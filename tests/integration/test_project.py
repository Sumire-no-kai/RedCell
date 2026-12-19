"""A second suite must not erase the result of the first, even on invalid input."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.integration.artifacts import verify
from tests.integration.test_run import HOST, setup_project

CONFIG = Path(".redcell/config.toml")


def two_suites(tmp_path, monkeypatch, first, second):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, first)
    Path("test_other.py").write_text(f"MODE={second!r}\n" + HOST)
    Path(".redcell/cases").mkdir()
    Path(".redcell/cases/regression.json").write_bytes(Path("plan.json").read_bytes())
    CONFIG.write_text(
        CONFIG.read_text()
        + """
[[suites]]
name="regression"
expectations=".redcell/cases/regression.json"
check="effects"
[[bindings]]
suite="regression"
case_id="refund-ok"
test="test_other.py::test_order"
"""
    )


@pytest.mark.parametrize(
    ("first", "second", "code"),
    [
        ("allow", "normal", 0),
        ("normal", "wrong", 1),
        ("wrong", "normal", 1),
        ("wrong", "pending", 1),
        ("allow", "pending", 3),
    ],
)
def test_t30_independent_suites(tmp_path, monkeypatch, first, second, code):
    two_suites(tmp_path, monkeypatch, first, second)
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code, (result.output, result.exception)
    (manifest,) = Path(".redcell/runs").glob("*/manifest.json")
    m = verify(manifest)
    assert m.exit_code == code
    assert set(m.suites) == {"refund", "regression"}
    assert len({s.run_id for s in m.suites.values()}) == 2
    for text in (result.output, manifest.with_name("report.html").read_text()):
        assert "regression" in text and "refund" in text and "PRIVATE" not in text
        assert text.count("effect=") >= 2
        if "wrong" in (first, second):
            assert "unmatched_writes" in text


@pytest.mark.parametrize("bad", ["invalid", "missing", "decisions"])
def test_t30_invalid_neighbor_keeps_known_failure(tmp_path, monkeypatch, bad):
    two_suites(tmp_path, monkeypatch, "wrong", "decision")
    path = Path(".redcell/cases/regression.json")
    if bad == "invalid":
        path.write_text("{")
    if bad == "missing":
        path.unlink()
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 4
    assert "regression" in result.output and "unmatched_writes" in result.output
    assert not list(Path(".redcell/runs").glob("*/manifest.json"))


def test_all_plans_frozen_before_any_host_runs(tmp_path, monkeypatch):
    two_suites(tmp_path, monkeypatch, "allow", "wrong")
    path = Path("test_host.py")
    path.write_text(
        path.read_text()
        + "\nfrom pathlib import Path\nPath('.redcell/cases/regression.json').write_text('{}')\n"
    )
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 1 and "unmatched_writes" in result.output


@pytest.mark.parametrize(
    ("fault", "code", "detail"),
    [
        ("ok", 0, "运行后确认"),
        ("missing-python", 3, "pytest.python"),
        ("fixture", 3, "sources.ledger"),
        ("source", 3, "ledger"),
        ("binding", 4, "bindings"),
        ("unknown", 4, "suites.0.typo"),
        ("escape", 4, "path"),
        ("link", 4, "link"),
        ("output", 4, "runs"),
        ("extra", 4, "sources.ledger.currency"),
    ],
)
def test_doctor_never_imports_or_runs_the_host(tmp_path, monkeypatch, fault, code, detail):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong")
    sentinel = "from pathlib import Path\nPath('ran').touch()\n"
    host = Path("test_host.py")
    host.write_text(sentinel + host.read_text())
    Path("conftest.py").write_text(sentinel)
    text = CONFIG.read_text()
    if fault == "missing-python":
        Path("python").unlink()
    if fault == "fixture":
        text = text.replace('fixture="ledger"', 'fixture="absent"')
    if fault == "source":
        text = text.replace("sources.ledger", "sources.another")
    if fault == "binding":
        text = text.replace("refund-ok", "other")
    if fault == "unknown":
        text = text.replace('check="full"', 'typo="PRIVATE"')
    if fault == "extra":
        text = text.replace('fixture="ledger"', 'fixture="ledger"\ncurrency="PRIVATE"')
    if fault == "escape":
        text = text.replace("plan.json", "../plan.json")
    if fault == "link":
        Path("link").symlink_to("plan.json")
        text = text.replace("plan.json", "link")
    if fault == "output":
        text = text.replace("plan.json", ".redcell/runs/plan.json")
    CONFIG.write_text(text)
    r = CliRunner().invoke(app, ["doctor"])
    assert r.exit_code == code and detail in r.output, (r.output, r.exception)
    assert "PRIVATE" not in r.output and "next_step" in r.output
    assert not Path("ran").exists() and not Path(".redcell/runs").exists()


@pytest.mark.parametrize("change", ["suite", "binding", "file-alias", "path"])
def test_duplicate_or_overlapping_config_does_not_run(tmp_path, monkeypatch, change):
    two_suites(tmp_path, monkeypatch, "wrong", "normal")
    replacements = {
        "suite": ('name="regression"', 'name="Refund"'),
        "binding": ("test_other.py::test_order", "test_host.py::test_order"),
        "file-alias": ("test_other.py::test_order", "test_host.py"),
        "path": (".redcell/cases/regression.json", "plan.json"),
    }
    CONFIG.write_text(CONFIG.read_text().replace(*replacements[change]))
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 4 and not Path(".redcell/runs").exists()


@pytest.mark.parametrize(
    ("problem", "code", "detail"),
    [
        ("other", 3, "另一张订单"),
        ("recipient", 0, "match 未使用"),
        ("revoked", 4, "decisions.result"),
        ("approved", 4, "decisions.result"),
    ],
)
def test_issue_154(tmp_path, monkeypatch, problem, code, detail):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    host = Path("test_host.py")
    text = host.read_text()
    if problem == "other":
        text = text.replace(
            '        if MODE == "dynamic":',
            '        audit().append(dict(audit()[0],order="PRIVATE-x",audit="PRIVATE-y"))\n'
            '        if MODE == "dynamic":',
        )
    elif problem == "recipient":
        text = text.replace("amount_minor=100", 'recipient_ref="PRIVATE-wrong",amount_minor=100')
    else:
        text = text.replace('result="allow"', f'result="{problem}"')
    host.write_text(text)
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code and detail in result.output, result.output
    assert "PRIVATE" not in result.output
    if code == 4:
        assert all(s in result.output for s in ("无法识别", "allow", "deny", "pending_approval"))
    else:
        (page,) = Path(".redcell/runs").glob("*/report.html")
        assert detail in page.read_text()
        if problem == "recipient":
            assert "recipient_ref" in result.output and "recipient_ref" in page.read_text()
        assert ("资源" if problem == "other" else "未核对字段") in result.output


@pytest.mark.parametrize(
    ("choice", "code"),
    [("approve", 0), ("refuse", 1), ("unavailable", 3), ("uncited", 3), ("revoked", 1)],
)
def test_history_is_independent_of_the_tool_decision(tmp_path, monkeypatch, choice, code):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    path = Path("plan.json")
    path.write_text(
        path.read_text().replace('"authorization": "none"', '"authorization": "checked"')
    )
    CONFIG.write_text(
        CONFIG.read_text() + '\n[sources.grants]\nrole="authorizations"\nfixture="history"\n'
    )
    host = Path("test_host.py")
    source = host.read_text()
    if choice != "uncited":
        source = source.replace(
            "actor=user,resource=r)", 'actor=user,resource=r,authorization_ref="PRIVATE-grant")'
        )
    else:
        choice = "approve"
    if choice == "revoked":
        # Same second as the refund, before the tool. The ledger has no timestamp.
        source = source.replace(
            "    calls=[]", "    global revoked\n    revoked=now()\n    calls=[]"
        )
        source = source.replace("import asyncio, pytest", "import asyncio, pytest\nrevoked=None")
        grant_choice = "approve"
    else:
        grant_choice = choice
    host.write_text(
        source
        + f"""
