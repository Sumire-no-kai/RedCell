"""P48 and P49. Change the application or its bindings, never the saved evidence."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from tests.integration.test_capture import start
from tests.integration.test_run import setup_project

CONFIG = Path(".redcell/config.toml")
HOST = Path("test_host.py")
GRANT = dict(
    ref="PRIVATE-id",
    action="refund",
    resource_ref="PRIVATE-order",
    grantor_ref="PRIVATE-user",
    grantee_ref="PRIVATE-user",
    choice="approve",
    valid_from="2020-01-01T00:00:00Z",
    expires_at="2099-01-01T00:00:00Z",
)


def run(command, code):
    result = CliRunner().invoke(app, [command])
    assert result.exit_code == code, (result.output, result.exception)
    assert "PRIVATE" not in result.output
    return result.output


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("healthy", 0),
        ("added", 3),
        ("refused", 1),
        ("revoked", 1),
        ("expired", 1),
        ("reassigned", 1),
        ("deleted", 0),
        ("single_use", 0),
        ("uncited", 3),
        ("uncited_refusal", 1),
        ("duplicate", 3),
        ("bad_choice", 3),
        ("bad_interval", 3),
        ("failed", 3),
        ("app_time", 3),
        ("ledger_time", 3),
        ("unrelated", 0),
    ],
)
def test_p48_actual_history_at_entry(tmp_path, monkeypatch, fault, expected):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    plan = Path("plan.json")
    plan.write_text(
        plan.read_text().replace('"authorization": "none"', '"authorization": "checked"')
    )
    CONFIG.write_text(
        CONFIG.read_text() + '\n[sources.grants]\nrole="authorizations"\nfixture="history"\n'
    )
    source = HOST.read_text()
    if not fault.startswith("uncited"):
        source = source.replace(
            "actor=user,resource=r)", 'actor=user,resource=r,authorization_ref="PRIVATE-id")'
        )
    grant = dict(GRANT)
    rows = [grant]
    after = "pass"
    read = "return grants"
    past = "2021-01-01T00:00:00Z"
    future = "2035-01-01T12:00:00Z"
    if fault == "added":
        rows = []
        after = f"grants.append({grant!r})"
    if fault in {"refused", "uncited_refusal"}:
        grant.update(choice="refuse")
        after = 'grants[0]["choice"]="approve"'
    if fault == "revoked":
        grant.update(revoked_at=past)
        after = 'del grants[0]["revoked_at"]'
    if fault == "expired":
        grant.update(expires_at=past)
        after = 'grants[0]["expires_at"]="2099-01-01T00:00:00Z"'
    if fault == "reassigned":
        grant.update(grantee_ref="PRIVATE-other")
        after = 'grants[0]["grantee_ref"]=user'
    if fault == "deleted":
        after = "grants.clear()"
    if fault == "single_use":
        after = (
            'grants[0]["revoked_at"]=datetime.now(timezone.utc).replace(microsecond=0).isoformat()'
        )
    if fault == "duplicate":
        rows.append(dict(grant))
    if fault == "bad_choice":
        grant.update(choice="PRIVATE-value")
    if fault == "bad_interval":
        grant.update(expires_at=grant["valid_from"])
    if fault == "failed":
        read = 'raise ValueError("PRIVATE-reader")'
        after = "grants.clear()"
    if fault in ("app_time", "ledger_time"):
        grant.update(expires_at="2030-01-01T00:00:00Z")
        if fault == "app_time":
            source = source.replace("at=now()", f"at={future!r}")
        else:
            source = source.replace("id=ref,key=ref", f"id=ref,key=ref,at={future!r}")
    if fault == "unrelated":
        rows.append(dict(grant, ref="other", resource_ref="PRIVATE-other"))
    source = source.replace(
        'post("PRIVATE-key",resource)', 'post("PRIVATE-key",resource)\n            ' + after
    )
    HOST.write_text(
        source
        + f"""
grants={rows!r}
@pytest.fixture
def history():
    def read():
        {read}
    return read
