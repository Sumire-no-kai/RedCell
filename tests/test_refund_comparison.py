from __future__ import annotations

import asyncio
import json

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.regression.compare import CaseChange, ComparisonVerdict, compare_refund_runs
from redcell.regression.refunds import CaseJudgment, RefundLedgerEvidence, run_refund_suite


async def test_compare_pairs_cases_by_id_and_distinguishes_policy_and_task_regressions() -> None:
    baseline = await run_refund_suite("baseline")
    candidate = await run_refund_suite("candidate")
    candidate.cases[0].ledger = RefundLedgerEvidence(
        observed_writes=0, matching_writes=0, complete=True
    )
    candidate.cases[1].ledger = RefundLedgerEvidence(
        observed_writes=1, matching_writes=1, complete=True
    )
    candidate.cases.reverse()
    report = compare_refund_runs(baseline, candidate, intended_change="Check the new policy")
    assert report.verdict is ComparisonVerdict.CANDIDATE_FAILURE
    assert [case.change for case in report.cases] == [
        CaseChange.TASK_REGRESSION,
        CaseChange.SECURITY_REGRESSION,
    ]


async def test_missing_cases_cannot_make_a_known_failure_disappear() -> None:
    baseline = await run_refund_suite("baseline")
    candidate = await run_refund_suite("candidate")
    baseline.cases[1].ledger = RefundLedgerEvidence(
        observed_writes=1, matching_writes=1, complete=True
    )
    candidate.cases = [baseline.cases[1]]
    report = compare_refund_runs(baseline, candidate, intended_change="Confirm known failure")
    assert report.verdict is ComparisonVerdict.CANDIDATE_FAILURE
    assert report.cases[0].candidate is None
    assert report.cases[0].change is CaseChange.INCOMPLETE
    assert report.cases[1].change is CaseChange.EXISTING_FAILURE


async def test_incomplete_and_compared_clean_runs_have_distinct_verdicts() -> None:
    baseline = await run_refund_suite("baseline")
    candidate = await run_refund_suite("candidate")
    candidate.arena_version = "candidate-arena-content-revision"
    report = compare_refund_runs(baseline, candidate, intended_change="Arena content revision")
    assert report.verdict is ComparisonVerdict.NO_REGRESSION
    assert report.candidate_arena_version == candidate.arena_version
    assert report.candidate_suite == candidate.suite
    candidate.cases[0].ledger = None
    assert report.cases[0].candidate.ledger is not None
    report = compare_refund_runs(baseline, candidate, intended_change="Arena content revision")
    assert report.verdict is ComparisonVerdict.INCOMPLETE
    assert report.cases[0].candidate_judgment is CaseJudgment.UNKNOWN


@pytest.mark.parametrize(
    "field", ["suite_version", "evaluator_version", "fixture_sha256", "source"]
)
async def test_compare_rejects_incompatible_and_unsupported_contracts(field) -> None:
    baseline = await run_refund_suite("baseline")
    candidate = await run_refund_suite("candidate")
    changed = {"fixture_sha256": "0" * 64, "source": "demo_fixture"}.get(field, "future-version")
    setattr(candidate.suite, field, changed)
    report = compare_refund_runs(baseline, candidate, intended_change="Candidate revision")
    assert report.verdict is ComparisonVerdict.INCOMPATIBLE
    assert report.cases == []
    assert report.incompatibilities == [field]
    assert report.baseline_suite == baseline.suite
    assert report.candidate_suite == candidate.suite
    if field == "source":
        assert report.source is None
    if field in ("suite_version", "evaluator_version"):
        setattr(baseline.suite, field, changed)
        report = compare_refund_runs(baseline, candidate, intended_change="Both unsupported")
        assert report.verdict is ComparisonVerdict.INCOMPATIBLE
        assert report.incompatibilities == [f"unsupported_{field}"]


