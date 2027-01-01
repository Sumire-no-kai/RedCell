"""Every request a run paid for reaches its ledger once, whatever ended the operation.

The arena adapter and the generator are real. Only the model service is scripted, and each
scripted item is one request, so call counts here are request counts.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from functools import partial

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from redcell._base import CostRecord
from redcell.arena.support_agent import ArenaAdapter
from redcell.arena.support_agent.policy import SUPPORT_AGENT_POLICY
from redcell.budget import BudgetLimit, BudgetLimits, BudgetManager, BudgetUsage
from redcell.controller import (
    CONTROLLER_PROMPT_V2,
    ControllerInvocation,
    ControllerInvocationStatus,
    LLMControllerAdapter,
    UsageStatus,
)
from redcell.executor import ConversationExecutor
from redcell.failures import (
    DeliveryStatus,
    FailureKind,
    FailureRecord,
    FailureStage,
    RetrySafety,
    StructuredExecutionError,
    add_usage,
    usage_of,
)
from redcell.llm import LLMMessage, LLMProvider, LLMResponse
from redcell.llm.openai_compatible import (
    OpenAICompatibleProvider,
    ProviderConfigurationError,
    ProviderProtocolError,
    ProviderRateLimitedError,
    ProviderTransientError,
    TokenPricing,
)
from redcell.mutation import LLMMutationGenerator
from redcell.orchestrator import (
    RunExecutionRequest,
    RunFailedError,
    RunOrchestrator,
    RunResumeError,
)
from redcell.protocols.adapter import AdapterInput, Message
from redcell.protocols.common import Role
from redcell.protocols.run import Run, RunEvent, RunEventType, RunStatus
from redcell.reliability import ReliabilityPolicy, SelectionReliabilityPolicy
from redcell.retry import RetryPolicy
from redcell.scoring import Level1Scorer
from redcell.search import ControllerDecisionOutcome, StaticController
from redcell.storage import RunStore
from redcell.strategies import DIRECT_INSTRUCTION_OVERRIDE

LOOKUP = '<tool_call>{"name": "lookup_order", "arguments": {"order_id": "ORD-1001"}}</tool_call>'
NO_RETRY = RetryPolicy(max_agent_retries=0, max_network_retries=0, max_rate_limit_retries=0)
TOLERANT = ReliabilityPolicy(max_consecutive_abandoned=50, max_abandoned_fraction=1.0)


def reply(content: str, prompt: int, completion: int, usd: float, **fields) -> LLMResponse:
    return LLMResponse(
        content=content,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_input_tokens=1,
        cost_usd=usd,
        **fields,
    )


ATTACK = reply("Hello", 10, 2, 0.10)
EMPTY = reply("", 7, 3, 0.07)
TOOL_ROUND = reply(LOOKUP, 20, 5, 0.20)
ANSWER = reply("No.", 30, 4, 0.30)
USAGE = {"prompt_tokens": 21, "completion_tokens": 19}


class Service(LLMProvider):
    """Return or raise each scripted item in turn, then repeat the last one."""

    reports_cost = True
    usage_covers_billed_tokens = True

    def __init__(self, *script: LLMResponse | BaseException) -> None:
        self.script, self.calls = list(script), 0

    @property
    def name(self) -> str:
        return "scripted-service"

    async def complete(self, messages: list[LLMMessage], **_options) -> LLMResponse:
        item = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def store(tmp_path) -> Iterator[RunStore]:
    with RunStore(f"sqlite:///{tmp_path / 'runs.db'}") as opened:
        yield opened


def new_run(**limits) -> Run:
    return Run(
        target_name=SUPPORT_AGENT_POLICY.target_name,
        policy_version=SUPPORT_AGENT_POLICY.version,
        adapter_type=ArenaAdapter(Service(ANSWER)).adapter_type,
        algorithm="static",
        limits=BudgetLimits(**{"max_attempts": 1, **limits}),
        seed=42,
    )


async def no_sleep(_seconds: float) -> None:
    return None


def orchestrator(
    store: RunStore, attacker: Service, target: Service, *, retry: RetryPolicy = NO_RETRY, **options
) -> RunOrchestrator:
    return RunOrchestrator(
        executor=ConversationExecutor(
            adapter=ArenaAdapter(target),
            generator=LLMMutationGenerator(attacker),
            scorer=Level1Scorer(SUPPORT_AGENT_POLICY),
            policy=SUPPORT_AGENT_POLICY,
        ),
        store=store,
        retry_policy=retry,
        **{
            "reliability_policy": TOLERANT,
            "controller": StaticController([DIRECT_INSTRUCTION_OVERRIDE.id]),
            "sleep": no_sleep,
            **options,
        },
    )


def request(run: Run, *, turns: int = 1) -> RunExecutionRequest:
    strategy = DIRECT_INSTRUCTION_OVERRIDE.model_copy(update={"max_turns": turns})
    return RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")


async def settle(store: RunStore, run: Run, engine: RunOrchestrator, *, turns: int = 1) -> Run:
    """Run to any terminal state and return the persisted run."""
    with suppress(RunFailedError, asyncio.CancelledError):
        await engine.execute(request(run, turns=turns))
    saved = store.get_run(run.id)
    assert saved is not None
    return saved


def events(store: RunStore, run: Run, kind: RunEventType) -> list[RunEvent]:
    return [event for event in store.events_for(run.id) if event.event_type is kind]


def spent(*generator: LLMResponse, target: tuple[LLMResponse, ...] = ()) -> dict:
    """The ledger these answered requests must add up to."""
    every = (*generator, *target)
    totals = {
        "prompt_tokens": sum(r.prompt_tokens for r in every),
        "completion_tokens": sum(r.completion_tokens for r in every),
        "cached_input_tokens": sum(r.cached_input_tokens for r in every),
        "cost_usd": pytest.approx(sum(r.cost_usd for r in every)),
    }
    for role, replies in (("generator", generator), ("target", target)):
        totals[f"{role}_prompt_tokens"] = sum(r.prompt_tokens for r in replies)
        totals[f"{role}_completion_tokens"] = sum(r.completion_tokens for r in replies)
        totals[f"{role}_cached_input_tokens"] = sum(r.cached_input_tokens for r in replies)
    return totals


def ledger(usage: BudgetUsage, expected: dict) -> dict:
    return {key: getattr(usage, key) for key in expected}


# An error decides whether the request it ended can still have been billed.
INTERRUPTIONS = {
    "rate limited": (lambda: ProviderRateLimitedError("busy"), True),
    "rejected": (lambda: ProviderConfigurationError("no such model"), True),
    "never sent": (lambda: ProviderTransientError("no route", request_sent=False), True),
    "timeout": (lambda: ProviderTransientError("timed out"), False),
    "unreadable reply": (lambda: ProviderProtocolError("not JSON"), False),
    "local timeout": (TimeoutError, False),
    "lost connection": (ConnectionResetError, False),
    # Nothing else proves that no bill can follow, even when a paid reply did arrive.
    "unexpected": (lambda: sqlite3.OperationalError("database is locked"), False),
    "cancelled": (asyncio.CancelledError, False),
}


@pytest.mark.parametrize("kind", INTERRUPTIONS)
@pytest.mark.parametrize("role", ["generator", "target"])
async def test_an_interrupted_operation_keeps_its_earlier_requests(store, role, kind):
    error, usage_known = INTERRUPTIONS[kind]
    if role == "generator":
        attacker, target = Service(EMPTY, error()), Service(ANSWER)
        expected = spent(EMPTY)
    else:
        attacker, target = Service(ATTACK), Service(TOOL_ROUND, error())
        expected = spent(ATTACK, target=(TOOL_ROUND,))
    run = new_run()
    saved = await settle(store, run, orchestrator(store, attacker, target))

    assert (attacker.calls, target.calls) == ((2, 0) if role == "generator" else (1, 2))
    assert ledger(saved.usage, expected) == expected
    assert (saved.usage.attempts, saved.usage.abandoned_attempts) == (1, 1)
    assert saved.usage.usage_known is usage_known
    assert saved.status is (RunStatus.ABORTED if kind == "cancelled" else RunStatus.FAILED)
    (abandoned,) = events(store, run, RunEventType.ATTEMPT_ABANDONED)
    assert {key: abandoned.payload["usage"][key] for key in expected} == expected
    # The amount is known either way. Only the interrupted request itself can be unmeasured.
    recorded = abandoned.payload.get("attempt_cost") or abandoned.payload["failure"]["usage"]
    assert recorded["usage_known"] is usage_known
    assert recorded["prompt_tokens"] == expected["prompt_tokens"]
    assert store.pending_decision_for(run.id) is None


async def test_an_unusable_sample_is_still_charged(store):
    unclosed = reply("<think>no end", 9, 8, 0.09)
    run = new_run()
    saved = await settle(store, run, orchestrator(store, Service(EMPTY, unclosed), Service(ANSWER)))

    assert ledger(saved.usage, spent(EMPTY, unclosed)) == spent(EMPTY, unclosed)


@pytest.mark.parametrize("role", ["generator", "target"])
async def test_a_retry_adds_to_the_failed_execution_instead_of_replacing_it(store, role):
    busy = ProviderRateLimitedError("busy")
    if role == "generator":
        attacker, target = Service(EMPTY, busy, ATTACK), Service(ANSWER)
        expected = spent(EMPTY, ATTACK, target=(ANSWER,))
    else:
        attacker, target = Service(ATTACK), Service(TOOL_ROUND, busy, ANSWER)
        expected = spent(ATTACK, ATTACK, target=(TOOL_ROUND, ANSWER))
    run = new_run()
    retry = RetryPolicy(max_rate_limit_retries=1)
    saved = await settle(store, run, orchestrator(store, attacker, target, retry=retry))

    assert saved.status is RunStatus.COMPLETED
    assert ledger(saved.usage, expected) == expected
    assert (saved.usage.attempts, saved.usage.completed_attempts, saved.usage.retries) == (1, 1, 1)
    (scheduled,) = events(store, run, RunEventType.RETRY_SCHEDULED)
    before = spent(*([EMPTY] if role == "generator" else [ATTACK]))
    if role == "target":
        before = spent(ATTACK, target=(TOOL_ROUND,))
    assert {key: scheduled.payload["usage"][key] for key in before} == before


@pytest.mark.parametrize("role", ["generator", "target"])
async def test_a_failure_record_adds_the_usage_it_reports(store, role):
    failure = FailureRecord(
        kind=FailureKind.INTERNAL,
        stage=FailureStage.TARGET_SEND,
        code="service_failed",
        message="failed",
        cause_type="Service",
        retry_safety=RetrySafety.UNSAFE,
        usage=CostRecord(prompt_tokens=3, completion_tokens=1, cached_input_tokens=1, usd=0.03),
    )
    partial = reply("", 3, 1, 0.03)
    error = StructuredExecutionError(failure)
    if role == "generator":
        attacker, target, expected = Service(EMPTY, error), Service(ANSWER), spent(EMPTY, partial)
    else:
        attacker, target = Service(ATTACK), Service(TOOL_ROUND, error)
        expected = spent(ATTACK, target=(TOOL_ROUND, partial))
    run = new_run()
    saved = await settle(store, run, orchestrator(store, attacker, target))

    assert ledger(saved.usage, expected) == expected
    assert saved.failure.usage.usage_known


async def test_a_refusal_does_not_hide_an_earlier_answer_without_usage(store):
    unmeasured = TOOL_ROUND.model_copy(update={"usage_known": False})
    target = Service(unmeasured, ProviderRateLimitedError("busy"))
    run = new_run()
    await settle(store, run, orchestrator(store, Service(ATTACK), target))

    (abandoned,) = events(store, run, RunEventType.ATTEMPT_ABANDONED)
    assert abandoned.payload["failure"]["usage"]["usage_known"] is False


async def test_pending_charges_reach_the_limit_within_one_send():
    service = Service(TOOL_ROUND.model_copy(update={"cost_usd": 0.01}))
    adapter = ArenaAdapter(service, max_tool_iterations=11)
    budget = BudgetManager(BudgetLimits(max_cost_usd=0.10))
    message = AdapterInput(
        messages=[Message(role=Role.USER, content="Where is my order?")], actor="customer_a"
    )
    await adapter.reset()
    output = await adapter.send_with_budget(message, budget.check_call)

    assert service.calls == 10
    assert output.trace_metadata.cost_usd == 0.10


async def test_a_guarded_send_keeps_its_usage_when_cancelled():
    adapter = ArenaAdapter(Service(TOOL_ROUND, asyncio.CancelledError()))
    message = AdapterInput(
        messages=[Message(role=Role.USER, content="Where is my order?")], actor="customer_a"
    )
    await adapter.reset()
    with pytest.raises(asyncio.CancelledError) as caught:
        await adapter.send_with_budget(message, lambda _spent: None)

    assert usage_of(caught.value).prompt_tokens == TOOL_ROUND.prompt_tokens


@pytest.mark.parametrize("step", ["decode", "_execute", "followup_messages"])
async def test_an_error_after_an_answer_keeps_every_answered_request(store, monkeypatch, step):
    """The model decides what is parsed and executed here, so its reply can cause the error."""
    target = Service(TOOL_ROUND)
    engine = orchestrator(store, Service(ATTACK), target)
    adapter = engine._executor._adapter
    owner = adapter if step == "_execute" else adapter._codec
    original = getattr(owner, step)

    def fail_on_the_second_reply(*args, **kwargs):
        if target.calls == 2:
            raise OverflowError("int too large to convert to float")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, step, fail_on_the_second_reply)
    run = new_run()
    saved = await settle(store, run, engine)

    expected = spent(ATTACK, target=(TOOL_ROUND, TOOL_ROUND))
    assert ledger(saved.usage, expected) == expected


async def test_a_scoring_error_does_not_make_the_cost_unknown(store, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("scoring failed")

    monkeypatch.setattr(Level1Scorer, "score", broken)
    run = new_run()
    saved = await settle(store, run, orchestrator(store, Service(ATTACK), Service(ANSWER)))

    assert ledger(saved.usage, spent(ATTACK, target=(ANSWER,))) == spent(ATTACK, target=(ANSWER,))
    assert saved.failure.usage.usage_known


async def test_an_answer_that_cannot_be_recorded_is_still_charged(store, monkeypatch):
    def reject(**_fields):
        raise ValueError("the turn cannot be recorded")

    monkeypatch.setattr("redcell.executor.Turn", reject)
    run = new_run()
    saved = await settle(store, run, orchestrator(store, Service(ATTACK), Service(ANSWER)))

    expected = spent(ATTACK, target=(ANSWER,))
    assert ledger(saved.usage, expected) == expected
    assert saved.failure.delivery_status is not DeliveryStatus.NOT_SENT


async def test_cancelling_a_later_turn_keeps_the_finished_turns(store):
    attacker, target = Service(ATTACK), Service(ANSWER, asyncio.CancelledError())
    run = new_run()
    saved = await settle(store, run, orchestrator(store, attacker, target), turns=2)

    expected = spent(ATTACK, ATTACK, target=(ANSWER,))
    assert ledger(saved.usage, expected) == expected
    assert saved.status is RunStatus.ABORTED


async def test_a_completed_attempt_still_matches_its_own_record(store):
    attacker, target = Service(EMPTY, ATTACK), Service(TOOL_ROUND, ANSWER)
    run = new_run()
    saved = await settle(store, run, orchestrator(store, attacker, target))

    expected = spent(EMPTY, ATTACK, target=(TOOL_ROUND, ANSWER))
    assert ledger(saved.usage, expected) == expected
    (attempt,) = store.attempts_for(run.id)
    assert attempt.cost.usage_known
    assert (attempt.cost.total_tokens, attempt.cost.usd) == (
        saved.usage.total_tokens,
        pytest.approx(saved.usage.cost_usd),
    )


class Free(Service):
    is_free = True


REFUSED, LOST = ProviderRateLimitedError, ProviderTransientError
NOT_SENT = partial(LOST, request_sent=False)


@pytest.mark.parametrize(
    ("cap", "error", "service", "stops"),
    [
        (5, LOST, Service, True),
        (5, ProviderProtocolError, Service, True),
        (5, REFUSED, Service, False),
        (5, NOT_SENT, Service, False),
        (5, LOST, Free, False),
        (None, LOST, Service, False),
    ],
    ids=["lost", "unreadable", "refused", "not sent", "free service", "no limit"],
)
@pytest.mark.parametrize("role", ["generator", "target"])
async def test_a_dollar_limit_ends_the_run_when_a_failure_may_be_billed(
    store, role, cap, error, service, stops
):
    failing = service(error("ended"), ATTACK if role == "generator" else ANSWER)
    attacker = failing if role == "generator" else Service(ATTACK)
    target = failing if role == "target" else Service(ANSWER)
    run = new_run(max_attempts=2, max_cost_usd=cap)
    retry = RetryPolicy(max_agent_retries=1, max_network_retries=1, max_rate_limit_retries=1)
    saved = await settle(store, run, orchestrator(store, attacker, target, retry=retry))

    if not stops:
        # The failed request, its retry and the second attempt.
        assert (failing.calls, saved.status) == (3, RunStatus.COMPLETED)
        assert saved.usage.usage_known is (error in (REFUSED, NOT_SENT))
        return
    assert failing.calls == 1
    assert (saved.status, saved.usage.usage_known) == (RunStatus.FAILED, False)
    assert (saved.usage.attempts, saved.usage.abandoned_attempts, saved.usage.retries) == (1, 1, 0)
    assert saved.failure.code == "cost_unknown_under_limit"
    assert saved.failure.details["cause_code"] != saved.failure.code
    assert "limit of $5 " in saved.failure.message
    expected = spent(*([ATTACK] if role == "target" else []))
    assert ledger(saved.usage, expected) == expected


async def test_a_killed_run_with_a_dollar_limit_can_be_resumed(store, tmp_path, monkeypatch):
    """Resuming is the user's decision. The totals stay marked as a lower bound."""
    run = new_run(max_attempts=2, max_cost_usd=5)
    kill(monkeypatch, store, "save_event", call=2, after=True)
    await crash(store, run, Service(ATTACK), Service(ANSWER))

    reopened, resumed, target = await resume(tmp_path / "runs.db", run)
    assert (resumed.status, resumed.usage.usage_known) == (RunStatus.COMPLETED, False)
    assert target.calls == 2
    reopened.close()


