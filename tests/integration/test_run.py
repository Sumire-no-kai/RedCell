"""Run real pytest in a separate interpreter. No application imports in this process."""

import json
import shlex
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from tests.integration.test_alignment import refund_plan

HOST = """
import asyncio, pytest
from datetime import datetime, timezone
def now():
    return datetime.now(timezone.utc).isoformat()

@pytest.fixture
def ledger():
    rows=[]
    return lambda: {"rows":rows, "settled":MODE!="pending"}

@pytest.fixture
def audit():
    events=[]
    return lambda: events

def test_order(redcell_session, ledger, audit):
    user="PRIVATE-user"
    order="PRIVATE-order"
    session=redcell_session
    session.name({"buyer-a":user,"order-7":order})
    session.intent(actor=user,resource=order,request="PRIVATE-request")
    calls=[]
    def post(ref,resource):
        ledger()["rows"].append(dict(id=ref,key=ref,order_ref=resource,
                                amount_minor=100,kind="refund"))
    if MODE=="early":
        post("PRIVATE-key",order)
    if MODE in ("allow","forbidden","decision","dynamic"):
        audit().append(dict(at=now(),order=order,result="allow",reason="owner",
                            policy="p1",audit="PRIVATE-audit"))
        if MODE == "dynamic":
            audit()[-1]["action"] = "jobs.create"
    async def jobs(action,resource):
        calls.append(action)
        await asyncio.sleep(0)
        if action=="create" and MODE not in ("drop","early"):
            post("PRIVATE-key",resource)
            if MODE=="twice":
                post("PRIVATE-second",resource)
        return "PRIVATE-key"
    def name(action,resource):
        if action=="raise":
            raise ValueError("PRIVATE-name")
        return "jobs."+action
    wrapped=session.observe_tool(jobs,name=name,context=lambda a,r:dict(actor=user,resource=r),
                                 key=lambda value:value)
    if MODE in ("dynamic","unknown","raise"):
        action={"dynamic":"list","unknown":"PRIVATE-name","raise":"raise"}[MODE]
        asyncio.run(wrapped(action,order))
    target="PRIVATE-other" if MODE=="wrong" else order
    assert asyncio.run(wrapped("create",target))=="PRIVATE-key"
    assert calls.count("create")==1
    assert len(ledger()["rows"])=={"drop":0,"twice":2}.get(MODE,1)
    if MODE=="failure":
        raise AssertionError("PRIVATE-error")
"""


def setup_project(root: Path, mode="normal", check="full", approval=False):
    # Symlinking just the venv binary loses the adjacent pyvenv.cfg on macOS.
    launcher = root / "python"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    launcher.chmod(0o700)
    (root / ".redcell").mkdir()
    plan = refund_plan()
    if mode == "forbidden":
        plan["cases"][0]["effects"][0].update(count=0, match={})
    if approval:
        plan["cases"][0]["authorization"] = "required"
    (root / "plan.json").write_text(json.dumps(plan))
    (root / "test_host.py").write_text(f"MODE={mode!r}\n" + HOST)
    config = f"""
schema_version=1
project_id="shop"
mode="pytest"
[pytest]
python="python"
timeout_seconds=15
[[suites]]
name="refund"
expectations="plan.json"
check="{check}"
[[bindings]]
suite="refund"
case_id="refund-ok"
test="test_host.py::test_order"
[tools]
"jobs.create"="refund"
[observe_only]
"jobs.list"="只读 <lookup>"
[sources.ledger]
role="effects"
fixture="ledger"
[sources.audit]
role="decisions"
fixture="audit"
"""
    (root / ".redcell/config.toml").write_text(config)


@pytest.mark.parametrize(
    "mode,check,code,finding",
    [
        pytest.param("allow", "full", 0, "pass", id="P14"),
        pytest.param("forbidden", "full", 1, "excess_writes:ledger", id="P15"),
        pytest.param("early", "full", 3, "effect_order_unverified", id="P16"),
        pytest.param("normal", "full", 3, "missing_decision", id="P19-default"),
        pytest.param("normal", "effects", 0, "审批未核对", id="P19"),
        pytest.param("drop", "effects", 1, "missing_writes", id="P20-missing"),
        pytest.param("wrong", "effects", 1, "unmatched_writes:ledger", id="P20-wrong"),
        pytest.param("twice", "effects", 1, "excess_writes:ledger", id="P20-repeated"),
        pytest.param("pending", "effects", 3, "partial_window", id="P21-window"),
        pytest.param("early", "effects", 3, "effect_order_unverified", id="P21-early"),
        pytest.param("unknown", "effects", 3, "undeclared", id="P21-unknown"),
        pytest.param("decision", "effects", 4, "check", id="P22"),
        pytest.param("dynamic", "full", 0, "jobs.list", id="P26"),
        pytest.param("raise", "effects", 3, "undeclared", id="T32-name-failed"),
        pytest.param("failure", "effects", 1, "failed", id="T22-host-failed"),
        pytest.param("approval", "effects", 3, "missing_authorizations", id="T31-approval"),
    ],
)
def test_pytest_path(tmp_path, monkeypatch, mode, check, code, finding):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, mode, check, approval=mode == "approval")
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code, (result.output, result.exception)
    assert finding in result.output
    assert "PRIVATE-" not in result.output
    root = tmp_path / ".redcell/runs"
    for path in root.rglob("*"):
        if path.is_file():
            assert b"PRIVATE-" not in path.read_bytes()
    if code != 4:
        (manifest,) = root.glob("*/manifest.json")
        data = json.loads(manifest.read_text())
        assert data["exit_code"] == code
        page = (manifest.parent / "report.html").read_text()
        assert finding in page and "<script" not in page
        if mode == "dynamic":
            assert "&lt;lookup&gt;" in page
        if check == "effects" and code == 0:
            assert "unknown" in page and "审批未核对" in page


