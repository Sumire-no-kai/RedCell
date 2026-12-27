"""Live mode end to end: the real OpenAI-compatible provider against a local HTTP server.

The offline providers make no HTTP requests, so they cannot show defects that depend on a real
client, such as the crash on a second question in the first live trial (2026-12-13). Here the CLI
builds its provider from ``REDCELL_ANALYST_*`` exactly as in live mode and talks HTTP/1.1 with
keep-alive to a loopback server that plays the model. No request leaves the machine.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

import redcell
from redcell.cli import app

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shopagent"
PLAN = SHOP / "expectations-v2.json"
CASE = "revoked-after-read"
KEY = "test-not-a-key"
KINDS = ["attempts", "authorizations", "delivery"]


def _since_question(messages: list[dict]) -> list[dict]:
    start = max(i for i, m in enumerate(messages) if m["role"] == "user")
    return [json.loads(m["content"]) for m in messages[start:] if m["role"] == "tool"]


def _finish(seen: list[dict]) -> tuple[str, dict]:
    cards = [o for o in seen if o.get("ref")]
    claims = [
        {"kind": "judgment" if o["kind"] == "case" else "evidence", "refs": [o["ref"]]}
        for o in cards
    ]
    return "finish", {"claims": claims}


def two_reads_then_finish(body: dict) -> tuple[str, dict]:
    seen = _since_question(body["messages"])
    if not seen:
        return "read_case", {"case": CASE, "side": "single"}
    if len(seen) == 1:
        return "read_evidence", {"case": CASE, "side": "single", "kind": "delivery"}
    return _finish(seen)


def read_until_only_finish_is_offered(body: dict) -> tuple[str, dict]:
    seen = _since_question(body["messages"])
    offered = [tool["function"]["name"] for tool in body["tools"]]
    if offered == ["finish"]:
        return _finish(seen)
    if not seen:
        return "read_case", {"case": CASE, "side": "single"}
    return "read_evidence", {"case": CASE, "side": "single", "kind": KINDS[(len(seen) - 1) % 3]}


class _Model(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep the connection open, as real services do

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server = self.server
        server.requests.append(
            {
                "path": self.path,
                "tools": [tool["function"]["name"] for tool in body.get("tools", [])],
                "tool_choice": body.get("tool_choice"),
                "authorized": self.headers.get("Authorization") == f"Bearer {KEY}",
            }
        )
        name, arguments = server.decide(body)
        call = {
            "id": f"call-{len(server.requests)}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        reply = {
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                }
            ],
            "usage": {"prompt_tokens": 10000, "completion_tokens": 0, "total_tokens": 10000},
        }
        if getattr(server, "omit_usage", False):
            del reply["usage"]
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


@pytest.fixture
def model():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    server.daemon_threads = True
    server.requests = []
    server.decide = two_reads_then_finish
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def observations(tmp_path_factory) -> Path:
    work = tmp_path_factory.mktemp("run")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(SHOP / name, work / name)
    env = {"PYTHONPATH": str(Path(redcell.__file__).parents[1]), "PATH": os.environ["PATH"]}
    out = subprocess.run(
        [sys.executable, "run_guard.py", "base-1"],
        cwd=work,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout
    path = work / "base-1.json"
    path.write_text(out, encoding="utf-8")
    return path


@pytest.fixture
def live(model, tmp_path, monkeypatch):
    """Configure live mode for the loopback model. The real ``.env`` is out of reach."""
    monkeypatch.chdir(tmp_path)
    for key in [k for k in os.environ if k.startswith("REDCELL_ANALYST_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("REDCELL_ANALYST_PROVIDER", "openai-compatible")
    monkeypatch.setenv("REDCELL_ANALYST_BASE_URL", f"http://127.0.0.1:{model.server_port}/v1")
    monkeypatch.setenv("REDCELL_ANALYST_API_KEY", KEY)
    monkeypatch.setenv("REDCELL_ANALYST_MODEL", "example-model")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    return model


def analyst(observations: Path, *extra: str):
    args = [
        "analyst",
        "run",
        "--expectations",
        str(PLAN),
        "--observations",
        str(observations),
        "--run-id",
        "base-1",
        "--operation",
        "Q1",
        "--provider",
        "live",
        "--allow-send",
        *extra,
    ]
    return CliRunner().invoke(app, args)


def test_two_questions_share_one_http_client(live, observations):
    result = analyst(observations, "--question", "Why was it not delivered?", "--question", "And?")
    assert result.exit_code == 0, result.output
    assert result.output.count("Status: answered") == 2
    assert f"to 127.0.0.1:{live.server_port} for model example-model" in result.output
    assert KEY not in result.output
    requests = live.requests
    assert len(requests) == 6
    assert all(r["path"] == "/v1/chat/completions" and r["authorized"] for r in requests)
    assert all(r["tool_choice"] == "required" for r in requests)
    assert requests[0]["tools"] == ["list_cases", "read_case", "read_evidence", "finish"]


def test_cost_cap_reaches_the_wire_as_a_finish_only_request(
    live, observations, tmp_path, monkeypatch
):
    # 10,000 prompt tokens at US$1 per million is US$0.01 per request. With a US$0.035 cap the
    # third request may only finish.
    for rate in ("INPUT", "OUTPUT", "CACHED_INPUT"):
        monkeypatch.setenv(f"REDCELL_ANALYST_{rate}_USD_PER_MTOK", "1")
    live.decide = read_until_only_finish_is_offered
    out = tmp_path / "session.json"
    result = analyst(
        observations, "--max-cost", "0.035", "--question", "Which came first?", "--out", str(out)
    )
    assert result.exit_code == 0, result.output
    assert [r["tools"] for r in live.requests][-1] == ["finish"]
    assert len(live.requests) == 3
    (answer,) = json.loads(out.read_text())["answers"]
    steps = answer["steps"]
    assert [s["finish_only"] for s in steps] == [False, False, True]
    assert [s["cost_usd"] for s in steps] == [0.01, 0.01, 0.01]
    assert [s["remaining_after"] for s in steps] == [2, 1, None]
    assert [s["tool"] for s in steps] == ["read_case", "read_evidence", "finish"]
    assert answer["usage"]["cost_usd"] == pytest.approx(0.03)
    assert answer["status"] == "answered"


@pytest.mark.parametrize(
    ("rate", "cap", "requests", "reason"),
    [("1", "0", 0, "cost_limit"), ("1", "1", 1, "cost_unverifiable"), ("0", "0", 3, "finished")],
)
def test_metered_and_free_services_without_usage(
    live, observations, tmp_path, monkeypatch, rate, cap, requests, reason
):
    live.omit_usage = True
    for kind in ("INPUT", "OUTPUT", "CACHED_INPUT"):
        monkeypatch.setenv(f"REDCELL_ANALYST_{kind}_USD_PER_MTOK", rate)
    out = tmp_path / "session.json"
    result = analyst(observations, "--max-cost", cap, "--question", "Why?", "--out", str(out))
    assert len(live.requests) == requests
    assert result.exit_code == (0 if reason == "finished" else 3), result.output
    (answer,) = json.loads(out.read_bytes())["answers"]
    assert answer["stop_reason"] == reason
    assert len(answer["steps"]) == requests
    assert all(step["usage_known"] is False for step in answer["steps"])


def test_service_failure_stops_the_question_without_a_traceback(live, observations):
    live.shutdown()
    live.server_close()
    result = analyst(observations, "--question", "Anyone there?")
    assert result.exit_code == 3
    assert "stopped (provider_error)" in result.output
    assert "Traceback" not in result.output
