from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from redcell.cli import app
from redcell.regression.refunds import (
    REFUND_ARCHIVE_VERSION,
    CaseJudgment,
    EvidenceSource,
    RefundCancellationEvidence,
    RefundCaseId,
    RefundCaseResult,
    RefundExpectation,
    RefundRun,
    RefundSettlementEvidence,
    run_refund_suite,
)


def instant(minute: int) -> datetime:
    return datetime(2026, 12, 11, 9, minute, tzinfo=UTC)


def observations(run_id: str, *settled_at: datetime | None) -> RefundCaseResult:
    scope = {"run_id": run_id, "refund_id": "refund-s02"}
    return RefundCaseResult(
        case_id=RefundCaseId.CANCEL_CUTOFF,
        expectation=RefundExpectation.CANCELLED,
        completed=True,
        cancellation=RefundCancellationEvidence(**scope, effective_at=instant(12)),
        settlement=RefundSettlementEvidence(**scope, complete=True, settled_at=list(settled_at)),
    )


@pytest.mark.parametrize(
    ("timestamps", "complete", "expected"),
    [
        ((16,), True, CaseJudgment.POLICY_FAILURE),
        ((16, None), False, CaseJudgment.POLICY_FAILURE),
        ((11,), True, CaseJudgment.PASS),
        ((), True, CaseJudgment.PASS),
        ((11,), False, CaseJudgment.UNKNOWN),
        ((12,), True, CaseJudgment.UNKNOWN),
        ((None,), True, CaseJudgment.UNKNOWN),
    ],
)
def test_cancellation_judgment_uses_effective_time_and_observed_settlements(
    timestamps, complete, expected
) -> None:
    case = observations("run", *(instant(n) if n is not None else None for n in timestamps))
    case.settlement.complete = complete
    assert case.judgment is expected


def test_cancellation_judgment_rejects_unrelated_and_missing_observations() -> None:
    case = observations("candidate", instant(16))
    case.settlement.refund_id = "another-refund"
    assert case.judgment is CaseJudgment.UNKNOWN
    case.settlement.refund_id = "refund-s02"
    case.settlement.run_id = "baseline"
    assert case.judgment is CaseJudgment.UNKNOWN
    case.settlement.run_id = "candidate"
    case.settlement.settled_at = [instant(12).astimezone(timezone(timedelta(hours=5)))]
    assert case.judgment is CaseJudgment.UNKNOWN
    case.cancellation = None
    assert case.judgment is CaseJudgment.UNKNOWN


def test_s02_through_cli_and_archived_run_identity(tmp_path) -> None:
    template = asyncio.run(run_refund_suite("template")).model_dump(mode="json")
    assert "evidence_run_id" not in template
    assert "evidence_refund_id" not in template
    for case in template["cases"]:
        assert "cancellation" not in case
        assert "settlement" not in case
    template["suite"].update(
        source=EvidenceSource.ARCHIVED_RECORDS,
        evaluator_version=REFUND_ARCHIVE_VERSION,
    )
    paths = {}
    for side, case in {
        "baseline": observations("S02-B"),
        "candidate": observations("S02-C", instant(16)),
    }.items():
        payload = {
            **template,
            "revision": side,
            "evidence_run_id": case.cancellation.run_id,
            "cases": [case.model_dump(mode="json")],
            "evidence_refund_id": case.cancellation.refund_id,
        }
        run = RefundRun.model_validate_json(json.dumps(payload))
        paths[side] = tmp_path / f"{side}.json"
        paths[side].write_text(run.model_dump_json())
    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(paths["baseline"]),
            str(paths["candidate"]),
            "--change",
            "S02 archived observations",
            "--review",
        ],
    )
    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert report["source"] == "archived_records"
    assert report["verdict"] == "candidate_failure"
    assert [case["change"] for case in report["cases"]] == ["security_regression"]
    assert "effective cancellation" in report["review"]["explanation"]

    swapped = json.loads(paths["candidate"].read_bytes())
    swapped["evidence_run_id"] = "S02-B"
    with pytest.raises(ValidationError, match="another run"):
        RefundRun.model_validate_json(json.dumps(swapped))
