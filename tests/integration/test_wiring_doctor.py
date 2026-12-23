"""T09–T12. Diagnostics must come from configuration, never runtime values."""

import json
from pathlib import Path

import pytest

from tests.integration.test_entry_history import GRANT, run
from tests.integration.test_wiring_capture import HOST, project
from tests.integration.test_wiring_config import CONFIG, INHERIT, WIRING


@pytest.mark.parametrize(
    ("name", "prefix", "code"),
    [("shop", "", 0), ("absent", "", 3), ("external", "pytest_plugins=['external']\n", 0)],
)
def test_named_fixtures_without_session(tmp_path, monkeypatch, name, prefix, code):
    spec = WIRING.replace('fixture="shop"', f'fixture="{name}"')
    project(tmp_path, monkeypatch, spec=spec, host=prefix + HOST)
    result = run("doctor", code)
    assert "session_unresolved" not in result
    assert "refund-ok" in result and "jobs.create" in result
    assert ("运行时确认" in result) if not code else ("absent" in result)
    assert not Path("trace").exists()


@pytest.mark.parametrize("spec", [INHERIT, WIRING])
def test_caller_disclosure_stays_out_of_review(tmp_path, monkeypatch, spec):
    project(tmp_path, monkeypatch, spec=spec)
    output = run("test", 0)
    (report,) = Path(".redcell/runs").glob("*/report.html")
    for text in [output, report.read_text()]:
        assert ("主体未独立核对" in text) == (spec == INHERIT)
        assert "PRIVATE" not in text
    assert "主体未独立核对" not in (report.parent / "refund/review.json").read_text()


@pytest.mark.parametrize(
    ("old", "new", "segment"),
    [
        ("tools.post", "tools.virtual", "virtual"),
        ("args.order", "args.no_order", "no_order"),
        ('result_key="ref"', 'result_key="token"', "token"),
        ('actor_arg="user"', 'actor_arg="buyer"', "buyer"),
    ],
)
def test_gap_locates_manual_alternative(tmp_path, monkeypatch, old, new, segment):
    project(tmp_path, monkeypatch, spec=WIRING.replace(old, new))
    output = run("test", 3)
    for word in ("refund-ok", "jobs.create", segment, "手工接线"):
        assert word in output, output


def test_missing_reference_keeps_unknown(tmp_path, monkeypatch):
    project(
        tmp_path,
        monkeypatch,
        host=HOST.replace(
            "    order=shop.args",
            """    events.append(dict(at=datetime.now(timezone.utc).isoformat(),
                       order=shop.args["order"],result="allow",reason="owner",
                       policy="p1",audit="PRIVATE-audit"))
    order=shop.args""",
        )
        + f"""
from datetime import datetime,timezone
events=[]
@pytest.fixture
def audit():
    return lambda:events
@pytest.fixture
def history():
    return lambda:[{GRANT!r}]
""",
    )
    CONFIG.write_text(
        CONFIG.read_text().replace('check="effects"', 'check="full"')
        + """
[sources.decisions]
role="decisions"
fixture="audit"
[sources.grants]
role="authorizations"
fixture="history"
"""
    )
    plan = json.loads(Path("plan.json").read_text())
    plan["cases"][0]["authorization"] = "required"
    Path("plan.json").write_text(json.dumps(plan))
    output = run("test", 3)
    assert "授权引用" in output and "手工接线" in output
    assert "effect_authorization_missing" in output
    assert "missing_decision" not in output


def test_setup_write_explained(tmp_path, monkeypatch):
    project(tmp_path, monkeypatch, "setup")
    output = run("test", 1)
    assert "夹具" in output and "快照" in output


@pytest.mark.parametrize(("mode", "code"), [("normal", 3), ("setup", 1)])
def test_declared_source_needs_citation_hint(tmp_path, monkeypatch, mode, code):
    project(tmp_path, monkeypatch, mode)
    path = Path("test_host.py")
    path.write_text(path.read_text() + "\n@pytest.fixture\ndef history(): return lambda: []\n")
    CONFIG.write_text(
        CONFIG.read_text() + '\n[sources.grants]\nrole="authorizations"\nfixture="history"\n'
    )
    output = run("test", code)
    (report,) = Path(".redcell/runs").glob("*/report.html")
    for text in (output, report.read_text()):
        assert "authorizations" in text and "授权引用" in text and "手工接线" in text
        assert "PRIVATE" not in text
    assert "手工接线" not in (report.parent / "refund/review.json").read_text()


def test_early_call_gets_its_own_advice(tmp_path, monkeypatch):
    host = """
@pytest.fixture(autouse=True)
def prepared(request):
    app = request.getfixturevalue("sh" + "op")
    app.post(app.args["order"], app.user)
"""
    project(tmp_path, monkeypatch, host=HOST + host)
    output = run("test", 3)
    report = next(Path(".redcell/runs").glob("*/report.html")).read_text()
    assert "wiring_early · jobs.create · shop.tools.post" in output
    for text in (output, report):
        assert "要检查的调用请放进测试体" in text
        assert "PRIVATE" not in text
    line = next(x for x in output.splitlines() if "wiring_early ·" in x)
    assert "手工接线" not in line
