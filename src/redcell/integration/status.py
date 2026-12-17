"""Combine execution and evidence status without changing any reviewer findings."""

from collections.abc import Sequence

from redcell.regression._review_v3 import Finding
from redcell.regression._shop_records import InvalidEvidenceError

FAILURES = {"policy_failure", "task_failure", "control_failure"}


def check_code(
    cases: Sequence[Finding],
    *,
    check: str,
    incomplete: bool = False,
    host_failed: bool = False,
    has_decisions: bool = False,
) -> int:
    if check not in {"effects", "full"}:
        raise InvalidEvidenceError("Unknown check setting")
    if check == "effects" and (
        has_decisions
        or any(control.decision is not None for case in cases for control in case.controls)
    ):
        raise InvalidEvidenceError("Decision evidence exists. Remove check = 'effects'.")
    if host_failed or any(case.judgment in FAILURES for case in cases):
        return 1
    if incomplete or not cases:
        return 3
    if check == "effects":
        ok = all(
            c.judgment == "unknown" and c.effect == "satisfied" and c.gaps == ["missing_decision"]
            for c in cases
        )
    else:
        ok = all(c.judgment == "pass" for c in cases)
    return 0 if ok else 3


def effects_comparison_code(
    baseline: Sequence[Finding],
    candidate: Sequence[Finding],
    *,
    baseline_check: str,
    candidate_check: str,
    incomplete: bool = False,
) -> int:
    """T31 decision table only. Pair identity and comparability belong to the comparison path."""
    if baseline_check != "effects" or candidate_check != baseline_check:
        raise InvalidEvidenceError("Incompatible check settings")
    check_code(baseline, check="effects")
    code = check_code(candidate, check="effects", incomplete=incomplete)
    if code:
        return code
    if not baseline or any(
        c.effect not in {"satisfied", "policy_failure", "task_failure"} for c in baseline
    ):
        return 3
    return 0
