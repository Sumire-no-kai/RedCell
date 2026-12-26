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
FIND = "    def find(self, order, user): return len(self.rows)\n"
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


def two_tests(tmp_path, monkeypatch, host, second=WIRING):
    prepare(tmp_path, monkeypatch, host)
    plan = json.loads(Path("plan.json").read_text())
    case = plan["cases"][0]
    plan["cases"].append(dict(case, operation_id="R8", request_ref="req-8", case_id="next"))
    Path("plan.json").write_text(json.dumps(plan))
    text = CONFIG.read_text().replace("[tools]\n", '[tools]\n"jobs.other"="refund"\n', 1)
    CONFIG.write_text(text + SECOND + second)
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
        ("copy.copy", True),
        ("copy.deepcopy", False),
        ("copy.deepcopy", True),
        ("lambda s: pickle.loads(pickle.dumps(s))", False),
        ("lambda s: pickle.loads(pickle.dumps(s))", True),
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
        (True, "app.tools.post = types.MethodType(own, app.tools)", 3),
        # What the class holds at this moment is watched too.
        (True, "app.tools.post = types.MethodType(Tools.post, app.tools)", 0),
        (True, f"app.tools.post = types.MethodType(Tools.post, app.tools); {USE}", 3),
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
def own(self, order, user, grant=None): return self.app.post(order, user, grant)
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


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("how", ["copy.copy", "copy.deepcopy"])
def test_copy_made_during_setup_writes_where_the_host_expects(tmp_path, monkeypatch, own, how):
    # A shallow copy shares a method that is stored on the object itself, and
    # that method stays bound to the parent. RedCell must not change either case.
    base = HOST.split("def test_order(")[0]
    if own:
        base = base.replace(
            "    return Shop()",
            "    from types import MethodType\n"
            "    app = Shop()\n    app.post = MethodType(Shop.post, app)\n    return app",
        )
    host = f"""
import copy
from pathlib import Path
import pytest
@pytest.fixture
def shop(shop):
    app = {how}(shop)
    app.rows = []
    {POST}
    with Path("rows").open("a") as log: log.write(f"{{len(shop.rows)}}{{len(app.rows)}} ")
    return app
def test_order(shop): shop.post(shop.args["order"], shop.user)
"""
    prepare(tmp_path, monkeypatch, host)
    Path("conftest.py").write_text(base)
    CONFIG.write_text(CONFIG.read_text().replace('patch="tools.post"', 'patch="post"'))
    raw = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"])
    result = observed()
    plain, captured = Path("rows").read_text().split()
    assert raw.returncode == 0 and "pytest=0" in result.output, result.output
    assert plain == captured == ("10" if own and how == "copy.copy" else "01")
    assert result.exit_code == 3 and "wiring_early" in result.output


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("name", ["jobs.create", "jobs.other"])
def test_second_test_may_declare_the_method_under_another_name(
    tmp_path, monkeypatch, extra, cached, name
):
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
@pytest.fixture(scope="session")
def tool(shop): return shop.post
@pytest.fixture
def late(request):
    app = request.getfixturevalue("sh" + "op")
    post = request.getfixturevalue("to" + "ol") if {cached} else app.post
    if {extra}: post(app.args["order"], app.user)
def test_order(shop, tool): shop.post(shop.args["order"], shop.user)
def test_next(late, shop, tool): tool(shop.args["order"], shop.user)
"""
    )
    result = two_tests(tmp_path, monkeypatch, host, WIRING.replace("jobs.create", name))
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == (3 if extra else 0), result.output
    assert ("wiring_early.node-2.m0" in result.output) is extra


@pytest.mark.parametrize("when", ["setup", "body"])
def test_kept_method_that_the_second_test_does_not_declare_is_a_gap(tmp_path, monkeypatch, when):
    # Nothing observes this call, and its row is gone before the next snapshot.
    use = 'shop.kept(shop.args["order"], shop.user); shop.rows.pop()'
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
class Other:
    def __init__(self, app): self.app = app
    def send(self, order, user, grant=None): return Shop.post(self.app, order, user)
@pytest.fixture(scope="session", autouse=True)
def keep(shop): shop.kept = shop.post; shop.other = Other(shop)
@pytest.fixture
def before(request):
    shop = request.getfixturevalue("sh" + "op")
    if {when == "setup"}: {use}
def test_order(shop): shop.post(shop.args["order"], shop.user)
def test_next(before, shop):
    if {when == "body"}: {use}
    shop.other.send(shop.args["order"], shop.user)
"""
    )
    second = WIRING.replace("jobs.create", "jobs.other").replace("tools.post", "other.send")
    result = two_tests(tmp_path, monkeypatch, host, second)
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == 3 and "late_call" in result.output, result.output


