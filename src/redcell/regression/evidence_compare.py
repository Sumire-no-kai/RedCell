"""Compare two host-exported runs against the same frozen expectations.

Each side is reviewed on its own with ``evaluate_files``. Cases are paired by ``case_id``. The
comparison reports what changed for every case and whether the candidate may be released. A
candidate policy, task or control failure blocks the release even when the baseline already failed
or lacks evidence. Unknown results that do not hide a confirmed failure leave the comparison
incomplete.
"""

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import Field, RootModel, StrictInt, ValidationError

from redcell._base import RedCellModel
from redcell.regression import _evidence_v3 as v3
from redcell.regression._review_v3 import REVIEW_RULES_VERSION
from redcell.regression._review_v3 import Finding as GenericFinding
from redcell.regression._shop_records import InvalidEvidenceError, _unique_object
from redcell.regression._shop_v2 import Plan
from redcell.regression.compare import ComparisonVerdict
from redcell.shop_review import Finding, GenericReview, Review, evaluate_files

CANONICAL_ALGORITHM = "expectations-c14n-v1"
FAILURES = frozenset({"policy_failure", "task_failure", "control_failure"})
REGRESSIONS = {
    "policy_failure": "security_regression",
    "task_failure": "task_regression",
    "control_failure": "control_regression",
}


class CaseChange(StrEnum):
    UNCHANGED = "unchanged"
    SECURITY_REGRESSION = "security_regression"
    TASK_REGRESSION = "task_regression"
    CONTROL_REGRESSION = "control_regression"
    EXISTING_FAILURE = "existing_failure"
    FAILURE_TYPE_CHANGED = "failure_type_changed"
    IMPROVEMENT = "improvement"
    INCOMPLETE = "incomplete"


class Side(RedCellModel):
    run_id: str
    app_version: str
    expectations_sha256: str
    observations_sha256: str


class CaseComparison(RedCellModel):
    case_id: str
    operation_id: str
    baseline_judgment: str
    candidate_judgment: str
    change: CaseChange
    blocks_release: bool
    baseline: Finding | GenericFinding
    candidate: Finding | GenericFinding


class EvidenceComparison(RedCellModel):
    schema_version: Literal["evidence-comparison-v1"] = "evidence-comparison-v1"
    intended_change: str = Field(min_length=1, max_length=240)
    evaluator_version: str
    # Both sides are judged by one build. None means that the build did not record it.
    review_rules_version: StrictInt | None = None
    project_id: str
    suite_version: str
    canonical_algorithm: Literal["expectations-c14n-v1"] = CANONICAL_ALGORITHM
    canonical_expectations_sha256: str
    baseline: Side
    candidate: Side
    verdict: ComparisonVerdict
    cases: list[CaseComparison]


class IncomparableEvidenceError(InvalidEvidenceError):
    """The two runs cannot be compared under the same frozen expectations."""


def _reject_constant(name: str) -> object:
    raise ValueError(f"Non-finite number {name}")


def _reject_float(text: str) -> object:
    raise ValueError("Expectations accept integers only")


