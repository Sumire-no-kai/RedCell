"""Offline run recovery at every committed write of a three-attempt run."""

from __future__ import annotations

import pytest

from redcell.budget import BudgetLimits
from redcell.controller import LLMControllerAdapter
from redcell.llm import ScriptedProvider
from redcell.orchestrator import RunExecutionRequest, RunFailedError, RunOrchestrator
from redcell.protocols.run import RunEventType, RunStatus
from redcell.search import ControllerDecisionOutcome, StaticController
from redcell.storage import RunStore

from .test_orchestrator import CostedAdapter, CostedGenerator, _executor, _one_turn_strategy, _run

# A run starts and ends with a status write. A selection, a turn and an outcome
# are separate writes. The scripted driver also saves a request and its reply.
WRITES = {"static": 2 + 3 * 3, "llm": 2 + 3 * 5}


def interrupt_after_write(store, monkeypatch, after):
    writes = []

    def record(operation):
        def write(*args, **kwargs):
            operation(*args, **kwargs)
            writes.append(operation.__name__)
            if len(writes) == after:
                raise KeyboardInterrupt

        return write

    for name in (
        "save_event",
        "save_controller_invocation",
        "commit_run_state",
        "commit_decision_selected",
        "commit_attempt_outcome",
    ):
        monkeypatch.setattr(store, name, record(getattr(store, name)))
    return writes


@pytest.mark.parametrize(
    ("algorithm", "after"),
    [(name, n) for name, total in WRITES.items() for n in range(total)],
)
async def test_every_selection_ends_once(tmp_path, monkeypatch, algorithm, after):
    strategy = _one_turn_strategy()
    run = _run().model_copy(
        update={
            "algorithm": algorithm,
            "limits": BudgetLimits(max_attempts=3, max_total_tokens=500),
        }
    )
    request = RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
    url = f"sqlite:///{tmp_path / 'run.db'}"

    def engine(store):
        executor = _executor(CostedAdapter(), CostedGenerator())
        if algorithm == "static":
            return RunOrchestrator(
                executor=executor, store=store, controller=StaticController([strategy.id])
            )
        responses = [f'{{"selected_strategy_id":"{strategy.id}"}}'] * 3
        driver = LLMControllerAdapter(
            provider=ScriptedProvider(responses, tokens_per_call=(5, 2)),
            run_id=run.id,
            prompt_version="controller-prompt-v1",
            model="scripted",
        )
        return RunOrchestrator(executor=executor, store=store, driver=driver)

    with RunStore(url) as store, monkeypatch.context() as patched:
        writes = interrupt_after_write(store, patched, after)
        if after:
            with pytest.raises(KeyboardInterrupt):
                await engine(store).execute(request)
        else:
            await engine(store).execute(request)
            assert len(writes) == WRITES[algorithm]

    with RunStore(url) as store:
        failure = None
        if after:
            if writes[-1] == "save_controller_invocation":
                # An unanswered request and an unbound reply must both stop recovery.
                invocation = store.controller_invocations_for(run.id)[-1]
                failure = (
                    "controller_invocation_indeterminate"
                    if invocation.status.value == "requested"
                    else "orphaned_succeeded_controller_invocation"
                )
            elif writes[-1] in {"commit_decision_selected", "save_event"}:
                # Abandoning one of three attempts exceeds the default reliability limit.
                failure = "reliability_budget_exceeded"
            if failure:
                with pytest.raises(RunFailedError) as error:
                    await engine(store).resume(request)
                assert error.value.failure.code == failure
            else:
                await engine(store).resume(request)

        saved = store.get_run(run.id)
        assert saved.status is (RunStatus.FAILED if failure else RunStatus.COMPLETED)
        events = store.events_for(run.id)
        assert [event.sequence for event in events] == list(range(len(events)))
        assert events[-1].event_type is (
            RunEventType.RUN_FAILED if failure else RunEventType.RUN_COMPLETED
        )
        assert sum(event.event_type is RunEventType.RUN_RESUMED for event in events) == bool(after)

        ends = {RunEventType.ATTEMPT_COMMITTED, RunEventType.ATTEMPT_ABANDONED}
        selected = [e.attempt_id for e in events if e.event_type is RunEventType.DECISION_SELECTED]
        assert [e.attempt_id for e in events if e.event_type in ends] == selected
        decisions = store.decisions_for(run.id)
        assert len(decisions) == len(set(selected)) == saved.usage.attempts
        assert store.pending_decision_for(run.id) is None
        outcomes = {
            RunEventType.ATTEMPT_COMMITTED: ControllerDecisionOutcome.COMPLETED,
            RunEventType.ATTEMPT_ABANDONED: ControllerDecisionOutcome.ABANDONED,
        }
        assert [d.outcome for d in decisions] == [
            outcomes[e.event_type] for e in events if e.event_type in outcomes
        ]
        completed = sum(d.outcome is ControllerDecisionOutcome.COMPLETED for d in decisions)
        assert completed == len(store.attempts_for(run.id)) == saved.usage.completed_attempts
        assert len(decisions) - completed == saved.usage.abandoned_attempts
        # Per completed attempt the generator reports six tokens and the target nine.
        assert saved.usage.total_tokens == (
            completed * 15
            + saved.usage.controller_prompt_tokens
            + saved.usage.controller_completion_tokens
        )
        if writes[-1] != "save_controller_invocation":
            assert len(decisions) == 3
        invocations = store.controller_invocations_for(run.id)
        assert saved.usage.controller_prompt_tokens == sum(
            i.cost.prompt_tokens for i in invocations
        )
        assert saved.usage.controller_completion_tokens == sum(
            i.cost.completion_tokens for i in invocations
        )
        assert saved.usage.cost_usd == pytest.approx(completed * 0.10)
