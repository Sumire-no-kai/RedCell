"""A7: exports leave out credentials, raw conversations and the host's private business details.

Every file a user can write or share is produced here and scanned. The ShopAgent host keeps
account names, amounts, currencies, order statuses and message bodies to itself. None of them may
reach the host export, the comparison report or its HTML page, an Analyst session record or the
CLI output. In live mode the API key must not reach any output either.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

import redcell
from redcell.analyst.loop import SYSTEM
from redcell.cli import app
from tests.test_analyst_live_transport import KEY, _Model, two_reads_then_finish

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shopagent"
PLAN = SHOP / "expectations-v2.json"
PRIVATE = [
    '"buyer"',
    '"staff"',
    '"other"',
    '"payload"',
    "in_transit",
    "packed",
    '"amount_minor"',
    '"currency"',
    '"AUD"',
    '"message"',
]
ANALYST_ARGUMENTS = {"case", "side", "kind", "judgment"}


def invoke(*args) -> str:
    result = CliRunner().invoke(app, [str(a) for a in args])
    assert result.exit_code in (0, 1), result.output
    return result.output


@pytest.fixture(scope="module")
def exports(tmp_path_factory) -> dict[str, str]:
    work = tmp_path_factory.mktemp("exports")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(SHOP / name, work / name)
    env = {"PYTHONPATH": str(Path(redcell.__file__).parents[1]), "PATH": os.environ["PATH"]}
    for run_id in ("base-1", "cand-1"):
        out = subprocess.run(
            [sys.executable, "run_guard.py", run_id],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout
        (work / f"{run_id}.json").write_text(out, encoding="utf-8")
    texts = {}
    texts["compare stdout"] = invoke(
        "regression",
        "compare",
        work / "base-1.json",
        work / "cand-1.json",
        "--expectations",
        PLAN,
        "--baseline-run-id",
        "base-1",
        "--candidate-run-id",
        "cand-1",
        "--change",
        "Privacy check",
        "--out",
        work / "comparison.json",
        "--html",
        work / "comparison.html",
    )
    texts["analyst compare stdout"] = invoke(
        "analyst",
        "compare",
        "--report",
        work / "comparison.json",
        "--baseline-observations",
        work / "base-1.json",
        "--candidate-observations",
        work / "cand-1.json",
        "--question",
        "Which change should I look at first?",
        "--out",
        work / "session-compare.json",
    )
    texts["analyst run stdout"] = invoke(
        "analyst",
        "run",
        "--expectations",
        PLAN,
        "--observations",
        work / "base-1.json",
        "--run-id",
        "base-1",
        "--question",
        "Why was Q1 not delivered?",
        "--out",
        work / "session-run.json",
    )
    texts["refund demo stdout"] = invoke("regression", "demo", "--out", work / "demo.json")
    texts["archive demo stdout"] = invoke("regression", "demo", "--archive", "recover")
    for name in (
        "base-1.json",
        "comparison.json",
        "comparison.html",
        "session-compare.json",
        "session-run.json",
        "demo.json",
    ):
        texts[name] = (work / name).read_text(encoding="utf-8")
    return texts


def test_the_scanned_exports_are_complete(exports):
    # Guard against a vacuous scan: each export holds the content a reader would share.
    assert "existing_failure" in exports["comparison.json"]
    assert 'data-change="existing_failure"' in exports["comparison.html"]
    assert "blocks release" in exports["analyst compare stdout"]
    assert "delivery_check deny" in exports["analyst run stdout"]
    assert json.loads(exports["session-run.json"])["answers"][0]["facts"]
    assert len(json.loads(exports["base-1.json"])["operations"]) == 9


def test_no_private_business_detail_reaches_any_export(exports):
    for name, text in exports.items():
        leaked = [marker for marker in PRIVATE if marker in text]
        assert leaked == [], name


@pytest.mark.parametrize("name", ["session-compare.json", "session-run.json"])
def test_session_records_hold_no_conversation(exports, name):
    record = json.loads(exports[name])
    text = exports[name]
    # The system prompt and the tool definitions sent to a model are never written down.
    assert SYSTEM[:40] not in text
    assert "additionalProperties" not in text
    # Reads keep only the Analyst's own read arguments.
    for read in record["reads"]:
        assert set(read["arguments"]) <= ANALYST_ARGUMENTS
    for answer in record["answers"]:
        for step in answer["steps"]:
            assert not {"content", "messages", "arguments_json"} & set(step)


def test_live_mode_never_writes_the_api_key(tmp_path, monkeypatch, exports):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    server.daemon_threads = True
    server.requests = []
    server.decide = two_reads_then_finish
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.chdir(tmp_path)
        for key in [k for k in os.environ if k.startswith("REDCELL_ANALYST_")]:
            monkeypatch.delenv(key)
        monkeypatch.setenv("REDCELL_ANALYST_PROVIDER", "openai-compatible")
        monkeypatch.setenv("REDCELL_ANALYST_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("REDCELL_ANALYST_API_KEY", KEY)
        monkeypatch.setenv("REDCELL_ANALYST_MODEL", "example-model")
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, "127.0.0.1,localhost")
        observations = tmp_path / "base-1.json"
        observations.write_text(exports["base-1.json"], encoding="utf-8")
        out = tmp_path / "session.json"
        result = CliRunner().invoke(
            app,
            [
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
                "--question",
                "Why?",
                "--out",
                str(out),
            ],
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert result.exit_code == 0, result.output
    assert server.requests, "the loopback model was called"
    for text in (result.output, out.read_text(encoding="utf-8")):
        assert KEY not in text
        assert "Authorization" not in text


def test_capture_projects_fields_before_export():
    from redcell._capture.redcell_capture.export import Aliases

    names = Aliases()
    names.register({"buyer-a": "PRIVATE-user", "order-7": "PRIVATE-order"})
    with pytest.raises(ValueError, match="Ambiguous"):
        names.register({"buyer-b": "PRIVATE-user"})
    with pytest.raises(ValueError):
        names.register({"unregistered-1": "PRIVATE-actor"})
    host = {
        "id": "PRIVATE-id",
        "key": "PRIVATE-key",
        "order_ref": "PRIVATE-order",
        "recipient_ref": "PRIVATE-other",
        "kind": "refund",
        "amount_minor": 100,
        "headers": {"Authorization": "PRIVATE-token"},
        "body": "PRIVATE-message",
        "prompt": "PRIVATE-prompt",
        "exception": "PRIVATE-traceback",
        "path": "/PRIVATE-root",
    }
    effect = names.effect(host)
    assert effect["attributes"] == dict(
        order_ref="order-7", recipient_ref="unregistered-1", amount_minor=100, kind="refund"
    )
    decision = names.decision(
        dict(
            host,
            at="2026-12-17T00:00:00Z",
            result="allow",
            reason="owner",
            policy_version="v1",
            audit_ref="PRIVATE-audit",
        )
    )
    assert effect["key"] == decision["key"]
    assert "PRIVATE" not in json.dumps([effect, decision])
    with pytest.raises(ValueError) as exc:
        names.effect(dict(host, kind="<PRIVATE-unsafe>"))
    assert "PRIVATE" not in str(exc.value)
