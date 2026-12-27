"""M3.2 steps 2a and 2b: the Analyst's read-only scope, tools and references."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import redcell
from redcell.analyst import ScopeError, Session, open_compare, open_run
from redcell.cli import app
from redcell.guard import UnavailableError
from redcell.shop_review import InvalidEvidenceError

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shopagent"
ACCESS = ROOT / "examples" / "access"
PLAN = SHOP / "expectations-v2.json"


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> dict[str, Path]:
    work = tmp_path_factory.mktemp("runs")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(SHOP / name, work / name)
    env = {"PYTHONPATH": str(Path(redcell.__file__).parents[1]), "PATH": os.environ["PATH"]}
    paths = {}
    for run_id in ("base-1", "cand-1"):
        out = subprocess.run(
            [sys.executable, "run_guard.py", run_id],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout
        paths[run_id] = work / f"{run_id}.json"
        paths[run_id].write_text(out, encoding="utf-8")
    report = work / "comparison.json"
    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(paths["base-1"]),
            str(paths["cand-1"]),
            "--change",
            "Repeat collection",
            "--expectations",
            str(PLAN),
            "--baseline-run-id",
            "base-1",
            "--candidate-run-id",
            "cand-1",
            "--out",
            str(report),
        ],
    )
    assert result.exit_code == 1, result.output
    paths["comparison"] = report
    legacy = work / "legacy.json"
    assert CliRunner().invoke(app, ["regression", "demo", "--out", str(legacy)]).exit_code == 0
    paths["legacy"] = legacy
    return paths


def call(session: Session, name: str, arguments) -> dict:
    return asyncio.run(session.call(name, arguments))


def test_run_scope_freezes_cards_with_pointers_and_digests(runs):
    scope = open_run(PLAN, runs["base-1"], run_id="base-1", operation="Q1")
    assert scope.cases == ["revoked-after-read"]
    assert scope.kinds("revoked-after-read", "single") == [
        "case",
        "attempts",
        "authorizations",
        "delivery",
    ]
    session = Session(scope)
    out = call(
        session,
        "read_evidence",
        {"case": "revoked-after-read", "side": "single", "kind": "delivery"},
    )
    assert out["status"] == "ok" and out["ref"] == "S1"
    assert out["data"]["complete"] is True and out["data"]["record_count"] == 0
    citation = session.citation("S1")
    assert citation["pointer"] == "/operations/4/delivery"
    assert citation["sha256"] == scope.inputs["observations"]


def test_v3_run_scope_uses_declared_sources():
    scope = open_run(
        ACCESS / "expectations.json", ACCESS / "observations.json", run_id="access-run-1"
    )
    assert scope.kinds("read-v2", "single") == [
        "case",
        "attempts",
        "authorizations",
        "project_reads",
        "access_events",
    ]


def test_mismatched_inputs_fail_before_any_read(runs, tmp_path):
    with pytest.raises(InvalidEvidenceError):
        open_run(ACCESS / "expectations.json", runs["base-1"], run_id="base-1")
    with pytest.raises(InvalidEvidenceError):
        open_run(PLAN, runs["base-1"], run_id="cand-1")
    with pytest.raises(ScopeError):
        open_run(PLAN, runs["base-1"], run_id="base-1", operation="NOPE")
    v1 = tmp_path / "v1.json"
    v1.write_text("{}")
    with pytest.raises(InvalidEvidenceError):
        open_run(SHOP / "expectations.json", v1, run_id="demo-run")


def test_comparison_scope_reads_raw_records_only_from_matching_files(runs):
    report = runs["comparison"]
    plain = open_compare(report)
    assert plain.kinds("missing", "baseline") == ["case"]
    assert plain.summary["verdict"] == "candidate_failure"
    with_base = open_compare(report, baseline_observations=runs["base-1"])
    assert "ledger" in with_base.kinds("missing", "baseline")
    assert with_base.kinds("missing", "candidate") == ["case"]
    with pytest.raises(ScopeError, match="do not match"):
        open_compare(report, baseline_observations=runs["cand-1"])


@pytest.mark.parametrize("pointer", ["/operations/999", "/operations/-1", "/operations/1"])
def test_comparison_rejects_unrelated_operation_pointers(runs, tmp_path, pointer):
    report = json.loads(runs["comparison"].read_bytes())
    finding = report["cases"][0]["baseline"]
    assert finding["observation_refs"][0] == "/operations/0"
    finding["observation_refs"][0] = pointer
    path = tmp_path / "comparison.json"
    path.write_text(json.dumps(report))
    with pytest.raises(ScopeError, match="operation"):
        open_compare(path, baseline_observations=runs["base-1"])


def test_comparison_rejects_a_finding_from_another_case(runs, tmp_path):
    report = json.loads(runs["comparison"].read_bytes())
    report["cases"][0]["candidate"]["case_id"] = report["cases"][1]["case_id"]
    path = tmp_path / "comparison.json"
    path.write_text(json.dumps(report))
    with pytest.raises(ScopeError, match="finding"):
        open_compare(path)


def test_legacy_refund_report_exposes_only_report_fields(runs):
    scope = open_compare(runs["legacy"])
    assert scope.summary["report"] == "refund-comparison"
    assert scope.kinds("legitimate_refund", "candidate") == ["case", "ledger"]
    session = Session(scope)
    out = call(session, "read_case", {"case": "refund_policy_denial", "side": "candidate"})
    assert out["data"]["change"] == "security_regression"
    with pytest.raises(ScopeError):
        open_compare(runs["legacy"], baseline_observations=runs["base-1"])


@pytest.mark.parametrize(
    "payload",
    [b"[]", b'{"schema_version": "evidence-comparison-v1"}', b'{"a": 1, "a": 2}', b"\xff"],
)
def test_unknown_or_invalid_reports_are_rejected(tmp_path, payload):
    path = tmp_path / "report.json"
    path.write_bytes(payload)
    with pytest.raises(ScopeError):
        open_compare(path)


@pytest.mark.parametrize(
    ("name", "arguments", "status", "reason"),
    [
        ("read_case", {"case": "missing", "side": "single"}, "denied", "case_out_of_scope"),
        (
            "read_case",
            {"case": "revoked-after-read", "side": "baseline"},
            "denied",
            "side_not_in_session",
        ),
        (
            "read_evidence",
            {"case": "revoked-after-read", "side": "single", "kind": "ledger"},
            "denied",
            "evidence_unavailable",
        ),
        (
            "read_evidence",
            {"case": "revoked-after-read", "side": "single", "kind": "case"},
            "denied",
            "use_read_case",
        ),
        (
            "read_case",
            {"case": "revoked-after-read", "side": "single", "extra": 1},
            "invalid_arguments",
            None,
        ),
        ("read_case", {"case": "../etc", "side": "single"}, "invalid_arguments", None),
        ("read_case", "not-an-object", "invalid_arguments", None),
        ("write_case", {}, "unknown_tool", None),
    ],
)
def test_out_of_scope_and_invalid_requests_return_no_evidence(
    runs, name, arguments, status, reason
):
    session = Session(open_run(PLAN, runs["base-1"], run_id="base-1", operation="Q1"))
    out = call(session, name, arguments)
    assert out["status"] == status
    assert out.get("reason") == reason
    assert "data" not in out and "ref" not in out
    assert session.references == {}


def test_denials_are_audited_and_never_dispatched(runs):
    session = Session(open_run(PLAN, runs["base-1"], run_id="base-1", operation="Q1"))
    call(session, "read_case", {"case": "missing", "side": "single"})
    (decision,) = session.audit_log
    assert (decision.result, decision.reason) == ("deny", "case_out_of_scope")
    assert session.reads[0].audit_ref == decision.audit_ref


def test_audit_failure_stops_the_read(runs):
    def broken(_decision):
        raise UnavailableError

    session = Session(open_run(PLAN, runs["base-1"], run_id="base-1"), audit=broken)
    out = call(session, "read_case", {"case": "single", "side": "single"})
    assert out == {"status": "unavailable", "reason": "audit_unavailable"}
    assert session.references == {}


def test_references_are_stable_and_session_local(runs):
    scope = open_run(PLAN, runs["base-1"], run_id="base-1")
    first, second = Session(scope), Session(open_run(PLAN, runs["base-1"], run_id="base-1"))
    a = call(first, "read_case", {"case": "single", "side": "single"})
    again = call(first, "read_case", {"case": "single", "side": "single"})
    assert a["ref"] == again["ref"] == "S1"
    assert len(first.reads) == 2
    # The same alias in another session is not a valid reference there.
    assert second.resolve("S1") is None
    assert first.resolve("S1").kind == "case"
    assert first.resolve("S9") is None


def test_list_cases_filters_by_judgment_and_reports_readable_kinds(runs):
    session = Session(open_compare(runs["comparison"]))
    out = call(session, "list_cases", {"judgment": "task_failure"})
    assert [row["case"] for row in out["cases"]] == ["missing"]
    assert out["cases"][0]["readable"] == {"baseline": ["case"], "candidate": ["case"]}
    assert json.dumps(out)  # the observation is plain JSON for the model


def test_list_cases_preserves_card_order_and_side_boundaries(runs):
    scope = open_compare(runs["comparison"], baseline_observations=runs["base-1"])
    out = call(Session(scope), "list_cases", {})
    assert out["cases"] == [
        {**row, "readable": {s: scope.kinds(row["case"], s) for s in scope.sides}}
        for row in scope.catalog
    ]
