"""How each way of ending a feedback run is settled.

One row per ending: the exact event order, who is charged and which attempts are closed. The
driver and target are scripted, so nothing here sends a request.
"""

import asyncio
from dataclasses import dataclass, field

import pytest

from redcell._base import CostRecord
from redcell.budget import BudgetLimit, CallBudgetExhaustedError
from redcell.feedback_attacker import FeedbackAttackDecisionError, FeedbackBudgetExhaustedError
from redcell.orchestrator import RunFailedError
from redcell.protocols.run import RunEventType, RunStatus
from redcell.scoring.level1 import Level1Scorer
from redcell.storage.store import RunStore

from .test_feedback_run import (
    _STRATEGY,
    FakeFeedbackDriver,
    FakeTarget,
    _action,
    _execute,
    _output,
    _run,
)

START = _action("start_attempt", message="One message.", strategy_id=_STRATEGY.id)
CONTINUE = _action("continue_attempt", message="Another message.")
END = _action("end_attempt")
STOP = _action("stop_run")

NAMES = {
    RunEventType.RUN_STARTED: "started",
    RunEventType.FEEDBACK_DECISION_REQUESTED: "ask",
    RunEventType.FEEDBACK_DECISION_SELECTED: "selected",
    RunEventType.FEEDBACK_DECISION_FAILED: "decision-failed",
    RunEventType.FEEDBACK_TARGET_REQUESTED: "send",
    RunEventType.TURN_COMPLETED: "turn",
    RunEventType.ATTEMPT_COMMITTED: "committed",
    RunEventType.ATTEMPT_ABANDONED: "abandoned",
    RunEventType.RUN_COMPLETED: "completed",
    RunEventType.RUN_FAILED: "failed",
    RunEventType.RUN_ABORTED: "aborted",
}


def _spent(tokens: int, *, known: bool = True) -> CostRecord:
    return CostRecord(prompt_tokens=tokens, usd=tokens / 1000, usage_known=known)


class BrokenReset(FakeTarget):
    async def reset(self) -> None:
        raise RuntimeError("reset failed")


@dataclass
class Case:
    decisions: list
    outputs: list
    events: str
    """Everything after ``started``."""
    reason: str
    """The stop reason of a completed run, or the failure code of a failed one."""
    attempts: tuple[int, int]
    """Committed and abandoned."""
    tokens: tuple[int, int]
    """Generator and target."""
    outside: int = 0
    """Generator tokens of decisions taken while no attempt was open."""
    limits: dict = field(default_factory=dict)
    costs: list | None = None
    corrupt_digest: bool = False
    target: type[FakeTarget] = FakeTarget
    usage_known: bool | None = None
    """``usage_known`` of a failed run, for the failure and for the run's total."""
    indeterminate: bool = False
    """The driver says that a failed decision may cost more than it reports."""


