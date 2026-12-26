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


OLD = """dict(at=now(), result={!r}, reason="owner", policy="p1", audit={!r},
                      action="jobs.create", {})"""
ORDER, KEY, OTHER_KEY = 'order="PRIVATE-order"', 'key="PRIVATE-key"', 'key="PRIVATE-old"'


@pytest.mark.parametrize(
    "records,check,expected",
    [
        ([("deny", KEY)], "full", 1),
        ([("deny", KEY)], "effects", 4),
        ([("allow", ORDER), ("deny", KEY)], "full", 3),
        ([("allow", KEY)], "full", 0),
        ([("allow", ORDER), ("deny", OTHER_KEY)], "full", 0),
        ([("deny", OTHER_KEY)], "effects", 0),
        ([("allow", ORDER), ("deny", "")], "full", 3),
        ([("deny", "")], "effects", 4),
    ],
)
def test_p53_old_decision_without_a_resource(tmp_path, monkeypatch, records, check, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal", check)
    rows = [OLD.format(result, f"PRIVATE-{i}", link) for i, (result, link) in enumerate(records)]
    change(HOST, "events=[]", f"events=[{', '.join(rows)}]")
    output = run(expected)
    if expected == 1:
        assert "policy_failure" in output


@pytest.mark.parametrize("check,expected", [("full", 3), ("effects", 4)])
def test_p53_old_key_cannot_be_ruled_out_when_the_call_has_none(
    tmp_path, monkeypatch, check, expected
):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal", check)
    rows = [OLD.format("allow", "PRIVATE-0", ORDER), OLD.format("deny", "PRIVATE-1", OTHER_KEY)]
    if check == "effects":
        rows = rows[1:]
    change(HOST, "events=[]", f"events=[{', '.join(rows)}]")
    change(HOST, "key=lambda value:value", "key=None")
    change(HOST, "key=ref,", "order=resource,")
    output = run(expected)
    if check == "full":
        assert "unlinked" in output


@pytest.mark.parametrize("prior,expected", [("refund", 3), ("charge", 0), (None, 0)])
def test_p53_old_posting_without_a_resource(tmp_path, monkeypatch, prior, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal")
    change(HOST, "events=[]", f"events=[{OLD.format('allow', 'PRIVATE-0', ORDER)}]")
    if prior:
        change(HOST, "rows=[]", f'rows=[dict(id="PRIVATE-old",key="PRIVATE-old",kind={prior!r})]')
        change(HOST, 'len(ledger()["rows"])==', 'len(ledger()["rows"])-1==')
    assert ("approval_may_be_used" in run(expected)) == bool(expected)


@pytest.mark.parametrize("value,expected", [("user", 0), ('"buyer-a"', 3), ('"acct9"', 1)])
def test_p53_value_cannot_pose_as_a_scenario_name(tmp_path, monkeypatch, value, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    change(CONFIG, 'fixture="ledger"', 'fixture="ledger"\nfields=["payout_to"]')
    change(PLAN, '"kind": "refund"', '"kind": "refund", "payout_to": "buyer-a"')
    change(HOST, 'kind="refund"', f'kind="refund",payout_to={value}')
    change(HOST, "def post(ref,resource):", "def post(ref,resource,user=user):")
    assert ("ledger_field_invalid.payout_to" in run(expected)) == (expected == 3)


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


@pytest.mark.parametrize("quantity,code", [(7, 1), (8, 0), (9, 1)])
def test_numeric_ledger_field_explains_alias_collision(tmp_path, monkeypatch, quantity, code):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    change(HOST, 'order="PRIVATE-order"', "order=7")
    change(CONFIG, 'fixture="ledger"', 'fixture="ledger"\nfields=["quantity"]')
    expected = 7 if quantity == 7 else 8
    change(PLAN, '"kind": "refund"', f'"kind": "refund", "quantity":{expected}')
    change(HOST, 'kind="refund"', f'kind="refund",quantity={quantity}')
    output = run(code)
    for text in (output, next(Path(".redcell/runs").rglob("report.html")).read_text()):
        assert ("ledger.quantity" in text and "数字" in text and "业务名称" in text) == (
            quantity == 7
        )
