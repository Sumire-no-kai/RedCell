"""Explicitly loaded by the host interpreter. The only IPC payload is projected JSON."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .session import MAX_EVENTS, GrantVersions, Session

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
    session = Session(
        binding["case_id"],
        binding["node"],
        clock=clock,
        actions=set(tracker.job["tools"]),
        observe_only=set(tracker.job["observe_only"]),
        effects=effects,
        fields={n: s.get("fields", []) for n, s in tracker.job["sources"].items()},
        decisions=tuple(decisions),
        histories=tuple(histories),
        case_action=binding["case_action"],
        grant_versions=tracker.grant_versions,
    )
    try:
        yield session
    finally:
        try:
            event = session.close()
        except Exception:
            tracker.errors.add("capture_failed")
        else:
            if "intent" in event:
                tracker.sessions.append(event)
            else:
                tracker.errors.add("missing_intent")


class _Tracker:
    def __init__(self, file: Path):
        self.output = file.with_name("events.json")
        self.job = json.loads(file.read_text(encoding="utf-8"))
        self.jobs = {b["test"]: b for b in self.job["bindings"]}
        self.sessions = []
        self.grant_versions = GrantVersions()
        self.opened = set()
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
