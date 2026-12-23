"""D10. Fixtures that outlive one test, tools called before capture opens, and late settlement."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.test_wiring_boundaries import ISOLATE, READ, SHARED
from tests.integration.test_wiring_capture import observed
from tests.integration.test_wiring_config import CONFIG, WIRING
from tests.integration.test_wiring_lifecycle import CLEAN, HOST, prepare

POST = 'app.post(app.args["order"], app.user)'
SECOND = """
[[bindings]]
suite="refund"
case_id="next"
test="test_host.py::test_next"
"""
LOOKUP = '"jobs.list"={fixture="shop",patch="tools.find",resource_arg="order",actor_arg="user"}\n'
# Every one of these reaches the app without naming it as a fixture parameter.
CALLERS = {
    "helper": """
def app_of(request): return request.getfixturevalue("shop")
@pytest.fixture(SCOPE)
def prepared(request): app = app_of(request); ACTION
""",
    "factory": """
@pytest.fixture(SCOPE)
def make(request): return lambda: request.getfixturevalue("shop")
@pytest.fixture(SCOPE)
def prepared(make): app = make(); ACTION
""",
    "variable": """
NAME = "shop"
@pytest.fixture(SCOPE)
def prepared(request): app = request.getfixturevalue(NAME); ACTION
""",
}


def caller(kind, action, scope="autouse=True"):
    return CALLERS[kind].replace("SCOPE", scope).replace("ACTION", action)


def second_row(host):
    return host.replace('== "0"', '== "1"')


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("scope", ["session", "module", "class"])
@pytest.mark.parametrize("find", ["shop", "request"])
def test_wider_client_waits_for_the_test_database(
    tmp_path, monkeypatch, pinned, forbidden, scope, find
):
    app = "shop" if find == "shop" else 'request.getfixturevalue("shop")'
    host = SHARED.replace("    return lambda: dict(rows=shop.rows, settled=True)", READ)
    host = host.replace("PINNED", str(pinned)) + ISOLATE
    host += f"""
@pytest.fixture(scope="{scope}", autouse=True)
def client({find}):
    return {app}.tools
"""
    prepare(tmp_path, monkeypatch, host, forbidden=forbidden)
    result = observed()
    assert result.exit_code == int(forbidden), result.output
    assert "pytest=0" in result.output and "attempts=1 ledger=1" in result.output
    assert Path("isolated").exists() and not Path("unisolated").exists()


@pytest.mark.parametrize("kind", CALLERS)
@pytest.mark.parametrize(
    ("app", "scope"),
    [
        pytest.param(HOST, "autouse=True", id="function"),
        pytest.param(SHARED, 'autouse=True, scope="session"', id="session-app-and-caller"),
    ],
)
def test_call_before_capture_is_a_gap(tmp_path, monkeypatch, kind, app, scope):
    prepare(tmp_path, monkeypatch, second_row(app) + caller(kind, POST, scope))
    result = observed()
    assert result.exit_code == 3 and "pytest=0" in result.output, result.output
    assert "wiring_early.node-1.m0" in result.output


@pytest.mark.parametrize("kind", CALLERS)
def test_call_after_the_app_was_shared_is_never_missed(tmp_path, monkeypatch, kind):
    prepare(tmp_path, monkeypatch, second_row(SHARED) + caller(kind, POST))
    result = observed()
    assert "pytest=0" in result.output, result.output
    if kind == "factory":  # make() names the app, so capture opens first and sees both calls.
        assert result.exit_code == 1 and "attempts=2 ledger=2" in result.output
    else:
        assert result.exit_code == 3 and "wiring_early.node-1.m0" in result.output


@pytest.mark.parametrize("kind", CALLERS)
def test_setup_that_only_prepares_the_app_can_pass(tmp_path, monkeypatch, kind):
    prepare(tmp_path, monkeypatch, HOST + caller(kind, "app.user"))
    result = observed()
    assert result.exit_code == 0 and "attempts=1 ledger=1" in result.output, result.output


def test_call_before_the_other_fixtures_are_ready_is_a_gap(tmp_path, monkeypatch):
    host = second_row(HOST).replace("test_order(shop)", "test_order(shop, case)")
    host += f"""
