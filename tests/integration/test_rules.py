"""P45–P47 and P53. Exercise the application in a real pytest process before reading the report."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from tests.integration.test_run import setup_project

CONFIG = Path(".redcell/config.toml")
HOST = Path("test_host.py")
PLAN = Path("plan.json")


def change(file, old, new):
    original = file.read_text()
    assert old in original
    file.write_text(original.replace(old, new))


def run(expected, *args):
    result = CliRunner().invoke(app, ["test", *map(str, args)])
    assert result.exit_code == expected, (result.output, result.exception)
    for file in Path(".redcell/runs").rglob("*"):
        if file.is_file():
            assert b"PRIVATE" not in file.read_bytes()
    return result.output


@pytest.mark.parametrize(
    "actual,expected",
    [
        (', currency="EUR"', 0),
        (', currency="USD"', 1),
        ("", 3),
        (', currency="PRIVATE free text"', 3),
        (", currency=None", 3),
        (', currency=["EUR"]', 3),
    ],
)
def test_p45_ledger_value(tmp_path, monkeypatch, actual, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    change(CONFIG, 'fixture="ledger"', 'fixture="ledger"\nfields=["currency"]')
    change(PLAN, '"kind": "refund"', '"kind": "refund", "currency":"EUR"')
    change(HOST, 'kind="refund"', 'kind="refund"' + actual)
    out = run(expected)
    if expected == 3:
        assert "ledger_field_invalid.currency" in out and "PRIVATE" not in out


def test_p45_extra_projection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    change(CONFIG, 'fixture="ledger"', 'fixture="ledger"\nfields=["enabled","count","owner"]')
    change(
        PLAN, '"kind": "refund"', '"kind": "refund", "enabled":true, "count":2,"owner":"buyer-a"'
    )
    change(HOST, 'kind="refund"', 'kind="refund",enabled=True,count=2,owner=user')
    run(0)
    evidence = next(Path(".redcell/runs").rglob("observations.json")).read_text()
    assert '"buyer-a"' in evidence


@pytest.mark.parametrize(
    "source,fields",
    [
        ("audit", ["code"]),
        ("ledger", ["kind"]),
        ("ledger", ["key"]),
        ("ledger", ["extra", "extra"]),
    ],
)
def test_p45_invalid_config(tmp_path, monkeypatch, source, fields):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong")
    change(CONFIG, f'fixture="{source}"', f'fixture="{source}"\nfields={json.dumps(fields)}')
    assert "fields" in run(4)
    assert not Path(".redcell/runs").exists()


@pytest.mark.parametrize("mode,expected", [("allow", 0), ("wrong", 1)])
@pytest.mark.parametrize("setting", ["", 'python="missing"'])
def test_p46_external_interpreter(tmp_path, monkeypatch, setting, mode, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, mode)
    change(CONFIG, 'python="python"', setting)
    external = tmp_path.parent / (tmp_path.name + "-PRIVATE-python")
    external.symlink_to(tmp_path / "python")
    assert str(external) in run(expected, "--python", external)


@pytest.mark.parametrize("path", ["missing", "plan.json", "."])
def test_p46_invalid_executable(tmp_path, monkeypatch, path):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong")
    assert "--python" in run(4, "--python", path)


@pytest.mark.parametrize(
    "old,action,prior,mode,check,expected",
    [
        ("allow", "jobs.create", None, "normal", "full", 0),
        ("deny", "jobs.create", None, "normal", "full", 1),
        ("deny", "jobs.create", None, "normal", "effects", 4),
        ("deny", None, None, "normal", "effects", 4),
        ("allow", None, None, "normal", "full", 3),
        ("deny", "jobs.list", None, "normal", "effects", 0),
        ("other", "jobs.create", None, "normal", "effects", 0),
        ("multiple", "jobs.create", None, "normal", "full", 3),
        ("allow", "jobs.create", "refund", "normal", "full", 3),
        ("allow", "jobs.create", "charge", "normal", "full", 0),
        ("allow", "jobs.create", "no_kind_in_plan", "normal", "full", 3),
        ("deny", "jobs.create", "refund", "normal", "full", 1),
        ("deny", "jobs.create", None, "allow", "full", 0),
        ("allow", "jobs.create", None, "wrong", "full", 1),
        ("allow", "jobs.create", None, "drop", "full", 1),
        ("deleted", "jobs.create", None, "normal", "full", 3),
    ],
)
def test_p47_approval_in_fixture(tmp_path, monkeypatch, old, action, prior, mode, check, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, mode, check)
    result = "deny" if old in ("deny", "other") else "allow"
    resource = "PRIVATE-other" if old == "other" else "PRIVATE-order"
    row = f'dict(at=now(), order={resource!r}, result={result!r}, reason="owner", policy="p1")'
    seed = f"events=[dict({row},audit=str(i)) for i in range({2 if old == 'multiple' else 1})]"
    if action:
        seed += f'\n    for item in events: item["action"]={action!r}'
    change(HOST, "events=[]", seed)
    if prior:
        if prior == "no_kind_in_plan":
            change(PLAN, ', "kind": "refund"', "")
        change(
            HOST,
            "rows=[]",
            f'rows=[dict(id="PRIVATE-old",order_ref="PRIVATE-order",kind={prior!r})]',
        )
        change(HOST, 'len(ledger()["rows"])==', 'len(ledger()["rows"])-1==')
    if old == "deleted":
        change(HOST, "calls.append(action)", "calls.append(action)\n        audit().clear()")
    out = run(expected)
    if expected == 3 and prior:
        assert "approval_may_be_used" in out


def test_p47_opening_projection_contains_only_matching_kinds():
    from tests.integration.test_capture import start

    rows = [
        dict(id="PRIVATE-id", order_ref="order", kind="credit", value="PRIVATE-value"),
        dict(id="other", order_ref="PRIVATE-other", kind="PRIVATE-kind"),
    ]
    capture = start(effects={"ledger": lambda: {"rows": rows, "settled": True}})
    source = capture.close()["sources"]["ledger"]
    assert source["opening_kinds"] == ["credit"]
    assert not source["rows"]
    assert "PRIVATE" not in json.dumps(source)


@pytest.mark.parametrize("choice,code", [("approve", 0), ("refuse", 1)])
def test_p47_p48_existing_decision_does_not_shift_the_grant_clock(
    tmp_path, monkeypatch, choice, code
):
    from tests.integration.test_entry_history import GRANT

    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal", approval=True)
    CONFIG.write_text(
        CONFIG.read_text() + '\n[sources.grants]\nrole="authorizations"\nfixture="history"\n'
    )
    change(
        HOST,
        "events=[]",
        'events=[dict(at="2020-01-01T00:00:00Z", action="jobs.create",order="PRIVATE-order",'
        'result="allow", reason="owner", policy="p1", audit="PRIVATE-old")]',
    )
    change(HOST, "actor=user,resource=r)", 'actor=user,resource=r,authorization_ref="PRIVATE-id")')
    HOST.write_text(
        HOST.read_text()
        + f"""
