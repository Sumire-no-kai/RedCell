"""T07–T09: use an ordinary host process and its own trace to check behavior."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from tests.integration.test_run import setup_project
from tests.integration.test_wiring_config import BASE, CONFIG, INHERIT, WIRING

HOST = """
import functools, os, pytest
from pathlib import Path

def note(value):
    with open("trace","a") as f:
        print(value,file=f)

class Shop:
    def __init__(self):
        self.user="PRIVATE-user"
        self.args={"order":"PRIVATE-order"}
        self.request_id="PRIVATE-request"
        self.tools=self
        self.rows=[]
        self.cached=self.post
    @property
    def secret(self):
        note("property")
        return self.user
    def __getattr__(self,key):
        note("getattr")
        raise AttributeError(key)
    def post(self, order, user="PRIVATE-user"):
        note("entered")
        if MODE=="raise":
            raise RuntimeError("PRIVATE-host")
        ref="PRIVATE-key"+str(len(self.rows))
        self.rows.append(dict(id=ref,key=ref,kind="refund",amount_minor=100,order_ref=order))
        return {"ref":ref}
    def read(self, order, user=None): pass

@pytest.fixture(scope="module")
def shop():
    app=Shop()
    original=app.post
    yield app
    note("restored" if app.post==original and "post" not in vars(app) else "leak")

@pytest.fixture
def ledger(shop):
    return lambda:dict(rows=shop.rows,settled=True)

@pytest.fixture(autouse=True)
def seed(shop):
    if MODE=="setup":
        shop.post(shop.args["order"])
    yield
    if MODE=="teardown":
        raise ValueError("PRIVATE-teardown")

def test_order(shop):
    order=shop.args["order"]
    if MODE=="raise":
        with pytest.raises(RuntimeError,match="PRIVATE-host"):
            shop.post(order)
        return
    if MODE in ("cached","mixed"):
        shop.cached(order)
    if MODE!="cached":
        if MODE=="kwargs":
            value=shop.post(user=shop.user,order=order)
        elif MODE=="wrong":
            value=shop.post("PRIVATE-other",shop.user)
        else:
            value=shop.post(order)
        assert value["ref"]==shop.rows[-1]["id"]
    if MODE=="fail":
        raise AssertionError("PRIVATE-failure")
    note("finished")
"""


def project(tmp_path, monkeypatch, mode="normal", spec=WIRING, host=HOST):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path)
    CONFIG.write_text(BASE + spec)
    Path("test_host.py").write_text(f"MODE={mode!r}\n" + host)


def observed():
    r = CliRunner().invoke(app, ["test"])
    assert "PRIVATE" not in r.output
    return r


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("normal", 0),
        ("kwargs", 0),
        ("wrong", 1),
        ("mixed", 1),
        ("setup", 1),
        ("fail", 1),
        ("teardown", 3),
        ("raise", 1),
    ],
)
def test_calls_and_cleanup(tmp_path, monkeypatch, mode, code):
    project(tmp_path, monkeypatch, mode)
    raw = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "test_host.py"],
        capture_output=True,
    )
    assert raw.returncode == int(mode in {"fail", "teardown"})
    trace = Path("trace")
    lines = trace.read_text()
    trace.unlink()
    r = observed()
    assert trace.read_text() == lines and lines.endswith("restored\n")
    assert r.exit_code == code, (r.output, r.exception)
    if mode in ("setup", "mixed"):
        assert "ledger=2" in r.output


def test_cached_reference_does_not_pass(tmp_path, monkeypatch):
    project(tmp_path, monkeypatch, "cached")
    r = observed()
    assert r.exit_code in (1, 3) and "ledger=1" in r.output


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        (WIRING.replace('path="user"', 'path="secret"'), "wiring_path"),
        (WIRING.replace('path="user"', 'path="virtual"'), "wiring_path"),
        (WIRING.replace('patch="tools.post"', 'patch="secret.post"'), "wiring_path"),
        (WIRING.replace('actor_arg="user"', 'actor_arg="missing"'), "wiring_arguments"),
        (WIRING.replace('fixture="shop"', 'fixture="absent"'), "wiring_fixture"),
        (
            WIRING
            + '\n"jobs.list"={fixture="shop",patch="unknown",actor_arg="u",resource_arg="r"}',
            "wiring_target",
        ),
    ],
)
def test_safe_lookup_and_partial_rollback(tmp_path, monkeypatch, spec, reason):
    project(tmp_path, monkeypatch, spec=spec)
    r = observed()
    assert r.exit_code == 3 and reason in r.output, r.output
    assert Path("trace").read_text() == "entered\nfinished\nrestored\n"


@pytest.mark.parametrize(
    "replacement",
    [
        "@staticmethod\n    def post(order, user=None): pass",
        "@classmethod\n    def post(cls, order, user=None): pass",
        "async def post(self, order, user=None): pass",
        "def post(self, order, user=None): yield 1",
        "async def post(self, order, user=None): yield 1",
        "@functools.wraps(note)\n    def post(self, order, user=None): pass",
    ],
)
def test_unsupported_methods(tmp_path, monkeypatch, replacement):
    host = (
        HOST[: HOST.index("    def post")]
        + "    "
        + replacement
        + "\n"
        + HOST[HOST.index("    def read") : HOST.index("def test_order")]
        + "def test_order(shop): pass\n"
    )
    project(tmp_path, monkeypatch, host=host)
    r = observed()
    assert r.exit_code == 3 and "wiring_" in r.output, r.output
    assert Path("trace").read_text() == "restored\n"


def test_shared_object_gets_new_capture(tmp_path, monkeypatch):
    project(tmp_path, monkeypatch, host=HOST + "\ndef test_next(shop): test_order(shop)\n")
    plan = json.loads(Path("plan.json").read_text())
    case = plan["cases"][0]
    plan["cases"].append(dict(case, operation_id="R8", request_ref="req-8", case_id="next"))
    Path("plan.json").write_text(json.dumps(plan))
    CONFIG.write_text(
        CONFIG.read_text()
        + """