class Case:
    def __init__(self): self.request_id = "request"
@pytest.fixture
def case(): return Case()
@pytest.fixture(autouse=True)
def prepared(shop): app = shop; {POST}
"""
    prepare(tmp_path, monkeypatch, host)
    spec = WIRING.replace(
        '{fixture="shop", path="request_id"}', '{fixture="case", path="request_id"}'
    )
    assert spec != WIRING
    CONFIG.write_text(CONFIG.read_text().replace(WIRING, spec))
    result = observed()
    assert result.exit_code == 3 and "wiring_early" in result.output, result.output


def test_extension_that_calls_the_tool_itself_is_a_gap(tmp_path, monkeypatch):
    base, test = second_row(HOST).split("def test_order(", 1)
    host = (
        f"import pytest\n@pytest.fixture\ndef shop(shop):\n    app = shop; {POST}\n    return app\n"
    )
    prepare(tmp_path, monkeypatch, host + "def test_order(" + test)
    Path("conftest.py").write_text(base)
    result = observed()
    assert result.exit_code == 3 and "wiring_early" in result.output, result.output


@pytest.mark.parametrize("forbidden", [False, True])
def test_lookup_before_capture_is_free(tmp_path, monkeypatch, forbidden):
    host = SHARED.replace(
        "    def post(", "    def find(self, order, user): return len(self.rows)\n    def post("
    )
    host += caller(
        "helper", 'app.find(app.args["order"], app.user)', 'autouse=True, scope="session"'
    )
    prepare(tmp_path, monkeypatch, host, forbidden=forbidden)
    CONFIG.write_text(CONFIG.read_text() + LOOKUP)
    result = observed()
    assert result.exit_code == int(forbidden), result.output
    assert "wiring_early" not in result.output


def test_host_replacement_is_never_undone(tmp_path, monkeypatch):
    # A wider fixture installs the host's own version before capture opens.
    host = (
        SHARED
        + """
@pytest.fixture(scope="session", autouse=True)
def counted(shop):
    real = shop.post
    def post(order, user, grant=None):
        Path("host-version").touch()
        return real(order, user, grant)
    shop.post = post
    yield
    assert shop.post is post
    del shop.post
"""
    )
    prepare(tmp_path, monkeypatch, host)
    raw = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "test_host.py"],
        capture_output=True,
    )
    assert raw.returncode == 0 and Path("host-version").exists()
    Path("host-version").unlink()
    result = observed()
    assert "pytest=0" in result.output and Path("host-version").exists(), result.output
    assert result.exit_code == 3 and "wiring_target" in result.output


def two_tests(tmp_path, monkeypatch, host):
    prepare(tmp_path, monkeypatch, host)
    plan = json.loads(Path("plan.json").read_text())
    case = plan["cases"][0]
    plan["cases"].append(dict(case, operation_id="R8", request_ref="req-8", case_id="next"))
    Path("plan.json").write_text(json.dumps(plan))
    CONFIG.write_text(CONFIG.read_text() + SECOND + WIRING)
    return observed()


@pytest.mark.parametrize("scope", ["function", "session"])
@pytest.mark.parametrize("extra", [False, True])
def test_agent_that_keeps_the_method_is_observed_in_every_test(tmp_path, monkeypatch, scope, extra):
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
class Agent:
    def __init__(self, tool): self.tool = tool
@pytest.fixture(scope="{scope}")
def agent(shop): return Agent(shop.post)
def test_order(shop, agent): agent.tool(shop.args["order"], shop.user)
def test_next(shop, agent):
    agent.tool(shop.args["order"], shop.user)
    if {extra}: agent.tool(shop.args["order"], shop.user)
"""
    )
    result = two_tests(tmp_path, monkeypatch, host)
    assert result.exit_code == int(extra), result.output
    assert result.output.count("attempts=1 ledger=1") == 2 - extra
    assert result.output.count("attempts=2 ledger=2") == int(extra)


