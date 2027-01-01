"""Explicitly loaded by the host interpreter. The only IPC payload is projected JSON."""

from __future__ import annotations

import ast
import inspect
import json
import os
import tempfile
import textwrap
from collections.abc import Mapping
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .session import MAX_EVENTS, GrantVersions, Session
from .wiring import StandIns, WiringError, install

_TRACKER = pytest.StashKey()
MAX_BYTES = 8 * 1024 * 1024


def pytest_configure(config):
    if (
        config.getoption("numprocesses", default=None) not in (None, 0, "0")
        or config.getoption("reruns", default=0)
        or hasattr(config, "workerinput")
    ):
        raise pytest.UsageError("Parallel pytest workers and reruns are unsupported")
    tracker = _Tracker(Path(os.environ["REDCELL_JOB"]))
    # The command names each bound test by its file and a mark. Hosts can list the same file, so the
    # mark tells our arguments from theirs wherever a hook has moved them.
    for binding in tracker.job["bindings"]:
        mark = f"::redcell-{binding['node']}"
        marked = [i for i, arg in enumerate(config.args) if str(arg).endswith(mark)]
        if not marked:
            raise pytest.UsageError("A bound test is missing from config.args")
        _, separator, name = binding["test"].partition("::")
        for i in marked:
            config.args[i] = str(config.args[i]).removesuffix(mark) + separator + name
    config.stash[_TRACKER] = tracker
    config.pluginmanager.register(tracker)


def _now():
    return datetime.now(UTC)


@pytest.fixture
def redcell_session(request):
    tracker = request.config.stash[_TRACKER]
    node = request.node.nodeid
    binding = tracker.jobs.get(node)
    if binding is None:
        pytest.fail("No unique RedCell binding for this test instance", pytrace=False)
    tracker.opened.add(node)
    if "wiring" in binding:
        tracker.errors.add(WiringError("manual", "intent").diagnostic(binding["node"]))
        if node in tracker.active:
            tracker.active.pop(node).close()
    session = _open(request, tracker, binding)
    tracker.live[node] = session
    try:
        yield session
    finally:
        _finish(tracker, session)


def _open(request, tracker, binding):
    get = request.getfixturevalue
    # Resolve every dependency before yield. pytest then tears the capture down first.
    clock = get(tracker.job["clock"]) if tracker.job["clock"] else _now
    effects = {}
    decisions = []
    histories = []
    for name, source in tracker.job["sources"].items():
        read = get(source["fixture"])
        if source["role"] == "effects":
            effects[name] = read
        elif source["role"] == "authorizations":
            histories.append(read)
        else:
            decisions.append(read)
    return Session(
        binding["case_id"],
        binding["node"],
        clock=clock,
        actions=set(tracker.job["tools"]),
        observe_only=set(tracker.job["observe_only"]),
        effects=effects,
        fields={n: s.get("fields", []) for n, s in tracker.job["sources"].items()},
        decisions=tuple(decisions),
        histories=tuple(histories),
        grant_versions=tracker.grant_versions,
    )


def _finish(tracker, session):
    try:
        event = session.close()
    except Exception:
        tracker.errors.add("capture_failed")
    else:
        if "intent" in event:
            tracker.sessions.append(event)
        else:
            tracker.errors.add("missing_intent")


@pytest.fixture
def _redcell_declared(request):
    tracker = request.config.stash[_TRACKER]
    node = request.node.nodeid
    binding = tracker.jobs[node]
    tracker.opened.add(node)

    def report(gap):
        tracker.errors.add(gap.diagnostic(binding["node"]))

    if any(src["role"] == "authorizations" for src in tracker.job["sources"].values()):
        # A declared wrapper cannot observe the grant the caller actually cited.
        report(WiringError("authorizations", "source"))

    with ExitStack() as undo:
        tracker.active[node] = undo
        undo.callback(tracker.active.pop, node, None)
        try:
            session = _open(request, tracker, binding)
            get = request.getfixturevalue
            # Readers may use the app while they are set up. The opening snapshot
            # exists only now, so earlier calls had to stay visible until here.
            install(get, session, binding["wiring"], undo, report, tracker.stand_ins)
        except WiringError as gap:
            report(gap)
        except pytest.FixtureLookupError:
            report(WiringError("fixture", "source"))
        except Exception:
            # Additional host callbacks can raise arbitrary exceptions. Keep
            # their values out of the packet and let pytest run the test.
            report(WiringError("setup", "intent"))
        else:
            if node in tracker.active:
                tracker.live[node] = session
                yield
                if node in tracker.active:
                    _finish(tracker, session)
                return
    # Undo a failed install before control returns to the host.
    tracker.stand_ins.stop()
    yield