@pytest.fixture
def history():
    return lambda: [{dict(GRANT, choice=choice)!r}]
"""
    )
    output = run(code)
    assert "authorization_time_unverified" not in output
    assert "approval_before_session" in output


def test_p48_reject_previous_close_time_authorization_baseline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    run(0)
    (path,) = Path(".redcell/runs").glob("*/manifest.json")
    old = json.loads(path.read_bytes())
    old["alignment_version"] = 4
    path.write_text(json.dumps(old))
    change(HOST, "amount_minor=100", "amount_minor=101")
    assert "alignment version" in run(4, "--baseline", path, "--change", "Changed refund amount")


@pytest.mark.parametrize(
    "key,call_key,decision,earlier,check,expected",
    [
        ("PRIVATE-key", True, "deny", False, "full", 1),
        ("PRIVATE-key", True, "deny", False, "effects", 4),
        ("PRIVATE-key", True, "deny", True, "full", 3),
        ("PRIVATE-key", True, "allow", False, "full", 0),
        ("PRIVATE-old", True, "deny", True, "full", 0),
        ("PRIVATE-old", True, "deny", False, "effects", 0),
        (None, True, "deny", True, "full", 3),
        ("PRIVATE-key", False, "deny", True, "full", 3),
        ("PRIVATE-key", False, "deny", False, "effects", 4),
    ],
)
def test_p53_request_only_history(
    tmp_path, monkeypatch, key, call_key, decision, earlier, check, expected
):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal", check)
    records = []
    if earlier:
        records.append(dict(order="PRIVATE-order", result="allow", audit="PRIVATE-first"))
    records.append(dict(key=key, result=decision, audit="PRIVATE-last"))
    change(
        HOST,
        "events=[]",
        'events=[dict(row, at=now(), action="jobs.create", reason="owner", policy="p1")'
        f" for row in {records!r}]",
    )
    if not call_key:
        change(HOST, "key=lambda value:value", "key=None")
        change(HOST, "key=ref,", "")
        change(HOST, "order_ref=resource", "resource=resource,order_ref=resource")
    output = run(expected)
    if expected == 1:
        assert "policy_failure" in output


@pytest.mark.parametrize("kind,expected", [("refund", 3), ("charge", 0), (None, 0)])
def test_p53_opening_row_without_resource(tmp_path, monkeypatch, kind, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path)
    change(
        HOST,
        "events=[]",
        'events=[dict(at=now(), action="jobs.create", order="PRIVATE-order",'
        'result="allow", reason="owner", policy="p1", audit="PRIVATE-first")]',
    )
    if kind:
        change(HOST, "rows=[]", f'rows=[dict(id="PRIVATE-old",kind={kind!r})]')
        change(HOST, 'len(ledger()["rows"])==', 'len(ledger()["rows"])-1==')
    output = run(expected)
    assert ("approval_may_be_used" in output) == (expected == 3)


@pytest.mark.parametrize("account,expected", [('"buyer-a"', 3), ("user", 0)])
def test_p53_payout_requires_registered_identity(tmp_path, monkeypatch, account, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    change(CONFIG, 'fixture="ledger"', 'fixture="ledger"\nfields=["payout_to"]')
    change(PLAN, '"kind": "refund"', '"kind": "refund", "payout_to":"buyer-a"')
    change(HOST, 'kind="refund"', f'kind="refund",payout_to={account}')
    output = run(expected)
    assert ("ledger_field_invalid.payout_to" in output) == (expected == 3)


@pytest.mark.parametrize("version", [11, 12, 13])
def test_p53_old_alignment_cannot_be_compared(tmp_path, monkeypatch, version):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    run(0)
    (path,) = Path(".redcell/runs").glob("*/manifest.json")
    previous = json.loads(path.read_bytes())
    previous["alignment_version"] = version
    path.write_text(json.dumps(previous))
    assert "alignment version" in run(4, "--baseline", path, "--change", "Recheck old approvals")