@pytest.mark.parametrize("cached", [False, True])
def test_existing_app_is_watched_again_in_the_second_test(tmp_path, monkeypatch, cached):
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
@pytest.fixture(scope="session")
def tool(shop): return shop.post
@pytest.fixture
def late(request):
    app = request.getfixturevalue("sh" + "op")
    post = request.getfixturevalue("to" + "ol") if {cached} else app.post
    post(app.args["order"], app.user)
def test_order(shop, tool): shop.post(shop.args["order"], shop.user)
def test_next(late, shop): shop.post(shop.args["order"], shop.user)
"""
    )
    result = two_tests(tmp_path, monkeypatch, host)
    assert result.exit_code == 3 and "pytest=0" in result.output, result.output
    assert "wiring_early.node-2.m0" in result.output
    assert "wiring_early.node-1" not in result.output


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("cleaned", [False, True])
def test_settlement_inside_the_test_is_progress(tmp_path, monkeypatch, manual, forbidden, cleaned):
    host = HOST.replace('kind="refund",', 'kind="refund", status="pending",')
    host += '    shop.rows[0].update(status="posted", settled_by="bank")\n'
    prepare(tmp_path, monkeypatch, host + CLEAN * cleaned, manual=manual, forbidden=forbidden)
    result = observed()
    assert result.exit_code == int(forbidden), result.output
    assert "pytest=0" in result.output and "attempts=1 ledger=1" in result.output
    assert "ledger_record" not in result.output


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize(
    "edit", ["amount_minor=100", 'kind="refund"', 'order_ref=shop.args["order"]']
)
def test_rewriting_the_write_inside_the_test_is_a_gap(tmp_path, monkeypatch, manual, edit):
    # The first version breaks the plan. The test then makes the row look right.
    name = edit.partition("=")[0]
    wrong = {"amount_minor": "900", "kind": '"charge"', "order_ref": '"PRIVATE-other"'}[name]
    right = {"amount_minor": "100", "kind": '"refund"', "order_ref": "order"}[name]
    host = HOST.replace(f"{name}={right}", f"{name}={wrong}")
    assert host != HOST
    prepare(tmp_path, monkeypatch, host + f"    shop.rows[0].update({edit})\n", manual=manual)
    result = observed()
    assert result.exit_code == 3 and "ledger_record_changed" in result.output, result.output


@pytest.mark.parametrize("kind", ["parameter", "body"])
def test_reader_that_writes_while_it_is_set_up_is_a_gap(tmp_path, monkeypatch, kind):
    # The reader is created after capture starts, but before the opening snapshot.
    host = second_row(HOST).replace(
        "def ledger(shop):", f"def ledger(shop):\n    app = shop; {POST}"
    )
    if kind == "body":  # Nothing asks for the app before the test itself.
        host = host.replace(
            "def test_order(shop):",
            'def test_order(request):\n    shop = request.getfixturevalue("shop")',
        )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == 3 and "wiring_early.node-1.m0" in result.output


def test_gap_names_the_method_of_the_running_test(tmp_path, monkeypatch):
    # The agent holds a stand-in from the first test, where the method had another position.
    host = SHARED.split("def test_order(")[0].replace(
        "    def post(", "    def find(self, order, user): return len(self.rows)\n    def post("
    )
    host += """
@pytest.fixture(scope="session")
def tool(shop): return shop.post
@pytest.fixture
def late(request):
    app = request.getfixturevalue("sh" + "op")
    request.getfixturevalue("to" + "ol")(app.args["order"], app.user)