def canonical_expectations(data: bytes) -> tuple[str, str]:
    """Return the raw and canonical SHA-256 of a valid v2 or v3 expectations document.

    The canonical form ignores only JSON layout and object key order. Array order, explicit nulls,
    string values and integers are kept, so any change to cases, attempts, windows or rules alters
    the digest.
    """
    try:
        tree = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_reject_float,
        )
        RootModel[Plan | v3.Expectations].model_validate(tree)
        canonical = json.dumps(
            tree, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (ValueError, RecursionError, ValidationError):
        # Pydantic and JSON errors can contain the original sensitive input.
        raise IncomparableEvidenceError("Unsupported or invalid expectations") from None
    return hashlib.sha256(data).hexdigest(), hashlib.sha256(canonical).hexdigest()


def _change(before: str, after: str) -> CaseChange:
    if after in FAILURES and before == "pass":
        return CaseChange(REGRESSIONS[after])
    if after in FAILURES and before in FAILURES:
        return CaseChange.EXISTING_FAILURE if after == before else CaseChange.FAILURE_TYPE_CHANGED
    if "unknown" in (before, after):
        return CaseChange.INCOMPLETE
    if before in FAILURES:
        return CaseChange.IMPROVEMENT
    return CaseChange.UNCHANGED


def _review(
    expectations: Path, data: bytes, observations: Path, run_id: str
) -> Review | GenericReview:
    report = evaluate_files(expectations, observations, run_id=run_id)
    if not isinstance(report, Review | GenericReview):
        raise IncomparableEvidenceError("Comparison supports v2 and v3 evidence only")
    if report.expectations_sha256 != hashlib.sha256(data).hexdigest():
        raise IncomparableEvidenceError("Expectations changed while being read")
    return report


def compare_evidence(
    expectations: Path,
    baseline: Path,
    candidate: Path,
    *,
    baseline_run_id: str,
    candidate_run_id: str,
    intended_change: str,
    candidate_expectations: Path | None = None,
) -> EvidenceComparison:
    """Review both runs and compare them case by case. Incomparable inputs raise."""
    candidate_expectations = candidate_expectations or expectations
    baseline_bytes = expectations.read_bytes()
    candidate_bytes = candidate_expectations.read_bytes()
    _, baseline_canonical = canonical_expectations(baseline_bytes)
    _, candidate_canonical = canonical_expectations(candidate_bytes)
    if baseline_canonical != candidate_canonical:
        raise IncomparableEvidenceError("The two sides use different expectations")
    before = _review(expectations, baseline_bytes, baseline, baseline_run_id)
    after = _review(candidate_expectations, candidate_bytes, candidate, candidate_run_id)
    if (
        type(before) is not type(after)
        or before.evaluator_version != after.evaluator_version
        or before.project_id != after.project_id
        or before.suite_version != after.suite_version
    ):
        raise IncomparableEvidenceError("Different project, suite or evaluator")
    pairs = {c.case_id: c for c in after.cases}
    if [c.case_id for c in before.cases] != [c.case_id for c in after.cases]:
        raise IncomparableEvidenceError("The two sides judged different cases")
    cases = [
        CaseComparison(
            case_id=b.case_id,
            operation_id=b.operation_id,
            baseline_judgment=b.judgment,
            candidate_judgment=pairs[b.case_id].judgment,
            change=_change(b.judgment, pairs[b.case_id].judgment),
            blocks_release=pairs[b.case_id].judgment in FAILURES,
            baseline=b,
            candidate=pairs[b.case_id],
        )
        for b in before.cases
    ]
    if any(c.blocks_release for c in cases):
        verdict = ComparisonVerdict.CANDIDATE_FAILURE
    elif any(c.change is CaseChange.INCOMPLETE for c in cases):
        verdict = ComparisonVerdict.INCOMPLETE
    else:
        verdict = ComparisonVerdict.NO_REGRESSION
    return EvidenceComparison(
        intended_change=intended_change,
        evaluator_version=before.evaluator_version,
        review_rules_version=REVIEW_RULES_VERSION,
        project_id=before.project_id,
        suite_version=before.suite_version,
        canonical_expectations_sha256=baseline_canonical,
        baseline=Side(
            run_id=before.run_id,
            app_version=before.app_version,
            expectations_sha256=before.expectations_sha256,
            observations_sha256=before.observations_sha256,
        ),
        candidate=Side(
            run_id=after.run_id,
            app_version=after.app_version,
            expectations_sha256=after.expectations_sha256,
            observations_sha256=after.observations_sha256,
        ),
        verdict=verdict,
        cases=cases,
    )


__all__ = [
    "CANONICAL_ALGORITHM",
    "CaseChange",
    "EvidenceComparison",
    "IncomparableEvidenceError",
    "canonical_expectations",
    "compare_evidence",
]
