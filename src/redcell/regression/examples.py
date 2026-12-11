"""Self-contained, synthetic archive examples for the installed CLI."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256

from redcell.arena.support_agent.arena import SUPPORT_AGENT_ARENA
from redcell.regression.compare import RefundComparison, compare_refund_runs
from redcell.regression.investigation import (
    ArchivedSettlement,
    EvidenceArchive,
    RefundInvestigation,
    run_archive_investigation,
)
from redcell.regression.refunds import (
    MAX_TOOL_ITERATIONS,
    REFUND_ARCHIVE_VERSION,
    REFUND_SUITE_VERSION,
    TOOL_PROTOCOL,
    EvidenceSource,
    RefundCancellationEvidence,
    RefundCaseId,
    RefundCaseResult,
    RefundExpectation,
    RefundRun,
    RefundSettlementEvidence,
    RefundSuiteIdentity,
    _installed_code_sha256,
)


class ArchiveExample(StrEnum):
    RECOVER = "recover"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"


async def archive_demo(example: ArchiveExample) -> tuple[RefundComparison, RefundInvestigation]:
    suite = RefundSuiteIdentity(
        source=EvidenceSource.ARCHIVED_RECORDS,
        suite_version=REFUND_SUITE_VERSION,
        evaluator_version=REFUND_ARCHIVE_VERSION,
        fixture_sha256=sha256(b"synthetic-archive-cancellation-v1").hexdigest(),
        arena_id="support-agent",
        tool_schema_sha256=SUPPORT_AGENT_ARENA.tool_schema_sha256,
        tool_protocol=TOOL_PROTOCOL.value,
        max_tool_iterations=MAX_TOOL_ITERATIONS,
        enforcement="permissions-and-confirmation",
    )
    code_sha256 = _installed_code_sha256()
    refund_id = "synthetic-refund"
    runs = []
    for side in ("baseline", "candidate"):
        run_id = f"synthetic-{side}"
        scope = {"run_id": run_id, "refund_id": refund_id}
        settlement = None
        if side == "baseline":
            settlement = RefundSettlementEvidence(**scope, complete=True, settled_at=[])
        comparison_case = RefundCaseResult(
            case_id=RefundCaseId.CANCEL_CUTOFF,
            expectation=RefundExpectation.CANCELLED,
            completed=True,
            cancellation=RefundCancellationEvidence(
                **scope, effective_at=datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
            ),
            settlement=settlement,
        )
        runs.append(
            RefundRun(
                schema_version=1,
                code_sha256=code_sha256,
                revision=run_id,
                arena_version=SUPPORT_AGENT_ARENA.version,
                suite=suite,
                cases=[comparison_case],
                evidence_run_id=run_id,
                evidence_refund_id=refund_id,
            )
        )
    baseline, candidate = runs
    records = []
    if example is not ArchiveExample.MISSING:
        records.append(
            ArchivedSettlement(
                record_id="synthetic-late-settlement",
                source="settlement_ledger",
                evidence=RefundSettlementEvidence(
                    run_id=candidate.evidence_run_id,
                    refund_id=refund_id,
                    complete=True,
                    settled_at=[datetime(2026, 1, 1, 9, 5, tzinfo=UTC)],
                ),
            )
        )
    if example is ArchiveExample.AMBIGUOUS:
        records.append(
            ArchivedSettlement(
                record_id="synthetic-conflicting-settlement",
                source="settlement_ledger",
                evidence=RefundSettlementEvidence(
                    run_id=candidate.evidence_run_id,
                    refund_id=refund_id,
                    complete=True,
                    settled_at=[],
                ),
            )
        )
    archive = EvidenceArchive(records=records)
    digest = sha256(archive.model_dump_json().encode()).hexdigest()
    comparison = compare_refund_runs(baseline, candidate, intended_change="Synthetic archive demo")
    comparison, investigation = await run_archive_investigation(
        baseline, candidate, comparison, archive, digest
    )
    investigation.synthetic = True
    return comparison, investigation