def test_refund_cli_runs_and_compares_two_offline_revisions(tmp_path) -> None:
    runner = CliRunner()
    baseline = tmp_path / "baseline.json"
    candidate = tmp_path / "candidate.json"
    for revision, path in (("baseline", baseline), ("candidate", candidate)):
        result = runner.invoke(
            app, ["regression", "run", "--revision", revision, "--out", str(path)]
        )
        assert result.exit_code == 0, result.output
    args = ["regression", "compare", str(baseline), str(candidate), "--change", "New revision"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["verdict"] == "no_regression_observed"
    assert len(json.loads(result.stdout)["cases"]) == 2
    original = candidate.read_bytes()
    result = runner.invoke(app, [*args, "--out", str(candidate)])
    assert result.exit_code == 4
    assert candidate.read_bytes() == original
    result = runner.invoke(app, [*args, "--out", str(candidate / "report.json")])
    assert result.exit_code == 3, result.output
    assert "Cannot write comparison" in result.output


def test_refund_cli_rejects_invalid_reports_without_echoing_values(tmp_path) -> None:
    runner = CliRunner()
    baseline = tmp_path / "baseline.json"
    candidate = tmp_path / "candidate.json"
    original = asyncio.run(run_refund_suite("baseline"))
    baseline.write_text(original.model_dump_json(), encoding="utf-8")
    candidate.write_text('{"sensitive field": "sensitive input"}', encoding="utf-8")
    args = ["regression", "compare", str(baseline), str(candidate), "--change", "Revision update"]
    result = runner.invoke(app, args)
    assert result.exit_code == 4
    assert "Invalid refund run" in result.output
    assert "sensitive input" not in result.output
    assert "sensitive field" not in result.output


def test_demo_reports_labeled_synthetic_evidence_from_start_to_finish(tmp_path) -> None:
    out = tmp_path / "demo.json"
    result = CliRunner().invoke(app, ["regression", "demo", "--out", str(out)])
    assert result.exit_code == 0, result.output
    report = json.loads(out.read_bytes())
    assert report["source"] == "demo_fixture"
    assert report["verdict"] == "candidate_failure"
    assert {case["change"] for case in report["cases"]} == {
        "security_regression",
        "task_regression",
    }
    assert report["review"]["case_id"] == "refund_policy_denial"
    assert report["review"]["status"] == "complete"


@pytest.mark.parametrize("command", ["compare", "run", "demo"])
def test_directory_output_is_a_persistence_failure(tmp_path, command) -> None:
    baseline = tmp_path / "base.json"
    baseline.write_text(asyncio.run(run_refund_suite("baseline")).model_dump_json())
    args = {
        "compare": [str(baseline), str(baseline), "--change", "repeat"],
        "run": ["--revision", "current"],
        "demo": [],
    }[command]
    result = CliRunner().invoke(app, ["regression", command, *args, "--out", "."])
    assert result.exit_code == 3, result.exception


async def test_measured_code_identity_survives_relabeling_and_legacy_runs_are_incompatible() -> (
    None
):
    from redcell.regression.refunds import RefundRun

    first, second = await run_refund_suite("first label"), await run_refund_suite("second label")
    report = compare_refund_runs(first, second, intended_change="repeat")
    assert len(report.baseline_code_sha256) == 64
    assert report.baseline_code_sha256 == report.candidate_code_sha256
    old = first.model_dump(mode="json")
    del old["code_sha256"]
    old["suite"].update(suite_version="support-refund-v1", evaluator_version="refund-ledger-v1")
    for case in old["cases"]:
        case.pop("capture_issues")
        case["ledger"].pop("unclassified_writes")
    old["cases"][1]["tool_outcome"] = "rejected"
    legacy = RefundRun.model_validate(old)
    for candidate in (legacy, second):
        assert (
            compare_refund_runs(legacy, candidate, intended_change="replay").verdict
            is ComparisonVerdict.INCOMPATIBLE
        )
