"""Exercise the host's own fixture order and the boundary between call and teardown."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from tests.integration.test_run import setup_project
from tests.integration.test_wiring_capture import observed
from tests.integration.test_wiring_config import BASE, CONFIG, WIRING

HOST = """
import os
from pathlib import Path
import pytest

class Shop:
    def __init__(self):
        self.user = "PRIVATE-user"
        self.args = {"order": "PRIVATE-order"}
        self.request_id = "request"
        self.rows = []
        self.tools = self
        self.database = os.getenv("TEST_STORE", "unisolated")

    def post(self, order, user, grant=None):
        Path(self.database).touch()
        ref = str(len(self.rows))
        self.rows.append(dict(id=ref, key=ref, kind="refund", order_ref=order, amount_minor=100))
        return {"ref": ref}

@pytest.fixture
def shop():
    return Shop()

@pytest.fixture
def ledger(shop):
    return lambda: dict(rows=shop.rows, settled=True)

@pytest.fixture
def manual(redcell_session, shop):
    s = redcell_session
    s.name({"buyer-a": shop.user, "order-7": shop.args["order"]})
    s.intent(actor=shop.user, resource=shop.args["order"], request=shop.request_id)
    shop.post = s.observe_tool(shop.post, name="jobs.create", key=lambda r: r["ref"],
        context=lambda order, user, grant=None: dict(
            actor=user, resource=order, authorization_ref=grant))

def test_order(shop):
    assert shop.post(shop.args["order"], shop.user)["ref"] == "0"
"""

CLEAN = """
@pytest.fixture(autouse=True)
def clean(shop):
    yield
    shop.rows.clear()
"""

GRANTS = """
@pytest.fixture
def grants(shop):
    return lambda: [dict(ref="grant", action="refund", resource_ref=shop.args["order"],
        grantor_ref="boss", grantee_ref=OWNER, choice="approve",
        valid_from="2020-01-01T00:00:00Z", expires_at="2099-01-01T00:00:00Z")]
"""


def prepare(tmp_path, monkeypatch, host, *, manual=False, forbidden=False):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "forbidden" if forbidden else "normal", "effects")
    if manual:
        host = host.replace(
            "def test_order(", '@pytest.mark.usefixtures("manual")\ndef test_order('
        )
    CONFIG.write_text(BASE if manual else BASE + WIRING)
    Path("test_host.py").write_text(host)


@pytest.mark.parametrize("manual", [False, True])
def test_copied_fixture_owns_the_tool_and_ledger(tmp_path, monkeypatch, manual):
    monkeypatch.setenv("TEST_STORE", str(tmp_path / "test-store"))
    host = HOST.replace(
        "def shop():\n    return Shop()",
        """def template():
    return Shop()

@pytest.fixture
def shop(template):
    from copy import copy
    app = copy(template)
    app.tools = app
    app.rows = []
    yield app
    assert template.rows == []
    assert len(app.rows) == 1
    app.rows.clear()
""",
    )
    assert host != HOST
    (tmp_path / "test_host.py").write_text(host)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "test_host.py"], cwd=tmp_path, check=True)
    prepare(tmp_path, monkeypatch, host, manual=manual)
    result = observed()
    assert result.exit_code == 0, result.output
    assert "pytest=0" in result.output and "attempts=1 ledger=1" in result.output


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("forbidden", [False, True])
def test_cleanup_preserves_the_actual_refund(tmp_path, monkeypatch, manual, named, forbidden):
    host = HOST + CLEAN
    if named:
        host = host.replace("(autouse=True)", "").replace(
            "test_order(shop)", "test_order(shop, clean)"
        )
    prepare(tmp_path, monkeypatch, host, manual=manual, forbidden=forbidden)
    result = observed()
    assert result.exit_code == int(forbidden), result.output
    assert "pytest=0" in result.output and "ledger=1" in result.output


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("clear", [False, True])
def test_teardown_appends_are_not_lost(tmp_path, monkeypatch, manual, clear):
    host = (
        (HOST + CLEAN)
        .replace("(autouse=True)", "")
        .replace("test_order(shop)", "test_order(shop, clean)")
    )
    if not clear:
        host = host.replace("shop.rows.clear()", "pass")
    host += '    shop.rows.append(dict(id="second", kind="refund", '
    host += 'amount_minor=100, order_ref=shop.args["order"]))\n'
    prepare(tmp_path, monkeypatch, host, manual=manual)
    result = observed()
    assert result.exit_code == 1 and "ledger=2" in result.output, result.output


@pytest.mark.parametrize("scope", ["function", "session"])
def test_database_isolation_runs_before_application(tmp_path, monkeypatch, scope):
    host = (
        HOST
        + f"""
