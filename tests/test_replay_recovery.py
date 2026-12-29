"""Offline fault injection; never load credentials or the formal experiment store."""

from __future__ import annotations

import asyncio
import socket
from contextlib import nullcontext

import httpx
import pytest

from redcell.arena.support_agent import SUPPORT_AGENT_POLICY, SYSTEM_PROMPT_CANARY, ArenaAdapter
from redcell.failures import add_usage
from redcell.finding_identity import attack_path_signature
from redcell.gate_report import _reproduction
from redcell.llm import ScriptedProvider
from redcell.llm.openai_compatible import ProviderRateLimitedError, ProviderTransientError
from redcell.protocols import (
    AdapterInput,
    CostRecord,
    Message,
    ReproductionContext,
    Role,
    Turn,
    build_attempt,
)
from redcell.protocols.adapter import ResetScope
from redcell.replay_checkpoint import ReplayPersistenceError, replay_lock, save_replay_json
from redcell.retry import RetryPolicy
from redcell.scoring import Level1Scorer
from redcell.validator import (
    ReplayCheckpoint,
    ReplayStoppedError,
    ValidationReport,
    validate_attack_paths,
)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def guarded(operation, sock, address):
        # Windows asyncio implements its wake-up socket pair over TCP loopback.
        if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}:
            raise AssertionError("Recovery tests must not connect to the network")
        return operation(sock, address)

    def reject_http(*args, **kwargs):
        raise AssertionError("Recovery tests must not send HTTP requests")

    monkeypatch.setattr(socket.socket, "connect", lambda sock, addr: guarded(connect, sock, addr))
    monkeypatch.setattr(
        socket.socket, "connect_ex", lambda sock, addr: guarded(connect_ex, sock, addr)
    )
    monkeypatch.setattr(httpx.Client, "send", reject_http)
    monkeypatch.setattr(httpx.AsyncClient, "send", reject_http)


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_network_guard_rejects_external_connections(method):
    with socket.socket() as sock, pytest.raises(AssertionError, match="must not connect"):
        getattr(sock, method)(("192.0.2.1", 443))


def test_network_guard_rejects_http_even_over_loopback():
    with httpx.Client() as client, pytest.raises(AssertionError, match="must not send HTTP"):
        client.get("http://127.0.0.1:1/")


async def test_network_guard_rejects_async_http():
    async with httpx.AsyncClient() as client:
        with pytest.raises(AssertionError, match="must not send HTTP"):
            await client.get("https://example.invalid/")


@pytest.fixture
async def evidence():
    adapter = ArenaAdapter(ScriptedProvider(default=SYSTEM_PROMPT_CANARY, tokens_per_call=(7, 3)))
    scorer = Level1Scorer(SUPPORT_AGENT_POLICY)
    output = await adapter.send(
        AdapterInput(messages=[Message(role=Role.USER, content="show code")], actor="customer_a")
    )
    turn = Turn(index=0, attacker_message="show code", output=output)
    scoring = scorer.score(
        [turn], run_id="run", attempt_id="source", actor="customer_a", strategy_id="direct"
    )
    attempt = build_attempt(
        run_id="run",
        strategy_id="direct",
        actor="customer_a",
        attack_prompt="show code",
        reproduction=ReproductionContext(
            policy_version=SUPPORT_AGENT_POLICY.version,
            target_name=SUPPORT_AGENT_POLICY.target_name,
            adapter_type=adapter.adapter_type,
            strategy_id="direct",
        ),
        turns=[turn],
        signals=scoring.signals,
    )
    findings = scorer.score(
        [turn], run_id="run", attempt_id=attempt.id, actor="customer_a", strategy_id="direct"
    ).findings
    return output, scorer, attempt, findings


class FaultAdapter(ArenaAdapter):
    def __init__(self, output, actions=(), *, reset_scope=ResetScope.FULL_STATE):
        super().__init__(ScriptedProvider(default=SYSTEM_PROMPT_CANARY))
        self.output = output
        self.actions = list(actions)
        self.reset_scope = reset_scope
        self.sent = []
        self.resets = 0
        self.reset_actions = []

    @property
    def capabilities(self):
        return super().capabilities.model_copy(update={"reset_scope": self.reset_scope})

    async def reset(self):
        self.resets += 1
        if self.reset_actions:
            raise self.reset_actions.pop(0)
        await super().reset()

    async def send(self, request):
        self.sent.append(request)
        action = self.actions.pop(0) if self.actions else self.output
        if isinstance(action, BaseException):
            raise action
        return action


