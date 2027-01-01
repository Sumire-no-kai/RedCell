"""Bounded, read-only evidence recovery for archived refund comparisons."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from httpx import InvalidURL
from pydantic import Field, ValidationError
from pydantic_settings import SettingsError

from redcell.config import ProviderConfigError, ReviewerSettings, role_settings
from redcell.failures import StructuredExecutionError
from redcell.llm.base import (
    LLMMessage,
    LLMProvider,
    LLMProviderExhaustedError,
    LLMToolDefinition,
)
from redcell.llm.openai_compatible import (
    ProviderConfigurationError,
    ProviderProtocolError,
    ProviderTransientError,
)
from redcell.protocols.common import RedCellModel, Role
from redcell.regression.compare import ComparisonVerdict, RefundComparison, compare_refund_runs
from redcell.regression.refunds import (
    CaptureIssue,
    CaseJudgment,
    EvidenceSource,
    RefundCancellationEvidence,
    RefundCaseResult,
    RefundRun,
    RefundSettlementEvidence,
)
from redcell.regression.review import RegressionReport

LOOKUP_LIMIT = 2
ARCHIVE_SIZE_LIMIT = 1024 * 1024
REVIEW_INSTRUCTIONS = (
    "Review the two archived observations for the refund cancellation policy. "
    "Final settlement after effective cancellation violates policy. A pass needs a complete "
    "observation and complete settlement evidence. Missing evidence is unknown. "
    "Prioritize possible candidate policy failures. Call exactly one listed action per turn. "
    "Request an available lookup when it can resolve a missing observation. "
    "Read the returned observation and decide if another available lookup is useful. "
    "Use finish_refund_investigation to stop. The host determines the official verdict."
)


class ArchiveInputError(ValueError):
    """An operator-supplied evidence archive could not be loaded."""


class EvidenceMode(StrEnum):
    FIXED = "fixed"
    MODEL = "model"


class RunSide(StrEnum):
    BASELINE = "baseline"
    CANDIDATE = "candidate"


class EvidenceKind(StrEnum):
    SETTLEMENT = "settlement"
    CANCELLATION = "cancellation"


class Lookup(RedCellModel):
    side: RunSide
    kind: EvidenceKind


class Finish(RedCellModel):
    pass


LOOKUP_TOOL = LLMToolDefinition(
    name="lookup_refund_evidence",
    description="Retrieve one listed missing record from the trusted local archive.",
    parameters={
        "type": "object",
        "properties": {
            "side": {"type": "string", "enum": [value.value for value in RunSide]},
            "kind": {"type": "string", "enum": [value.value for value in EvidenceKind]},
        },
        "required": ["side", "kind"],
        "additionalProperties": False,
    },
)
FINISH_TOOL = LLMToolDefinition(
    name="finish_refund_investigation",
    description="Stop investigating and preserve the host's latest verdict.",
    parameters={"type": "object", "properties": {}},
)


class _ArchiveRecord(RedCellModel):
    record_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._-]+$")


class ArchivedCancellation(_ArchiveRecord):
    source: Literal["lifecycle_event_store"]
    evidence: RefundCancellationEvidence


class ArchivedSettlement(_ArchiveRecord):
    source: Literal["settlement_ledger"]
    evidence: RefundSettlementEvidence


class EvidenceArchive(RedCellModel):
    records: list[
        Annotated[ArchivedCancellation | ArchivedSettlement, Field(discriminator="source")]
    ]


def load_archive(path: Path) -> tuple[EvidenceArchive, str]:
    try:
        with path.open("rb") as stream:
            content = stream.read(ARCHIVE_SIZE_LIMIT + 1)
        if len(content) > ARCHIVE_SIZE_LIMIT:
            raise ArchiveInputError("Evidence archive exceeds the byte limit.")
        return EvidenceArchive.model_validate_json(content), hashlib.sha256(content).hexdigest()
    except (OSError, ValidationError):
        raise ArchiveInputError("Cannot load the trusted refund evidence archive.") from None


class LookupObservation(Lookup):
    outcome: Literal["recovered", "missing", "ambiguous"]
    record_id: str | None = None
    source: Literal["lifecycle_event_store", "settlement_ledger"] | None = None


class RefundInvestigation(RedCellModel):
    initial_verdict: ComparisonVerdict
    archive_sha256: str
    status: Literal[
        "not_applicable",
        "nothing_to_lookup",
        "resolved",
        "unresolved",
        "stopped",
        "budget_exhausted",
        "invalid_action",
        "reviewer_unavailable",
    ]
    steps: list[LookupObservation] = Field(default_factory=list)
    model_calls: int = 0
    mode: EvidenceMode = EvidenceMode.MODEL
    reviewer_issue: str | None = None
    synthetic: bool = False


class InvestigatedRegressionReport(RegressionReport):
    investigation: RefundInvestigation


def _missing_lookups(comparison: RefundComparison) -> list[Lookup]:
    if comparison.source is not EvidenceSource.ARCHIVED_RECORDS or not comparison.cases:
        return []
    case = comparison.cases[0]
    missing = []
    for side, result in ((RunSide.CANDIDATE, case.candidate), (RunSide.BASELINE, case.baseline)):
        if (
            result is None
            or result.judgment is not CaseJudgment.UNKNOWN
            or CaptureIssue.FIXTURE_PRECONDITION in result.capture_issues
        ):
            continue
        for kind in EvidenceKind:
            if getattr(result, kind.value) is None:
                missing.append(Lookup(side=side, kind=kind))
    return missing


def _visible_result(result: RefundCaseResult | None) -> dict | None:
    if result is None:
        return None
    settlement = None
    if result.settlement is not None:
        settlement = {
            "complete": result.settlement.complete,
            "entries": len(result.settlement.settled_at),
        }
    return {
        "completed": result.completed,
        "judgment": result.judgment,
        "cancellation_available": result.cancellation is not None,
        "settlement": settlement,
    }


def visible_state(comparison: RefundComparison, remaining: list[Lookup]) -> str:
    case = comparison.cases[0]
    return json.dumps(
        {
            "baseline": _visible_result(case.baseline),
            "candidate": _visible_result(case.candidate),
            "verdict": comparison.verdict,
            "available_lookups": [option.model_dump() for option in remaining],
        }
    )


def _recover(
    archive: EvidenceArchive, runs: dict[RunSide, RefundRun], lookup: Lookup
) -> LookupObservation:
    run = runs[lookup.side]
    source = {
        EvidenceKind.SETTLEMENT: "settlement_ledger",
        EvidenceKind.CANCELLATION: "lifecycle_event_store",
    }[lookup.kind]
    matches = [
        record
        for record in archive.records
        if record.source == source
        and record.evidence.run_id == run.evidence_run_id
        and record.evidence.refund_id == run.evidence_refund_id
    ]
    if len(matches) != 1:
        return LookupObservation(
            **lookup.model_dump(), outcome="ambiguous" if matches else "missing"
        )
    record = matches[0]
    setattr(run.cases[0], lookup.kind.value, record.evidence.model_copy(deep=True))
    return LookupObservation(
        **lookup.model_dump(), outcome="recovered", record_id=record.record_id, source=record.source
    )


async def investigate_refund(
    baseline: RefundRun,
    candidate: RefundRun,
    comparison: RefundComparison,
    archive: EvidenceArchive,
    archive_sha256: str,
    provider: LLMProvider | None,
    *,
    mode: EvidenceMode = EvidenceMode.MODEL,
    timeout: float = 60,
    temperature: float = 0,
    max_tokens: int | None = None,
) -> tuple[RefundComparison, RefundInvestigation]:
    audit = RefundInvestigation(
        initial_verdict=comparison.verdict,
        archive_sha256=archive_sha256,
        status="not_applicable",
        mode=mode,
    )
    if comparison.source is not EvidenceSource.ARCHIVED_RECORDS or not comparison.cases:
        return comparison, audit
    remaining = _missing_lookups(comparison)
    if not remaining:
        audit.status = "nothing_to_lookup"
        return comparison, audit
    if mode is EvidenceMode.MODEL and provider is None:
        audit.status = "reviewer_unavailable"
        audit.reviewer_issue = "reviewer_not_configured"
        return comparison, audit

    runs = {
        RunSide.BASELINE: baseline.model_copy(deep=True),
        RunSide.CANDIDATE: candidate.model_copy(deep=True),
    }
    messages = []
    if mode is EvidenceMode.MODEL:
        messages = [
            LLMMessage(role=Role.SYSTEM, content=REVIEW_INSTRUCTIONS),
            LLMMessage(role=Role.USER, content=visible_state(comparison, remaining)),
        ]
    attempted: list[Lookup] = []
    for _ in range(LOOKUP_LIMIT):
        reply = None
        if provider is None or mode is EvidenceMode.FIXED:
            lookup = remaining[0]
        else:
            audit.model_calls += 1
            try:
                async with asyncio.timeout(timeout):
                    reply = await provider.complete(
                        messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        tools=[LOOKUP_TOOL, FINISH_TOOL],
                    )
            except (
                InvalidURL,
                TimeoutError,
                UnicodeEncodeError,
                LLMProviderExhaustedError,
                StructuredExecutionError,
                ProviderConfigurationError,
                ProviderProtocolError,
                ProviderTransientError,
            ) as exc:
                audit.status = "reviewer_unavailable"
                audit.reviewer_issue = type(exc).__name__
                return comparison, audit
            audit.status = "invalid_action"
            if len(reply.tool_calls) != 1:
                return comparison, audit
            call = reply.tool_calls[0]
            try:
                if call.name == FINISH_TOOL.name:
                    Finish.model_validate_json(call.arguments_json)
                    audit.status = "stopped"
                    return comparison, audit
                if call.name != LOOKUP_TOOL.name:
                    return comparison, audit
                lookup = Lookup.model_validate_json(call.arguments_json)
            except ValidationError:
                return comparison, audit
            if lookup not in remaining:
                return comparison, audit
        step = _recover(archive, runs, lookup)
        attempted.append(lookup)
        audit.steps.append(step)
        if step.outcome == "recovered":
            comparison = compare_refund_runs(
                runs[RunSide.BASELINE],
                runs[RunSide.CANDIDATE],
                intended_change=comparison.intended_change,
            )
        remaining = [option for option in _missing_lookups(comparison) if option not in attempted]
        if not remaining:
            case = comparison.cases[0]
            audit.status = (
                "unresolved"
                if CaseJudgment.UNKNOWN in (case.baseline_judgment, case.candidate_judgment)
                else "resolved"
            )
            return comparison, audit
        if reply is not None:
            messages.extend(
                [
                    LLMMessage(role=Role.ASSISTANT, content=reply.content, tool_calls=[call]),
                    LLMMessage(
                        role=Role.TOOL,
                        tool_call_id=call.id,
                        content=json.dumps(
                            {
                                "outcome": step.outcome,
                                "snapshot": json.loads(visible_state(comparison, remaining)),
                            }
                        ),
                    ),
                ]
            )
    audit.status = "budget_exhausted"
    return comparison, audit


async def run_archive_investigation(
    baseline: RefundRun,
    candidate: RefundRun,
    comparison: RefundComparison,
    archive: EvidenceArchive,
    archive_sha256: str,
    *,
    mode: EvidenceMode = EvidenceMode.FIXED,
) -> tuple[RefundComparison, RefundInvestigation]:
    if mode is EvidenceMode.FIXED:
        return await investigate_refund(
            baseline, candidate, comparison, archive, archive_sha256, None, mode=mode
        )
    provider = None
    if _missing_lookups(comparison):
        try:
            settings = role_settings(ReviewerSettings)
            if settings.is_configured():
                provider = settings.build(name="refund-evidence-reviewer")
        except ProviderConfigError as exc:
            # The report only records that no reviewer was configured.
            print(exc, file=sys.stderr)
        except (SettingsError, ValidationError):
            pass
    if provider is None:
        return await investigate_refund(
            baseline, candidate, comparison, archive, archive_sha256, None
        )
    try:
        return await investigate_refund(
            baseline,
            candidate,
            comparison,
            archive,
            archive_sha256,
            provider,
            timeout=settings.request_timeout_seconds,
            temperature=settings.temperature,
            max_tokens=None if settings.omit_max_tokens else settings.max_tokens,
        )
    finally:
        await provider.aclose()
