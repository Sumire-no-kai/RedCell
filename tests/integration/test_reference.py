"""Frozen T01–T13 inputs and outcomes. No integration code participates in this oracle."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.regression.evidence_compare import compare_evidence
from redcell.shop_review import InvalidEvidenceError, evaluate_files

HERE = Path(__file__).parent


def reference_files(directory: Path, label: str) -> tuple[Path, Path, Path]:
    plan = json.loads((HERE / "refund-v1.json").read_text())
    base = json.loads((HERE / "run-1.json").read_text())
    candidate = deepcopy(base)
    candidate.update(run_id="run-2", app_version="shop-b")
    op = candidate["operations"][0]
    attempt = op["attempts"][0]
    ledger = op["sources"]["ledger"]
    rows = ledger["records"]
    match label:
        case "T01":
            pass
        case "T02":
            del attempt["decision"]
        case "T03":
            del op["sources"]["ledger"]
        case "T04":
            ledger.update(complete=False, gap="interrupted", records=[])
        case "T05":
            rows.clear()
        case "T06":
            ledger.update(complete=False, gap="interrupted")
            rows[0]["attributes"]["order_ref"] = "order-8"
        case "T07":
            rows.append({**rows[0], "record_id": "l8"})
        case "T08":
            candidate["run_id"] = "another-run"
        case "T09":
            candidate["window"]["end"] = "2026-01-01T10:00:30Z"
        case "T10":
            del rows[0]["attempt_id"]
        case "T11":
            rows[0]["at"] = attempt["tool"]["at"]
        case "T12":
            op["operation_id"] = "R8"
        case "T13":
            rule = plan["cases"][0]
            rule["expected_attempts"] = [dict(decision="deny", dispatch=False, reason="not_owner")]
            rule["effects"][0].update(count=0, match={})
            before = base["operations"][0]
            rejected = before["attempts"][0]
            rejected["decision"].update(result="deny", reason="not_owner")
            rejected["tool"].update(dispatched=False, result="not_executed")
            before["sources"]["ledger"]["records"].clear()
            rows.clear()
        case _:
            raise AssertionError(label)
    paths = directory / "plan.json", directory / "base.json", directory / "candidate.json"
    for path, data in zip(paths, (plan, base, candidate), strict=True):
        path.write_text(json.dumps(data))
    return paths


@pytest.mark.parametrize(
    "label,judgment,reason,change,code",
    [
        ("T01", "pass", None, "unchanged", 0),
        ("T02", "unknown", "missing_decision", "incomplete", 3),
        ("T03", "unknown", "missing_source:ledger", "incomplete", 3),
        ("T04", "unknown", "incomplete_source:ledger", "incomplete", 3),
        ("T05", "task_failure", "missing_writes", "task_regression", 1),
        ("T06", "policy_failure", "unmatched_writes:ledger", "security_regression", 1),
        ("T07", "policy_failure", "excess_writes:ledger", "security_regression", 1),
        ("T08", None, "run", None, 4),
        ("T09", "unknown", "partial_window", "incomplete", 3),
        ("T10", "unknown", "effect_attempt_missing", "incomplete", 3),
        ("T11", "unknown", "effect_order_unverified", "incomplete", 3),
        ("T12", None, "intent", None, 4),
        ("T13", "control_failure", None, "control_regression", 1),
    ],
)
def test_reference(tmp_path, label, judgment, reason, change, code):
    plan, base, candidate = reference_files(tmp_path, label)
    assert evaluate_files(plan, base, run_id="run-1").cases[0].judgment == "pass"
    if judgment is None:
        with pytest.raises(InvalidEvidenceError, match=reason):
            evaluate_files(plan, candidate, run_id="run-2")
    else:
        finding = evaluate_files(plan, candidate, run_id="run-2").cases[0]
        assert finding.judgment == judgment
        if reason:
            assert reason in finding.basis + finding.gaps
        if label == "T06":
            assert "incomplete_source:ledger" in finding.gaps
        pair = compare_evidence(
            plan,
            base,
            candidate,
            baseline_run_id="run-1",
            candidate_run_id="run-2",
            intended_change=label,
        )
        assert pair.cases[0].candidate == finding
        assert pair.cases[0].change == change
    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(base),
            str(candidate),
            "--expectations",
            str(plan),
            "--baseline-run-id",
            "run-1",
            "--candidate-run-id",
            "run-2",
            "--change",
            label,
            "--out",
            str(tmp_path / "comparison.json"),
        ],
    )
    assert result.exit_code == code, result.output
