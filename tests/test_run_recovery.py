"""A run killed after any write and resumed ends every selection exactly once.

The process ends right after one store write, for a free controller and for a paid one. Ending
it just before a write leaves the same file as ending it after the previous one. Services are
scripted, so nothing here sends a request.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress

import pytest

from redcell.budget import BudgetLimit
from redcell.controller import ControllerInvocation, ControllerInvocationStatus
from redcell.failures import DeliveryStatus
from redcell.llm.openai_compatible import ProviderRateLimitedError, ProviderTransientError
from redcell.orchestrator import RunFailedError, RunResumeError
from redcell.protocols.run import Run, RunEventType, RunStatus
from redcell.reliability import ReliabilityPolicy, SelectionReliabilityPolicy
from redcell.retry import RetryPolicy
from redcell.search.base import ControllerDecisionOutcome
from redcell.storage import RunStore

from .test_run_accounting import (
    ANSWER,
    ATTACK,
    CHOICE,
    INVALID,
    TOLERANT,
    Clock,
    Service,
    controlled,
    kill,
    new_run,
    orchestrator,
    request,
    slow_service,
)

WRITES = (
    "save_event",
    "save_controller_invocation",
    "commit_run_state",
    "commit_run_state_events",
    "commit_decision_selected",
    "commit_attempt_outcome",
    "commit_abandonment",
)
# The first selection needs a repair, the second fails twice, the later ones are valid.
CHOICES = (INVALID, CHOICE, INVALID, INVALID, CHOICE)
# Here the first selection waits before each of its two answers.
BUSY = ProviderRateLimitedError("busy")
THROTTLED = (BUSY, INVALID, BUSY, CHOICE)
TOTAL_WRITES = {"free": 11, "paid": 22, "throttled": 24}


def new(kind: str) -> Run:
    run = new_run(max_attempts=3, max_total_tokens=10_000)
    return run if kind == "free" else run.model_copy(update={"algorithm": "llm"})


def engine(store: RunStore, run: Run, *choices):
    if run.algorithm == "llm":
        retry = RetryPolicy(max_rate_limit_retries=2)
        return controlled(store, run, Service(*choices), Service(ANSWER), retry=retry)
    return orchestrator(store, Service(ATTACK), Service(ANSWER))


def record_writes(store: RunStore, monkeypatch, *, last: int | None = None) -> list[str]:
    """Name every write in order. End the process after number ``last``."""
    seen: list[str] = []

    def recorded(name, original):
        def write(*args, **kwargs):
            original(*args, **kwargs)
            seen.append(name)
            if len(seen) == last:
                raise KeyboardInterrupt

        return write

    for name in WRITES:
        monkeypatch.setattr(store, name, recorded(name, getattr(store, name)))
    return seen


@pytest.mark.parametrize("kind", TOTAL_WRITES)
async def test_the_cases_below_cover_every_write(tmp_path, monkeypatch, kind):
    run = new(kind)
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        seen = record_writes(store, monkeypatch)
        choices = THROTTLED if kind == "throttled" else CHOICES
        await engine(store, run, *choices).execute(request(run))
        assert len(seen) == TOTAL_WRITES[kind]
        assert store.get_run(run.id).status is RunStatus.COMPLETED


@pytest.mark.parametrize(
    ("kind", "last"),
    [(kind, last) for kind, total in TOTAL_WRITES.items() for last in range(1, total)],
)
async def test_every_selection_ends_once_after_a_resume(tmp_path, monkeypatch, kind, last):
    run = new(kind)
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store, monkeypatch.context() as patched:
        record_writes(store, patched, last=last)
        with pytest.raises(KeyboardInterrupt):
            choices = THROTTLED if kind == "throttled" else CHOICES
            await engine(store, run, *choices).execute(request(run))

    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        # A paid choice without its decision cannot be replayed. Nothing else ends the run early.
        used = {decision.invocation_id for decision in store.decisions_for(run.id)}
        lost_choice = any(
            invocation.id not in used
            for invocation in store.controller_invocations_for(run.id)
            if invocation.status is not ControllerInvocationStatus.FAILED
        )
        with suppress(RunFailedError):
            await engine(store, run, CHOICE).resume(request(run))
        saved, events = store.get_run(run.id), store.events_for(run.id)
        assert saved.status is (RunStatus.FAILED if lost_choice else RunStatus.COMPLETED)

        usage, kinds = saved.usage, Counter(event.event_type for event in events)
        assert [event.sequence for event in events] == list(range(len(events)))
        assert kinds[RunEventType.RUN_COMPLETED] + kinds[RunEventType.RUN_FAILED] == 1

        # Each selected attempt ends in one commit or one abandonment, with a matching decision.
        ends = {RunEventType.ATTEMPT_COMMITTED, RunEventType.ATTEMPT_ABANDONED}
        ended = [event.attempt_id for event in events if event.event_type in ends]
        assert ended == [
            event.attempt_id
            for event in events
            if event.event_type is RunEventType.DECISION_SELECTED
        ]
        outcomes = Counter(decision.outcome for decision in store.decisions_for(run.id))
        assert outcomes[ControllerDecisionOutcome.PENDING] == 0
        assert outcomes[ControllerDecisionOutcome.COMPLETED] == usage.completed_attempts
        assert outcomes[ControllerDecisionOutcome.ABANDONED] == usage.abandoned_attempts
        assert usage.attempts == usage.completed_attempts + usage.abandoned_attempts
        assert len(store.attempts_for(run.id)) == usage.completed_attempts

        # Every answered controller request is charged once, whatever became of its answer.
        invocations = store.controller_invocations_for(run.id)
        assert [i.logical_selection_index for i in invocations] == list(range(len(invocations)))
        assert usage.controller_prompt_tokens == sum(i.cost.prompt_tokens for i in invocations)
        assert kinds[RunEventType.SELECTION_ABANDONED] == usage.abandoned_selections
        if not lost_choice:
            assert usage.completed_attempts + usage.abandoned_attempts == 3


@pytest.mark.parametrize("ending", ["cancelled", "failed"])
async def test_a_finished_attempt_survives_an_interrupted_commit(tmp_path, monkeypatch, ending):
    """The attempt has its outcome. Whatever stops its commit must not turn it into a loss."""
    run = new("free")
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        commit, calls = store.commit_attempt_outcome, 0

        def interrupted(**fields):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise asyncio.CancelledError if ending == "cancelled" else ValueError("broken")
            commit(**fields)

        monkeypatch.setattr(store, "commit_attempt_outcome", interrupted)
        with pytest.raises(asyncio.CancelledError if ending == "cancelled" else RunFailedError):
            await engine(store, run).execute(request(run))

        saved = store.get_run(run.id)
        assert saved.status is (RunStatus.ABORTED if ending == "cancelled" else RunStatus.FAILED)
        assert len(store.attempts_for(run.id)) == saved.usage.completed_attempts == 2
        assert saved.usage.abandoned_attempts == 0
        last = store.events_for(run.id)[-1]
        assert last.attempt_id == store.attempts_for(run.id)[-1].id
        outcomes = {decision.outcome for decision in store.decisions_for(run.id)}
        assert outcomes == {ControllerDecisionOutcome.COMPLETED}


# Each execution either answers or is refused by a rate limit without a retry.
STREAKS = {
    "a row of three": (".xxx", None, RunStatus.FAILED),
    "a success in between": ("xx.xx.", None, RunStatus.COMPLETED),
    "a row across a crash": (".xxx", 3, RunStatus.FAILED),
    "a success before the crash": ("xx.x.", 3, RunStatus.COMPLETED),
}


@pytest.mark.parametrize("name", STREAKS)
async def test_only_an_unbroken_row_of_lost_attempts_ends_the_run(tmp_path, monkeypatch, name):
    pattern, crash_after, expected = STREAKS[name]
    policy = ReliabilityPolicy(max_consecutive_abandoned=3, max_abandoned_fraction=1.0)
    script = [ANSWER if mark == "." else ProviderRateLimitedError("busy") for mark in pattern]
    run = new_run(max_attempts=len(pattern))

    def start(store, replies):
        return orchestrator(store, Service(ATTACK), Service(*replies), reliability_policy=policy)

    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        if crash_after is None:
            with suppress(RunFailedError):
                await start(store, script).execute(request(run))
        else:
            with monkeypatch.context() as patched:
                # The run starts with one write. Each attempt then selects and ends with one
                # write each, and an answered one also saves its turn.
                answered = pattern[:crash_after].count(".")
                record_writes(store, patched, last=1 + 2 * crash_after + answered)
                with pytest.raises(KeyboardInterrupt):
                    await start(store, script).execute(request(run))
            with suppress(RunFailedError):
                await start(store, script[crash_after:]).resume(request(run))
        saved = store.get_run(run.id)
        assert saved.status is expected
        assert saved.usage.attempts == len(pattern)
        if expected is RunStatus.FAILED:
            assert saved.failure.code == "reliability_budget_exceeded"


async def test_the_final_reliability_check_names_the_last_lost_attempt(tmp_path):
    policy = ReliabilityPolicy(max_consecutive_abandoned=5, max_abandoned_fraction=0.10)
    target = Service(ANSWER, ProviderRateLimitedError("busy"), ANSWER)
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        built = orchestrator(store, Service(ATTACK), target, reliability_policy=policy)
        with pytest.raises(RunFailedError) as failed:
            await built.execute(request(new_run(max_attempts=3)))

    assert target.calls == 3
    assert failed.value.failure.code == "reliability_budget_exceeded"
    assert failed.value.failure.details["last_failure_kind"] == "rate_limited"


async def test_a_lost_attempt_is_not_abandoned_again_when_the_run_is_cancelled(tmp_path):
    run = new("paid")
    controller = Service(CHOICE, asyncio.CancelledError())
    target = Service(ProviderRateLimitedError("busy"))
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        with pytest.raises(asyncio.CancelledError):
            await controlled(store, run, controller, target).execute(request(run))
        story = [event.event_type for event in store.events_for(run.id)]
    assert story == [
        RunEventType.RUN_STARTED,
        RunEventType.DECISION_SELECTED,
        RunEventType.ATTEMPT_ABANDONED,
        RunEventType.RUN_ABORTED,
    ]


@pytest.mark.parametrize("ending", ["cancelled", "crashed"])
async def test_an_open_attempt_ends_before_its_run(tmp_path, monkeypatch, ending):
    run = new("free")
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        built = orchestrator(store, Service(ATTACK), Service(asyncio.CancelledError()))
        if ending == "crashed":

            async def crash(*_args):
                raise RuntimeError("not expected")

            monkeypatch.setattr(built, "_execute_with_retry", crash)
        with pytest.raises((asyncio.CancelledError, RunFailedError)):
            await built.execute(request(run))
        story = [event.event_type for event in store.events_for(run.id)]
    last = RunEventType.RUN_ABORTED if ending == "cancelled" else RunEventType.RUN_FAILED
    assert story == [
        RunEventType.RUN_STARTED,
        RunEventType.DECISION_SELECTED,
        RunEventType.ATTEMPT_ABANDONED,
        last,
    ]


@pytest.mark.parametrize("answered", [True, False])
async def test_a_crash_before_the_last_write_keeps_the_final_reliability_check(
    tmp_path, monkeypatch, answered
):
    """The second paid selection uses the last tokens, so its attempt never starts."""
    spent = [CHOICE, ATTACK, CHOICE, *([ANSWER] if answered else [])]
    target = Service(ANSWER if answered else ProviderRateLimitedError("busy"))
    run = new_run(max_attempts=5, max_total_tokens=sum(item.total_tokens for item in spent))
    run = run.model_copy(update={"algorithm": "llm"})
    writes, ends = 0, []
    for name in ("whole", "interrupted"):
        with RunStore(f"sqlite:///{tmp_path / name}.db") as store:
            with monkeypatch.context() as patched, suppress(RunFailedError, KeyboardInterrupt):
                seen = record_writes(store, patched, last=writes - 1 if writes else None)
                await controlled(store, run, Service(CHOICE), target).execute(request(run))
            writes = len(seen)
            if name == "interrupted":
                assert store.get_run(run.id).status is RunStatus.RUNNING
                with suppress(RunFailedError):
                    await controlled(store, run, Service(CHOICE), target).resume(request(run))
            saved = store.get_run(run.id)
            assert len(store.controller_invocations_for(run.id)) == 2
            assert saved.usage.total_tokens == run.limits.max_total_tokens
            last = store.events_for(run.id)[-1].event_type
            ends.append((saved.status, saved.failure and saved.failure.code, last))
    assert ends[0] == ends[1]
    assert ends[0][0] is (RunStatus.COMPLETED if answered else RunStatus.FAILED)


async def test_a_valid_selection_ends_a_row_of_failed_ones(tmp_path):
    controller = Service(INVALID, INVALID, CHOICE, INVALID, INVALID, CHOICE)
    run = new("paid").model_copy(
        update={
            "selection_reliability": SelectionReliabilityPolicy(
                max_consecutive_abandoned_selections=2
            )
        }
    )
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        result = await controlled(store, run, controller, Service(ANSWER)).execute(request(run))

    assert result.run.status is RunStatus.COMPLETED
    assert result.run.usage.abandoned_selections == 2


# An earlier version could leave a second failure behind. The first write of the resumed run
# settles both. The next ones belong to the selection that follows.
@pytest.mark.parametrize("last", range(1, 4))
async def test_a_crash_while_old_failures_are_settled_charges_none_twice(
    tmp_path, monkeypatch, last
):
    tolerant = SelectionReliabilityPolicy(max_consecutive_abandoned_selections=5)
    run = new("paid").model_copy(update={"selection_reliability": tolerant})
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        with monkeypatch.context() as patched:
            record_writes(store, patched, last=4)
            with pytest.raises(KeyboardInterrupt):
                await engine(store, run, INVALID).execute(request(run))
        (failed,) = store.controller_invocations_for(run.id)
        assert failed.status is ControllerInvocationStatus.FAILED
        second = failed.model_dump(exclude={"id", "created_at"}) | {"logical_selection_index": 1}
        store.save_controller_invocation(ControllerInvocation.model_validate(second))

        with monkeypatch.context() as patched:
            record_writes(store, patched, last=last)
            with pytest.raises(KeyboardInterrupt):
                await engine(store, run, CHOICE).resume(request(run))
        with suppress(RunFailedError):
            await engine(store, run, CHOICE).resume(request(run))

        saved, invocations = store.get_run(run.id), store.controller_invocations_for(run.id)
        assert saved.usage.controller_prompt_tokens == sum(
            invocation.cost.prompt_tokens for invocation in invocations
        )
        assert saved.usage.abandoned_selections == 2
        kinds = Counter(event.event_type for event in store.events_for(run.id))
        assert kinds[RunEventType.SELECTION_ABANDONED] == 2


# What the run's thresholds make of one answered and one lost attempt.
BLOCKED_ENDS = {
    "completed": (TOLERANT, RunStatus.COMPLETED),
    "too many in a row": (
        ReliabilityPolicy(max_consecutive_abandoned=1, max_abandoned_fraction=1.0),
        RunStatus.FAILED,
    ),
    "too large a share": (ReliabilityPolicy(max_abandoned_fraction=0.1), RunStatus.FAILED),
}


@pytest.mark.parametrize("name", BLOCKED_ENDS)
async def test_a_refused_wait_is_stored_together_with_the_end_of_the_run(
    tmp_path, monkeypatch, name
):
    """Only the refused wait tells that the run cannot go on. A resume would not know it."""
    policy, expected = BLOCKED_ENDS[name]
    clock = Clock()
    options = {
        "retry": RetryPolicy(rate_limit_max_delay_seconds=60, retry_after_jitter_seconds=0),
        "reliability_policy": policy,
        "clock": clock,
        "utcnow": clock.utcnow,
    }
    busy = ProviderRateLimitedError("busy", retry_after_seconds=60)
    run = new_run(max_attempts=4, max_wall_seconds=100)
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store, monkeypatch.context() as patched:
        kill(patched, store, "commit_abandonment", call=1, after=True)
        built = orchestrator(
            store, Service(ATTACK), slow_service(clock, 30, ANSWER, busy), **options
        )
        with pytest.raises(KeyboardInterrupt):
            await built.execute(request(run))

    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        saved = store.get_run(run.id)
        assert (saved.status, saved.usage.attempts) == (expected, 2)
        if name != "too many in a row":
            assert saved.stopped_by is BudgetLimit.WALL_CLOCK
        target = Service(ANSWER)
        with pytest.raises(RunResumeError):
            await orchestrator(store, Service(ATTACK), target, **options).resume(request(run))
        assert target.calls == 0
        # The wait never happened, so it is not part of the elapsed time.
        assert saved.usage.wall_seconds == 60
        story = [event.event_type for event in store.events_for(run.id)][-2:]
        end = RunEventType.RUN_COMPLETED
        if expected is RunStatus.FAILED:
            end = RunEventType.RUN_FAILED
            assert saved.failure.code == "reliability_budget_exceeded"
        assert story == [RunEventType.ATTEMPT_ABANDONED, end]


IN_A_ROW = ReliabilityPolicy(max_consecutive_abandoned=5, max_abandoned_fraction=1.0)
SHARE = ReliabilityPolicy(max_abandoned_fraction=0.5, fraction_min_attempts=3)


async def interrupt(path, monkeypatch, run: Run, times: int, **options) -> None:
    """End the process ``times`` times, each time right after a turn was saved."""
    for index in range(times):
        with RunStore(f"sqlite:///{path}") as store, monkeypatch.context() as patched:
            kill(patched, store, "save_event", call=1, after=True)
            built = orchestrator(store, Service(ATTACK), Service(ANSWER), **options)
            with pytest.raises(KeyboardInterrupt):
                await (built.resume if index else built.execute)(request(run))


@pytest.mark.parametrize(
    ("interruptions", "attempts", "policy", "expected"),
    [
        (4, 55, IN_A_ROW, RunStatus.COMPLETED),
        (5, 55, IN_A_ROW, RunStatus.FAILED),
        (5, 5, IN_A_ROW, RunStatus.FAILED),
        (2, 55, SHARE, RunStatus.COMPLETED),
        (3, 55, SHARE, RunStatus.FAILED),
    ],
    ids=["one below", "at the limit", "budget used up too", "few attempts", "share"],
)
async def test_interrupted_attempts_count_before_the_next_request(
    tmp_path, monkeypatch, interruptions, attempts, policy, expected
):
    path, run = tmp_path / "runs.db", new_run(max_attempts=attempts)
    await interrupt(path, monkeypatch, run, interruptions, reliability_policy=policy)

    target = Service(ANSWER)
    with RunStore(f"sqlite:///{path}") as store:
        # The thresholds stored with the run count, not the ones a later process brings along.
        built = orchestrator(store, Service(ATTACK), target, reliability_policy=TOLERANT)
        with suppress(RunFailedError):
            await built.resume(request(run))
        saved = store.get_run(run.id)
        story = Counter(event.event_type for event in store.events_for(run.id))
    assert story[RunEventType.RUN_COMPLETED] + story[RunEventType.RUN_FAILED] == 1
    if expected is RunStatus.COMPLETED:
        assert (target.calls, saved.status) == (attempts - interruptions, RunStatus.COMPLETED)
        return
    assert (target.calls, saved.status) == (0, RunStatus.FAILED)
    assert saved.usage.abandoned_attempts == saved.usage.attempts == interruptions
    assert saved.failure.code == "reliability_budget_exceeded"
    assert saved.failure.details["last_failure_kind"] == "ambiguous_side_effect"


async def test_a_crash_while_a_resume_ends_the_run_does_not_lose_the_end(tmp_path, monkeypatch):
    path, run = tmp_path / "runs.db", new_run(max_attempts=55)
    policy = ReliabilityPolicy(max_consecutive_abandoned=2)
    await interrupt(path, monkeypatch, run, 2, reliability_policy=policy)
    with RunStore(f"sqlite:///{path}") as store, monkeypatch.context() as patched:
        kill(patched, store, "commit_abandonment", call=1, after=True)
        with pytest.raises(KeyboardInterrupt):
            await orchestrator(store, Service(ATTACK), Service(ANSWER)).resume(request(run))
        assert store.get_run(run.id).status is RunStatus.RUNNING

    target = Service(ANSWER)
    with RunStore(f"sqlite:///{path}") as store:
        with pytest.raises(RunFailedError):
            await orchestrator(store, Service(ATTACK), target).resume(request(run))
        saved = store.get_run(run.id)
        ends = [e for e in store.events_for(run.id) if e.event_type is RunEventType.RUN_FAILED]
    assert (target.calls, saved.usage.attempts, len(ends)) == (0, 2, 1)
    # The second attempt may have reached the target. The reason must not say otherwise.
    assert saved.failure.details["last_failure_kind"] == "ambiguous_side_effect"
    assert saved.failure.delivery_status is DeliveryStatus.UNKNOWN


async def test_a_resume_still_knows_why_the_last_attempt_was_lost(tmp_path, monkeypatch):
    """The rate limit is stored with the attempt, and the run ends in the write after it."""
    run = new_run(max_attempts=2)
    policy = ReliabilityPolicy(max_consecutive_abandoned=5, max_abandoned_fraction=0.10)
    ends = []
    for name in ("whole", "interrupted"):
        with RunStore(f"sqlite:///{tmp_path / name}.db") as store:
            refused = ProviderTransientError("connection refused", request_sent=False)
            target = Service(refused, ProviderRateLimitedError("busy"))
            built = orchestrator(store, Service(ATTACK), target, reliability_policy=policy)
            with monkeypatch.context() as patched:
                if name == "interrupted":
                    kill(patched, store, "commit_abandonment", call=2, after=True)
                with pytest.raises((RunFailedError, KeyboardInterrupt)):
                    await built.execute(request(run))
            if name == "interrupted":
                assert store.get_run(run.id).status is RunStatus.RUNNING
                built = orchestrator(store, Service(ATTACK), Service(ANSWER))
                with pytest.raises(RunFailedError):
                    await built.resume(request(run))
            ends.append(store.get_run(run.id).failure)
    assert ends[0].details["last_failure_kind"] == "rate_limited"
    assert ends[0] == ends[1]


async def test_a_selection_without_an_attempt_is_not_a_lost_attempt(tmp_path, monkeypatch):
    """The third paid selection uses the last tokens. Only one attempt was lost before it."""
    spent = [CHOICE, ATTACK, ANSWER, CHOICE, ATTACK, CHOICE]
    policy = ReliabilityPolicy(max_consecutive_abandoned=2, max_abandoned_fraction=1.0)
    run = new_run(max_attempts=5, max_total_tokens=sum(item.total_tokens for item in spent))
    run = run.model_copy(update={"algorithm": "llm"})

    def start(store):
        target = Service(ANSWER, ProviderRateLimitedError("busy"))
        return controlled(store, run, Service(CHOICE), target, reliability_policy=policy)

    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        with monkeypatch.context() as patched:
            kill(patched, store, "commit_abandonment", call=2, after=True)
            with pytest.raises(KeyboardInterrupt):
                await start(store).execute(request(run))
        result = await start(store).resume(request(run))
    assert result.run.status is RunStatus.COMPLETED
    assert result.run.usage.abandoned_attempts == 1


async def test_a_resume_judges_the_share_only_where_a_whole_run_would(tmp_path, monkeypatch):
    """The share is checked when an attempt is lost, and there were too few attempts then."""
    path, run = tmp_path / "runs.db", new_run(max_attempts=10)
    await interrupt(path, monkeypatch, run, 2, reliability_policy=SHARE)
    with RunStore(f"sqlite:///{path}") as store, monkeypatch.context() as patched:
        kill(patched, store, "commit_attempt_outcome", call=1, after=True)
        with pytest.raises(KeyboardInterrupt):
            await orchestrator(store, Service(ATTACK), Service(ANSWER)).resume(request(run))
        usage = store.get_run(run.id).usage
        assert (usage.attempts, usage.abandoned_attempts) == (3, 2)

    with RunStore(f"sqlite:///{path}") as store:
        result = await orchestrator(store, Service(ATTACK), Service(ANSWER)).resume(request(run))
    assert result.run.status is RunStatus.COMPLETED


async def test_a_run_cancelled_during_its_last_write_does_not_keep_the_lost_end(
    tmp_path, monkeypatch
):
    """That end would have been a failed reliability check. The stored run says only aborted."""
    run = new_run(max_attempts=2)
    policy = ReliabilityPolicy(max_consecutive_abandoned=5, max_abandoned_fraction=0.10)
    target = Service(ProviderRateLimitedError("busy"), ANSWER)
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as store:
        commit = store.commit_run_state

        def cancelled_once(**fields):
            if fields["run"].status is RunStatus.FAILED:
                raise asyncio.CancelledError
            commit(**fields)

        monkeypatch.setattr(store, "commit_run_state", cancelled_once)
        with pytest.raises(asyncio.CancelledError):
            await orchestrator(store, Service(ATTACK), target, reliability_policy=policy).execute(
                request(run)
            )
        saved = store.get_run(run.id)
    assert (saved.status, saved.failure, saved.stopped_by) == (RunStatus.ABORTED, None, None)