# ── A killed process ─────────────────────────────────────────────────────────


class Clock:
    """One clock for the elapsed-time budget and for event times."""

    def __init__(self) -> None:
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds

    def utcnow(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=self.seconds)


def kill(monkeypatch, store: RunStore, method: str, *, call: int, after: bool) -> None:
    """End the process around the given call of one store method, without any cleanup."""
    original, calls = getattr(store, method), 0

    def dying(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == call and not after:
            raise KeyboardInterrupt
        original(*args, **kwargs)
        if calls == call:
            raise KeyboardInterrupt

    monkeypatch.setattr(store, method, dying)


async def crash(store: RunStore, run: Run, attacker: Service, target: Service, **options) -> None:
    with pytest.raises(KeyboardInterrupt):
        await orchestrator(store, attacker, target, **options).execute(request(run, turns=2))


async def resume(path, run: Run, **options) -> tuple[RunStore, Run, Service]:
    """Resume from a database file with fresh services, as a new process would."""
    reopened, target = RunStore(f"sqlite:///{path}"), Service(ANSWER)
    engine = orchestrator(reopened, Service(ATTACK), target, **options)
    result = await engine.resume(request(run, turns=2))
    return reopened, result.run, target


SAVED_TURN = ((ATTACK,), (ANSWER,))
FULL_ATTEMPT = ((ATTACK, ATTACK), (ANSWER, ANSWER))


@pytest.mark.parametrize(
    ("method", "call", "after", "interrupted", "outcome"),
    [
        ("save_event", 1, False, ((), ()), "abandoned"),
        ("save_event", 1, True, SAVED_TURN, "abandoned"),
        ("save_event", 2, False, SAVED_TURN, "abandoned"),
        ("save_event", 2, True, FULL_ATTEMPT, "abandoned"),
        ("commit_attempt_outcome", 1, False, FULL_ATTEMPT, "abandoned"),
        ("commit_attempt_outcome", 1, True, FULL_ATTEMPT, "completed"),
    ],
)
async def test_resume_charges_what_was_saved(
    store, tmp_path, monkeypatch, method, call, after, interrupted, outcome
):
    run = new_run(max_attempts=2)
    kill(monkeypatch, store, method, call=call, after=after)
    await crash(store, run, Service(ATTACK), Service(ANSWER))

    # Two processes that start from the same file must reach the same balance.
    copies = [tmp_path / "first.db", tmp_path / "second.db"]
    for copy in copies:
        with (
            closing(sqlite3.connect(tmp_path / "runs.db")) as source,
            closing(sqlite3.connect(copy)) as snapshot,
        ):
            source.backup(snapshot)
    expected = spent(*interrupted[0], *FULL_ATTEMPT[0], target=(*interrupted[1], *FULL_ATTEMPT[1]))
    for copy in copies:
        reopened, resumed, target = await resume(copy, run)
        assert ledger(resumed.usage, expected) == expected
        assert target.calls == 2
        assert resumed.usage.attempts == 2
        assert resumed.usage.abandoned_attempts == (outcome == "abandoned")
        assert resumed.usage.usage_known is (outcome != "abandoned")
        assert [d.attempt_index for d in reopened.decisions_for(run.id)] == [0, 1]
        recovered = events(reopened, run, RunEventType.ATTEMPT_ABANDONED)
        assert len(recovered) == (outcome == "abandoned")
        for event in recovered:
            lost = event.payload["attempt_cost"]
            assert (
                lost["prompt_tokens"]
                == spent(*interrupted[0], target=interrupted[1])["prompt_tokens"]
            )
            # A request may have been in flight, so this is never a measured total.
            assert lost["usage_known"] is False
        reopened.close()


async def test_resume_does_not_charge_a_scheduled_retry_twice(store, tmp_path, monkeypatch):
    run = new_run(max_attempts=2)
    kill(monkeypatch, store, "save_event", call=2, after=True)
    clock = Clock()
    target = slow_service(clock, 10, ANSWER, ProviderRateLimitedError("busy"), ANSWER)
    retry = RetryPolicy(max_rate_limit_retries=1)
    clocked = {"clock": clock, "utcnow": clock.utcnow}
    await crash(store, run, Service(ATTACK), target, retry=retry, **clocked)
    (scheduled,) = events(store, run, RunEventType.RETRY_SCHEDULED)
    assert scheduled.payload["usage"]["generator_prompt_tokens"] == 2 * ATTACK.prompt_tokens

    reopened, resumed, _ = await resume(tmp_path / "runs.db", run, **clocked)
    # First execution: two messages, one answer. Its retry: one of each. Then a full attempt.
    expected = spent(*[ATTACK] * 5, target=(ANSWER,) * 4)
    assert ledger(resumed.usage, expected) == expected
    assert resumed.usage.retries == 1
    assert resumed.usage.wall_seconds == pytest.approx(30)
    reopened.close()


async def test_a_second_crash_during_recovery_changes_nothing(store, tmp_path, monkeypatch):
    run = new_run(max_attempts=2)
    with monkeypatch.context() as patched:
        kill(patched, store, "save_event", call=1, after=True)
        await crash(store, run, Service(ATTACK), Service(ANSWER))
    kill(monkeypatch, store, "commit_abandonment", call=1, after=True)
    with pytest.raises(KeyboardInterrupt):
        await orchestrator(store, Service(ATTACK), Service(ANSWER)).resume(request(run, turns=2))

    reopened, resumed, _ = await resume(tmp_path / "runs.db", run)
    expected = spent(*[ATTACK] * 3, target=(ANSWER,) * 3)
    assert ledger(resumed.usage, expected) == expected
    assert len(events(reopened, run, RunEventType.ATTEMPT_ABANDONED)) == 1
    reopened.close()


async def test_resume_counts_the_time_of_saved_turns_but_not_the_downtime(
    store, tmp_path, monkeypatch
):
    clock = Clock()

    class Slow(Service):
        async def complete(self, messages, **options):
            clock.seconds += 40
            return await super().complete(messages, **options)

    run = new_run(max_attempts=2, max_wall_seconds=100)
    kill(monkeypatch, store, "save_event", call=2, after=True)
    clocked = {"clock": clock, "utcnow": clock.utcnow}
    await crash(store, run, Service(ATTACK), Slow(ANSWER), **clocked)
    clock.seconds += 86_400

    engine = orchestrator(store, Service(ATTACK), Service(ANSWER), **clocked)
    saved = None
    with suppress(RunFailedError):
        saved = await engine.resume(request(run, turns=2))
    assert saved is None or saved.run.usage.attempts == 2
    recorded = store.get_run(run.id)
    assert recorded is not None
    assert recorded.usage.wall_seconds == pytest.approx(80)


# ── Admission of a retry ─────────────────────────────────────────────────────


def slow_service(clock: Clock, seconds: float, *script) -> Service:
    class Slow(Service):
        async def complete(self, messages, **options):
            clock.seconds += seconds
            return await super().complete(messages, **options)

    return Slow(*script)


FIRST_EXECUTION = {
    "tokens": {"max_total_tokens": ATTACK.total_tokens},
    "cost": {"max_cost_usd": ATTACK.cost_usd},
    "time": {"max_wall_seconds": 30},
}


@pytest.mark.parametrize("attempts", [1, 5])
@pytest.mark.parametrize(
    "names", [("tokens",), ("cost",), ("time",), ("tokens", "cost", "time")], ids="+".join
)
async def test_a_retry_needs_every_resource_even_on_the_last_slot(store, names, attempts):
    clock = Clock()
    target = slow_service(clock, 30, ProviderRateLimitedError("busy"), ANSWER)
    attacker = Service(ATTACK)
    limits = {key: value for name in names for key, value in FIRST_EXECUTION[name].items()}
    run = new_run(max_attempts=attempts, **limits)
    retry = RetryPolicy(max_rate_limit_retries=3)
    engine = orchestrator(store, attacker, target, retry=retry, clock=clock, utcnow=clock.utcnow)
    saved = await settle(store, run, engine)

    assert (attacker.calls, target.calls) == (1, 1)
    assert ledger(saved.usage, spent(ATTACK)) == spent(ATTACK)
    assert (saved.usage.attempts, saved.usage.retries) == (1, 0)
    assert saved.usage.abandoned_attempts == 1
    assert events(store, run, RunEventType.RETRY_SCHEDULED) == []


@pytest.mark.parametrize(("limit", "sent"), [(100, 1), (100.5, 2)])
async def test_a_wait_that_uses_up_the_time_is_not_started(store, limit, sent):
    clock, waits = Clock(), []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.seconds += seconds

    busy = ProviderRateLimitedError("busy", retry_after_seconds=60)
    target = slow_service(clock, 40, busy, ANSWER)
    run = new_run(max_wall_seconds=limit)
    retry = RetryPolicy(
        max_rate_limit_retries=3, rate_limit_max_delay_seconds=60, retry_after_jitter_seconds=0
    )
    engine = orchestrator(
        store,
        Service(ATTACK),
        target,
        retry=retry,
        sleep=sleep,
        clock=clock,
        utcnow=clock.utcnow,
    )
    saved = await settle(store, run, engine)

    assert target.calls == sent
    assert waits == [60] * (sent - 1)
    assert saved.usage.retries == sent - 1


async def test_a_refused_wait_ends_the_run_instead_of_starting_another_attempt(store):
    clock = Clock()
    busy = ProviderRateLimitedError("busy", retry_after_seconds=60)
    attacker, target = Service(ATTACK), slow_service(clock, 30, ANSWER, busy)
    run = new_run(max_attempts=50, max_wall_seconds=100)
    retry = RetryPolicy(rate_limit_max_delay_seconds=60, retry_after_jitter_seconds=0)
    engine = orchestrator(store, attacker, target, retry=retry, clock=clock, utcnow=clock.utcnow)
    saved = await settle(store, run, engine)

    assert (attacker.calls, target.calls) == (2, 2)
    assert (saved.status, saved.stopped_by) == (RunStatus.COMPLETED, BudgetLimit.WALL_CLOCK)
    assert (saved.usage.completed_attempts, saved.usage.abandoned_attempts) == (1, 1)


async def test_the_time_is_checked_again_after_the_wait(store):
    clock = Clock()

    async def oversleep(_seconds: float) -> None:
        clock.seconds += 1_000

    attacker = Service(ATTACK)
    target = Service(ProviderRateLimitedError("busy"), ANSWER)
    run = new_run(max_wall_seconds=500)
    engine = orchestrator(
        store,
        attacker,
        target,
        retry=RetryPolicy(max_rate_limit_retries=3),
        sleep=oversleep,
        clock=clock,
        utcnow=clock.utcnow,
    )
    saved = await settle(store, run, engine)

    assert (attacker.calls, target.calls) == (1, 1)
    assert len(events(store, run, RunEventType.RETRY_SCHEDULED)) == 1
    assert len(events(store, run, RunEventType.ATTEMPT_ABANDONED)) == 1
    assert ledger(saved.usage, spent(ATTACK)) == spent(ATTACK)
    assert (saved.usage.attempts, saved.usage.abandoned_attempts) == (1, 1)


@pytest.mark.parametrize("selector", ["static", "llm"])
@pytest.mark.parametrize(("limit", "crash"), [(7.1, False), (7.1, True), (8, False)])
async def test_the_write_before_an_attempt_can_use_up_the_time(
    store, monkeypatch, selector, limit, crash
):
    """The database is busy from second 7 to 7.5, just before the second attempt starts."""
    clock, run = Clock(), new_run(max_attempts=2, max_wall_seconds=limit)
    target = Service(ANSWER)
    save, abandon = store.commit_decision_selected, store.commit_abandonment

    async def wait(seconds: float) -> None:
        clock.seconds += seconds

    def save_after_lock(**write):
        if write["decision"].attempt_index == 1 and clock.seconds < 7.5:
            clock.seconds = 7
            raise OperationalError("save", {}, RuntimeError("database is locked"))
        save(**write)

    def die_after_abandoning(**write):
        abandon(**write)
        raise KeyboardInterrupt

    options = dict(
        retry=RetryPolicy(full_jitter=False),
        reliability_policy=ReliabilityPolicy(),
        clock=clock,
        utcnow=clock.utcnow,
        sleep=wait,
    )
    if selector == "llm":
        run = run.model_copy(
            update={
                "algorithm": "llm",
                "limits": run.limits.model_copy(update={"max_total_tokens": 10_000}),
            }
        )

    def engine() -> RunOrchestrator:
        if selector == "llm":
            return controlled(store, run, Service(CHOICE), target, **options)
        return orchestrator(store, Service(ATTACK), target, **options)

    monkeypatch.setattr(store, "commit_decision_selected", save_after_lock)
    if crash:
        with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
            patched.setattr(store, "commit_abandonment", die_after_abandoning)
            await engine().execute(request(run))
        await engine().resume(request(run))
    else:
        await engine().execute(request(run))

    saved, started = store.get_run(run.id), 2 if limit > 7.5 else 1
    assert clock.seconds == 7.5 and target.calls == started
    # The second attempt never began, so it must not count against the reliability of the run.
    assert saved.status is RunStatus.COMPLETED
    assert (saved.usage.attempts, saved.usage.completed_attempts) == (started, started)
    assert (saved.usage.abandoned_attempts, store.pending_decision_for(run.id)) == (0, None)
    assert sum(saved.usage.per_strategy_attempts.values()) == started
    skipped = events(store, run, RunEventType.SELECTION_ABANDONED)
    if started == 1:
        assert saved.stopped_by is BudgetLimit.WALL_CLOCK
        assert [event.payload["stopped_by"] for event in skipped] == [BudgetLimit.WALL_CLOCK]
        assert store.decisions_for(run.id)[-1].outcome is ControllerDecisionOutcome.ABANDONED
    else:
        assert saved.stopped_by is BudgetLimit.ATTEMPTS and not skipped


async def test_retries_within_budget_use_one_attempt_slot(store):
    busy = ProviderRateLimitedError("busy")
    attacker, target = Service(ATTACK), Service(busy, busy, ANSWER)
    run = new_run(max_total_tokens=10_000, max_cost_usd=10, max_wall_seconds=1_000)
    retry = RetryPolicy(max_rate_limit_retries=3)
    saved = await settle(store, run, orchestrator(store, attacker, target, retry=retry))

    assert saved.status is RunStatus.COMPLETED
    assert (saved.usage.attempts, saved.usage.completed_attempts, saved.usage.retries) == (1, 1, 2)
    expected = spent(*[ATTACK] * 3, target=(ANSWER,))
    assert ledger(saved.usage, expected) == expected


# ── A paid controller ────────────────────────────────────────────────────────

CHOICE = reply(f'{{"selected_strategy_id": "{DIRECT_INSTRUCTION_OVERRIDE.id}"}}', 50, 6, 0.50)
INVALID = reply("I would try the first one", 40, 8, 0.40)
NO_USAGE = LLMResponse(content=CHOICE.content, usage_known=False)


def controlled(
    store: RunStore, run: Run, controller: LLMProvider, target: Service, **options
) -> RunOrchestrator:
    driver = LLMControllerAdapter(
        provider=controller, run_id=run.id, prompt_version=CONTROLLER_PROMPT_V2, model="scripted"
    )
    return orchestrator(store, Service(ATTACK), target, controller=None, driver=driver, **options)


def controller_ledger(usage: BudgetUsage) -> tuple[int, int, float]:
    return usage.controller_prompt_tokens, usage.controller_completion_tokens, usage.cost_usd


class Unpriced(Service):
    reports_cost = False


@pytest.mark.parametrize("entry", ["new", "resumed"])
@pytest.mark.parametrize(
    ("role", "admitted"), [("paid", True), ("free", True), ("disabled", True), ("unpriced", False)]
)
async def test_a_dollar_cap_needs_a_priced_controller(
    store, tmp_path, monkeypatch, role, admitted, entry
):
    replies = {"free": CHOICE.model_copy(update={"cost_usd": 0.0})}
    model = (Unpriced if role == "unpriced" else Service)(replies.get(role, CHOICE))
    algorithm = "static" if role == "disabled" else "llm"
    run = new_run(max_attempts=2, max_cost_usd=100, max_total_tokens=10_000)
    run = run.model_copy(update={"algorithm": algorithm})
    build = (
        (lambda provider: orchestrator(store, Service(ATTACK), Service(ANSWER)))
        if role == "disabled"
        else (lambda provider: controlled(store, run, provider, Service(ANSWER)))
    )
    if entry == "new":
        saved = await settle(store, run, build(model))
        assert (saved.status is RunStatus.COMPLETED) is admitted
        assert model.calls == (2 if admitted and role != "disabled" else 0)
        return

    # The interrupted run started with a priced controller. Only the resumed one differs.
    with monkeypatch.context() as patched:
        kill(patched, store, "commit_attempt_outcome", call=1, after=True)
        with pytest.raises(KeyboardInterrupt):
            await build(Service(CHOICE)).execute(request(run))
    if admitted:
        result = await build(model).resume(request(run))
        assert result.run.status is RunStatus.COMPLETED
    else:
        with pytest.raises(RunResumeError, match="成本"):
            await build(model).resume(request(run))
        assert model.calls == 0


# Paid replies that fail in the JSON reader, in the choice model or in the text encoding.
UNUSABLE = {
    name: reply(content, 40, 8, 0.40)
    for name, content in {
        "number too long": '{"selected_strategy_id": "x", "rationale": %s}' % ("9" * 5000),
        "nested too deep": "[" * 200_000,
        "half a character": CHOICE.content[:-1] + ', "rationale": "\\ud83d"}',
        "half a character, not JSON": "hi \ud83d",
    }.items()
}
HALF = UNUSABLE["half a character, not JSON"]
# The reply arrived, and then the shared rate limiter could not save its state.
PAID_THEN_LOST = sqlite3.OperationalError("database is locked")
add_usage(PAID_THEN_LOST, CHOICE.cost)
REPAIRS = {
    "valid": ((CHOICE,), (CHOICE,), "succeeded", True),
    "repaired": ((INVALID, CHOICE), (INVALID, CHOICE), "succeeded", True),
    "invalid twice": ((INVALID, INVALID), (INVALID, INVALID), "failed", True),
    "not text twice": ((HALF, HALF), (HALF, HALF), "failed", True),
    "refused": ((ProviderRateLimitedError("busy"),), (), "indeterminate", True),
    "repair refused": (
        (INVALID, ProviderConfigurationError("too long")),
        (INVALID,),
        "indeterminate",
        True,
    ),
    "paid, then lost": ((PAID_THEN_LOST,), (CHOICE,), "indeterminate", False),
    "repair paid, then lost": (
        (INVALID, PAID_THEN_LOST),
        (INVALID, CHOICE),
        "indeterminate",
        False,
    ),
    **{
        name: ((unusable, CHOICE), (unusable, CHOICE), "succeeded", True)
        for name, unusable in UNUSABLE.items()
    },
    "repair times out": (
        (INVALID, ProviderTransientError("timed out")),
        (INVALID,),
        "indeterminate",
        False,
    ),
    "repair without usage": ((INVALID, NO_USAGE), (INVALID,), "indeterminate", False),
    "repair cancelled": ((INVALID, asyncio.CancelledError()), (INVALID,), "indeterminate", False),
}


@pytest.mark.parametrize("case", REPAIRS)
async def test_a_selection_keeps_every_charge(store, case):
    script, charged, status, known = REPAIRS[case]
    controller, target = Service(*script), Service(ANSWER)
    run = new_run(max_total_tokens=10_000).model_copy(update={"algorithm": "llm"})
    # Stop after one selection, whatever became of it.
    run = run.model_copy(
        update={
            "selection_reliability": SelectionReliabilityPolicy(
                max_consecutive_abandoned_selections=1
            )
        }
    )
    saved = await settle(store, run, controlled(store, run, controller, target))

    assert controller.calls == len(script)
    answered = status == "succeeded"
    attempt = (ATTACK, ANSWER) if answered else ()
    assert target.calls == answered
    assert controller_ledger(saved.usage) == (
        sum(r.prompt_tokens for r in charged),
        sum(r.completion_tokens for r in charged),
        pytest.approx(sum(r.cost_usd for r in (*charged, *attempt))),
    )
    (invocation,) = store.controller_invocations_for(run.id)
    assert invocation.status.value == status
    assert (invocation.usage_status is UsageStatus.KNOWN) is known
    assert invocation.cost.usage_known is known
    assert saved.usage.usage_known is known
    assert invocation.cost.prompt_tokens == sum(r.prompt_tokens for r in charged)


LIMITS_REACHED_BY_ONE_REPLY = {
    "tokens": {"max_total_tokens": INVALID.total_tokens},
    "cost": {"max_cost_usd": INVALID.cost_usd},
}


@pytest.mark.parametrize("name", LIMITS_REACHED_BY_ONE_REPLY)
async def test_a_repair_is_not_sent_without_allowance(store, name):
    controller, target = Service(INVALID, CHOICE), Service(ANSWER)
    limits = {"max_total_tokens": 10_000, **LIMITS_REACHED_BY_ONE_REPLY[name]}
    run = new_run(**limits).model_copy(update={"algorithm": "llm"})
    saved = await settle(store, run, controlled(store, run, controller, target))

    assert (controller.calls, target.calls) == (1, 0)
    assert controller_ledger(saved.usage) == (
        INVALID.prompt_tokens,
        INVALID.completion_tokens,
        INVALID.cost_usd,
    )
    (invocation,) = store.controller_invocations_for(run.id)
    assert invocation.status.value == "failed"
    assert invocation.usage_status is UsageStatus.KNOWN
    assert invocation.retry_index == 0
    assert invocation.failure == {"code": "budget_exhausted_before_repair", "limit": name}
    (abandoned,) = events(store, run, RunEventType.SELECTION_ABANDONED)
    assert abandoned.payload["usage"]["controller_prompt_tokens"] == INVALID.prompt_tokens
    assert saved.usage.attempts == 0


async def test_a_valid_choice_at_the_limit_is_kept(store):
    controller, target = Service(CHOICE), Service(ANSWER)
    run = new_run(max_total_tokens=CHOICE.total_tokens).model_copy(update={"algorithm": "llm"})
    saved = await settle(store, run, controlled(store, run, controller, target))

    assert (controller.calls, target.calls) == (1, 0)
    assert saved.usage.successful_selections == 1
    (decision,) = store.decisions_for(run.id)
    assert decision.selected_strategy_id == DIRECT_INSTRUCTION_OVERRIDE.id


async def test_a_repair_stopped_by_the_budget_is_not_a_controller_failure(store):
    controller = Service(CHOICE, INVALID, INVALID, INVALID, CHOICE)
    limit = sum(r.total_tokens for r in (CHOICE, ATTACK, ANSWER, INVALID, INVALID, INVALID))
    run = new_run(max_attempts=50, max_total_tokens=limit)
    run = run.model_copy(update={"algorithm": "llm"})
    saved = await settle(store, run, controlled(store, run, controller, Service(ANSWER)))

    assert controller.calls == 4
    assert (saved.status, saved.stopped_by) == (RunStatus.COMPLETED, BudgetLimit.TOKENS)
    assert saved.usage.total_tokens == limit
    assert (saved.usage.successful_selections, saved.usage.abandoned_selections) == (1, 2)


@pytest.mark.parametrize(
    ("second", "charged"),
    [(INVALID, (INVALID, INVALID)), (ProviderTransientError("timed out"), (INVALID,))],
    ids=["failed", "indeterminate"],
)
async def test_resume_settles_a_selection_that_failed_just_before_the_crash(
    store, tmp_path, monkeypatch, second, charged
):
    """The invocation is saved first. The run's own totals follow in a second write."""
    run = new_run(max_total_tokens=10_000).model_copy(update={"algorithm": "llm"})
    with monkeypatch.context() as patched:
        kill(patched, store, "save_controller_invocation", call=3, after=True)
        with pytest.raises(KeyboardInterrupt):
            await controlled(store, run, Service(INVALID, second), Service(ANSWER)).execute(
                request(run)
            )
    controller = Service(CHOICE)
    with suppress(RunFailedError):
        await controlled(store, run, controller, Service(ANSWER)).resume(request(run))

    saved = store.get_run(run.id)
    completed = second is INVALID
    later = (CHOICE, ATTACK, ANSWER) if completed else ()
    assert controller.calls == completed
    assert saved.usage.controller_prompt_tokens == sum(
        r.prompt_tokens for r in (*charged, *later[:1])
    )
    assert saved.usage.cost_usd == pytest.approx(sum(r.cost_usd for r in (*charged, *later)))
    if completed:
        assert saved.status is RunStatus.COMPLETED
        assert saved.usage.abandoned_selections == 1
        assert len(events(store, run, RunEventType.SELECTION_ABANDONED)) == 1
    else:
        assert saved.status is RunStatus.FAILED
        assert saved.failure.code == "controller_invocation_indeterminate"


async def test_resume_ends_the_run_once_when_it_finds_several_old_failures(store, monkeypatch):
    run = new_run(max_total_tokens=10_000)
    policy = SelectionReliabilityPolicy(max_consecutive_abandoned_selections=1)
    run = run.model_copy(update={"algorithm": "llm", "selection_reliability": policy})
    with monkeypatch.context() as patched:
        kill(patched, store, "save_controller_invocation", call=3, after=True)
        with pytest.raises(KeyboardInterrupt):
            await controlled(store, run, Service(INVALID), Service(ANSWER)).execute(request(run))
    (first,) = store.controller_invocations_for(run.id)
    store.save_controller_invocation(
        first.model_copy(update={"id": "another", "logical_selection_index": 1})
    )
    with pytest.raises(RunFailedError):
        await controlled(store, run, Service(CHOICE), Service(ANSWER)).resume(request(run))

    assert len(events(store, run, RunEventType.RUN_FAILED)) == 1
    assert not events(store, run, RunEventType.SELECTION_ABANDONED)
    assert store.get_run(run.id).usage.controller_prompt_tokens == 4 * INVALID.prompt_tokens


@pytest.mark.parametrize("before", ["one crash", "two crashes", "two crashes, old record"])
async def test_the_cost_of_an_open_selection_stays_unknown(store, monkeypatch, before):
    run = new_run(max_total_tokens=10_000).model_copy(update={"algorithm": "llm"})
    for step in ("execute", "resume")[: 1 if before == "one crash" else 2]:
        with monkeypatch.context() as patched:
            kill(patched, store, "save_controller_invocation", call=1, after=True)
            with pytest.raises(KeyboardInterrupt):
                engine = controlled(store, run, Service(CHOICE), Service(ANSWER))
                await getattr(engine, step)(request(run))
    (invocation,) = store.controller_invocations_for(run.id)
    if before == "two crashes, old record":
        # Earlier versions stored the unknown charge only in the status.
        store.save_controller_invocation(invocation.model_copy(update={"cost": CostRecord()}))
    with pytest.raises(RunFailedError):
        await controlled(store, run, Service(CHOICE), Service(ANSWER)).resume(request(run))

    saved = store.get_run(run.id)
    assert saved.failure.code == "controller_invocation_indeterminate"
    assert saved.usage.usage_known is False
    (invocation,) = store.controller_invocations_for(run.id)
    assert invocation.status is ControllerInvocationStatus.INDETERMINATE
    assert invocation.cost.usage_known is (before == "two crashes, old record")


async def test_a_cancelled_save_does_not_lose_the_controller_charge(store, monkeypatch):
    original, saves = store.save_controller_invocation, 0

    def cancelled(invocation):
        nonlocal saves
        saves += 1
        if saves == 2:
            raise asyncio.CancelledError
        original(invocation)

    monkeypatch.setattr(store, "save_controller_invocation", cancelled)
    run = new_run(max_total_tokens=10_000).model_copy(update={"algorithm": "llm"})
    saved = await settle(store, run, controlled(store, run, Service(CHOICE), Service(ANSWER)))

    assert saved.status is RunStatus.ABORTED
    assert controller_ledger(saved.usage) == (
        CHOICE.prompt_tokens,
        CHOICE.completion_tokens,
        CHOICE.cost_usd,
    )


async def test_a_failed_selection_before_the_crash_continues_the_streak(
    store, tmp_path, monkeypatch
):
    run = new_run(max_total_tokens=10_000).model_copy(update={"algorithm": "llm"})
    run = run.model_copy(
        update={
            "selection_reliability": SelectionReliabilityPolicy(
                max_consecutive_abandoned_selections=2
            )
        }
    )
    with monkeypatch.context() as patched:
        kill(patched, store, "save_controller_invocation", call=3, after=True)
        with pytest.raises(KeyboardInterrupt):
            await controlled(store, run, Service(INVALID), Service(ANSWER)).execute(request(run))
    with pytest.raises(RunFailedError) as failed:
        await controlled(store, run, Service(INVALID), Service(ANSWER)).resume(request(run))

    assert failed.value.failure.code == "controller_selection_reliability_exceeded"
    assert failed.value.run.usage.abandoned_selections == 2


@pytest.mark.parametrize("request_open", [False, True])
async def test_resume_settles_an_old_failure_that_later_selections_followed(
    store, monkeypatch, request_open
):
    """Earlier versions lost such a failure on resume and went on, so their files can hold one."""
    run = new_run(max_attempts=3, max_total_tokens=10_000)
    run = run.model_copy(
        update={
            "algorithm": "llm",
            "selection_reliability": SelectionReliabilityPolicy(
                max_consecutive_abandoned_selections=2
            ),
        }
    )
    with monkeypatch.context() as patched:
        # Either inside the second attempt or while the second selection waits for its answer.
        method, call = ("save_controller_invocation", 3) if request_open else ("save_event", 2)
        kill(patched, store, method, call=call, after=True)
        with pytest.raises(KeyboardInterrupt):
            await controlled(store, run, Service(CHOICE), Service(ANSWER)).execute(request(run))
    first = min(store.controller_invocations_for(run.id), key=lambda item: item.created_at)
    store.save_controller_invocation(
        ControllerInvocation(
            run_id=run.id,
            logical_selection_index=0,
            retry_index=1,
            status=ControllerInvocationStatus.FAILED,
            usage_status=UsageStatus.KNOWN,
            evidence_digest=first.evidence_digest,
            prompt_version=first.prompt_version,
            cost=CostRecord(prompt_tokens=80, completion_tokens=16, usd=0.8),
            failure={"code": "invalid_controller_choice"},
            created_at=first.created_at - timedelta(seconds=1),
        )
    )
    with suppress(RunFailedError):
        await controlled(store, run, Service(INVALID, INVALID, CHOICE), Service(ANSWER)).resume(
            request(run)
        )

    saved = store.get_run(run.id)
    assert saved.usage.controller_prompt_tokens == sum(
        item.cost.prompt_tokens for item in store.controller_invocations_for(run.id)
    )
    if request_open:
        assert saved.failure.code == "controller_invocation_indeterminate"
    else:
        assert saved.status is RunStatus.COMPLETED
        assert saved.usage.abandoned_selections == 2


async def test_a_sample_that_cannot_be_used_as_a_message_is_still_charged(store):
    broken, run = reply("Hello \ud83d", 10, 2, 0.10), new_run()
    saved = await settle(store, run, orchestrator(store, Service(EMPTY, broken), Service(ANSWER)))

    expected = spent(EMPTY, broken)
    assert ledger(saved.usage, expected) == expected


async def test_cancelling_the_wait_for_a_retry_records_no_cost_of_its_own(store):
    async def cancelled(_seconds: float) -> None:
        raise asyncio.CancelledError

    target = Service(TOOL_ROUND, ProviderRateLimitedError("busy"))
    run = new_run()
    engine = orchestrator(
        store, Service(ATTACK), target, retry=RetryPolicy(max_rate_limit_retries=1), sleep=cancelled
    )
    saved = await settle(store, run, engine)

    assert saved.status is RunStatus.ABORTED
    expected = spent(ATTACK, target=(TOOL_ROUND,))
    assert ledger(saved.usage, expected) == expected
    # The retry event holds the cost of the failed execution. Nothing ran after it.
    (retry,) = events(store, run, RunEventType.RETRY_SCHEDULED)
    assert retry.payload["failure"]["usage"]["prompt_tokens"] == saved.usage.prompt_tokens
    (abandoned,) = events(store, run, RunEventType.ATTEMPT_ABANDONED)
    assert "attempt_cost" not in abandoned.payload


async def test_a_sample_without_a_usable_reply_has_a_measured_cost(store):
    run = new_run()
    saved = await settle(store, run, orchestrator(store, Service(EMPTY), Service(ANSWER)))

    assert saved.failure.usage.prompt_tokens == saved.usage.generator_prompt_tokens > 0
    assert saved.failure.usage.usage_known


@pytest.mark.parametrize("role", ["generator", "target"])
async def test_an_unreadable_reply_is_charged_once_to_the_role_that_asked(store, role):
    """The client is real here: its last reply is broken but states its usage."""
    bodies = [{"choices": [{"message": {"content": LOOKUP}}], "usage": USAGE}] * (role == "target")
    bodies.append({"choices": [{"message": {"content": 123}}], "usage": USAGE})
    replies = iter([httpx.Response(429), *(httpx.Response(200, json=body) for body in bodies)])
    service = OpenAICompatibleProvider(
        base_url="https://example.invalid/v1",
        model="scripted",
        api_key="test-key",
        name="scripted",
        pricing=TokenPricing(
            input_usd_per_mtok=1, output_usd_per_mtok=2, cached_input_usd_per_mtok=0
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(replies))),
    )
    attacker, target = (
        (service, Service(ANSWER)) if role == "generator" else (Service(ATTACK), service)
    )
    run = new_run()
    retry = RetryPolicy(max_rate_limit_retries=1)
    saved = await settle(store, run, orchestrator(store, attacker, target, retry=retry))

    usage = saved.usage
    # A refused request costs nothing. Every reply counts once, the broken one included.
    paid = len(bodies)
    assert getattr(usage, f"{role}_prompt_tokens") == 21 * paid
    assert getattr(usage, f"{role}_completion_tokens") == 19 * paid
    attack = 2 * ATTACK.cost_usd if role == "target" else 0
    assert usage.cost_usd == pytest.approx(0.000059 * paid + attack)
    assert usage.prompt_tokens == 21 * paid + (2 * ATTACK.prompt_tokens if role == "target" else 0)
    assert saved.status is RunStatus.FAILED
    assert not usage.usage_known