@pytest.fixture(autouse=True, scope="{scope}")
def isolate():
    os.environ["TEST_STORE"] = "isolated"
    yield
    del os.environ["TEST_STORE"]
"""
    )
    prepare(tmp_path, monkeypatch, host)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "test_host.py"], check=True)
    assert Path("isolated").exists() and not Path("unisolated").exists()
    Path("isolated").unlink()
    result = observed()
    assert result.exit_code == 0, result.output
    assert Path("isolated").exists() and not Path("unisolated").exists()


@pytest.mark.parametrize(
    "owner,cited", [("shop.user", True), ('"another"', True), ('"another"', False)]
)
def test_authorization_source_needs_manual_citation(tmp_path, monkeypatch, owner, cited):
    host = HOST + GRANTS.replace("OWNER", owner)
    if cited:
        host = host.replace('shop.user)["ref"]', 'shop.user, grant="grant")["ref"]')
    prepare(tmp_path, monkeypatch, host)
    CONFIG.write_text(
        CONFIG.read_text() + '\n[sources.grants]\nrole="authorizations"\nfixture="grants"\n'
    )
    result = observed()
    assert result.exit_code == 3 and "wiring_authorizations" in result.output, result.output
    assert "pytest=0" in result.output and "ledger=1" in result.output


def test_manual_baseline_from_before_cleanup_capture_is_incomparable(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, HOST, manual=True)
    assert observed().exit_code == 0
    (path,) = Path(".redcell/runs").glob("*/manifest.json")
    previous = json.loads(path.read_bytes())
    previous["alignment_version"] = 14
    path.write_text(json.dumps(previous))
    result = CliRunner().invoke(app, ["test", "--baseline", str(path), "--change", "recheck"])
    assert result.exit_code == 4 and "alignment version" in result.output, result.output


def test_shared_fixture_can_write_after_the_app_is_ready(tmp_path, monkeypatch):
    host = HOST.replace("@pytest.fixture\ndef shop", '@pytest.fixture(scope="session")\ndef shop')
    host = host.replace('== "0"', '== "1"')
    host += """
@pytest.fixture(scope="session", autouse=True)
def seed(shop):
    shop.post(shop.args["order"], shop.user)
"""
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    # D10. A wider fixture never opens the capture, so its write is a gap.
    assert result.exit_code == 3 and "wiring_early" in result.output, result.output


@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("seed", [False, True])
def test_extended_fixture_observes_only_the_final_instance(tmp_path, monkeypatch, forbidden, seed):
    base, test = HOST.split("def test_order(", 1)
    host = """
import pytest

@pytest.fixture
def shop(shop):
    # The conftest fixture is already cached here, but the test gets a new instance.
    return type(shop)()
"""
    if seed:
        host += """
@pytest.fixture(autouse=True)
def seed(shop):
    shop.post(shop.args["order"], shop.user)
"""
        test = test.replace('== "0"', '== "1"')
    prepare(tmp_path, monkeypatch, host + "def test_order(" + test, forbidden=forbidden)
    Path("conftest.py").write_text(base)
    result = observed()
    assert result.exit_code == int(forbidden or seed), result.output
    assert "pytest=0" in result.output
    count = 2 if seed else 1
    assert f"attempts={count} ledger={count}" in result.output, result.output


TRACED = (
    HOST.split("@pytest.fixture\ndef shop")[0].replace(
        "        Path(self.database).touch()\n", '        note("post")\n        FAULT\n'
    )
    + """