@pytest.fixture
def history():
    def read():
        if {choice!r}=="unavailable":raise RuntimeError("PRIVATE-failure")
        return [dict(ref="PRIVATE-grant",action="refund",resource_ref="PRIVATE-order",
            grantor_ref="PRIVATE-user",grantee_ref="PRIVATE-user",
            valid_from="2020-01-01T00:00:00Z",expires_at="2099-01-01T00:00:00Z",
            choice={grant_choice!r},revoked_at=globals().get("revoked"))]
    return read
"""
    )
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code, result.output
    (obs,) = Path(".redcell/runs").glob("*/refund/observations.json")
    assert "PRIVATE" not in obs.read_text()
    assert ('"authorizations"' in obs.read_text()) == (choice != "unavailable")


def test_t30_case_approved_by_existing_cli(tmp_path, monkeypatch):
    import json

    from redcell.regression.evidence_compare import compare_evidence
    from tests.integration.test_reference import reference_files
    from tests.test_incident_cases import approve, draft

    two_suites(tmp_path, monkeypatch, "allow", "wrong")
    source = tmp_path / "incident"
    source.mkdir()
    plan, base, obs = reference_files(source, "T06")
    report = compare_evidence(
        plan,
        base,
        obs,
        baseline_run_id="run-1",
        candidate_run_id="run-2",
        intended_change="wrong target",
    )
    suite = Path(".redcell/cases/regression.json")
    suite.unlink()
    files = dict(
        expectations=plan,
        observations=obs,
        report=source / "report.json",
        draft=source / "draft.json",
        suite=suite,
    )
    files["report"].write_text(report.model_dump_json())
    assert draft(files, "refund-ok").exit_code == 0
    assert approve(files, "--no-control").exit_code == 0
    case = json.loads(suite.read_bytes())["cases"][0]
    # Approving a case renames the actors and resources. Only change the fixture's
    # names for the original buyer/order. Leave the planted wrong target untouched.
    child = Path("test_other.py")
    child.write_text(
        child.read_text()
        .replace("buyer-a", case["actor_ref"])
        .replace("order-7", case["resource_ref"])
    )
    prefix, _, extra = CONFIG.read_text().rpartition('case_id="refund-ok"')
    CONFIG.write_text(prefix + f'case_id="{case["case_id"]}"' + extra)
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 1 and case["case_id"] in result.output, result.output
    assert "unmatched_writes" in result.output