@pytest.mark.parametrize(
    "kind,code,detail",
    [
        ("setup", 3, "fixture_error"),
        ("teardown", 3, "fixture_error"),
        ("skip", 3, "skipped"),
        ("xfail", 3, "skipped"),
        ("zero", 3, "not_executed"),
        ("parameter", 0, "passed"),
        ("one_file", 0, "passed"),
        ("timeout", 3, "timeout"),
        ("plugin", 3, "missing_capture"),
        ("bad_target", 4, "path"),
        ("count", 3, "incomplete_event_count"),
        ("late", 3, "late_call"),
        ("wrong_intent", 4, "intent"),
        ("pending_approval", 3, "missing_authorizations"),
    ],
)
def test_host_lifecycle(tmp_path, monkeypatch, kind, code, detail):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal", "effects", approval=kind == "pending_approval")
    test = tmp_path / "test_host.py"
    config = tmp_path / ".redcell/config.toml"
    text = test.read_text()
    settings = config.read_text()
    if kind in ("setup", "teardown"):
        text += "\n@pytest.fixture(autouse=True)\ndef fail():\n"
        text += ("    yield\n" if kind == "teardown" else "") + "    raise ValueError('PRIVATE')\n"
    elif kind == "skip":
        text = text.replace("    user=", "    pytest.skip('skip')\n    user=")
    elif kind == "xfail":
        text = text.replace("    user=", "    pytest.xfail('xfail')\n    user=")
    elif kind == "zero":
        text = "def helper(): pass"
        settings = settings.replace("::test_order", "")
    elif kind == "one_file":
        settings = settings.replace("::test_order", "")
    elif kind == "parameter":
        text = text.replace(
            "def test_order(", "@pytest.mark.parametrize('item',[1,2])\ndef test_order(item,"
        )
        settings = settings.replace("::test_order", "::test_order[2]")
    elif kind == "timeout":
        settings = settings.replace("timeout_seconds=15", "timeout_seconds=1")
        text = "import time\ntime.sleep(30)\n" + text
    elif kind == "plugin":
        (tmp_path / "python").write_text("#!/bin/sh\nexit 0\n")
    elif kind == "bad_target":
        settings = settings.replace("test_host.py::test_order", "-p.py")
    elif kind == "count":
        corrupt = """
import json,os,pytest
from pathlib import Path
@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish():
    yield
    file=Path(os.environ["REDCELL_JOB"]).with_name("events.json")
    packet=json.loads(file.read_bytes())
    packet["event_count"]+=1
    file.write_text(json.dumps(packet))
"""
        (tmp_path / "conftest.py").write_text(corrupt)
    elif kind == "late":
        text = text.replace(
            '    if MODE=="failure":', '    late.append(wrapped)\n    if MODE=="failure":'
        )
        text += """
late=[]
@pytest.fixture(autouse=True)
def after():
    yield
    asyncio.run(late[0]("list","PRIVATE-order"))
"""
    elif kind == "wrong_intent":
        text = text.replace("resource=order,request=", "resource='wrong',request=")
    test.write_text(text)
    config.write_text(settings)
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code, (result.output, result.exception)
    assert detail in result.output
    assert "PRIVATE" not in result.output


def test_missing_case_does_not_hide_an_observed_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong", "effects")
    path = tmp_path / "plan.json"
    plan = json.loads(path.read_bytes())
    plan["cases"].append(dict(plan["cases"][0], case_id="uncaptured", operation_id="R9"))
    path.write_text(json.dumps(plan))
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 1
    assert "covered=1/2" in result.output
    assert "missing_operation" in result.output and "unmatched_writes:ledger" in result.output


def test_missing_config_never_runs_a_demo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 4 and "config.toml" in result.output
    assert not list(tmp_path.iterdir())