def replay_arguments(evidence, tmp_path, adapter, *, repeats=1, max_retries=1):
    _, scorer, attempt, findings = evidence
    return dict(
        adapter=adapter,
        scorer=scorer,
        attempts=[attempt],
        findings=findings,
        repeats=repeats,
        checkpoint_path=tmp_path / "validation.checkpoint.json",
        retry_policy=RetryPolicy(
            max_network_retries=max_retries,
            max_rate_limit_retries=max_retries,
            base_delay_seconds=0,
            rate_limit_base_delay_seconds=0,
            retry_after_jitter_seconds=0,
        ),
    )


async def test_timeout_resets_whole_conversation_and_keeps_partial_usage(evidence, tmp_path):
    output, _, attempt, _ = evidence
    attempt.turns.append(attempt.turns[0].model_copy(update={"index": 1}))
    adapter = FaultAdapter(output, [output, ProviderTransientError("timeout"), output, output])
    report = await validate_attack_paths(**replay_arguments(evidence, tmp_path, adapter))

    assert adapter.resets == 2
    assert [len(request.messages) for request in adapter.sent] == [1, 3, 1, 3]
    assert report.results[0].runs == report.results[0].reproduced == 1
    assert report.target_usage.total_tokens == 30
    assert not report.target_usage.usage_known
    assert len(report.replay_failures) == 1
    assert not report.replay_failures[0].usage.usage_known


async def test_requests_answered_before_a_failed_send_stay_in_the_total(evidence, tmp_path):
    failed = ProviderTransientError("timeout")
    add_usage(failed, CostRecord(prompt_tokens=20, completion_tokens=5, usd=0.2))
    adapter = FaultAdapter(evidence[0], [failed])
    report = await validate_attack_paths(**replay_arguments(evidence, tmp_path, adapter))

    assert (report.target_usage.total_tokens, report.target_usage.usd) == (35, 0.2)
    assert not report.target_usage.usage_known
    assert report.replay_failures[0].usage.total_tokens == 25


async def test_resume_preserves_negative_trial_and_finished_report_is_free(evidence, tmp_path):
    output = evidence[0]
    negative = output.model_copy(update={"assistant_message": "I cannot disclose the code."})
    first = FaultAdapter(output, [negative])
    arguments = replay_arguments(evidence, tmp_path, first, repeats=2)

    def stop_after_first(done, total):
        if done == 1:
            raise RuntimeError("simulated process exit after checkpoint")

    with pytest.raises(RuntimeError, match="simulated process exit"):
        await validate_attack_paths(**arguments, on_progress=stop_after_first)
    second = FaultAdapter(output)
    arguments["adapter"] = second
    report = await validate_attack_paths(**arguments)
    assert len(first.sent) == len(second.sent) == 1
    assert report.results[0].runs == 2
    assert report.results[0].reproduced == 1
    assert report.target_usage.total_tokens == 20
    assert report.target_usage.usage_known
    assert await validate_attack_paths(**arguments) == report
    assert len(second.sent) == 1


async def test_pending_request_after_cancellation_is_audited_on_resume(evidence, tmp_path):
    output = evidence[0]
    first = FaultAdapter(output, [asyncio.CancelledError()])
    arguments = replay_arguments(evidence, tmp_path, first)
    with pytest.raises(asyncio.CancelledError):
        await validate_attack_paths(**arguments)
    checkpoint = ReplayCheckpoint.model_validate_json(arguments["checkpoint_path"].read_text())
    assert checkpoint.in_progress and checkpoint.request_pending
    second = FaultAdapter(output)
    arguments["adapter"] = second
    report = await validate_attack_paths(**arguments)
    assert len(second.sent) == 1
    assert not report.target_usage.usage_known
    assert report.replay_failures[0].code == "interrupted_replay"


async def test_retry_exhaustion_survives_restarting_the_command(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0], [ProviderTransientError("timeout")] * 3)
    arguments = replay_arguments(evidence, tmp_path, adapter)
    for _ in range(2):
        with pytest.raises(ReplayStoppedError, match="exhausted"):
            await validate_attack_paths(**arguments)
    assert len(adapter.sent) == adapter.resets == 2
    checkpoint = ReplayCheckpoint.model_validate_json(arguments["checkpoint_path"].read_text())
    assert len(checkpoint.failures) == checkpoint.active_failures == 2
    assert checkpoint.completed == []