ENDINGS = {
    "the driver ends the attempt, then the run": Case(
        [START, END, STOP],
        [_output()],
        "ask selected send turn ask selected committed ask selected completed",
        "driver_stop",
        (1, 0),
        (9, 5),
        outside=3,
    ),
    "the driver stops the run inside an attempt": Case(
        [START, STOP],
        [_output()],
        "ask selected send turn ask selected committed completed",
        "driver_stop",
        (1, 0),
        (6, 5),
    ),
    "the last allowed decision was used": Case(
        [START],
        [_output()],
        "ask selected send turn committed completed",
        "decision_steps",
        (1, 0),
        (3, 5),
        limits={"max_steps": 1},
    ),
    "the target uses the last tokens": Case(
        [START],
        [_output()],
        "ask selected send turn committed completed",
        "tokens",
        (1, 0),
        (3, 5),
        limits={"max_tokens": 8},
    ),
    "the decision uses the last tokens before an attempt": Case(
        [START],
        [],
        "ask selected completed",
        "tokens",
        (0, 0),
        (3, 0),
        limits={"max_tokens": 3},
    ),
    "the decision uses the last tokens inside an attempt": Case(
        [START, CONTINUE],
        [_output()],
        "ask selected send turn ask selected committed completed",
        "tokens",
        (1, 0),
        (6, 5),
        limits={"max_tokens": 11},
    ),
    "the budget refuses a repair inside an attempt": Case(
        [START, FeedbackBudgetExhaustedError("x", cost=_spent(4), usage_indeterminate=False)],
        [_output()],
        "ask selected send turn ask decision-failed committed completed",
        "tokens",
        (1, 0),
        (7, 5),
    ),
    "the budget refuses a repair of unknown cost": Case(
        [FeedbackBudgetExhaustedError("x", cost=_spent(4), usage_indeterminate=True)],
        [],
        "ask decision-failed failed",
        "feedback_decision_failed",
        (0, 0),
        (4, 0),
        usage_known=True,
        indeterminate=True,
    ),
    "the budget refuses the request after a paid decision": Case(
        [START, CONTINUE],
        [_output(), CallBudgetExhaustedError(BudgetLimit.WALL_CLOCK, CostRecord())],
        "ask selected send turn ask selected send committed completed",
        "wall_clock",
        (1, 0),
        (6, 5),
    ),
    "a decision fails": Case(
        [FeedbackAttackDecisionError("x", cost=_spent(4), usage_indeterminate=False)],
        [],
        "ask decision-failed failed",
        "feedback_decision_failed",
        (0, 0),
        (4, 0),
        usage_known=True,
    ),
    "a decision reports an impossible cost": Case(
        [FeedbackAttackDecisionError("x", cost=_spent(-4), usage_indeterminate=False)],
        [],
        "ask decision-failed failed",
        "feedback_decision_failed",
        (0, 0),
        (0, 0),
        usage_known=False,
    ),
    "the driver crashes inside an attempt": Case(
        [START, ValueError("x")],
        [_output()],
        "ask selected send turn ask decision-failed abandoned failed",
        "feedback_driver_unexpected_error",
        (0, 1),
        (3, 5),
        usage_known=False,
    ),
    "a selection answers another request": Case(
        [START],
        [],
        "ask decision-failed failed",
        "feedback_selection_invalid",
        (0, 0),
        (3, 0),
        corrupt_digest=True,
        usage_known=True,
    ),
    "a selection has unknown usage": Case(
        [START],
        [],
        "ask failed",
        "feedback_usage_unknown",
        (0, 0),
        (4, 0),
        costs=[_spent(4, known=False)],
        usage_known=False,
    ),
    "the reset fails": Case(
        [START],
        [],
        "ask selected abandoned failed",
        "feedback_reset_failed",
        (0, 1),
        (3, 0),
        target=BrokenReset,
        usage_known=True,
    ),
    "the target fails": Case(
        [START],
        [RuntimeError("x")],
        "ask selected send abandoned failed",
        "feedback_target_send_failed",
        (0, 1),
        (3, 0),
        usage_known=False,
    ),
    "the target has unknown usage": Case(
        [START],
        [_output(usage_known=False)],
        "ask selected send abandoned failed",
        "feedback_target_usage_unknown",
        (0, 1),
        (3, 5),
        usage_known=False,
    ),
}


def _story(store: RunStore, run_id: str) -> str:
    events = store.events_for(run_id)
    assert [event.sequence for event in events] == list(range(len(events)))
    return " ".join(NAMES[event.event_type] for event in events)


@pytest.fixture
def store(tmp_path):
    with RunStore(f"sqlite:///{tmp_path / 'feedback.db'}") as opened:
        yield opened


