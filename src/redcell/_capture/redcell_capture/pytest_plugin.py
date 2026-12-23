"""Explicitly loaded by the host interpreter. The only IPC payload is projected JSON."""

from __future__ import annotations

import inspect
import json
import os
import tempfile
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .session import MAX_EVENTS, GrantVersions, Session
from .wiring import WiringError, install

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
            install(request.getfixturevalue, session, binding["wiring"], undo, report)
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
    # A failed install must roll back before the original function fixtures run.
    yield


def _host_dependencies(item, wiring, job):
    """Find prerequisites shared with host setup without requesting their values."""
    specs = [*wiring["intent"].values(), *wiring["methods"].values(), *job["sources"].values()]
    pending = [s["fixture"] for s in specs]
    if job["clock"]:
        pending.append(job["clock"])
    seen = set()
    # A reader used only by capture can itself depend on a host fixture.
    # pytest exposes no public query for its transitive fixture dependencies.
    manager = item.session._fixturemanager
    # Older pytest 8 releases accept the ID in place of the node.
    target = (
        item.nodeid if "nodeid" in inspect.signature(manager.getfixturedefs).parameters else item
    )
    while pending:
        name = pending.pop()
        if name in seen or name == "request":
            continue
        seen.add(name)
        if name not in item.fixturenames:
            for definition in manager.getfixturedefs(name, target) or ():
                pending.extend(definition.argnames)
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
        self.errors = set()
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
            if "redcell_session" in item.fixturenames:
                self.errors.add(WiringError("manual", "intent").diagnostic(binding["node"]))
                continue
            self.waiting[item.nodeid] = _host_dependencies(item, binding["wiring"], self.job)
            # Fall back to the end of setup when nothing else needs the app.
            item.fixturenames = [*item.fixturenames, "_redcell_declared"]

    @pytest.hookimpl(tryfirst=True)
    def pytest_fixture_setup(self, request):
        # pytest has resolved this fixture's dependencies, but its body has
        # not yet run. A dependent seed fixture may itself call the tool.
        if not self.waiting or request.fixturename == "_redcell_declared":
            return
        # Use the test's request even if the next fixture has a wider scope.
        # Its completed fixtures are local to this item, unlike cached_result.
        item = request._pyfuncitem
        node = item.nodeid
        required = self.waiting.get(node)
        if not required or node in self.opened:
            return
        # While an override such as shop(shop) runs, the cache still holds
        # its parent. Only the closest definition supplies the test's object.
        definitions = item._fixtureinfo.name2fixturedefs
        if all(
            definitions.get(name) and request._fixture_defs.get(name) is definitions[name][-1]
            for name in required
        ):
            item._request.getfixturevalue("_redcell_declared")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item):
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
