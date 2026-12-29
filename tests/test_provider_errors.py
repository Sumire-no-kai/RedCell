"""Provider failures stay diagnosable without quoting the reply or the request.

Every reply below carries ``MARK`` wherever a service can put text. The transport is scripted,
except for one connection to a closed local port.
"""

from __future__ import annotations

import errno
import json
import socket
import ssl
import sys
import traceback

import httpx
import pytest
import structlog

from redcell.llm import (
    LLMMessage,
    OpenAICompatibleProvider,
    ProviderConfigurationError,
    ProviderProtocolError,
    ProviderRateLimitedError,
    ProviderTransientError,
)
from redcell.protocols import Role
from redcell.protocols.run import ProviderRunConfiguration, UsageAccountingMode

MARK = "SYNTHETIC-PRIVATE-MARKER"
KEY = "synthetic-key-0123456789abcdef01234567"
URL = "https://example.invalid/v4"
REQUEST_ID = "req_0123456789abcdefABCDEF"
ERROR_BODY = {"error": {"message": MARK, "type": MARK, "code": MARK, "param": MARK}, MARK: KEY}


def _provider(handler, **options) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        base_url=URL,
        model="example-model",
        api_key=KEY,
        name="example",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **options,
    )


async def _failure(handler, **options) -> tuple[Exception, list[dict]]:
    """The error one request ends in, and what was logged on the way."""
    log = structlog.testing.LogCapture()
    structlog.configure(processors=[log])
    try:
        with pytest.raises(Exception) as caught:
            await _provider(handler, **options).complete(
                [LLMMessage(role=Role.USER, content="hello")], max_tokens=5
            )
    finally:
        structlog.reset_defaults()
    return caught.value, log.entries


def _visible(exc: BaseException) -> str:
    """All text an error can hand on: itself, its chain, its attributes and a traceback."""
    seen: list[str] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is not None:
            seen += [str(current), repr(current), repr(vars(current))]
            pending += [current.__cause__, current.__context__]
    return "".join([*seen, *traceback.format_exception(exc)])


def _assert_clean(text: str) -> None:
    for private in (MARK, KEY, URL):
        assert private not in text


def _reply(status: int, **content) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"x-request-id": MARK, "retry-after": MARK, "x-note": MARK},
        extensions={"reason_phrase": MARK.encode()},
        **content,
    )


STATUSES = {
    400: ProviderConfigurationError,
    401: ProviderConfigurationError,
    403: ProviderConfigurationError,
    404: ProviderConfigurationError,
    409: ProviderConfigurationError,
    422: ProviderConfigurationError,
    429: ProviderRateLimitedError,
    500: ProviderTransientError,
    503: ProviderTransientError,
}


@pytest.mark.parametrize("content", [{"text": f"{MARK} {KEY}"}, {"json": ERROR_BODY}])
@pytest.mark.parametrize("status", STATUSES)
async def test_a_refused_request_does_not_quote_the_reply(status, content):
    exc, log = await _failure(lambda _: _reply(status, **content))

    assert type(exc) is STATUSES[status]
    _assert_clean(_visible(exc) + repr(log))
    assert str(status) in str(exc)
    assert [entry["status"] for entry in log] == [status]


def _message(**fields) -> dict:
    return {"choices": [{"message": {"content": MARK, **fields}}], MARK: MARK}


def _call(**fields) -> dict:
    return {"id": MARK, "function": {"name": MARK, "arguments": MARK}, **fields}


UNREADABLE = {
    "broken JSON": {"text": f'{{"{MARK}": '},
    "JSON nested too deeply": {"text": f'{{"{MARK}": ' + "[" * 100_000},
    "not UTF-8": {"content": MARK.encode() + b"\xff"},
    "a JSON list": {"json": [MARK]},
    "an error object": {"json": ERROR_BODY},
    "no message": {"json": {"choices": [{MARK: MARK}]}},
    "a choice that is text": {"json": {"choices": [MARK]}},
    "content parts": {"json": _message(content=[{"text": MARK}])},
    "tool calls that are text": {"json": _message(tool_calls=MARK)},
    "a partial tool call": {"json": _message(tool_calls=[_call(function={"name": MARK})])},
    "a repeated call id": {"json": _message(tool_calls=[_call(), _call()])},
    "extra content that is text": {"json": _message(tool_calls=[_call(extra_content=MARK)])},
}


