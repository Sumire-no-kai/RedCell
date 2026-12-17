"""Exercise entry snapshots, source coverage and diagnostics through a real host pytest."""

import json
import os
import shlex

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from tests.integration.test_run import setup_project

# Fix both rounding hazards: an approval can appear before the session or
# between intent and entry even when it was only written after the refund.
HOST = """
from datetime import UTC, datetime, timedelta
from pathlib import Path
import pytest

Path("host-started").touch()
ticks = iter(range(100))
def now():
    tick = next(ticks)
    origin = datetime(2026, 12, 1, 8, 30, 0, 501100, UTC)
    if MODE == "late" and tick < 2:
        origin -= timedelta(seconds=1)
    return origin + timedelta(microseconds=tick)

@pytest.fixture
def clock():
    return now

@pytest.fixture
def ledger():
    rows = [dict(id=1, kind="charge", amount_minor=45, note={"value": "PRIVATE-opening"})]
    return lambda: {"rows": rows, "settled": True}

@pytest.fixture
def bonus():
    rows = []
    return lambda: {"rows": rows, "settled": True}

@pytest.fixture
def approvals():
    return []

@pytest.fixture
def audit(approvals):
    reads = 0
    def read():
        nonlocal reads
        reads += 1
        if MODE == f"unavailable-{reads}":
            raise OSError("PRIVATE-storage")
        return approvals
    return read

def test_order(redcell_session, ledger, bonus, approvals):
    s = redcell_session
    s.name({"buyer-a": "PRIVATE-actor", "order-7": 7 if MODE == "numeric" else "7"})
    s.intent(actor="PRIVATE-actor", resource="7", request="PRIVATE-request")
    def context(order):
        return dict(actor="PRIVATE-actor", resource=order)
    def authorize(action):
        record = dict(at=now().isoformat(timespec=PRECISION), order="7", result="allow",
                      audit=len(approvals), policy="p", reason="owner", actor="PRIVATE-actor")
        if MODE not in ("ambiguous", "single", "unique-key", "shared-key"):
            record["action"] = action
        if MODE in ("unique-key", "shared-key", "wrong-user", "lookup-only"):
            record["key"] = "25"
        if MODE == "wrong-user":
            record["actor"] = "PRIVATE-different"
        approvals.append(record)
    rows = ledger()["rows"]
    def issue(order):
        row = dict(id=2, key="25", kind="refund", order_ref=order, amount_minor=100,
                   at=now().isoformat(timespec=PRECISION), currency="PRIVATE-money")
        rows.append(row)
        if MODE == "change":
            rows[0]["amount_minor"] += 1
        elif MODE == "nested":
            rows[0]["note"]["value"] = "PRIVATE-changed"
        elif MODE == "remove":
            rows.pop(0)
        elif MODE == "reuse":
            rows[0] = dict(row, id="1", order_ref="PRIVATE-elsewhere")
        elif MODE == "transient":
            rows.pop(1)
        elif MODE == "extra-source":
            bonus()["rows"].append(dict(row, kind="credit"))
        elif MODE in ("extra-refund", "both"):
            rows.append(dict(row, id=3, key="PRIVATE-extra", order_ref="PRIVATE-elsewhere"))
            if MODE == "both":
                rows.pop(0)
        return 25 if MODE == "numeric" else "25"

    if MODE == "transient":
        rows.append(dict(id=9, kind="charge"))
    if MODE != "single":
        lookup = s.observe_tool(lambda order: "25" if MODE == "shared-key" else "10",
                                name="jobs.list", context=context, key=str)
        if MODE in ("every", "lookup-only"):
            authorize("jobs.list")
        lookup("7")
    if CHECK == "full" and MODE not in ("late", "lookup-only"):
        authorize("jobs.create")
    refund = s.observe_tool(issue, name="jobs.create", context=context, key=lambda ref: ref)
    assert str(refund("7")) == "25"
    if MODE == "late":
        authorize("jobs.create")
    if MODE == "failure":
        print("PRIVATE-host-output")
        raise AssertionError("PRIVATE-trace")
"""


def prepare(root, mode, precision="microseconds", check="full"):
    setup_project(root, check=check)
    config = root / ".redcell/config.toml"
    config.write_text(
        config.read_text()
        + """
[clock]
fixture = "clock"
[sources.bonus]
fixture = "bonus"
role = "effects"
"""
    )
    (root / "test_host.py").write_text(
        f"MODE={mode!r}\nPRECISION={precision!r}\nCHECK={check!r}\n" + HOST
    )


def verify(root, code, *details):
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code, (result.exception, result.output)
    (page,) = (root / ".redcell/runs").glob("*/report.html")
    report = page.read_text()
    for detail in details:
        assert detail in result.output and detail in report, result.output
    assert "PRIVATE" not in result.output
    for file in page.parent.rglob("*"):
        if file.is_file():
            assert b"PRIVATE" not in file.read_bytes()
    return result.output