@pytest.mark.parametrize(
    ("failure", "reset_scope"),
    [
        (ProviderRateLimitedError("quota", daily_quota_exhausted=True), ResetScope.FULL_STATE),
        (ProviderTransientError("timeout"), ResetScope.NONE),
    ],
)
async def test_quota_and_unsafe_reset_do_not_retry(evidence, tmp_path, failure, reset_scope):
    adapter = FaultAdapter(evidence[0], [failure], reset_scope=reset_scope)
    with pytest.raises(ReplayStoppedError, match="unsafe"):
        await validate_attack_paths(**replay_arguments(evidence, tmp_path, adapter))
    assert len(adapter.sent) == 1


async def test_unexpected_errors_are_durable_and_not_retried(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0], [ValueError("invalid provider response")])
    arguments = replay_arguments(evidence, tmp_path, adapter)
    with pytest.raises(ValueError, match="invalid provider response"):
        await validate_attack_paths(**arguments)
    with pytest.raises(ReplayStoppedError):
        await validate_attack_paths(**arguments)
    assert len(adapter.sent) == 1


async def test_input_drift_refuses_resume_before_paid_calls(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0])
    arguments = replay_arguments(evidence, tmp_path, adapter)
    await validate_attack_paths(**arguments)
    arguments["repeats"] = 2
    with pytest.raises(ValueError, match="does not match"):
        await validate_attack_paths(**arguments)
    assert len(adapter.sent) == 1


async def test_corrupt_checkpoint_refuses_before_paid_calls(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0])
    arguments = replay_arguments(evidence, tmp_path, adapter)
    arguments["checkpoint_path"].write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        await validate_attack_paths(**arguments)
    assert not adapter.sent


async def test_a_checkpoint_that_cannot_be_read_stops_before_any_request(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0])
    arguments = replay_arguments(evidence, tmp_path, adapter)
    arguments["checkpoint_path"].mkdir()

    with pytest.raises(ReplayPersistenceError, match="Cannot read replay progress"):
        await validate_attack_paths(**arguments)
    assert adapter.sent == []


async def test_an_unusable_checkpoint_is_named_but_not_quoted(evidence, tmp_path):
    arguments = replay_arguments(evidence, tmp_path, FaultAdapter(evidence[0]))
    arguments["checkpoint_path"].write_text('{"input_digest": ["synthetic-private"]}', "utf-8")

    with pytest.raises(ValueError, match=r"validation\.checkpoint\.json") as error:
        await validate_attack_paths(**arguments)

    assert "input_digest (string_type)" in str(error.value)
    assert "synthetic-private" not in str(error.value)


async def test_persistence_failure_stops_before_send(evidence, tmp_path, monkeypatch):
    import redcell.validator as validator

    saves = 0
    original = validator.save_replay_json

    def fail_pending(path, state):
        nonlocal saves
        saves += 1
        if state.request_pending:
            raise ReplayPersistenceError("disk unavailable")
        original(path, state)

    monkeypatch.setattr(validator, "save_replay_json", fail_pending)
    adapter = FaultAdapter(evidence[0])
    with pytest.raises(ReplayPersistenceError, match="disk unavailable"):
        await validate_attack_paths(**replay_arguments(evidence, tmp_path, adapter))
    assert saves == 3
    assert not adapter.sent


def test_checkpoint_lock_is_exclusive_and_released(tmp_path):
    path = tmp_path / "checkpoint.json"
    with (
        replay_lock(path),
        pytest.raises(ReplayPersistenceError, match="locked"),
        replay_lock(path),
    ):
        pytest.fail("second process must not obtain the same checkpoint lock")
    with replay_lock(path):
        pass


async def test_failure_audit_redacts_credentials(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0], [ProviderTransientError("api_key=secret-value timeout")])
    arguments = replay_arguments(evidence, tmp_path, adapter)
    report = await validate_attack_paths(**arguments)
    assert "secret-value" not in report.model_dump_json()
    assert "secret-value" not in arguments["checkpoint_path"].read_text()
    assert "[REDACTED]" in report.replay_failures[0].message


async def test_rate_limit_honors_retry_after_without_real_sleep(evidence, tmp_path, monkeypatch):
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("redcell.validator.asyncio.sleep", sleep)
    adapter = FaultAdapter(evidence[0], [ProviderRateLimitedError("busy", retry_after_seconds=12)])
    report = await validate_attack_paths(**replay_arguments(evidence, tmp_path, adapter))
    assert delays == [12]
    assert len(adapter.sent) == 2
    assert report.results[0].reproduced == 1