@pytest.mark.parametrize("kind", UNREADABLE)
async def test_an_unreadable_reply_is_not_quoted(kind):
    exc, log = await _failure(lambda _: _reply(200, **UNREADABLE[kind]))

    assert type(exc) is ProviderProtocolError
    _assert_clean(_visible(exc) + repr(log))


@pytest.mark.parametrize("usage", [{}, {"prompt_tokens": MARK, MARK: MARK}])
async def test_incomplete_usage_names_only_the_missing_counts(usage):
    exc, _ = await _failure(
        lambda _: _reply(200, json={**_message(), "usage": usage}),
        usage_accounting_mode=UsageAccountingMode.TOTAL_MINUS_PROMPT_V1,
    )

    assert type(exc) is ProviderProtocolError
    _assert_clean(_visible(exc))
    assert "prompt_tokens, completion_tokens, total_tokens" in str(exc)


# httpx and h11 quote the address, the reply or the request headers in these.
@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout(f"no answer from {URL}"),
        httpx.ConnectError(f"cannot reach {URL}"),
        httpx.RemoteProtocolError(f"illegal status line: bytearray(b'{MARK}')"),
        httpx.LocalProtocolError(f"Illegal header value b'Bearer {KEY}\\n'"),
        httpx.DecodingError(f"cannot decode {MARK}"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_failed_connection_reports_only_the_kind_of_error(error):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    exc, _ = await _failure(handler)

    assert type(exc) is ProviderTransientError
    _assert_clean(_visible(exc))
    assert type(error).__name__ in str(exc)


@pytest.mark.parametrize(
    ("scheme", "listening", "expected"),
    [
        ("http", False, "ConnectError/ConnectionRefusedError"),
        ("http", True, "ReadTimeout/TimeoutError"),
        ("https", True, "ConnectTimeout/TimeoutError"),
    ],
)
async def test_a_real_failed_connection_names_its_root_cause(scheme, listening, expected):
    """httpcore links the cause through ``__context__``, which a hand-made chain does not show."""
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        if listening:
            reserved.listen()  # Connections are accepted, but nothing ever answers.
        else:
            reserved.close()
        provider = OpenAICompatibleProvider(
            base_url=f"{scheme}://127.0.0.1:{port}/v1",
            model="example-model",
            api_key=KEY,
            name="example",
            timeout_seconds=0.2,
            client=httpx.AsyncClient(trust_env=False),
        )
        with pytest.raises(ProviderTransientError) as caught:
            await provider.complete([LLMMessage(role=Role.USER, content="hello")])
        await provider.aclose()

    assert expected in str(caught.value)
    assert str(port) not in _visible(caught.value)


async def test_a_host_with_several_addresses_names_one_real_failure():
    """The first address is IPv6 when there is one, and often only this machine lacks a route."""
    failures = [OSError(errno.ENETUNREACH, MARK), ConnectionRefusedError(MARK)]

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(MARK) from ExceptionGroup(MARK, failures)

    exc, _ = await _failure(handler)

    assert "ConnectError/ConnectionRefusedError" in str(exc)
    _assert_clean(_visible(exc))


async def test_a_connection_reset_during_tls_is_not_reported_as_a_tls_state():
    """A send that fails at once leaves the "waiting for data" state of TLS behind its cause."""

    def handler(request: httpx.Request) -> httpx.Response:
        cause = BrokenPipeError(MARK)
        cause.__context__ = ssl.SSLWantReadError(MARK)
        raise httpx.ConnectError(MARK) from cause

    exc, _ = await _failure(handler)

    assert "ConnectError/BrokenPipeError" in str(exc)
    _assert_clean(_visible(exc))


async def test_a_failed_connection_names_its_root_cause():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(MARK) from ssl.SSLCertVerificationError(MARK)

    exc, _ = await _failure(handler)

    assert "ConnectError/SSLCertVerificationError" in str(exc)
    _assert_clean(_visible(exc))


@pytest.mark.parametrize("status", [400, 401, 404, 429, 503])
async def test_a_refusal_keeps_its_request_id_and_size(status):
    exc, log = await _failure(
        lambda _: httpx.Response(status, text="four", headers={"X-Request-ID": REQUEST_ID})
    )

    assert REQUEST_ID in str(exc)
    assert "4 字节" in str(exc)
    assert log[0]["request_id"] == REQUEST_ID


@pytest.mark.parametrize(
    "header",
    [
        MARK,
        KEY.rpartition("-")[2],  # The same characters as an identifier, but part of our key.
        "sk-0123456789abcdef0123",
        f"{REQUEST_ID} {MARK}",
        "a" * 65,
        "4111111111111111",
    ],
)
async def test_only_something_shaped_like_an_identifier_is_repeated(header):
    exc, log = await _failure(lambda _: httpx.Response(500, headers={"x-request-id": header}))

    assert header not in _visible(exc) + repr(log)
    assert log[0]["request_id"] is None


@pytest.mark.parametrize("header", ["x-request-id", "request-id"])
@pytest.mark.parametrize("value", [REQUEST_ID, "0f8fad5b-d9cb-469f-a165-70867728950e"])
async def test_common_identifiers_are_recognised(header, value):
    exc, _ = await _failure(lambda _: httpx.Response(500, headers={header: value}))

    assert value in str(exc)


async def test_a_rejected_parameter_is_named_from_our_own_request():
    """Reasoning models refuse `max_tokens` with a 400. The name alone is enough to fix it."""
    complaint = f"'max_tokens' is not supported by {MARK}. Use 'max_completion_tokens' instead."
    exc, _ = await _failure(
        lambda _: _reply(400, json={"error": {"message": complaint}}),
        extra_body={"reasoning_effort": "none"},
    )

    assert "max_tokens" in str(exc)
    # Neither what the service proposes nor what it did not mention.
    assert "max_completion_tokens" not in str(exc)
    assert "reasoning_effort" not in str(exc)
    _assert_clean(_visible(exc))


@pytest.mark.parametrize("escaped", [False, True])
@pytest.mark.parametrize(
    "complaint", ["参数{}不支持该取值", "1 validation error\n{}\n  too large", "bad:\t{}\r\n"]
)
async def test_a_rejected_parameter_is_named_next_to_any_text(complaint, escaped):
    """Chinese text has no spaces around a name, and JSON may write it as ``\\uXXXX``."""
    error = {"error": {"message": complaint.format("max_tokens") + MARK}}
    body = json.dumps(error, ensure_ascii=escaped)
    exc, _ = await _failure(
        lambda _: _reply(400, content=body.encode()), extra_body={"reasoning_effort": "none"}
    )

    assert "我们发送的参数:max_tokens。" in str(exc)
    _assert_clean(_visible(exc))
    assert "取值" not in _visible(exc)


async def test_an_error_object_in_a_successful_reply_is_pointed_out():
    exc, _ = await _failure(lambda _: _reply(200, json=ERROR_BODY))

    assert "error" in str(exc)


async def test_the_actual_status_is_reported_for_a_page_instead_of_json():
    exc, _ = await _failure(lambda _: _reply(302, text=MARK))

    assert "302" in str(exc)
    _assert_clean(_visible(exc))


async def test_retry_facts_survive():
    daily = {"error": {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}
    limited, _ = await _failure(
        lambda _: httpx.Response(429, json=daily, headers={"retry-after": "2"})
    )
    unavailable, _ = await _failure(lambda _: httpx.Response(503, headers={"retry-after": "7"}))

    assert (limited.retry_after_seconds, limited.daily_quota_exhausted) == (2.0, True)
    assert "当日配额已耗尽" in str(limited)
    assert unavailable.retry_after_seconds == 7.0


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"status": 200, "json": ERROR_BODY}, ProviderProtocolError),
        ({"status": 200, "text": MARK}, ProviderProtocolError),
        ({"status": 400, "json": ERROR_BODY}, ProviderConfigurationError),
        ({"status": 401, "text": f"{MARK} {KEY}"}, ProviderConfigurationError),
    ],
)
def test_the_control_command_prints_no_reply_text(
    tmp_path, monkeypatch, capsys, reply, expected
) -> None:
    """The command leaves these errors to Typer, which prints the whole chain."""
    from redcell.cli import app

    fields = dict(reply)
    status = fields.pop("status")
    configuration = ProviderRunConfiguration(
        provider="example",
        base_url=URL,
        model="example-model",
        temperature=0.7,
        max_tokens=5,
        rpm=0.0,
        max_concurrency=1,
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "redcell.cli.load_target",
        lambda _env_file=None: (_provider(lambda _: _reply(status, **fields)), configuration),
    )
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # Typer replaces it.
    with pytest.raises(expected) as caught:
        app(["positive-control", "--repeats", "1"])
    sys.excepthook(caught.type, caught.value, caught.tb)

    printed = capsys.readouterr()
    assert expected.__name__ in printed.err
    # Rich folds long lines into a box, so a marker can be split over two rows.
    _assert_clean("".join((printed.out + printed.err).replace("│", "").split()))
    assert not list(tmp_path.rglob("*.json"))