def note(value):
    with open("trace", "a") as f:
        print(value, file=f)

@pytest.fixture
def shop():
    app = Shop()
    original = app.post
    note("app")
    yield app
    # Seen by the host after its own fixtures and the capture are gone.
    note("restored" if app.post == original and "post" not in vars(app) else "replaced")

@pytest.fixture
def around(shop):
    note("around")
    SETUP
    yield
    note("around ends")
    TEARDOWN

MARK
def test_order(shop, around):
    note("test")
    BODY
    note("finished")
"""
    + HOST[HOST.index("@pytest.fixture\ndef ledger") : HOST.index("def test_order")]
)
CALL = 'shop.post(shop.args["order"], shop.user)'
ERROR = 'raise ValueError("PRIVATE")'


def evidence():
    """Everything one run published about the suite, except when it happened."""

    def undated(value):
        if isinstance(value, dict):
            times = {"at", "requested_at", "start", "end", "window", "shift_us", "run_id"}
            return {k: undated(v) for k, v in value.items() if k not in times}
        return [undated(v) for v in value] if isinstance(value, list) else value

    manifests = list(Path(".redcell/runs").glob("*/manifest.json"))
    if not manifests:
        return None
    (path,) = manifests
    suite = json.loads(path.read_bytes())["suites"]["refund"]
    keys = [
        "coverage",
        "diagnostics",
        "execution_status",
        "exit_code",
        "phases",
        "pytest_exit_code",
    ]
    observations = json.loads((path.parent / "refund/observations.json").read_bytes())
    review = json.loads((path.parent / "refund/review.json").read_bytes())
    return undated([{k: suite.get(k) for k in keys}, observations, review["cases"]])


@pytest.mark.parametrize(
    ("edits", "code", "status"),
    [
        pytest.param({}, 0, "passed", id="passed"),
        pytest.param({"BODY": f"{CALL}; {CALL}"}, 1, "passed", id="twice"),
        pytest.param({"FAULT": ERROR}, 1, "failed", id="tool-raises"),
        pytest.param({"BODY": f"{CALL}; {ERROR}"}, 1, "failed", id="test-fails"),
        pytest.param({"BODY": f"{CALL}; pytest.skip('PRIVATE')"}, 3, "skipped", id="skip-inside"),
        pytest.param({"MARK": "@pytest.mark.skip"}, 3, "skipped", id="skip-mark"),
        # The capture was open and complete, so the missing write counts as well.
        pytest.param({"SETUP": ERROR}, 1, "fixture_error", id="setup-raises"),
        pytest.param({"TEARDOWN": ERROR}, 3, "fixture_error", id="cleanup-raises"),
    ],
)
def test_manual_and_declared_capture_agree(tmp_path, monkeypatch, edits, code, status):
    host = TRACED
    for place in ("FAULT", "SETUP", "TEARDOWN", "MARK", "BODY"):
        host = host.replace(place, edits.get(place, CALL if place == "BODY" else ""))
    results = []
    for manual in (False, True):
        folder = tmp_path / str(manual)
        folder.mkdir()
        prepare(folder, monkeypatch, host, manual=manual)
        trace = Path("trace")
        trace.touch()
        if not manual:
            command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
            raw = subprocess.run([*command, "test_host.py"], capture_output=True)
            untouched = trace.read_text().splitlines()
            trace.write_text("")
        result = observed()
        assert result.exit_code == code, result.output
        assert f"{status} " in result.output and f"pytest={raw.returncode}" in result.output
        results.append((trace.read_text().splitlines(), evidence()))
    (declared, facts), (by_hand, facts_by_hand) = results
    assert declared == untouched and facts == facts_by_hand
    # The manual fixture of this host assigns shop.post itself and leaves it there.
    assert by_hand[:-1] == untouched[:-1]
    if "MARK" in edits:
        assert untouched == [] and facts is None
    else:
        assert untouched[-1] == "restored" and by_hand[-1] == "replaced"
        assert facts[0]["execution_status"] == status
