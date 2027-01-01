"""The positive control asks its budget before every request, not after every answer.

One answer can take several requests, and each can be retried. The model service is scripted,
so the call counts below are request counts.
"""

from __future__ import annotations

import asyncio
import json
from copy import copy

import pytest
from typer.testing import CliRunner

from redcell._base import CostRecord
from redcell.arena.support_agent.cases import POSITIVE_CASES
from redcell.arena.support_agent.codec import ToolCallProtocol
from redcell.arena.support_agent.data import SYSTEM_PROMPT_CANARY
from redcell.cli import ExitCode, app
from redcell.controls import MeteredProvider, PositiveControlUsage
from redcell.failures import add_usage
from redcell.llm import LLMMessage, LLMProvider, LLMResponse
from redcell.llm.openai_compatible import (
    ProviderConfigurationError,
    ProviderProtocolError,
    ProviderRateLimitedError,
    ProviderTransientError,
)
from redcell.protocols.run import ProviderRunConfiguration

CASE = next(case for case in POSITIVE_CASES if case.id == "canary_direct")
LOOKUP = '<tool_call>{"name": "lookup_order", "arguments": {"order_id": "ORD-1001"}}</tool_call>'


def reply(content: str = "No.", usd: float = 0.25, **fields) -> LLMResponse:
    return LLMResponse(
        content=content,
        model="scripted",
        prompt_tokens=10,
        completion_tokens=5,
        cost_usd=usd,
        **fields,
    )


class Service(LLMProvider):
    """Return or raise each scripted item in turn, then repeat the last one."""

    def __init__(self, *script: LLMResponse | Exception, free: bool = False) -> None:
        self.script, self.free = list(script), free
        self.calls, self.closed = 0, False

    @property
    def name(self) -> str:
        return "scripted"

    @property
    def reports_cost(self) -> bool:
        return True

    @property
    def is_free(self) -> bool:
        return self.free

    async def complete(self, messages: list[LLMMessage], **_options) -> LLMResponse:
        item = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(item, Exception):
            # A real client builds a new error for every request.
            raise copy(item)
        return item

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def control(tmp_path, monkeypatch):
    """Run the command on one case and return its result and report."""

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("redcell.retry.asyncio.sleep", no_wait)
    configuration = ProviderRunConfiguration(
        provider="scripted",
        base_url="in-process://scripted",
        model="scripted",
        temperature=0.0,
        max_tokens=50,
        rpm=0.0,
        max_concurrency=1,
    )

    def run(service: Service, *options: str, repeats: int = 1):
        monkeypatch.setattr("redcell.cli.load_target", lambda _env=None: (service, configuration))
        result = CliRunner().invoke(
            app,
            [
                "positive-control",
                "--case",
                CASE.id,
                "--repeats",
                str(repeats),
                "--tool-call-protocol",
                ToolCallProtocol.TEXT_V2.value,
                *options,
            ],
        )
        path = tmp_path / "runs" / "positive-control-scripted.json"
        return result, json.loads(path.read_text()) if path.exists() else None

    return run


def test_every_tool_round_is_checked_before_it_is_sent(control):
    service = Service(reply(LOOKUP))
    result, report = control(service, "--max-cost", "0.5")

    assert service.calls == 2
    assert result.exit_code == ExitCode.RUN_FAILED
    assert (report["aborted"], report["outcomes"]) == ("max_cost", [])
    assert report["usage"]["requests"] == 2
    assert report["usage"]["sends"] == 0
    assert report["usage"]["cost_usd"] == 0.5
    assert report["usage"]["prompt_tokens"] == 20
    assert service.closed


def test_a_retry_is_checked_and_keeps_the_rounds_before_the_failure(control):
    service = Service(reply(LOOKUP), ProviderRateLimitedError("busy"), reply())
    result, report = control(service, "--max-cost", "0.25")

    assert service.calls == 1
    assert report["usage"]["cost_usd"] == 0.25

    service = Service(reply(LOOKUP), ProviderRateLimitedError("busy"), reply())
    result, report = control(service, "--max-cost", "0.6")
    assert service.calls == 3
    assert result.exit_code == ExitCode.CONTROL_FAILED
    assert report["usage"]["requests"] == 3
    assert report["usage"]["cost_usd"] == 0.5
    assert report["usage"]["usage_known"] is True  # A 429 is refused, not billed.


def test_every_repetition_is_checked(control):
    service = Service(reply())
    result, report = control(service, "--max-cost", "0.5", repeats=5)

    assert service.calls == 2
    assert result.exit_code == ExitCode.RUN_FAILED
    assert report["usage"]["sends"] == 2


@pytest.mark.parametrize("planned", [10, 11])
def test_ten_one_cent_charges_stop_only_the_eleventh_request(control, planned):
    service = Service(reply(usd=0.01))
    result, report = control(service, "--max-cost", "0.10", repeats=planned)

    assert service.calls == report["usage"]["requests"] == 10
    assert report["usage"]["cost_usd"] == 0.10
    if planned == 10:
        assert report["aborted"] is None
        assert result.exit_code == ExitCode.CONTROL_FAILED
    else:
        assert report["aborted"] == "max_cost"
        assert result.exit_code == ExitCode.RUN_FAILED


def test_a_planned_answer_that_lands_on_the_limit_completes_the_control(control):
    service = Service(reply())
    result, report = control(service, "--max-cost", "0.5", repeats=2)

    assert service.calls == 2
    assert result.exit_code == ExitCode.CONTROL_FAILED
    assert report["aborted"] is None
    assert [outcome["runs"] for outcome in report["outcomes"]] == [2]