def test_kept_method_can_be_wrapped_by_hand_in_the_second_test(tmp_path, monkeypatch):
    host = (
        SHARED.split("def test_order(")[0]
        + """
from types import SimpleNamespace
@pytest.fixture(scope="session")
def agent(shop): return SimpleNamespace(tool=shop.post)
@pytest.fixture
def by_hand(redcell_session, shop, agent):
    s, tool = redcell_session, agent.tool
    s.name({"buyer-a": shop.user, "order-7": shop.args["order"]})
    s.intent(actor=shop.user, resource=shop.args["order"], request=shop.request_id)
    agent.tool = s.observe_tool(tool, name="jobs.create", key=lambda r: r["ref"],
        context=lambda order, user, grant=None: dict(actor=user, resource=order))
    yield
    agent.tool = tool
def test_order(shop, agent): agent.tool(shop.args["order"], shop.user)
def test_next(by_hand, shop, agent): agent.tool(shop.args["order"], shop.user)
"""
    )
    result = two_tests(tmp_path, monkeypatch, host, "")
    assert "pytest=0" in result.output and result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("place", "scope"),
    [
        ("extension", "session"),
        ("extension", "function"),
        ("fixture", "session"),
        ("fixture", "function"),
        ("class", "session"),
    ],
)
@pytest.mark.parametrize("forbidden", [False, True])
def test_forwarding_wrapper_of_the_host_runs_once(tmp_path, monkeypatch, place, scope, forbidden):
    # Without functools.wraps, the wrapper is a plain method and can be declared.
    base = (SHARED if scope == "session" else HOST).split("def test_order(")[0]
    before, receiver, after = {
        "class": ("Shop.post", "self, ", "Shop.post = post\n    yield\n    Shop.post = real"),
        "fixture": ("shop.post", "", "shop.post = MethodType(post, shop)"),
        "extension": ("shop.post", "", "shop.post = MethodType(post, shop)\n    return shop"),
    }[place]
    header = "def shop(shop):" if place == "extension" else "def metrics(shop):"
    host = f"""
from pathlib import Path
from types import MethodType
import pytest
from conftest import Shop
@pytest.fixture(scope="{scope}", autouse=True)
{header}
    real = {before}
    def post(self, order, user, grant=None):
        with Path("log").open("a") as log: log.write("x")
        return real({receiver}order, user, grant)
    {after}
def test_order(shop):
    assert shop.post(shop.args["order"], shop.user)["ref"] == "0"
    assert len(shop.rows) == 1 and Path("log").read_text() == "x"
"""
    prepare(tmp_path, monkeypatch, host, forbidden=forbidden)
    Path("conftest.py").write_text(base)
    result = observed()
    assert "pytest=0" in result.output, result.output
    # A wider fixture swaps the method while nobody watches the new one.
    blind = place != "extension" and scope == "session"
    assert ("wiring_early" in result.output) is blind, result.output
    assert result.exit_code == (1 if forbidden else 3 if blind else 0), result.output