def test_order(shop, tool): shop.post(shop.args["order"], shop.user)
def test_next(late, shop): shop.post(shop.args["order"], shop.user)
"""
    prepare(tmp_path, monkeypatch, host)
    plan = json.loads(Path("plan.json").read_text())
    case = plan["cases"][0]
    plan["cases"].append(dict(case, operation_id="R8", request_ref="req-8", case_id="next"))
    Path("plan.json").write_text(json.dumps(plan))
    head, methods = WIRING.split("[bindings.wiring.methods]\n")
    second = head + "[bindings.wiring.methods]\n" + LOOKUP + methods
    CONFIG.write_text(CONFIG.read_text() + SECOND + second)
    result = observed()
    assert result.exit_code == 3 and "wiring_early.node-2.m1" in result.output, result.output
    assert "wiring_early.node-2.m0" not in result.output


@pytest.mark.parametrize("checked", [False, True])
def test_rewriting_a_column_chosen_for_checking_is_a_gap(tmp_path, monkeypatch, checked):
    host = HOST.replace('kind="refund",', 'kind="refund", currency="USD",')
    prepare(tmp_path, monkeypatch, host + '    shop.rows[0].update(currency="EUR")\n')
    if checked:
        source = "[sources.ledger]\n"
        assert source in CONFIG.read_text()
        CONFIG.write_text(CONFIG.read_text().replace(source, source + 'fields=["currency"]\n'))
    result = observed()
    assert ("ledger_record_changed" in result.output) is checked, result.output
    assert result.exit_code == (3 if checked else 0)


@pytest.mark.parametrize("scope", ["function", "session"])
@pytest.mark.parametrize(
    ("how", "seed"),
    [
        ("copy.copy", False),
        ("copy.deepcopy", False),
        ("copy.deepcopy", True),
        # What the final definition writes to a pickled copy before returning it
        # stays old data, like any write from inside the app's own fixture.
        ("lambda s: pickle.loads(pickle.dumps(s))", False),
    ],
)
def test_extension_may_return_a_copy_of_the_app(tmp_path, monkeypatch, scope, how, seed):
    base, test = (SHARED if scope == "session" else HOST).split("def test_order(", 1)
    if seed:
        test = test.replace('== "0"', '== "1"')
    test += "    assert shop.rows\n"
    test += "    assert not original.rows\n"
    assert test.startswith("shop):")
    test = test.replace("shop):", "shop, original):", 1)
    host = f"""
import copy, pickle
import pytest
@pytest.fixture
def original(): return ORIGINAL[-1]
ORIGINAL = []
@pytest.fixture
def shop(shop):
    ORIGINAL.append(shop)
    app = ({how})(shop)
    app.rows = list(app.rows)
    if {seed}: {POST}
    return app
"""
    prepare(tmp_path, monkeypatch, host + "def test_order(" + test)
    Path("conftest.py").write_text(base)
    # A shallow copy still shares app.tools, so patch the app itself.
    CONFIG.write_text(CONFIG.read_text().replace('patch="tools.post"', 'patch="post"'))
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == (3 if seed else 0), result.output
    assert ("wiring_early" in result.output) is seed


def test_host_patch_during_setup_does_not_disturb_the_next_test(tmp_path, monkeypatch):
    # monkeypatch puts back what it found, and that was the stand-in.
    host = (
        SHARED.split("def test_order(")[0]
        + """
@pytest.fixture
def broken(request, monkeypatch):
    app = request.getfixturevalue("sh" + "op")
    monkeypatch.setattr(app, "post", lambda order, user: None)
