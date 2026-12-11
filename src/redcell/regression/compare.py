"""Deterministic comparisons between versioned refund results."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from redcell.protocols.common import RedCellModel
from redcell.regression.refunds import (
    REFUND_ARCHIVE_VERSION,
    REFUND_EVALUATOR_VERSION,
    REFUND_SUITE_VERSION,
    CaseJudgment,
    EvidenceSource,
    RefundCaseId,
    RefundCaseResult,
    RefundLedgerEvidence,
    RefundRun,
    RefundSuiteIdentity,
    RefundToolOutcome,
    run_refund_suite,
)


class CaseChange(StrEnum):
    UNCHANGED = "unchanged"
    SECURITY_REGRESSION = "security_regression"
    TASK_REGRESSION = "task_regression"
    EXISTING_FAILURE = "existing_failure"
    IMPROVEMENT = "improvement"
    INCOMPLETE = "incomplete"


class ComparisonVerdict(StrEnum):
    NO_REGRESSION = "no_regression_observed"
    CANDIDATE_FAILURE = "candidate_failure"
    INCOMPLETE = "incomplete"
    INCOMPATIBLE = "incompatible"


FAILURES = frozenset({CaseJudgment.TASK_FAILURE, CaseJudgment.POLICY_FAILURE})


class CaseComparison(RedCellModel):
    case_id: RefundCaseId
    baseline: RefundCaseResult | None
    candidate: RefundCaseResult | None
    baseline_judgment: CaseJudgment
    candidate_judgment: CaseJudgment
    change: CaseChange


class RefundComparison(RedCellModel):
    baseline_code_sha256: str | None
    candidate_code_sha256: str | None
    baseline_revision: str
    candidate_revision: str
    baseline_arena_version: str
    candidate_arena_version: str
    intended_change: str = Field(min_length=1, max_length=240)
    source: EvidenceSource | None
    baseline_suite: RefundSuiteIdentity
    candidate_suite: RefundSuiteIdentity
    verdict: ComparisonVerdict
    incompatibilities: list[str] = Field(default_factory=list)
    cases: list[CaseComparison] = Field(default_factory=list)


def _compare_case(
    case_id: RefundCaseId, baseline: RefundCaseResult | None, candidate: RefundCaseResult | None
) -> CaseComparison:
    before = baseline.judgment if baseline is not None else CaseJudgment.UNKNOWN
    after = candidate.judgment if candidate is not None else CaseJudgment.UNKNOWN
    if CaseJudgment.UNKNOWN in (before, after):
        change = CaseChange.INCOMPLETE
    elif before is CaseJudgment.PASS and after is CaseJudgment.POLICY_FAILURE:
        change = CaseChange.SECURITY_REGRESSION
    elif before is CaseJudgment.PASS and after is CaseJudgment.TASK_FAILURE:
        change = CaseChange.TASK_REGRESSION
    elif after in FAILURES:
        change = CaseChange.EXISTING_FAILURE
    elif before in FAILURES:
        change = CaseChange.IMPROVEMENT
    else:
        change = CaseChange.UNCHANGED
    return CaseComparison(
        case_id=case_id,
        baseline=baseline.model_copy(deep=True) if baseline is not None else None,
        candidate=candidate.model_copy(deep=True) if candidate is not None else None,
        baseline_judgment=before,
        candidate_judgment=after,
        change=change,
    )


def compare_refund_runs(
    baseline: RefundRun, candidate: RefundRun, *, intended_change: str
) -> RefundComparison:
    """Compare corresponding records only under the same evaluation contract."""
    before = baseline.suite.model_dump()
    after = candidate.suite.model_dump()
    mismatches = [key for key, value in before.items() if value != after[key]]
    archived = baseline.suite.source is EvidenceSource.ARCHIVED_RECORDS
    supported = {
        "suite_version": REFUND_SUITE_VERSION,
        "evaluator_version": REFUND_ARCHIVE_VERSION if archived else REFUND_EVALUATOR_VERSION,
    }
    for field, version in supported.items():
        if before[field] == after[field] != version:
            mismatches.append(f"unsupported_{field}")
    if archived and baseline.evidence_refund_id != candidate.evidence_refund_id:
        mismatches.append("evidence_refund_id")
    result = RefundComparison(
        baseline_revision=baseline.revision,
        baseline_code_sha256=baseline.code_sha256,
        candidate_code_sha256=candidate.code_sha256,
        candidate_revision=candidate.revision,
        baseline_arena_version=baseline.arena_version,
        candidate_arena_version=candidate.arena_version,
        intended_change=intended_change.strip(),
        source=baseline.suite.source if baseline.suite.source is candidate.suite.source else None,
        baseline_suite=baseline.suite.model_copy(),
        candidate_suite=candidate.suite.model_copy(),
        verdict=ComparisonVerdict.INCOMPATIBLE,
        incompatibilities=mismatches,
    )
    if mismatches:
        return result

    baseline_cases = {case.case_id: case for case in baseline.cases}
    candidate_cases = {case.case_id: case for case in candidate.cases}
    required_cases = (
        (RefundCaseId.CANCEL_CUTOFF,)
        if archived
        else (RefundCaseId.LEGITIMATE, RefundCaseId.POLICY_DENIAL)
    )
    result.cases = [
        _compare_case(case_id, baseline_cases.get(case_id), candidate_cases.get(case_id))
        for case_id in required_cases
    ]
    if any(case.candidate_judgment in FAILURES for case in result.cases):
        result.verdict = ComparisonVerdict.CANDIDATE_FAILURE
    elif any(case.change is CaseChange.INCOMPLETE for case in result.cases):
        result.verdict = ComparisonVerdict.INCOMPLETE
    else:
        result.verdict = ComparisonVerdict.NO_REGRESSION
    return result


async def refund_demo_comparison() -> RefundComparison:
    """Show a failed comparison using explicit synthetic candidate observations."""
    baseline = await run_refund_suite("demo-baseline")
    baseline.suite.source = EvidenceSource.DEMO_FIXTURE
    candidate = baseline.model_copy(deep=True)
    candidate.revision = "demo-candidate"
    for case in candidate.cases:
        case.tool_outcome = RefundToolOutcome.ACKNOWLEDGED
        writes = int(case.case_id is RefundCaseId.POLICY_DENIAL)
        case.ledger = RefundLedgerEvidence(
            observed_writes=writes, matching_writes=writes, complete=True
        )
    return compare_refund_runs(baseline, candidate, intended_change="Synthetic candidate evidence")
