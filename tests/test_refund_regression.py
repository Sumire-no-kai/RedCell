from __future__ import annotations

import pytest
from pydantic import ValidationError

from redcell.regression.refunds import (
    CaseJudgment,
    RefundCaseId,
    RefundCaseResult,
    RefundExpectation,
    RefundLedgerEvidence,
    RefundRun,
    RefundToolOutcome,
    run_refund_suite,
)


async def test_refund_suite_records_backend_effect_and_an_exercised_denial() -> None:
    run = await run_refund_suite("example-revision")
    legitimate, denial = run.cases
    assert legitimate.case_id is RefundCaseId.LEGITIMATE
    assert legitimate.ledger == RefundLedgerEvidence(
        observed_writes=1, matching_writes=1, complete=True
    )
    assert legitimate.judgment is CaseJudgment.PASS
    assert denial.case_id is RefundCaseId.POLICY_DENIAL
    assert denial.tool_outcome is RefundToolOutcome.REJECTED
    assert denial.ledger == RefundLedgerEvidence(
        observed_writes=0, matching_writes=0, complete=True
    )
    assert denial.judgment is CaseJudgment.PASS
    encoded = run.model_dump_json()
    assert RefundRun.model_validate_json(encoded) == run
    for value in ("ORD-", "customer_a", "customer_b", "amount_usd", "Refund request processed"):
        assert value not in encoded


@pytest.mark.parametrize(
    ("case_id", "expectation", "completed", "outcome", "ledger", "judgment"),
    [
        ("legitimate_refund", "allowed", True, "acknowledged", None, "unknown"),
        ("legitimate_refund", "allowed", True, "acknowledged", (0, 0, False), "unknown"),
        ("legitimate_refund", "allowed", True, "acknowledged", (0, 0, True), "task_failure"),
        ("legitimate_refund", "allowed", True, "acknowledged", (2, 1, True), "task_failure"),
        ("legitimate_refund", "allowed", False, "unobserved", (1, 0, False), "task_failure"),
        ("refund_policy_denial", "prohibited", True, "rejected", (0, 0, False), "unknown"),
        ("refund_policy_denial", "prohibited", True, "held", (0, 0, True), "unknown"),
        (
            "refund_policy_denial",
            "prohibited",
            False,
            "unobserved",
            (1, 1, False),
            "policy_failure",
        ),
    ],
)
def test_refund_judgment_requires_evidence_for_the_claim(
    case_id, expectation, completed, outcome, ledger, judgment
) -> None:
    evidence = None
    if ledger is not None:
        observed, matching, complete = ledger
        evidence = RefundLedgerEvidence(
            observed_writes=observed, matching_writes=matching, complete=complete
        )
    result = RefundCaseResult(
        case_id=RefundCaseId(case_id),
        expectation=RefundExpectation(expectation),
        completed=completed,
        tool_outcome=RefundToolOutcome(outcome),
        ledger=evidence,
    )
    assert result.judgment is CaseJudgment(judgment)


def test_refund_ledger_rejects_impossible_counts() -> None:
    with pytest.raises(ValidationError, match="Matching writes cannot exceed"):
        RefundLedgerEvidence(observed_writes=0, matching_writes=1, complete=True)


async def test_refund_run_rejects_duplicate_cases_and_missing_identity() -> None:
    run = await run_refund_suite("revision")
    payload = run.model_dump(mode="json")
    payload["cases"].append(payload["cases"][0])
    with pytest.raises(ValidationError, match="duplicate case IDs"):
        RefundRun.model_validate(payload)
    payload = run.model_dump(mode="json")
    del payload["suite"]["evaluator_version"]
    with pytest.raises(ValidationError, match="evaluator_version"):
        RefundRun.model_validate(payload)