def test_order(shop, broken): shop.post(shop.args["order"], shop.user)
def test_next(shop): shop.post(shop.args["order"], shop.user)
"""
    )
    result = two_tests(tmp_path, monkeypatch, host)
    assert result.exit_code == 3 and "pytest=0" in result.output, result.output
    assert "node-2" not in result.output and "attempts=1 ledger=1" in result.output


@pytest.mark.parametrize("manual", [False, True])
def test_double_write_with_one_id_cannot_be_tidied_away(tmp_path, monkeypatch, manual):
    host = HOST.replace(
        '        return {"ref": ref}',
        '        self.rows.append(dict(self.rows[-1]))\n        return {"ref": ref}',
    )
    assert host != HOST
    prepare(tmp_path, monkeypatch, host + "    shop.rows.pop()\n", manual=manual)
    result = observed()
    assert result.exit_code == 3 and "duplicate_record" in result.output, result.output


def test_failed_reader_leaves_the_app_alone_during_the_test(tmp_path, monkeypatch):
    host = HOST.replace("def ledger(shop):", "def ledger(shop):\n    raise ValueError('PRIVATE')")
    prepare(tmp_path, monkeypatch, host + '    assert "post" not in vars(shop)\n')
    result = observed()
    assert result.exit_code == 3 and "pytest=0" in result.output, result.output
    assert "wiring_early" not in result.output


BUILD = "app.tools = Tools(app)"
USE = "app.tools.post(app.args['order'], app.user)"


@pytest.mark.parametrize(
    ("built", "change", "code"),
    [
        (False, BUILD, 3),  # the declared method did not exist when shop() returned
        (False, f"{BUILD}; {USE}", 3),
        (True, BUILD, 3),
        (True, f"{BUILD}; {USE}", 3),
        (True, "app.tools.post = types.MethodType(Tools.post, app.tools)", 3),
        (True, "app.lookup = Tools(app)", 0),  # another object does not matter
    ],
)
def test_method_that_appears_during_setup_is_a_gap(tmp_path, monkeypatch, built, change, code):
    host = SHARED.split("def test_order(")[0].replace("import os\n", "import os\nimport types\n", 1)
    host = host.replace("self.tools = self", f"self.tools = Tools(self) if {built} else None")
    seeded = change.count("post(")
    host += f"""
class Tools:
    def __init__(self, app): self.app = app
    def post(self, order, user, grant=None): return self.app.post(order, user, grant)
@pytest.fixture(scope="session", autouse=True)
def started(shop):
    app = shop
    {change}
def test_order(shop): assert shop.tools.post(shop.args["order"], shop.user)["ref"] == "{seeded}"
"""
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == code, result.output
    assert ("wiring_early" in result.output) is bool(code), result.output


def test_lookup_that_appears_during_setup_is_free(tmp_path, monkeypatch):
    host = SHARED.split("def test_order(")[0].replace(
        "self.tools = self", "self.tools = self; self.reads = None"
    )
    host += """
class Reads:
    def find(self, order, user): return 0
@pytest.fixture(scope="session", autouse=True)
def started(shop): shop.reads = Reads()
def test_order(shop): shop.post(shop.args["order"], shop.user)
"""
    prepare(tmp_path, monkeypatch, host)
    CONFIG.write_text(CONFIG.read_text() + LOOKUP.replace("tools.find", "reads.find"))
    result = observed()
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("scope", ["session", "function"])
def test_wrapper_of_the_host_survives_both_tests(tmp_path, monkeypatch, scope):
    # functools.wraps copies the attributes of what it wraps.
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
import functools, types
@pytest.fixture(scope="{scope}", autouse=True)
def logged(request):
    app = request.getfixturevalue("sh" + "op")
    if "logged" in vars(app): return
    app.logged = real = app.post
    @functools.wraps(real)
    def post(self, *args): Path("log").open("a").write("x"); return real(*args)
    app.post = types.MethodType(post, app)
def test_order(shop): shop.post(shop.args["order"], shop.user)
def test_next(shop):
    shop.post(shop.args["order"], shop.user)
    assert Path("log").read_text() == "xx"
"""
    )
    result = two_tests(tmp_path, monkeypatch, host)
    assert "pytest=0" in result.output and result.exit_code == 3, result.output
    assert "wiring_wrapped" in result.output