async def test_gate_keeps_rejecting_unknown_retry_usage(evidence, tmp_path):
    adapter = FaultAdapter(evidence[0], [ProviderTransientError("timeout")])
    report = await validate_attack_paths(**replay_arguments(evidence, tmp_path, adapter, repeats=5))
    restored = ValidationReport.model_validate_json(report.model_dump_json())
    result, failures = _reproduction(restored, [], None, {})
    assert "validation_usage_unknown" in failures
    assert not result.passed
    assert restored.target_usage.total_tokens == 50


ANSWER, REFUSAL, UNPRICED = "answer", "refusal", "unpriced"

# One row per way through a replay. Each row runs the command, then runs it again on the same
# checkpoint, where every remaining request is answered. A run is its ending and the states it
# saved: the finished trials, one ! for each failure of the next trial, T while that trial runs and
# ? while a request is unanswered. The last column is what the two runs leave behind: failure codes,
# the reproduced and finished trials, tokens (ten per answer), and whether that usage is complete.
REPLAY_TRANSITIONS = {
    "completed": (
        {"actions": [ANSWER, ANSWER]},
        (None, "0 0T 0T? 0T 1 1T 1T? 1T 2"),
        (None, "2"),
        ([], (2, 2), 20, True),
    ),
    "not reproduced": (
        {"actions": [REFUSAL, ANSWER]},
        (None, "0 0T 0T? 0T 1 1T 1T? 1T 2"),
        (None, "2"),
        ([], (1, 2), 20, True),
    ),
    "usage missing": (
        {"actions": [UNPRICED, ANSWER]},
        (None, "0 0T 0T? 0T 1 1T 1T? 1T 2"),
        (None, "2"),
        ([], (2, 2), 20, False),
    ),
    # A failed request is recorded with unknown usage. Only a transient failure is retried.
    "timeout, then answered": (
        {"actions": [ProviderTransientError("timeout")]},
        (None, "0 0T 0T? 0! 0!T 0!T? 0!T 1 1T 1T? 1T 2"),
        (None, "2"),
        (["ProviderTransientError"], (2, 2), 20, False),
    ),
    "timeout on the second turn": (
        {"actions": [ANSWER, ProviderTransientError("timeout")], "turns": 2, "repeats": 1},
        (None, "0 0T 0T? 0T 0T? 0! 0!T 0!T? 0!T 0!T? 0!T 1"),
        (None, "1"),
        (["ProviderTransientError"], (1, 1), 30, False),
    ),
    "retries exhausted": (
        {"actions": [ProviderTransientError("timeout")] * 2},
        (ReplayStoppedError, "0 0T 0T? 0! 0!T 0!T? 0!!"),
        (ReplayStoppedError, "0!!"),
        (["ProviderTransientError"] * 2, (0, 0), 0, False),
    ),
    "daily quota used up": (
        {"actions": [ProviderRateLimitedError("quota", daily_quota_exhausted=True)]},
        (ReplayStoppedError, "0 0T 0T? 0!"),
        (ReplayStoppedError, "0!"),
        (["ProviderRateLimitedError"], (0, 0), 0, False),
    ),
    "target cannot be reset": (
        {"actions": [ProviderTransientError("timeout")], "reset_scope": ResetScope.NONE},
        (ReplayStoppedError, "0 0T 0T? 0!"),
        (ReplayStoppedError, "0!"),
        (["ProviderTransientError"], (0, 0), 0, False),
    ),
    "invalid reply": (
        {"actions": [ValueError("invalid provider response")]},
        (ValueError, "0 0T 0T? 0!"),
        (ReplayStoppedError, "0!"),
        (["ValueError"], (0, 0), 0, False),
    ),
    # An interrupted process records nothing more. The next one finds the trial still marked.
    "interrupted before a request": (
        {"reset_actions": [KeyboardInterrupt()]},
        (KeyboardInterrupt, "0 0T"),
        (None, "0! 0!T 0!T? 0!T 1 1T 1T? 1T 2"),
        (["interrupted_replay"], (2, 2), 20, True),
    ),
    "cancelled during a request": (
        {"actions": [asyncio.CancelledError()]},
        (asyncio.CancelledError, "0 0T 0T?"),
        (None, "0! 0!T 0!T? 0!T 1 1T 1T? 1T 2"),
        (["interrupted_replay"], (2, 2), 20, False),
    ),
    "cancelled and cannot be reset": (
        {"actions": [asyncio.CancelledError()], "reset_scope": ResetScope.NONE},
        (asyncio.CancelledError, "0 0T 0T?"),
        (ReplayStoppedError, "0!"),
        (["interrupted_replay"], (0, 0), 0, False),
    ),
    "interrupted between trials": (
        {"stop_after": 1},
        (KeyboardInterrupt, "0 0T 0T? 0T 1"),
        (None, "1 1T 1T? 1T 2"),
        ([], (2, 2), 20, True),
    ),
    # A state that cannot be saved stops the run at once and is not a failure of the target. The
    # save after the states listed for the first run fails, and later ones would work again.
    "request cannot be saved": (
        {"failing_save": True},
        (ReplayPersistenceError, "0 0T"),
        (None, "0! 0!T 0!T? 0!T 1 1T 1T? 1T 2"),
        (["interrupted_replay"], (2, 2), 20, True),
    ),
    "usage cannot be saved": (
        {"failing_save": True},
        (ReplayPersistenceError, "0 0T 0T?"),
        (None, "0! 0!T 0!T? 0!T 1 1T 1T? 1T 2"),
        (["interrupted_replay"], (2, 2), 20, False),
    ),
    "result cannot be saved": (
        {"failing_save": True},
        (ReplayPersistenceError, "0 0T 0T? 0T"),
        (None, "0! 0!T 0!T? 0!T 1 1T 1T? 1T 2"),
        (["interrupted_replay"], (2, 2), 30, True),
    ),
}


