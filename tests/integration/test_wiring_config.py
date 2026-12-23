"""T05, T06 and T09. Freeze the old data, not just the current serializer."""

import json
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.integration.project import Settings, load
from redcell.regression._evidence_v3 import Expectations
from tests.integration.test_alignment import refund_plan
from tests.integration.test_run import setup_project

CONFIG = Path(".redcell/config.toml")
BASE = """
schema_version=1
project_id="shop"
mode="pytest"
[pytest]
python="python"
[[suites]]
name="refund"
expectations="plan.json"
check="effects"
[[bindings]]
suite="refund"
case_id="refund-ok"
test="test_host.py::test_order"
[tools]
"jobs.create"="refund"
[observe_only]
"jobs.list"="read only"
[sources.ledger]
role="effects"
fixture="ledger"
"""
WIRING = """
[bindings.wiring.intent]
actor = {fixture="shop", path="user", name="buyer-a"}
resource = {fixture="shop", path="args.order", name="order-7"}
request = {fixture="shop", path="request_id"}
[bindings.wiring.methods]
"jobs.create"={fixture="shop",patch="tools.post",resource_arg="order",actor_arg="user",\
result_key="ref"}
"""
INHERIT = WIRING.replace('actor_arg="user"', 'actor_from="intent"')


def test_ec1051d_digest_and_plugin_job():
    old = Settings.model_validate(tomllib.loads(BASE))
    assert old.scope_digest() == "9af5aae2b46ad4e63335f6ffac0716adeedb0ce71247a14253dd1df011e706d1"
    assert old.job(Expectations.model_validate(refund_plan()), "r") == {
        "clock": None,
        "run_id": "r",
        "tools": ["jobs.create"],
        "observe_only": ["jobs.list"],
        "bindings": [
            {"node": "node-1", "test": "test_host.py::test_order", "case_id": "refund-ok"}
        ],
        "sources": {"ledger": {"role": "effects", "fixture": "ledger", "fields": []}},
    }


def test_declared_job_is_scoped_to_one_suite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path)
    other = """
[[suites]]
name="other"
expectations="second.json"
[[bindings]]
suite="other"
case_id="refund-ok"
test="test_second.py::test_order"
"""
    scopes = []
    for spec in [
        "",
        WIRING,
        WIRING.replace("tools.post", "tools.credit"),
        WIRING.replace("args.order", "args.id"),
        WIRING.replace('arg="user"', 'arg="buyer"'),
        INHERIT,
    ]:
        CONFIG.write_text(BASE + spec + other)
        settings = load(tmp_path)
        first, second = [settings.select(s) for s in settings.suites]
        scopes.append((first.scope_digest(), second.scope_digest()))
        assert (
            "wiring" in first.job(Expectations.model_validate(refund_plan()), "r")["bindings"][0]
        ) == bool(spec)
    assert len({x for x, _ in scopes}) == len(scopes)
    assert len({y for _, y in scopes}) == 1


@pytest.mark.parametrize(
    "config",
    [
        BASE.replace('mode="pytest"', 'mode="import"') + WIRING,
        BASE.replace("::test_order", "") + WIRING,
        BASE + "[bindings.wiring]",
        BASE + WIRING.split('"jobs.create"')[0],
        BASE + WIRING.replace("resource_arg", "secret"),
        BASE + WIRING.replace("jobs.create", "unknown"),
        BASE + WIRING.replace("jobs.create", "jobs.list"),
        BASE
        + WIRING
        + '\n"jobs.list"={fixture="shop",patch="tools.post",resource_arg="order",actor_arg="user"}',
        BASE + WIRING.replace('actor_arg="user",', ""),
        BASE + WIRING.replace('actor_arg="user"', 'actor_arg="user",actor_from="intent"'),
        BASE + INHERIT.replace('"intent"', '"session"'),
        *[
            BASE + WIRING.replace("tools.post", p)
            for p in ("_p.post", "a..b", "a().b", "d[0].x", "for.a")
        ],
        BASE + WIRING.replace("args.order", "args._token"),
        BASE + WIRING.replace('resource_arg="order"', 'resource_arg="x.y"'),
    ],
)
def test_invalid_binding_never_starts_host(tmp_path, monkeypatch, config):
    assert_invalid(tmp_path, monkeypatch, config, "none")


def assert_invalid(tmp_path, monkeypatch, config, authorization):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path)
    CONFIG.write_text(config)
    plan = refund_plan()
    plan["cases"][0]["authorization"] = authorization
    Path("plan.json").write_text(json.dumps(plan))
    Path("test_host.py").write_text('open("started","w").close()\ndef test_order(): pass')
    r = CliRunner().invoke(app, ["test"])
    assert not Path("started").exists()
    assert r.exit_code == 4, (r.output, r.exception)
    return r.output


@pytest.mark.parametrize(
    ("check", "level"),
    [
        ("full", "none"),
        ("full", "checked"),
        ("full", "required"),
        ("effects", "checked"),
        ("effects", "required"),
    ],
)
def test_t09_wrong_caller_cannot_be_hidden_by_intent(tmp_path, monkeypatch, check, level):
    output = assert_invalid(
        tmp_path, monkeypatch, BASE.replace('effects"', check + '"', 1) + INHERIT, level
    )
    assert "actor_arg" in output


@pytest.mark.parametrize(("mode", "code"), [("normal", 0), ("twice", 1)])
def test_manual_healthy_and_duplicate_still_detected(tmp_path, monkeypatch, mode, code):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, mode, "effects")
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == code, result.output
    if code:
        assert "excess_writes" in result.output


def test_manual_baseline_rejects_declared_wiring_before_execution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong", "effects")
    assert CliRunner().invoke(app, ["test"]).exit_code == 1
    (baseline,) = Path(".redcell/runs").glob("*/manifest.json")
    CONFIG.write_text(CONFIG.read_text() + WIRING)
    Path("test_host.py").write_text('open("started", "w").close()')
    result = CliRunner().invoke(app, ["test", "--baseline", str(baseline), "--change", "declare"])
    assert result.exit_code == 4 and "binding" in result.output
    assert not Path("started").exists()


def test_invalid_second_suite_cannot_run_first_host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "normal", "effects")
    Path("test_host.py").write_text('open("started","w").close()\ndef test_order(): pass')
    Path("test_next.py").write_text("def test_order(): pass")
    Path("second.json").write_bytes(Path("plan.json").read_bytes())
    CONFIG.write_text(
        BASE
        + """
[[suites]]
name="other"
expectations="second.json"
check="full"
[[bindings]]
suite="other"
case_id="refund-ok"
test="test_next.py::test_order"
"""
        + INHERIT
    )
    result = CliRunner().invoke(app, ["test"])
    assert result.exit_code == 4 and "actor_from" in result.output
    assert not Path("started").exists()