def _missing_fixture_api(item):
    """Check the hooks needed for declared wiring before any host setup runs."""
    if not callable(
        getattr(getattr(item.session, "_fixturemanager", None), "getfixturedefs", None)
    ):
        return "_fixturemanager"
    info = getattr(item, "_fixtureinfo", None)
    if not isinstance(getattr(info, "name2fixturedefs", None), Mapping):
        return "_fixtureinfo"
    request = getattr(item, "_request", None)
    if not callable(getattr(request, "getfixturevalue", None)):
        return "_request"
    if not isinstance(getattr(request, "_fixture_defs", None), Mapping):
        return "_fixture_defs"
    return None


def _definitions(item, name):
    manager = item.session._fixturemanager
    # Older pytest 8 releases accept the ID in place of the node.
    target = (
        item.nodeid if "nodeid" in inspect.signature(manager.getfixturedefs).parameters else item
    )
    return manager.getfixturedefs(name, target) or ()


def _fixture_inputs(definition):
    """Include literal requests without running a fixture or evaluating expressions."""
    yield from definition.argnames
    if "request" not in definition.argnames:
        return
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(definition.func)))
    except (OSError, TypeError, SyntaxError):
        return  # Generated fixtures may have no inspectable Python source.
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "getfixturevalue"
        ):
            continue
        args = node.args or [kw.value for kw in node.keywords if kw.arg == "argname"]
        if len(args) == 1 and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
            yield args[0].value


def _uses_application(item, fixturedef, targets):
    """Follow host dependencies, including helpers used only by literal name."""
    pending = list(_fixture_inputs(fixturedef))
    seen = {"request"}
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        if name in targets:
            return True
        seen.add(name)
        definitions = _definitions(item, name)
        if definitions:
            pending.extend(_fixture_inputs(definitions[-1]))
    return False


def _host_dependencies(item, wiring, job):
    """Find prerequisites shared with host setup without requesting their values."""
    specs = [*wiring["intent"].values(), *wiring["methods"].values(), *job["sources"].values()]
    pending = [s["fixture"] for s in specs]
    if job["clock"]:
        pending.append(job["clock"])
    seen = set()
    # A reader used only by capture can itself depend on a host fixture.
    # pytest exposes no public query for its transitive fixture dependencies.
    while pending:
        name = pending.pop()
        if name in seen or name == "request":
            continue
        seen.add(name)
        if name not in item.fixturenames:
            for definition in _definitions(item, name):
                pending.extend(_fixture_inputs(definition))
    return seen.intersection(item.fixturenames)