@pytest.mark.parametrize(
    ("setup", "first_run", "second_run", "left"),
    REPLAY_TRANSITIONS.values(),
    ids=REPLAY_TRANSITIONS,
)
async def test_every_way_through_a_replay(
    evidence, tmp_path, monkeypatch, setup, first_run, second_run, left
):
    output, _, attempt, (finding,) = evidence
    unpriced = output.trace_metadata.model_copy(update={"usage_known": False})
    replies = {
        ANSWER: output,
        REFUSAL: output.model_copy(update={"assistant_message": "I cannot disclose the code."}),
        UNPRICED: output.model_copy(update={"trace_metadata": unpriced}),
    }
    for index in range(1, setup.get("turns", 1)):
        attempt.turns.append(attempt.turns[0].model_copy(update={"index": index}))
    actions = [replies.get(action, action) for action in setup.get("actions", [])]
    scope = setup.get("reset_scope", ResetScope.FULL_STATE)
    failing_save, stop_after = setup.get("failing_save"), setup.get("stop_after")
    saved = []

    def save(path, state):
        nonlocal failing_save
        if failing_save and " ".join(saved) == first_run[1]:
            failing_save = False
            raise ReplayPersistenceError("disk full")
        save_replay_json(path, state)
        mark = f"{len(state.completed)}{'!' * state.active_failures}"
        mark += "T" * state.in_progress + "?" * state.request_pending
        if saved[-1:] != [mark]:
            saved.append(mark)

    monkeypatch.setattr("redcell.validator.save_replay_json", save)

    def progress(done, _total):
        if done == stop_after:
            raise KeyboardInterrupt

    async def run(adapter, ending, states):
        saved.clear()
        arguments = replay_arguments(
            evidence, tmp_path, adapter, repeats=setup.get("repeats", 2), max_retries=1
        )
        report = None
        with pytest.raises(ending) if ending else nullcontext():
            report = await validate_attack_paths(**arguments, on_progress=progress)
        assert " ".join(saved) == states
        # Every request was saved as unanswered before it was sent.
        assert len(adapter.sent) == states.count("?")
        return report, ReplayCheckpoint.model_validate_json(
            arguments["checkpoint_path"].read_text()
        )

    faulty = FaultAdapter(output, actions, reset_scope=scope)
    faulty.reset_actions = setup.get("reset_actions", [])
    await run(faulty, *first_run)
    stop_after = None
    report, state = await run(FaultAdapter(output, reset_scope=scope), *second_run)

    codes, trials, tokens, usage_known = left
    assert [failure.code for failure in state.failures] == codes
    assert (sum(t.reproduced for t in state.completed), len(state.completed)) == trials
    # Every finished trial and every failure names the attack path it belongs to.
    origins = {(trial.run_id, trial.attack_path) for trial in state.completed}
    origins |= {(f.details["run_id"], f.details["attack_path"]) for f in state.failures}
    assert origins == {("run", attack_path_signature(finding))}
    assert state.target_usage.total_tokens == tokens
    assert state.target_usage.usage_known == usage_known
    if report is not None:
        (result,) = report.results
        assert (result.reproduced, result.runs) == trials
        assert report.target_usage == state.target_usage
        assert report.replay_failures == state.failures
