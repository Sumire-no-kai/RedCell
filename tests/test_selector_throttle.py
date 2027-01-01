"""A rate-limited strategy selector is asked again, within the limits that attempts already have.

Services are scripted and time is simulated, so nothing here sends a request or waits.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.exc import DatabaseError, OperationalError

from redcell.budget import BudgetLimit
from redcell.controller import ControllerInvocationStatus, UsageStatus
from redcell.llm.openai_compatible import (
    ProviderConfigurationError,
    ProviderProtocolError,
    ProviderRateLimitedError,
    ProviderTransientError,
)
from redcell.protocols.run import RunEventType, RunStatus
from redcell.retry import RetryPolicy
from redcell.storage import RunStore

from .test_run_accounting import (
    ANSWER,
    ATTACK,
    CHOICE,
    INVALID,
    Clock,
    Service,
    controlled,
    events,
    kill,
    new_run,
    request,
    settle,
)

BUSY = ProviderRateLimitedError("busy", retry_after_seconds=7)
RETRY = RetryPolicy(max_rate_limit_retries=2, retry_after_jitter_seconds=0)
# The request that meets the limit: the first one of a selection, or its repair.
BEFORE = {"first request": (), "repair": (INVALID,)}


@pytest.fixture
def store(tmp_path):
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as opened:
        yield opened


def selector_run(**limits):
    return new_run(**{"max_total_tokens": 10_000, **limits}).model_copy(update={"algorithm": "llm"})


def charged(saved) -> tuple[int, float]:
    return saved.usage.controller_prompt_tokens, round(saved.usage.cost_usd, 6)


def bill(*replies, attempt: bool = True) -> tuple[int, float]:
    other = ATTACK.cost_usd + ANSWER.cost_usd if attempt else 0
    return sum(r.prompt_tokens for r in replies), round(sum(r.cost_usd for r in replies) + other, 6)


@pytest.mark.parametrize("before", BEFORE.values(), ids=BEFORE)
@pytest.mark.parametrize("refusals", [1, 2])
async def test_the_refused_request_is_sent_again_after_the_wait(store, before, refusals):
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        (waiting,) = store.controller_invocations_for(run.id)
        # Nothing is on its way now, and what the selection cost so far is known.
        assert waiting.status is ControllerInvocationStatus.FAILED
        assert waiting.usage_status is UsageStatus.KNOWN
        assert waiting.cost.prompt_tokens == sum(reply.prompt_tokens for reply in before)

    run = selector_run()
    selector, target = Service(*before, *[BUSY] * refusals, CHOICE), Service(ANSWER)
    saved = await settle(
        store, run, controlled(store, run, selector, target, retry=RETRY, sleep=sleep)
    )

    assert (saved.status, target.calls) == (RunStatus.COMPLETED, 1)
    assert selector.calls == len(before) + refusals + 1
    assert waits == [7] * refusals
    assert charged(saved) == bill(*before, CHOICE)
    assert saved.usage.usage_known
    assert (saved.usage.successful_selections, saved.usage.abandoned_selections) == (1, 0)
    assert saved.usage.retries == refusals
    (invocation,) = store.controller_invocations_for(run.id)
    assert invocation.status is ControllerInvocationStatus.SUCCEEDED
    assert invocation.failure is None
    scheduled = events(store, run, RunEventType.RETRY_SCHEDULED)
    assert [event.payload["retry_number"] for event in scheduled] == [*range(1, refusals + 1)]
    assert {event.payload["failure"]["stage"] for event in scheduled} == {"controller_selection"}


async def test_both_requests_of_a_selection_share_the_retries(store):
    run = selector_run()
    selector, target = Service(BUSY, INVALID, BUSY, BUSY, CHOICE), Service(ANSWER)
    saved = await settle(store, run, controlled(store, run, selector, target, retry=RETRY))

    assert (selector.calls, target.calls) == (4, 0)
    assert saved.status is RunStatus.FAILED
    assert saved.failure.code == "controller_invocation_indeterminate"
    assert charged(saved) == bill(INVALID, attempt=False)
    assert saved.usage.usage_known


@pytest.mark.parametrize("before", BEFORE.values(), ids=BEFORE)
@pytest.mark.parametrize(
    "failure",
    [
        ProviderRateLimitedError("quota", retry_after_seconds=1, daily_quota_exhausted=True),
        ProviderConfigurationError("no such model"),
        ProviderProtocolError("broken reply"),
        ProviderTransientError("timed out"),
        ProviderTransientError("no connection", request_sent=False),
    ],
    ids=["daily quota", "configuration", "protocol", "timeout", "not sent"],
)
async def test_any_other_failure_is_not_repeated(store, before, failure):
    run = selector_run()
    selector, target = Service(*before, failure, CHOICE), Service(ANSWER)
    saved = await settle(store, run, controlled(store, run, selector, target, retry=RETRY))

    assert (selector.calls, target.calls) == (len(before) + 1, 0)
    assert saved.status is RunStatus.FAILED
    assert saved.failure.code == "controller_invocation_indeterminate"
    assert charged(saved) == bill(*before, attempt=False)
    assert not events(store, run, RunEventType.RETRY_SCHEDULED)


@pytest.mark.parametrize("before", BEFORE.values(), ids=BEFORE)
@pytest.mark.parametrize("crash", [None, "save_controller_invocation", "commit_run_state_events"])
async def test_a_wait_beyond_the_time_limit_ends_the_run_at_once(store, monkeypatch, before, crash):
    """The limit is not used up yet, so nothing but the stored refusal tells a resume to stop.

    One attempt was completed before. Without any the run would fail for having no sample.
    """
    clock, run = Clock(), selector_run(max_attempts=4, max_wall_seconds=5)
    options = {"retry": RETRY, "clock": clock, "utcnow": clock.utcnow}
    selector = Service(CHOICE, *before, BUSY, CHOICE)
    built = controlled(store, run, selector, Service(ANSWER), **options)
    if crash is None:
        await built.execute(request(run))
    else:
        with monkeypatch.context() as patched:
            call = len(before) + 4 if crash == "save_controller_invocation" else 1
            kill(patched, store, crash, call=call, after=True)
            with pytest.raises(KeyboardInterrupt):
                await built.execute(request(run))
    later = Service(CHOICE)
    if store.get_run(run.id).status is RunStatus.RUNNING:
        assert crash == "save_controller_invocation"
        resumed = await controlled(store, run, later, Service(ANSWER), **options).resume(
            request(run)
        )
        assert resumed.run.status is RunStatus.COMPLETED

    saved = store.get_run(run.id)
    assert (selector.calls, later.calls) == (len(before) + 2, 0)
    assert (saved.status, saved.stopped_by) == (RunStatus.COMPLETED, BudgetLimit.WALL_CLOCK)
    assert charged(saved) == bill(CHOICE, *before)
    assert (saved.usage.attempts, saved.usage.abandoned_selections) == (1, 1)
    assert saved.usage.retries == 0
    assert [event.event_type for event in store.events_for(run.id)][-2:] == [
        RunEventType.SELECTION_ABANDONED,
        RunEventType.RUN_COMPLETED,
    ]


async def test_the_limits_are_checked_again_after_the_wait(store):
    clock, run = Clock(), selector_run(max_attempts=2, max_wall_seconds=10)

    async def overslept(seconds: float) -> None:
        clock.seconds += seconds + 5

    selector = Service(CHOICE, BUSY, CHOICE)
    options = {"retry": RETRY, "clock": clock, "utcnow": clock.utcnow, "sleep": overslept}
    saved = await settle(store, run, controlled(store, run, selector, Service(ANSWER), **options))

    assert selector.calls == 2
    assert (saved.status, saved.stopped_by) == (RunStatus.COMPLETED, BudgetLimit.WALL_CLOCK)
    assert (saved.usage.retries, saved.usage.usage_known) == (1, True)


@pytest.mark.parametrize("before", BEFORE.values(), ids=BEFORE)
@pytest.mark.parametrize("deadline, crash", [(7.1, False), (7.1, True), (8, False)])
async def test_the_last_write_before_sending_can_use_up_the_budget(
    store, monkeypatch, before, deadline, crash
):
    clock, run = Clock(), selector_run(max_attempts=2, max_wall_seconds=deadline)
    selector, target = Service(CHOICE, *before, BUSY, CHOICE), Service(ANSWER)
    save = store.save_controller_invocation

    async def wait(seconds: float) -> None:
        clock.seconds += seconds

    def save_after_lock(invocation):
        if clock.seconds == 7 and invocation.status is ControllerInvocationStatus.REQUESTED:
            raise OperationalError("save", {}, RuntimeError("database is locked"))
        save(invocation)
        if crash and clock.seconds > 7 and invocation.status is ControllerInvocationStatus.FAILED:
            raise KeyboardInterrupt

    options = dict(
        retry=RETRY.model_copy(update={"full_jitter": False}),
        clock=clock,
        utcnow=clock.utcnow,
        sleep=wait,
    )
    built = controlled(store, run, selector, target, **options)
    with monkeypatch.context() as patched:
        patched.setattr(store, "save_controller_invocation", save_after_lock)
        if crash:
            with pytest.raises(KeyboardInterrupt):
                await built.execute(request(run))
        else:
            await built.execute(request(run))
    if crash:
        await controlled(store, run, selector, target, **options).resume(request(run))

    saved = store.get_run(run.id)
    assert clock.seconds == 7.5
    assert saved.status is RunStatus.COMPLETED and saved.usage.usage_known
    last = store.controller_invocations_for(run.id)[-1]
    if deadline > clock.seconds:
        assert (selector.calls, target.calls) == (len(before) + 3, 2)
        assert last.status is ControllerInvocationStatus.SUCCEEDED
    else:
        assert (selector.calls, target.calls) == (len(before) + 2, 1)
        assert saved.stopped_by is BudgetLimit.WALL_CLOCK
        assert charged(saved) == bill(CHOICE, *before)
        assert last.status is ControllerInvocationStatus.FAILED
        assert last.usage_status is UsageStatus.KNOWN
        assert last.failure == {
            "code": "budget_exhausted_before_request",
            "limit": BudgetLimit.WALL_CLOCK.value,
        }


@pytest.mark.parametrize("before", BEFORE.values(), ids=BEFORE)
@pytest.mark.parametrize("ending", [asyncio.CancelledError, KeyboardInterrupt])
async def test_a_run_that_stops_during_the_wait_is_charged_once(store, before, ending):
    async def interrupted(_seconds: float) -> None:
        raise ending

    run = selector_run()
    built = controlled(
        store, run, Service(*before, BUSY), Service(ANSWER), retry=RETRY, sleep=interrupted
    )
    with pytest.raises(ending):
        await built.execute(request(run))
    if ending is asyncio.CancelledError:
        saved = store.get_run(run.id)
        assert (saved.status, saved.usage.abandoned_selections) == (RunStatus.ABORTED, 0)
        assert charged(saved) == bill(*before, attempt=False)
    else:
        selector = Service(CHOICE)
        await controlled(store, run, selector, Service(ANSWER), retry=RETRY).resume(request(run))
        saved = store.get_run(run.id)
        assert selector.calls == 1
        assert (saved.status, saved.usage.abandoned_selections) == (RunStatus.COMPLETED, 1)
        assert charged(saved) == bill(*before, CHOICE)
    assert saved.usage.usage_known


async def test_a_crash_during_the_repair_keeps_the_cost_of_the_first_reply(store):
    """The repair may have been billed, so the total is a lower bound that holds the known part."""
    run = selector_run()
    with pytest.raises(KeyboardInterrupt):
        await controlled(
            store, run, Service(INVALID, KeyboardInterrupt()), Service(ANSWER)
        ).execute(request(run))
    selector = Service(CHOICE)
    saved = store.get_run(run.id)
    assert saved.usage.controller_prompt_tokens == 0
    with pytest.raises(Exception, match="unknown delivery"):
        await controlled(store, run, selector, Service(ANSWER)).resume(request(run))

    saved = store.get_run(run.id)
    assert (selector.calls, saved.status) == (0, RunStatus.FAILED)
    assert charged(saved) == bill(INVALID, attempt=False)
    assert not saved.usage.usage_known


@pytest.mark.parametrize(
    ("replies", "method", "call"),
    [
        ((INVALID, CHOICE), "save_controller_invocation", 2),
        ((INVALID, BUSY, CHOICE), "save_controller_invocation", 3),
        ((INVALID, BUSY, CHOICE), "commit_run_state", 2),
        ((INVALID, BUSY, CHOICE), "save_controller_invocation", 4),
    ],
    ids=["before the repair", "before the wait", "the retry event", "after the wait"],
)
@pytest.mark.parametrize("lost", ["database", "cancelled"])
async def test_a_write_that_fails_between_two_requests_keeps_the_paid_answer(
    store, monkeypatch, replies, method, call, lost
):
    error = DatabaseError("", {}, RuntimeError("database disk image is malformed"))
    original, calls = getattr(store, method), 0

    def failing(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == call:
            raise error if lost == "database" else asyncio.CancelledError
        original(*args, **kwargs)

    monkeypatch.setattr(store, method, failing)
    selector, run = Service(*replies), selector_run()
    saved = await settle(store, run, controlled(store, run, selector, Service(ANSWER), retry=RETRY))

    assert saved.status is (RunStatus.FAILED if lost == "database" else RunStatus.ABORTED)
    assert selector.calls < len(replies)
    # Nothing was on its way, so what the first answer cost is the whole bill.
    assert charged(saved) == bill(INVALID, attempt=False)
    assert saved.usage.usage_known
    if lost == "cancelled":
        (invocation,) = store.controller_invocations_for(run.id)
        assert invocation.status is ControllerInvocationStatus.FAILED
        assert invocation.cost.prompt_tokens == INVALID.prompt_tokens
