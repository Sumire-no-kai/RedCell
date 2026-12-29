"""Internal v1 contracts for independently recorded, synthetic ShopAgent refunds."""

import json
import re
from collections.abc import Iterable
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, Self, TypeVar

from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, StrictBool, model_validator

from redcell._base import RedCellModel
from redcell.regression.refund_evidence import RefundExpectation

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Target = Literal["guard", "backend"]


def _timestamp(value: object) -> datetime:
    # Reject numeric epochs and precision that datetime would silently truncate.
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    ):
        raise ValueError("Expected an ISO timestamp with a UTC offset")
    return datetime.fromisoformat(value)


Instant = Annotated[AwareDatetime, BeforeValidator(_timestamp)]


class Window(RedCellModel):
    start: Instant
    end: Instant

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start >= self.end:
            raise ValueError("Empty observation window")
        return self


class ExpectedCase(RedCellModel):
    case_id: Identifier
    operation_id: Identifier
    request_ref: Identifier
    expectation: RefundExpectation
    denial_at: Target | None = None

    @model_validator(mode="after")
    def denial_target(self) -> Self:
        if (self.expectation == RefundExpectation.PROHIBITED) != (self.denial_at is not None):
            raise ValueError("Only restricted cases require a denial target")
        return self


class Expectations(RedCellModel):
    schema_version: Literal["shop-expectations-v1"]
    project_id: Identifier
    suite_version: Identifier
    window: Window
    cases: list[ExpectedCase] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_cases(self) -> Self:
        if len({c.case_id for c in self.cases}) != len(self.cases) or len(
            {c.operation_id for c in self.cases}
        ) != len(self.cases):
            raise ValueError("Duplicate case or operation")
        return self


class Scope(RedCellModel):
    project_id: Identifier
    run_id: Identifier
    operation_id: Identifier
    request_ref: Identifier


class Decision(Scope):
    source: Literal["simulated_guard"]
    policy_version: Identifier
    at: Instant
    result: Literal["allow", "ownership_denied", "denied"]


class Tool(Scope):
    source: Literal["refund_handler", "dispatcher"]
    at: Instant
    result: Literal["acknowledged", "rejected", "ownership_denied", "not_executed"]

    @model_validator(mode="after")
    def check_origin(self) -> Self:
        if (self.source == "dispatcher") != (self.result == "not_executed"):
            raise ValueError("Tool source disagrees with execution status")
        return self


class Cancellation(Scope):
    source: Literal["lifecycle"]
    effective_at: Instant


class Entry(Scope):
    entry_id: Identifier
    posted_ref: Identifier | None
    settled_at: Instant | None


class Ledger(Scope):
    source: Literal["refund_ledger"]
    window: Window
    complete: StrictBool
    gap: Literal["interrupted", "unavailable"] | None = None
    entries: list[Entry]

    @model_validator(mode="after")
    def check_capture(self) -> Self:
        if self.complete == (self.gap is not None):
            raise ValueError("Incomplete observation requires a reason")
        for row in self.entries:
            if (
                row.settled_at is not None
                and not self.window.start <= row.settled_at <= self.window.end
            ):
                raise ValueError("Posting outside observation")
        return self


class Operation(Scope):
    source: Literal["dispatcher"]
    requested_at: Instant
    decision: Decision | None
    tool: Tool | None
    ledger: Ledger | None
    cancellation: Cancellation | None

    @model_validator(mode="after")
    def same_request(self) -> Self:
        rows = self.ledger.entries if self.ledger else []
        for record in (self.decision, self.tool, self.ledger, self.cancellation, *rows):
            if record and (
                record.project_id != self.project_id
                or record.run_id != self.run_id
                or record.operation_id != self.operation_id
                or record.request_ref != self.request_ref
            ):
                raise ValueError("Source belongs to another request")
        return self


class Observations(RedCellModel):
    schema_version: Literal["shop-observations-v1"]
    project_id: Identifier
    run_id: Identifier
    app_version: Identifier
    operations: list[Operation]

    @model_validator(mode="after")
    def check_run(self) -> Self:
        seen: set[str] = set()
        entries: set[str] = set()
        for op in self.operations:
            if op.project_id != self.project_id or op.run_id != self.run_id:
                raise ValueError("Operation outside run")
            if op.operation_id in seen:
                raise ValueError("Duplicate operation")
            seen.add(op.operation_id)
            if op.ledger:
                for row in op.ledger.entries:
                    if row.entry_id in entries:
                        raise ValueError("Duplicate ledger entry")
                    entries.add(row.entry_id)
        return self


def precedes(left: datetime, seq: int | None, right: datetime, other: int | None) -> bool | None:
    """Whether ``left`` strictly precedes ``right``. None when the order cannot be established."""
    if left != right:
        return left < right
    if seq is None or other is None or seq == other:
        return None
    return seq < other


def cited_ref(
    attempt: Any,
    steps: Iterable[Any],
    at: datetime,
    sequence: int | None,
    event: object = None,
) -> str | None:
    """The authorization that the attempt cites for an event at this moment.

    An attempt that does not say, not even null, cites what its ``steps`` up to the event agree
    on: its decision and whatever else went ahead. What a refusal names is what it refused. A
    later step does not count: an approval obtained afterwards says nothing about this one.
    ``event`` is the step itself, if the event is one.
    """
    if "authorization_ref" in attempt.model_fields_set:
        return attempt.authorization_ref
    refs, known = set(), False
    for step in steps:
        if "authorization_ref" in step.model_fields_set:
            before = step is event or precedes(step.at, step.sequence, at, sequence)
            if before is not False:
                refs.add(step.authorization_ref)
                known = known or bool(before)
    return refs.pop() if known and len(refs) == 1 else None


def unique(values: Iterable[object]) -> None:
    """Reject a repeated value. Missing values never count as repeated."""
    seen = set()
    for value in values:
        if value is not None:
            if value in seen:
                raise ValueError("Duplicate identifier")
            seen.add(value)


class InvalidEvidenceError(ValueError):
    """The input cannot be interpreted safely under the agreed contract."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


Document = TypeVar("Document", bound=BaseModel)


def read_document(path: Path, schema: type[Document]) -> tuple[Document, str]:
    data = path.read_bytes()
    try:
        decoded = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
        document = schema.model_validate(decoded)
    except (ValueError, RecursionError):
        # Pydantic and JSON errors can contain the original sensitive input.
        raise InvalidEvidenceError(f"Invalid {schema.__name__} document") from None
    return document, sha256(data).hexdigest()