[[bindings]]
suite="refund"
case_id="next"
test="test_host.py::test_next"
"""
        + WIRING
    )
    r = observed()
    assert r.exit_code == 0, r.output
    assert r.output.count("attempts=1 ledger=1") == 2
    assert Path("trace").read_text() == "entered\nfinished\nentered\nfinished\nrestored\n"


def test_manual_collision(tmp_path, monkeypatch):
    project(
        tmp_path,
        monkeypatch,
        host=HOST.replace("test_order(shop)", "test_order(shop,redcell_session)"),
    )
    r = observed()
    assert r.exit_code == 3 and "wiring_manual" in r.output, r.output


def test_inherited_actor_is_explicit(tmp_path, monkeypatch):
    project(tmp_path, monkeypatch, spec=INHERIT)
    assert observed().exit_code == 0


def test_rejected_assignment_does_not_shadow_the_method(tmp_path, monkeypatch):
    host = HOST.replace(
        "    def read",
        """    def __setattr__(self,key,value):
        object.__setattr__(self,key,value)
        if key=="post": raise ValueError("PRIVATE-immutable")
    def read""",
    )
    project(tmp_path, monkeypatch, host=host)
    r = observed()
    assert r.exit_code == 3 and "wiring_target" in r.output
    assert Path("trace").read_text() == "entered\nfinished\nrestored\n"


def test_no_wiring_resolves_no_extra_fixtures(tmp_path, monkeypatch):
    host = HOST.replace("def ledger(shop):", 'def ledger(shop):\n    note("reader")')
    project(tmp_path, monkeypatch, spec="", host=host)
    r = observed()
    assert r.exit_code == 3
    assert Path("trace").read_text() == "entered\nfinished\nrestored\n"


@pytest.mark.parametrize(
    "old,new,gap",
    [
        ('return {"ref":ref}', 'return {"ref":None}', "wiring_result.node-1.m0"),
        ('user="PRIVATE-user"):', "user=None):", "wiring_arguments.node-1.m0"),
        ('self.request_id="PRIVATE-request"', "self.request_id=None", "wiring_path.node-1.request"),
    ],
)
def test_invalid_identity_has_a_position_without_changing_the_call(
    tmp_path, monkeypatch, old, new, gap
):
    host = HOST.replace(old, new).replace(
        'assert value["ref"]==shop.rows[-1]["id"]', 'assert "ref" in value'
    )
    project(tmp_path, monkeypatch, host=host)
    result = observed()
    assert gap in result.output, result.output
    assert result.exit_code == 3
    assert Path("trace").read_text() == "entered\nfinished\nrestored\n"


@pytest.mark.parametrize("name", ["_fixturemanager", "_fixtureinfo", "_fixture_defs", "_request"])
def test_missing_pytest_fixture_api_stops_before_setup(tmp_path, monkeypatch, name):
    project(
        tmp_path, monkeypatch, "setup", host=HOST.replace("app=Shop()", 'note("setup"); app=Shop()')
    )
    Path("conftest.py").write_text(
        f"""
import pytest

@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, items):
    item = items[0]
    name = {name!r}
    owner = {{"_fixturemanager": session, "_fixture_defs": item._request}}.get(name, item)
    patch = pytest.MonkeyPatch()
    session.config.add_cleanup(patch.undo)
    patch.setattr(owner, name, None)
"""
    )
    result = observed()
    assert result.exit_code == 3, result.output
    assert "pytest_incompatible" in result.output and name in result.output, result.output
    assert not Path("trace").exists()