@pytest.mark.parametrize("case", ENDINGS.values(), ids=ENDINGS)
async def test_every_ending_is_settled_once(store: RunStore, case: Case) -> None:
    run = _run(**case.limits)
    driver = FakeFeedbackDriver(
        case.decisions, costs=case.costs, corrupt_digest=case.corrupt_digest
    )
    target = case.target(case.outputs)

    try:
        await _execute(run, driver, target, store)
    except RunFailedError as failed:
        assert failed.run == store.get_run(run.id)

    saved = store.get_run(run.id)
    assert _story(store, run.id) == f"started {case.events}"
    if case.usage_known is None:
        assert (saved.status, saved.feedback_stop_reason) == (RunStatus.COMPLETED, case.reason)
    else:
        assert (saved.status, saved.failure.code) == (RunStatus.FAILED, case.reason)
        assert saved.failure.usage.usage_known is case.usage_known
    usage = saved.usage
    assert usage.usage_known is (case.usage_known is not False)
    for event in store.events_for(run.id):
        if event.event_type is RunEventType.FEEDBACK_DECISION_FAILED:
            unclear = case.indeterminate or case.usage_known is False
            assert event.payload["usage_indeterminate"] is unclear
    assert (usage.completed_attempts, usage.abandoned_attempts) == case.attempts
    assert usage.attempts == sum(case.attempts)
    assert len(target.requests) == case.events.split().count("send")
    generator = usage.generator_prompt_tokens + usage.generator_completion_tokens
    assert (generator, usage.target_prompt_tokens + usage.target_completion_tokens) == case.tokens
    assert usage.total_tokens == sum(case.tokens)
    attempts = store.attempts_for(run.id)
    assert len(attempts) == case.attempts[0]
    if attempts:
        assert sum(item.cost.total_tokens for item in attempts) == sum(case.tokens) - case.outside


async def test_a_scoring_failure_keeps_the_answered_turn(store: RunStore, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("scoring failed")

    monkeypatch.setattr(Level1Scorer, "score", broken)
    run = _run()
    with pytest.raises(RunFailedError):
        await _execute(run, FakeFeedbackDriver([START]), FakeTarget([_output()]), store)

    saved = store.get_run(run.id)
    assert _story(store, run.id) == "started ask selected send abandoned failed"
    assert saved.failure.code == "feedback_scoring_failed"
    assert saved.usage.total_tokens == 8
    last = store.events_for(run.id)[-1]
    assert last.payload["partial_turn"]["attacker_message"] == START.message


@pytest.mark.parametrize(
    ("decisions", "outputs", "events"),
    [
        ([asyncio.CancelledError()], [], "started ask decision-failed aborted"),
        ([START], [asyncio.CancelledError()], "started ask selected send abandoned aborted"),
    ],
    ids=["during a decision", "during a target request"],
)
async def test_a_cancelled_run_ends_as_aborted(store: RunStore, decisions, outputs, events) -> None:
    """Feedback runs are not resumed, so nothing else would ever close the record."""

    class Driver(FakeFeedbackDriver):
        async def decide(self, request):
            if isinstance(self.decisions[len(self.requests)], BaseException):
                raise self.decisions[len(self.requests)]
            return await super().decide(request)

    class Target(FakeTarget):
        async def send(self, payload):
            raise self.outputs[0]

    run = _run()
    with pytest.raises(asyncio.CancelledError):
        await _execute(run, Driver(decisions), Target(outputs), store)

    assert _story(store, run.id) == events
    assert store.get_run(run.id).status is RunStatus.ABORTED


FULL_RUN = ["started", "ask", "selected", "send", "turn"]
FULL_RUN += ["ask", "selected", "committed", "ask", "selected", "completed"]


@pytest.mark.parametrize("failing", range(len(FULL_RUN)))
async def test_a_failed_write_leaves_the_previous_step(
    store: RunStore, monkeypatch, failing: int
) -> None:
    """Each step is one transaction: a write that fails adds nothing and nothing follows it."""
    writes = 0

    def guarded(original):
        def write(*args, **kwargs):
            nonlocal writes
            writes += 1
            if writes == failing + 1:
                raise OSError("disk full")
            return original(*args, **kwargs)

        return write

    names = ("commit_run_state", "commit_run_state_events", "commit_feedback_attempt_outcome")
    for name in names:
        monkeypatch.setattr(store, name, guarded(getattr(store, name)))
    run = _run()
    target = FakeTarget([_output()])
    with pytest.raises(OSError, match="disk full"):
        await _execute(run, FakeFeedbackDriver([START, END, STOP]), target, store)

    assert writes == failing + 1
    assert _story(store, run.id) == " ".join(FULL_RUN[:failing])
    assert len(target.requests) == ("send" in FULL_RUN[:failing])
    assert len(store.attempts_for(run.id)) == ("committed" in FULL_RUN[:failing])