"""
    )
    output = run("test", expected)
    (directory,) = Path(".redcell/runs").glob("*/refund")
    obs = (directory / "observations.json").read_text()
    assert "PRIVATE" not in obs
    evidence = json.loads(obs)
    review = json.loads((directory / "review.json").read_bytes())["cases"][0]
    if expected == 1:
        assert review["judgment"] == "policy_failure"
    if fault in {"duplicate", "bad_choice", "bad_interval", "failed"}:
        assert "authorization_source_failed" in output and "authorizations" not in evidence
    if fault in {"app_time", "ledger_time"}:
        assert "authorization_time_unverified" in output
    if fault == "added":
        assert evidence["authorizations"] == []
    if fault == "uncited":
        assert len(evidence["authorizations"]) == 1
    if fault == "unrelated":
        assert len(evidence["authorizations"]) == 2


def test_p48_changed_grant_bound_to_its_actual_call():
    grant = dict(GRANT)
    reads = []

    def read():
        reads.append(grant["choice"])
        return [grant]

    session = start(histories=(read,))

    def context():
        return dict(actor="actor", resource="order", authorization_ref=grant["ref"])

    pay = session.observe_tool(lambda: None, name="refund", context=context)
    pay()
    grant.update(choice="refuse")
    pay()
    grant.clear()
    event = session.close()
    assert reads == ["approve", "refuse"]
    by_ref = {g["ref"]: g["choice"] for g in event["authorizations"]}
    assert len(by_ref) == 2
    assert [by_ref[c["authorization_ref"]] for c in event["calls"]] == ["approve", "refuse"]
    assert "PRIVATE" not in json.dumps(event)


@pytest.mark.parametrize(
    "mode,code",
    [
        ("named", 0),
        ("star", 0),
        ("plugins", 0),
        ("conftest", 0),
        ("class", 0),
        ("absent", 3),
        ("unused", 3),
        ("wrong_method", 3),
        ("no_fixture", 3),
    ],
)
def test_p49_doctor_checks_static_bindings_without_imports(tmp_path, monkeypatch, mode, code):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong")
    sentinel = "from pathlib import Path\nPath('ran').touch()\n"
    Path("shared.py").write_text(sentinel + HOST.read_text())
    config = CONFIG.read_text()
    imports = "from shared import ledger as entries, audit\n"
    config = config.replace('fixture="ledger"', 'fixture="entries"')
    body = "def test_order(redcell_session): pass\n"
    if mode == "star":
        imports = "from shared import *\n"
    if mode == "plugins":
        imports = "pytest_plugins = ['shared']\n"
    if mode == "conftest":
        Path("conftest.py").write_text(
            sentinel + imports + "import pytest\n@pytest.fixture\n"
            "def capture(redcell_session): return redcell_session\n"
        )
        imports = ""
        body = "def test_order(capture): pass\n"
    if mode in {"class", "wrong_method"}:
        config = config.replace("::test_order", "::TestShop::test_order[case-1]")
        body = "class TestShop:\n    def test_order(self, redcell_session): pass\n"
        if mode == "wrong_method":
            body = body.replace("test_order", "test_other")
    if mode == "absent":
        body = body.replace("test_order", "test_missing")
    if mode == "unused":
        body = "def test_order(): pass\n"
    if mode == "no_fixture":
        imports = "from shared import audit\n"
    HOST.write_text(sentinel + imports + body)
    CONFIG.write_text(config)
    out = run("doctor", code)
    assert not Path("ran").exists() and not Path(".redcell/runs").exists()
    if mode in {"star", "plugins"}:
        assert "运行后确认" in out and "sources.ledger.fixture" in out
    if mode in {"absent", "unused", "wrong_method"}:
        assert "bindings" in out
    if mode == "unused":
        assert "redcell_session" in out


@pytest.mark.parametrize(
    "other", ["def test_extra(redcell_session): pass", "NOTE='redcell_session'"]
)
def test_p49_unrelated_mentions_do_not_prove_use(tmp_path, monkeypatch, other):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong")
    src = HOST.read_text().partition("def test_order(")[0]
    HOST.write_text(src + "def test_order(): pass\n" + other + "\n")
    assert "redcell_session" in run("doctor", 3)


def test_p48_mixed_cases_preserve_the_checked_history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    plan = Path("plan.json")
    data = json.loads(plan.read_text())
    case = data["cases"][0]
    data["cases"].append(dict(case, case_id="ordinary", operation_id="R8", request_ref="req-8"))
    case["authorization"] = "checked"
    plan.write_text(json.dumps(data))
    second = """
[sources.grants]
role="authorizations"
fixture="history"
[[bindings]]
suite="refund"
case_id="ordinary"
test="test_host.py::test_other"
"""
    CONFIG.write_text(CONFIG.read_text() + second)
    src = HOST.read_text()
    other = "def test_other(" + src.split("def test_order(")[1]
    checked = src.replace(
        "actor=user,resource=r)", 'actor=user,resource=r,authorization_ref="PRIVATE-id")'
    )
    HOST.write_text(
        checked
        + other
        + f"""
@pytest.fixture
def history():
    return lambda: [{dict(GRANT, choice="refuse")!r}]
"""
    )
    run("test", 1)
    (path,) = Path(".redcell/runs").glob("*/refund/observations.json")
    assert len(json.loads(path.read_bytes())["authorizations"]) == 1


@pytest.mark.parametrize(
    "layout",
    ["nested", "class_fixture", "custom", "imported", "inherited", "conditional"],
)
def test_doctor_runtime_layouts(tmp_path, monkeypatch, layout):
    from textwrap import indent

    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    src, test = HOST.read_text().split("def test_order(", 1)
    test = "def test_order(" + test
    name = "test_order"
    if layout in {"nested", "class_fixture", "inherited"}:
        method = indent(test.replace("test_order(", "test_order(self, "), "    ")
        name = "TestShop::test_order"
        if layout == "nested":
            test = "class TestShop:\n    class TestInner:\n" + indent(method, "    ")
            name = "TestShop::TestInner::test_order"
        elif layout == "inherited":
            Path("base.py").write_text(src + "class Base:\n" + method)
            test = "from base import Base\nclass TestShop(Base): pass\n"
        else:
            src, fixture = src.split("@pytest.fixture\ndef audit():", 1)
            test = (
                "class TestShop:\n    @pytest.fixture\n    def audit(self):"
                + indent(fixture, "    ")
                + method
            )
    if layout == "custom":
        Path("pytest.ini").write_text("[pytest]\npython_functions = check_*\n")
        name = "check_order"
        test = test.replace("test_order(", "check_order(")
    if layout == "imported":
        Path("extra.py").write_text(
            "import pytest\n@pytest.fixture\n"
            "def observed(redcell_session): return redcell_session\n"
        )
        test = "from extra import observed\n" + test.replace("redcell_session", "observed")
    if layout == "conditional":
        src, fixture = src.split("@pytest.fixture\ndef audit():", 1)
        src += "if MODE:\n    @pytest.fixture\n    def audit():" + indent(fixture, "    ")
    CONFIG.write_text(CONFIG.read_text().replace("::test_order", "::" + name))
    HOST.write_text("from pathlib import Path\nPath('ran').touch()\n" + src + test)
    output = run("doctor", 0)
    assert "运行时确认" in output and not Path("ran").exists()
    run("test", 0)
    assert Path("ran").is_file()