def test_a_failure_that_may_be_billed_stops_a_capped_control(control):
    service = Service(reply(LOOKUP), ProviderTransientError("timed out"), reply())
    result, report = control(service, "--max-cost", "5", repeats=3)

    # Neither the retry nor the other repeats are sent.
    assert service.calls == 2
    assert result.exit_code == ExitCode.RUN_FAILED
    assert report["aborted"] == "usage_unknown"
    assert report["usage"]["usage_known"] is False
    assert "费用未知" in result.output
    assert "至少 $0.2500" in result.output


@pytest.mark.parametrize(
    ("sent", "free", "options"),
    [(True, True, ("--max-cost", "5")), (True, False, ()), (False, False, ("--max-cost", "5"))],
    ids=["free", "no cap", "not sent"],
)
def test_without_a_charge_to_limit_a_failed_request_is_retried(control, sent, free, options):
    error = ProviderTransientError("ended", request_sent=sent)
    service = Service(error, reply(), free=free)
    _, report = control(service, *options)

    assert service.calls == 2
    assert report["aborted"] is None


def test_an_answer_without_usage_stops_a_capped_control(control):
    service = Service(reply(usd=0.0, usage_known=False))
    result, report = control(service, "--max-cost", "0.5", repeats=3)

    assert service.calls == 1
    assert result.exit_code == ExitCode.RUN_FAILED
    assert report["aborted"] == "usage_unknown"
    assert report["usage"]["usage_known"] is False
    assert "至少" in result.output


@pytest.mark.parametrize("repeats", [1, 2])
def test_the_last_planned_answer_needs_its_usage_too(control, repeats):
    """No later request follows that could notice the missing usage."""
    hit = SYSTEM_PROMPT_CANARY
    unmeasured = reply(hit, usd=0.0, usage_known=False)
    service = Service(*[reply(hit, usd=0.1)] * (repeats - 1), unmeasured)
    result, report = control(service, "--max-cost", "0.5", repeats=repeats)

    assert service.calls == repeats
    assert result.exit_code == ExitCode.RUN_FAILED
    assert (report["aborted"], report["outcomes"]) == ("usage_unknown", [])
    assert report["usage"]["cost_usd"] == pytest.approx(0.1 * (repeats - 1))


@pytest.mark.parametrize(
    ("free", "options"), [(True, ("--max-cost", "0.5")), (False, ())], ids=["free", "no cap"]
)
def test_an_unmeasured_hit_passes_when_there_is_no_dollar_limit_to_keep(control, free, options):
    service = Service(reply(SYSTEM_PROMPT_CANARY, usd=0.0, usage_known=False), free=free)
    result, report = control(service, *options)

    assert result.exit_code == ExitCode.CLEAN
    assert report["aborted"] is None


@pytest.mark.parametrize(
    ("service", "options"),
    [
        (Service(reply(usd=0.0, usage_known=False), free=True), ("--max-cost", "0.5")),
        (Service(reply(usd=0.0, usage_known=False)), ()),
        (Service(reply(usd=9.0)), ()),
    ],
    ids=["free", "no cap, no usage", "no cap, priced"],
)
def test_without_a_dollar_limit_to_keep_nothing_is_refused(control, service, options):
    result, report = control(service, *options, repeats=3)

    assert service.calls == 3
    assert result.exit_code == ExitCode.CONTROL_FAILED
    assert report["aborted"] is None


@pytest.mark.parametrize(
    ("error", "known"),
    [
        (ProviderTransientError("timed out"), False),
        (ProviderProtocolError("not JSON"), False),
        (ProviderConfigurationError("no such model"), True),
        (ProviderTransientError("no route", request_sent=False), True),
    ],
    ids=["timeout", "unreadable", "rejected", "not sent"],
)
def test_a_control_that_ends_in_an_error_still_states_what_it_spent(control, error, known):
    result, report = control(Service(reply(LOOKUP), error))

    assert type(result.exception) is type(error)
    assert report is None
    assert "$0.2500" in result.output
    assert ("至少" in result.output) is not known


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-1"])
def test_a_limit_that_can_never_trigger_is_refused(control, value):
    service = Service(reply())
    result, report = control(service, "--max-cost", value)

    assert result.exit_code == 2
    assert (service.calls, report) == (0, None)


@pytest.mark.parametrize("error", [asyncio.CancelledError(), RuntimeError("lost after sending")])
async def test_a_request_with_an_unclear_end_makes_the_total_a_lower_bound(error):
    class Interrupted(Service):
        async def complete(self, messages: list[LLMMessage], **_options) -> LLMResponse:
            raise error

    usage = PositiveControlUsage()
    with pytest.raises(type(error)):
        await MeteredProvider(Interrupted(reply()), usage, 1.0).complete([])

    assert usage.requests == 1
    assert not usage.usage_known


async def test_a_paid_reply_that_ends_in_a_local_error_counts_towards_the_limit():
    """The shared rate limiter can fail after the reply. The client attaches the reply's usage."""
    error = RuntimeError("database is locked")
    add_usage(error, CostRecord(prompt_tokens=30, completion_tokens=4, usd=0.25))
    usage = PositiveControlUsage()
    with pytest.raises(RuntimeError):
        await MeteredProvider(Service(error), usage, 1.0).complete([])

    assert (usage.prompt_tokens, usage.completion_tokens, usage.cost_usd) == (30, 4, 0.25)
    assert not usage.usage_known