def test_patch_of_the_class_during_setup_takes_effect_at_once(tmp_path, monkeypatch):
    host = (
        SHARED.split("def test_order(")[0]
        + """
@pytest.fixture(scope="session", autouse=True)
def offline(shop):
    kept = shop.post
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Shop, "post", lambda self, order, user: "offline")
        assert shop.post("order", "user") == Shop().post("order", "user") == "offline"
        assert not shop.rows
        yield
    assert Shop().post("order", "user") == {"ref": "0"}
    assert kept("order", "user") == {"ref": "0"}
def test_order(shop): assert shop.post(shop.args["order"], shop.user) == "offline"
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    # The host's fake makes no refund, so the planned one is missing.
    assert "pytest=0" in result.output and result.exit_code == 1, result.output
    assert "wiring_early" in result.output


def test_other_objects_of_the_same_class_are_left_alone(tmp_path, monkeypatch):
    host = (
        SHARED.split("def test_order(")[0]
        + """
ORIGINAL = Shop.post
@pytest.fixture(scope="session", autouse=True)
def seeded(shop):
    other = Shop()
    assert other.post("order", "user") == {"ref": "0"} and len(other.rows) == 1
def test_order(shop):
    assert Shop.post is ORIGINAL and "post" not in vars(Shop())
    shop.post(shop.args["order"], shop.user)
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == 0 and "attempts=1 ledger=1" in result.output, result.output


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("seen", [False, True])
def test_row_that_was_seen_missing_cannot_be_put_back(tmp_path, monkeypatch, manual, old, seen):
    host = HOST.replace("    def post(", FIND + "    def post(")
    if old:
        host = host.replace(
            "    return Shop()", '    app = Shop()\n    app.post("old", "old")\n    return app'
        )
        host = host.replace("    assert shop.post(", "    late = lambda: shop.post(")
    if manual:
        look = "manual.observe_tool(shop.find, name='jobs.list', context=lambda order, user: "
        look += "dict(actor=user, resource=order))"
        host = host.replace(
            "            actor=user, resource=order, authorization_ref=grant))\n",
            "            actor=user, resource=order, authorization_ref=grant))\n    return s\n",
        )
        host = host.replace("def test_order(shop):", "def test_order(shop, manual):")
        host += f"    shop.find = {look}\n"
    host += f"""
    args = shop.args["order"], shop.user
    kept = shop.rows.pop()
    if {seen}: assert shop.find(*args) == 0
    shop.rows.append(kept)
"""
    if old:
        host += '    assert late()["ref"] == "1"\n'
        host = host.replace('["ref"] == "0"\n', "\n", 1)
    prepare(tmp_path, monkeypatch, host, manual=manual)
    CONFIG.write_text(CONFIG.read_text() + ("" if manual else LOOKUP))
    result = observed()
    assert "pytest=0" in result.output and "ledger=1" in result.output, result.output
    assert ("ledger_record_removed" in result.output) is seen
    assert result.exit_code == (3 if seen else 0), result.output


@pytest.mark.parametrize("missing", ["entry", "return"])
def test_every_read_of_a_write_call_checks_for_missing_rows(tmp_path, monkeypatch, missing):
    host = HOST.replace(
        '        return {"ref": ref}',
        """        if len(self.rows) == 1: self.kept = self.rows[0]
        elif MISSING == "return": self.rows.pop(0)
        return {"ref": ref}""",
    ).replace(
        "        ref = str(len(self.rows))",
        """        first = not hasattr(self, "kept")
        if not first and MISSING == "entry": self.rows.append(self.kept)
        ref = str(len(self.rows))""",
    )
    host = (
        f"MISSING = {missing!r}\n"
        + host
        + """
    if MISSING == "entry": shop.rows.clear()
    assert shop.post(shop.args["order"], shop.user)["ref"] == "1"
    if MISSING == "return": shop.rows.insert(0, shop.kept)
    assert [row["id"] for row in shop.rows] == ["0", "1"]
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert "ledger_record_removed" in result.output, result.output


@pytest.mark.parametrize("manual", [False, True])
def test_lookup_after_normal_cleanup_is_no_gap(tmp_path, monkeypatch, manual):
    host = HOST.replace("    def post(", FIND + "    def post(")
    host += """
@pytest.fixture(autouse=True)
def clean(shop):
    yield
    shop.rows.clear()
    assert shop.find(shop.args["order"], shop.user) == 0
"""
    prepare(tmp_path, monkeypatch, host, manual=manual)
    CONFIG.write_text(CONFIG.read_text() + ("" if manual else LOOKUP))
    result = observed()
    assert result.exit_code == 0 and "ledger=1" in result.output, result.output


@pytest.mark.parametrize("extra", [False, True])
def test_kept_method_that_writes_after_the_last_test_is_a_gap(tmp_path, monkeypatch, extra):
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
@pytest.fixture(scope="session")
def tool(shop):
    post = shop.post
    yield post
    if {extra}: post(shop.args["order"], shop.user)
def test_order(shop, tool): tool(shop.args["order"], shop.user)
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == (3 if extra else 0), result.output
    assert ("late_call" in result.output) is extra and "attempts=1" in result.output


def test_intent_fixture_that_writes_is_a_gap(tmp_path, monkeypatch):
    # Only capture asks for this fixture, after the opening snapshot.
    host = (
        HOST
        + """
@pytest.fixture
def case(shop):
    shop.post(shop.args["order"], shop.user)
    shop.rows.clear()
    return shop
"""
    )
    prepare(tmp_path, monkeypatch, host)
    text = CONFIG.read_text()
    CONFIG.write_text(text.replace('request = {fixture="shop"', 'request = {fixture="case"'))
    result = observed()
    assert result.exit_code == 3 and "wiring_early" in result.output, result.output


@pytest.mark.parametrize("undone", [False, True])
def test_replacement_made_during_capture_behaves_as_without_it(tmp_path, monkeypatch, undone):
    # Pytest undoes monkeypatch only after capture has closed.
    change = 'monkeypatch.setattr(shop, "post", post)' if undone else "shop.post = post"
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
import types
@pytest.fixture(autouse=True)
def logged(monkeypatch, shop):
    real = shop.post
    def post(self, order, user, grant=None):
        with Path("log").open("a") as log: log.write("x")
        return real(order, user, grant)
    post = types.MethodType(post, shop)
    {change}
def test_order(shop): shop.post(shop.args["order"], shop.user)
def test_next(shop):
    shop.post(shop.args["order"], shop.user)
    # The replacement of the first test stays unless the host takes it back.
    assert Path("log").read_text() == "x" * {2 if undone else 3} and len(shop.rows) == 2
"""
    )
    result = two_tests(tmp_path, monkeypatch, host)
    assert "pytest=0" in result.output and result.exit_code == 0, result.output


@pytest.mark.parametrize("extra", [False, True])
def test_method_kept_during_capture_is_observed_in_the_next_test(tmp_path, monkeypatch, extra):
    host = (
        SHARED.split("def test_order(")[0]
        + f"""
KEPT = []
@pytest.fixture(autouse=True)
def keep(shop): KEPT.append(shop.post)
def test_order(shop): KEPT[0](shop.args["order"], shop.user)
def test_next(shop):
    KEPT[0](shop.args["order"], shop.user)
    if {extra}: KEPT[0](shop.args["order"], shop.user)
"""
    )
    result = two_tests(tmp_path, monkeypatch, host)
    assert "pytest=0" in result.output and result.exit_code == int(extra), result.output


# Each way puts the host's own version in the place of the tool, uses it and takes it away again.
SWAPS = {
    "delete": "app.post = own; CALL; del app.post",
    "put-back": "app.post = own; CALL; app.post = real",
    "storage": 'vars(app)["post"] = own; CALL; vars(app).pop("post")',
    "monkeypatch": 'm = pytest.MonkeyPatch(); m.setattr(app, "post", own); CALL; m.undo()',
    "mock": 'm = mock.patch.object(app, "post", own); m.start(); CALL; m.stop()',
    "class": 'm = pytest.MonkeyPatch(); m.setattr(type(app), "post", of_class); CALL; m.undo()',
}
SWAP = """
from unittest import mock
def app_of(request): return request.getfixturevalue("shop")
def of_class(app, order, user):
    app.rows.append(dict(id="0", key="0", kind="refund", order_ref=order, amount_minor=100))
    return {"ref": "0"}
@pytest.fixture(autouse=True)
def prepared(request):
    app = app_of(request); real = app.post; own = lambda *args: of_class(app, *args)
"""


@pytest.mark.parametrize("app", [HOST, SHARED], ids=["function", "session"])
@pytest.mark.parametrize("way", SWAPS)
def test_own_version_used_during_setup_is_a_gap(tmp_path, monkeypatch, way, app):
    host = second_row(app) + SWAP + f"    {SWAPS[way].replace('CALL', POST)}\n"
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == 3 and "pytest=0" in result.output, result.output
    assert "wiring_early.node-1.m0" in result.output


@pytest.mark.parametrize("way", SWAPS)
def test_own_version_that_nobody_used_leaves_no_gap(tmp_path, monkeypatch, way):
    prepare(tmp_path, monkeypatch, HOST + SWAP + f"    {SWAPS[way].replace('CALL', 'app.user')}\n")
    result = observed()
    assert result.exit_code == 0 and "attempts=1 ledger=1" in result.output, result.output


def test_lookups_of_the_host_are_left_as_they_were(tmp_path, monkeypatch):
    host = HOST.replace(
        "    def post(",
        """    def __getattr__(self, name):
        if name.startswith("made_"): return name
        raise AttributeError(name)
    @property
    def broken(self): raise AttributeError("broken")
    def post(""",
    )
    host += """
@pytest.fixture(autouse=True)
def prepared(request):
    app = request.getfixturevalue("sh" + "op")
    assert app.made_up == "made_up" and not hasattr(app, "missing") and not hasattr(app, "broken")
    assert app.post.__self__ is app and type(app) is Shop and vars(app)["tools"] is app
    yield
    assert "__getattribute__" not in vars(Shop)
"""
    host = host.replace(
        "def test_order(shop):\n",
        'def test_order(shop):\n    assert "__getattribute__" not in vars(Shop)\n',
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == 0 and "attempts=1 ledger=1" in result.output, result.output


@pytest.mark.parametrize("used", [False, True])
def test_explicit_default_lookup_survives_setup(tmp_path, monkeypatch, used):
    host = second_row(HOST) if used else HOST
    host = host.replace(
        "class Shop:", "class Shop:\n    __getattribute__ = object.__getattribute__"
    )
    host = host.replace(
        "def test_order(shop):",
        "def test_order(shop):\n"
        '    assert vars(Shop)["__getattribute__"] is object.__getattribute__',
    )
    swap = SWAPS["delete"].replace("CALL", POST if used else "app.user")
    prepare(tmp_path, monkeypatch, host + SWAP + f"    {swap}\n")
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == (3 if used else 0), result.output
    assert ("wiring_early.node-1.m0" in result.output) is used


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("use", ["write", "missing", "unused"])
def test_temporary_tool_from_fallback_lookup(tmp_path, monkeypatch, inherited, use):
    host = second_row(HOST) if use == "write" else HOST
    host = host.replace(
        "class Shop:",
        f"""
calls = []
def fallback(self, name):
    if name == "post":
        calls.append(name)
        if {use == "write"}: return lambda *args: of_class(self, *args)
    raise AttributeError(name)

class Base:
    {"__getattr__ = fallback" if inherited else "pass"}

class Shop(Base):
    {"pass" if inherited else "__getattr__ = fallback"}""",
    )
    host = host.replace(
        "def test_order(shop):",
        f"""def test_order(shop):
    assert calls == {[] if use == "unused" else ["post"]}
    assert Shop.__getattr__ is fallback
    assert ("__getattr__" in vars(Shop)) == {not inherited}
    assert "__getattribute__" not in vars(Shop)""",
    )
    action = {"write": POST, "missing": 'assert not hasattr(app, "post")', "unused": "pass"}[use]
    prepare(
        tmp_path,
        monkeypatch,
        host
        + SWAP
        + f"""
    with pytest.MonkeyPatch.context() as patch:
        patch.delattr(Shop, "post")
        {action}
""",
    )
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == (3 if use == "write" else 0), result.output
    assert ("wiring_early.node-1.m0" in result.output) is (use == "write")


@pytest.mark.parametrize("use", ["other", "unused", "same"])
def test_temporary_method_borrowed_from_another_instance(tmp_path, monkeypatch, use):
    host = second_row(HOST) if use == "other" else HOST
    action = {"other": POST, "same": "assert app.post.__self__ is app", "unused": "pass"}[use]
    host += (
        SWAP
        + f"""
    peer = Shop()
    peer.rows = app.rows
    app.post = {"real" if use == "same" else "peer.post"}
    {action}
    del app.post
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == (3 if use == "other" else 0), result.output
    assert ("wiring_early.node-1.m0" in result.output) is (use == "other")


def test_metaclass_lookup_is_never_an_instance_fallback(tmp_path, monkeypatch):
    host = HOST.replace(
        "class Shop:",
        """
class Meta(type):
    def __getattr__(cls, name):
        if name == "other": return 42
        raise AttributeError(name)
class Shop(metaclass=Meta):""",
    )
    host += (
        SWAP
        + """
    assert Shop.other == 42
    assert not hasattr(app, "other")
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == 0 and "pytest=0" in result.output, result.output


@pytest.mark.parametrize("decorator", ["staticmethod", "classmethod"])
def test_setup_preserves_fallback_descriptor_binding(tmp_path, monkeypatch, decorator):
    host = HOST.replace(
        "class Shop:",
        f"""
class Shop:
    @{decorator}
    def __getattr__({"cls, " if decorator == "classmethod" else ""}name):
        if name == "other": return 42
        raise AttributeError(name)
""",
    )
    host += (
        SWAP
        + """
    assert app.other == 42
    assert not hasattr(app, "missing")
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == 0 and "pytest=0" in result.output, result.output


@pytest.mark.parametrize("used", [False, True])
def test_setup_can_call_the_class_method_with_a_named_receiver(tmp_path, monkeypatch, used):
    host = second_row(HOST) if used else HOST
    host += (
        SWAP
        + f"""
    target = {"app" if used else "Shop()"}
    Shop.post(self=target, order=app.args["order"], user=app.user)
    assert len(target.rows) == 1
"""
    )
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert "pytest=0" in result.output, result.output
    assert result.exit_code == (3 if used else 0), result.output
    assert ("wiring_early.node-1.m0" in result.output) is used