@pytest.mark.parametrize("precision", ["microseconds", "milliseconds", "seconds"])
@pytest.mark.parametrize(
    "mode,code,detail",
    [
        pytest.param("late", 3, "control_order_unverified", id="P27"),
        pytest.param("normal", 0, "judgment=pass", id="P33"),
        pytest.param("extra-refund", 1, "unmatched_writes:ledger", id="P34"),
    ],
)
def test_record_precision(tmp_path, monkeypatch, precision, mode, code, detail):
    monkeypatch.chdir(tmp_path)
    prepare(tmp_path, mode, precision)
    output = verify(tmp_path, code, "pytest=0", detail)
    if precision != "microseconds":
        assert "时间由快照推定" in output


@pytest.mark.parametrize(
    "mode,code,detail",
    [
        pytest.param("lookup-only", 3, "missing_decision", id="P28"),
        pytest.param("wrong-user", 3, "missing_decision", id="P29"),
        pytest.param("every", 0, "judgment=pass", id="P35-actions"),
        pytest.param("ambiguous", 3, "missing_decision", id="P35-ambiguous"),
        pytest.param("single", 0, "judgment=pass", id="P35-only"),
        pytest.param("unique-key", 0, "judgment=pass", id="P35-key"),
        pytest.param("shared-key", 3, "missing_decision", id="P35-shared-key"),
        pytest.param("numeric", 0, "judgment=pass", id="P36"),
        pytest.param("unavailable-1", 3, "decision_source_failed", id="T33-opening"),
        pytest.param("unavailable-2", 3, "control_order_unverified", id="T33-entry"),
        pytest.param("unavailable-3", 3, "decision_source_failed", id="T33-end"),
    ],
)
def test_approval_ownership(tmp_path, monkeypatch, mode, code, detail):
    monkeypatch.chdir(tmp_path)
    prepare(tmp_path, mode)
    output = verify(tmp_path, code, "pytest=0", detail)
    if mode == "unavailable-1":
        assert "judgment=pass" not in output


@pytest.mark.parametrize("check", ["effects", "full"])
@pytest.mark.parametrize(
    "mode,detail",
    [
        pytest.param("change", "ledger_record_changed", id="P30"),
        pytest.param("nested", "ledger_record_changed", id="P30-nested"),
        pytest.param("remove", "ledger_record_removed", id="P31"),
        pytest.param("reuse", "ledger_record_changed", id="P31-reused"),
        pytest.param("transient", "ledger_record_removed", id="P31-at-entry"),
        pytest.param("extra-source", "unreviewed_source", id="P32"),
        pytest.param("both", "ledger_record_removed", id="T34-policy-priority"),
    ],
)
def test_append_only_sources(tmp_path, monkeypatch, mode, detail, check):
    monkeypatch.chdir(tmp_path)
    prepare(tmp_path, mode, check=check)
    output = verify(tmp_path, 1 if mode == "both" else 3, "pytest=0", detail)
    if mode == "both":
        assert "policy_failure" in output
    if mode == "extra-source":
        assert "bonus" in output


def test_p37_invalid_match_prevents_host_import(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    prepare(tmp_path, "normal")
    path = tmp_path / "plan.json"
    plan = json.loads(path.read_text())
    plan["cases"][0]["effects"][0]["match"]["currency"] = "PRIVATE-value"
    path.write_text(json.dumps(plan))
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 4 and "currency" in result.output and "ledger" in result.output
    assert "PRIVATE" not in result.output and not (tmp_path / "host-started").exists()


def test_p37_unchecked_names_and_host_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    prepare(tmp_path, "normal")
    lib = tmp_path / "host modules"
    lib.mkdir()
    (lib / "host_support.py").write_text("READY = True")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["other", str(lib)]))
    host = tmp_path / "test_host.py"
    host.write_text("import host_support\nassert host_support.READY\n" + host.read_text())
    verify(tmp_path, 0, "currency", "未核对", "judgment=pass")


@pytest.mark.parametrize("mode", ["failure", "no-session", "no-packet", "parameter"])
def test_t35_host_command_excludes_private_parameters(tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    prepare(tmp_path, mode)
    host = tmp_path / "test_host.py"
    if mode == "no-session":
        host.write_text("def test_order(): print('PRIVATE-output')\n")
    elif mode == "no-packet":
        host.write_text("import os\nos._exit(2)\n")
    elif mode == "parameter":
        host.write_text(
            'import pytest\n@pytest.mark.parametrize("item", [1], ids=["PRIVATE-argument"])\n'
            "def test_order(item): assert False\n"
        )
    host.rename(tmp_path / "test order.py")
    config = tmp_path / ".redcell/config.toml"
    text = config.read_text().replace("test_host.py", "test order.py")
    if mode == "parameter":
        text = text.replace("::test_order", "::test_order[PRIVATE-argument]")
    config.write_text(text)
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == (1 if mode in ("failure", "parameter") else 3)
    assert "PRIVATE" not in result.output and str(tmp_path) not in result.output
    (command,) = [line for line in result.output.splitlines() if " -m pytest " in line]
    args = shlex.split(command)
    assert args[:3] == ["./python", "-m", "pytest"]
    assert args[-1] == "test order.py::test_order"
    assert config.read_text() == text
    for file in (tmp_path / ".redcell/runs").rglob("*"):
        if file.is_file():
            assert b"PRIVATE" not in file.read_bytes()
