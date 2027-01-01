"""One selected pytest execution. The host and reviewer never share an interpreter."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import StrictBool, StrictInt

from redcell._base import RedCellModel
from redcell.integration.align import Alignment, IncompleteCaptureError, align
from redcell.integration.artifacts import RunArtifacts, Suite, bounded, decode
from redcell.integration.history import Baseline, compare_suite
from redcell.integration.project import Settings, Wiring, input_path
from redcell.integration.status import check_code
from redcell.regression._evidence_v3 import Expectations, Observations
from redcell.regression._shop_records import Identifier, InvalidEvidenceError
from redcell.shop_review import GenericReview, evaluate_files

if TYPE_CHECKING:
    from redcell.regression.evidence_compare import EvidenceComparison

PLUGIN = Path(__file__).resolve().parents[1] / "_capture"
MAX_PACKET = 8 * 1024 * 1024
Outcome = Literal["passed", "failed", "skipped", "xfail"]


class Packet(RedCellModel):
    schema_version: Literal[1]
    run_id: Identifier
    sessions: list[dict[str, Any]]
    phases: dict[Identifier, dict[Literal["setup", "call", "teardown"], Outcome]]
    diagnostics: list[Identifier]
    event_count: StrictInt
    complete: StrictBool
    pytest_exit_code: StrictInt


@dataclass(frozen=True)
class Result:
    review: GenericReview
    aligned: Alignment
    packet: Packet | None
    comparison: EvidenceComparison | None
    previous: Suite | None
    status: str
    check: str
    code: int
    diagnostics: tuple[str, ...]
    artifacts: RunArtifacts
    wiring_notes: tuple[str, ...] = ()


class NoCaptureError(IncompleteCaptureError):
    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code


def _launch(project: Path, settings: Settings, job: dict, directory: Path) -> Packet:
    assert settings.pytest
    with TemporaryDirectory(dir=directory) as tmp:
        request = Path(tmp) / "job.json"
        request.write_text(json.dumps(job), encoding="utf-8")
        pythonpath = str(PLUGIN)
        if "PYTHONPATH" in os.environ:
            pythonpath += os.pathsep + os.environ["PYTHONPATH"]
        env = dict(
            os.environ,
            PYTHONPATH=pythonpath,
            PYTHONDONTWRITEBYTECODE="1",
            REDCELL_JOB=str(request),
        )
        command = [
            str(project / settings.pytest.python),
            "-m",
            "pytest",
            "--rootdir=.",
            "-p",
            "no:cacheprovider",
            "-p",
            "redcell_capture.pytest_plugin",
            # Name each file and a neutral mark. The job file carries the exact node IDs.
            *[f"{b['test'].partition('::')[0]}::redcell-{b['node']}" for b in job["bindings"]],
        ]
        # Host stdout, pytest tracebacks and captured logging may hold real values.
        with subprocess.Popen(
            command,
            cwd=project,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        ) as child:
            try:
                rc = child.wait(timeout=settings.pytest.timeout_seconds)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                if child.poll() is None:
                    if os.name == "posix":
                        os.killpg(child.pid, signal.SIGKILL)
                    else:
                        child.kill()
                child.wait()
                reason = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "interrupted"
                raise NoCaptureError(3, reason) from None
        output = request.with_name("events.json")
        target_error = "Check pytest target, config.args changes, plugins and worker options"
        if not output.exists():
            if rc == 4:
                raise NoCaptureError(4, target_error)
            raise NoCaptureError(1 if rc == 1 else 3, f"missing_capture pytest={rc}")
        packet = decode(bounded(output, MAX_PACKET), Packet)
        if packet.run_id != job["run_id"]:
            raise InvalidEvidenceError("Capture identity mismatch")
        if packet.pytest_exit_code != rc:
            # A plugin can fail the process after pytest_sessionfinish wrote the packet.
            if rc == 0:
                raise InvalidEvidenceError("Capture pytest status mismatch")
            packet.pytest_exit_code = rc
            packet.diagnostics.append("pytest_exit_changed")
        elif rc == 4:
            raise NoCaptureError(4, target_error)
        if not packet.complete:
            raise NoCaptureError(1 if rc == 1 else 3, f"capture_incomplete pytest={rc}")
        return packet


def _execution(packet: Packet, job: dict) -> tuple[str, bool]:
    expected = {b["node"]: b["case_id"] for b in job["bindings"]}
    if packet.phases.keys() - expected.keys():
        raise InvalidEvidenceError("Unexpected test identity")
    if "pytest_exit_changed" in packet.diagnostics:
        return "failed", True
    if any(p.get("call") == "failed" for p in packet.phases.values()):
        return "failed", True
    if any("failed" in p.values() for p in packet.phases.values()):
        return "fixture_error", False
    if packet.pytest_exit_code == 1:
        return "failed", True
    if packet.pytest_exit_code or packet.phases.keys() != expected.keys():
        return "not_executed", False
    complete = {"setup": "passed", "call": "passed", "teardown": "passed"}
    if any(p != complete for p in packet.phases.values()):
        return "skipped", False
    return "passed", False


def _position(wiring: Wiring, reason: str, field: str, segment: int) -> str | None:
    """Name the configured path behind a diagnostic, or None if there is no such position."""
    if field in ("source", "intent"):
        return field
    segments = []
    if field in ("actor", "resource", "request"):
        spec = getattr(wiring.intent, field)
        path = f"intent.{field} · {spec.fixture}"
        if spec.path:
            path += "." + spec.path
            segments = spec.path.split(".")
    elif re.fullmatch(r"m\d+", field) and int(field[1:]) < len(wiring.methods):
        name, method = list(wiring.methods.items())[int(field[1:])]
        path = f"{name} · {method.fixture}.{method.patch}"
        segments = method.patch.split(".")
        if reason == "wiring_arguments":
            path += f" · {method.resource_arg}, {method.actor_arg or 'intent'}"
        elif reason == "wiring_result":
            path += f" · result_key={method.result_key}"
            segments = (method.result_key or "").split(".")
    else:
        return None
    if reason in ("wiring_path", "wiring_result") and segment < len(segments):
        path += f" · 无法读取 {segments[segment]}"
    return path


def _wiring_notes(
    settings: Settings, diagnostics: list[str], review: GenericReview | None = None
) -> tuple[str, ...]:
    """Resolve host positions only against verified configuration, never host error text."""
    notes = []
    if any(code.startswith("pytest_incompatible.") for code in diagnostics):
        notes.append(
            "当前 pytest 缺少声明式接线所需的夹具接口。"
            "测试尚未开始，请检查宿主 pytest 版本或改用手工接线。"
        )
    findings = {case.case_id: case for case in review.cases} if review else {}
    for index, binding in enumerate(settings.bindings, 1):
        wiring = binding.wiring
        if not wiring:
            continue
        prefix = f"{binding.case_id} · {', '.join(wiring.methods)}"
        if any(m.actor_from for m in wiring.methods.values()):
            notes.append(f"{prefix} · 主体未独立核对，调用主体沿用意图。")
        case = findings.get(binding.case_id)
        grant_gap = f"wiring_authorizations.node-{index}.source.0"
        if grant_gap in diagnostics:
            notes.append(
                f"{prefix} · 已配置 authorizations，声明接线无法核实调用的授权引用。"
                "即使调用未引用授权，也请改用 redcell_session 手工接线。"
            )
        elif case and any("authorization" in gap for gap in case.gaps):
            notes.append(f"{prefix} · 声明接线无法传递调用的授权引用。依赖授权时请改用手工接线。")
        if case and (case.effect != "satisfied" or "missing_attempt" in case.gaps):
            notes.append(
                f"{prefix} · 检查方法是否已缓存。开场快照后夹具写入也计入新增记录，"
                "请在来源初始化时准备旧数据，或改用手工接线。"
            )
        for code in diagnostics:
            match = re.fullmatch(rf"(wiring_[^.]*)\.node-{index}\.([^.]*)\.(\d+)", code)
            if not match or code == grant_gap:
                continue
            reason, field, segment = match.groups()
            position = _position(wiring, reason, field, int(segment))
            if position is None:
                continue
            hint = "请核对夹具和普通同步实例方法，或改用 redcell_session 手工接线。"
            if reason == "wiring_early":
                # Manual wiring would not notice the call at all, so do not suggest it.
                hint = (
                    "测试准备阶段调用过这个写入工具，或在应用夹具返回后才建立、替换了它，"
                    "期间的写入无法归到本次测试。请让应用夹具返回时工具已经就位。"
                    "旧数据请直接写进测试库或放进应用夹具，要检查的调用请放进测试体。"
                )
            notes.append(f"{prefix} · {reason} · {position} · {hint}")
    return tuple(notes)


def _capture(
    project: Path, settings: Settings, artifacts: RunArtifacts, expected: Path, run_id: str
):
    suite = settings.suites[0]
    assert settings.pytest
    if not Path(settings.pytest.python).is_absolute():
        input_path(project, settings.pytest.python, python=True)
    for binding in settings.bindings:
        input_path(project, binding.test.partition("::")[0])
    plan = decode(bounded(expected), Expectations)
    job = settings.job(plan, run_id)
    packet = _launch(project, settings, job, artifacts.directory)
    status, failed = _execution(packet, job)
    if not packet.sessions:
        details = " ".join([*packet.diagnostics, *_wiring_notes(settings, packet.diagnostics)])
        raise NoCaptureError(
            1 if failed else 3, f"{status} pytest={packet.pytest_exit_code} no_session {details}"
        )
    if settings.clock and any(
        s.get("start") is not None and s["start"] == s.get("end") for s in packet.sessions
    ):
        raise InvalidEvidenceError("采集时钟没有前进。请去掉 [clock]，使用系统时钟后重试。")
    events = dict(
        schema_version=1,
        project_id=settings.project_id,
        run_id=run_id,
        app_version="unversioned",
        sessions=packet.sessions,
    )
    aligned = align(
        plan,
        events,
        run_id=run_id,
        tools=settings.tools,
        observe_only=settings.observe_only,
        fields={name: set(s.fields) for name, s in settings.sources.items()},
    )
    bindings = {b["node"]: b["case_id"] for b in job["bindings"]}
    for c in aligned.coverage:
        if bindings.get(c.node) != c.case_id:
            raise InvalidEvidenceError("Unexpected binding")
    count = sum(
        1
        + len(s["calls"])
        + len(s["decisions"])
        + len(s.get("authorizations", []))
        + sum(len(src["rows"]) for src in s["sources"].values())
        for s in packet.sessions
    )
    if count != packet.event_count or count > 10000:
        raise NoCaptureError(1 if failed else 3, "incomplete_event_count")
    diagnostics = list(packet.diagnostics)
    if {c.case_id for c in aligned.coverage} != {c.case_id for c in plan.cases}:
        diagnostics.append("missing_binding")
    if any(c.undeclared for c in aligned.coverage):
        diagnostics.append("undeclared")
    observed = artifacts.seal(
        suite.name, aligned.observations.model_dump_json(exclude_none=True).encode(), run_id=run_id
    )
    return observed, aligned, packet, status, failed, diagnostics


def run_suite(
    project: Path,
    settings: Settings,
    artifacts: RunArtifacts,
    expected: Path,
    baseline: Baseline | None,
) -> Result:
    suite = settings.suites[0]
    run_id = suite.run_id or uuid4().hex
    if suite.observations:
        observed = artifacts.seal(
            suite.name, input_path(project, suite.observations), run_id=run_id
        )
        aligned = Alignment(decode(bounded(observed), Observations), [])
        packet, status, failed, diagnostics = None, "imported", False, []
    else:
        observed, aligned, packet, status, failed, diagnostics = _capture(
            project, settings, artifacts, expected, run_id
        )
    review = evaluate_files(expected, observed, run_id=run_id)
    if not isinstance(review, GenericReview):
        raise InvalidEvidenceError("Expected v3 review")
    code = check_code(
        review.cases,
        check=suite.check,
        has_decisions=any(c.decision_count for c in aligned.coverage)
        or any(
            a.decision is not None for op in aligned.observations.operations for a in op.attempts
        ),
        incomplete=bool(aligned.incomplete or diagnostics or status not in ("passed", "imported")),
        host_failed=failed,
    )
    comparison = None
    previous = None
    if baseline:
        previous = baseline.manifest.suites[suite.name]
        comparison, code = compare_suite(baseline, expected.parent, review, suite.check, code)
    artifacts.save_review(
        suite.name,
        review,
        coverage=aligned.coverage,
        check=suite.check,
        exit_code=code,
        comparison=comparison,
        scope_sha256=settings.scope_digest(),
        pytest_exit_code=packet.pytest_exit_code if packet else None,
        execution_status=status,
        diagnostics=diagnostics,
        phases=packet.phases if packet else None,
    )
    return Result(
        review,
        aligned,
        packet,
        comparison,
        previous,
        status,
        suite.check,
        code,
        tuple(diagnostics),
        artifacts,
        _wiring_notes(settings, diagnostics, review),
    )