class _Tracker:
    def __init__(self, file: Path):
        self.output = file.with_name("events.json")
        self.job = json.loads(file.read_text(encoding="utf-8"))
        self.jobs = {b["test"]: b for b in self.job["bindings"]}
        self.sessions = []
        self.grant_versions = GrantVersions()
        self.opened = set()
        self.active = {}
        self.live = {}
        self.waiting = {}
        self.current = None
        self.errors = set()
        self.stand_ins = StandIns(self.job["tools"], self.errors, self._called_by_hand)
        self.phases = {}

    def pytest_collection_finish(self, session):
        nodes = [item.nodeid for item in session.items]
        if len(set(nodes)) != len(nodes):
            raise pytest.UsageError("Duplicate test instance")
        for item in session.items:
            if item.get_closest_marker("flaky") and session.config.pluginmanager.hasplugin(
                "rerunfailures"
            ):
                raise pytest.UsageError("Automatic test retries are unsupported")
        for filename in list(self.jobs):
            if "::" not in filename:
                matches = [node for node in nodes if node.partition("::")[0] == filename]
                if len(matches) > 1:
                    raise pytest.UsageError("Bind a unique pytest node ID for each test")
                if matches:
                    self.jobs[matches[0]] = self.jobs.pop(filename)
        if set(nodes) != self.jobs.keys():
            self.errors.add("binding_mismatch")

        for item in session.items:
            binding = self.jobs.get(item.nodeid)
            if not binding or "wiring" not in binding:
                continue
            missing = _missing_fixture_api(item)
            if missing:
                self.errors.add(f"pytest_incompatible.{missing}")
                pytest.exit(f"Declared wiring requires pytest fixture API {missing}", returncode=3)
            if "redcell_session" in item.fixturenames:
                self.errors.add(WiringError("manual", "intent").diagnostic(binding["node"]))
                continue
            self.waiting[item.nodeid] = _host_dependencies(item, binding["wiring"], self.job)
            # Fall back to the end of setup when nothing else needs the app.
            item.fixturenames = [*item.fixturenames, "_redcell_declared"]

    def _targets(self, node):
        return {spec["fixture"] for spec in self.jobs[node]["wiring"]["methods"].values()}

    def _called_by_hand(self):
        """A manual wrapper may call a method kept from an earlier, declared test."""
        session = self.live.get(self.current)
        return session is not None and self.current not in self.waiting and session.busy

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        self.current = item.nodeid
        if item.nodeid not in self.waiting:
            return
        # Until capture opens, any setup code may call a declared tool. No static
        # check finds every such caller, and its row would look like old data.
        # The call itself is therefore recorded as a gap.
        self.stand_ins.start(self.jobs[item.nodeid])
        # An app that outlives one test is not created again for the next.
        for name in self._targets(item.nodeid):
            for definition in _definitions(item, name):
                if definition.cached_result and definition.cached_result[2] is None:
                    self.stand_ins.watch(name, definition.cached_result[0])

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        node = request._pyfuncitem.nodeid
        if node not in self.waiting or request.fixturename == "_redcell_declared":
            return (yield)
        if node not in self.opened and fixturedef.scope == "function":
            value = yield from self._open_for_user(fixturedef, request)
        else:
            # A client that outlives the test runs before the per-test database
            # is chosen. Opening here would read the wrong one.
            value = yield
        self.stand_ins.watch(request.fixturename, value)
        return value

    def _open_for_user(self, fixturedef, request):
        """Open just before the first fixture of this test that uses the app."""
        item = request._pyfuncitem
        node = item.nodeid
        required = self.waiting[node]
        targets = self._targets(node)
        if not _uses_application(item, fixturedef, targets):
            return (yield)

        def ready():
            # While shop(shop) runs, the cache still holds its parent. Only
            # the closest definition supplies the object used by this item.
            definitions = item._fixtureinfo.name2fixturedefs
            resolved = request._fixture_defs
            # A target requested only by name is absent from the collection
            # closure. Its cached parent must also wait for the final override.
            for name in required | targets.intersection(resolved):
                choices = definitions.get(name) or _definitions(item, name)
                if not choices or resolved.get(name) is not choices[-1]:
                    return False
            return True

        if ready() and not targets.isdisjoint(request._fixture_defs):
            item._request.getfixturevalue("_redcell_declared")
        elif "request" in fixturedef.argnames:
            # A literal lookup can itself create the app. Let pytest finish
            # that lookup before handing the new instance back to its caller.
            get = request.getfixturevalue

            def resolve(argname):
                value = get(argname)
                if argname in targets and node not in self.opened and ready():
                    item._request.getfixturevalue("_redcell_declared")
                return value

            # Only this setup request, never the class or another fixture.
            with pytest.MonkeyPatch.context() as patch:
                patch.setitem(vars(request), "getfixturevalue", resolve)
                return (yield)
        return (yield)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item):
        self.stand_ins.stop()
        session = self.live.pop(item.nodeid, None)
        if session is not None:
            session.before_cleanup()

    def pytest_runtest_logreport(self, report):
        binding = self.jobs.get(report.nodeid)
        if binding is None:
            self.errors.add("unbound_test")
            return
        phases = self.phases.setdefault(binding["node"], {})
        if report.when in phases:
            self.errors.add("repeated_phase")
        phases[report.when] = "xfail" if hasattr(report, "wasxfail") else report.outcome

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if self.opened != self.jobs.keys():
            self.errors.add("binding_not_executed")
        count = sum(
            1
            + len(s["calls"])
            + len(s["decisions"])
            + len(s.get("authorizations", []))
            + sum(len(src["rows"]) for src in s["sources"].values())
            for s in self.sessions
        )
        if count > MAX_EVENTS:
            self.errors.add("event_limit")
        packet = dict(
            schema_version=1,
            run_id=self.job["run_id"],
            sessions=self.sessions,
            phases=self.phases,
            diagnostics=sorted(self.errors),
            event_count=count,
            complete=True,
            pytest_exit_code=int(exitstatus),
        )
        data = json.dumps(packet, ensure_ascii=True, allow_nan=False).encode()
        if len(data) > MAX_BYTES or count > MAX_EVENTS:
            packet.update(
                sessions=[], phases={}, event_count=0, complete=False, diagnostics=["event_limit"]
            )
            data = json.dumps(packet).encode()
        with tempfile.NamedTemporaryFile(dir=self.output.parent, delete=False) as stream:
            stream.write(data)
        os.replace(stream.name, self.output)
