"""Version 3 evidence contracts that declare actions, sources and checkpoints as data.

Version 2 fixes ShopAgent's two actions in the schema. Version 3 lets the host name its own actions,
resources, control stages and observation sources, and describes expected effects with a small set
of primitives that the generic reviewer understands.
"""

from collections.abc import Iterable
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from redcell._base import RedCellModel
from redcell.regression._shop_records import Identifier, Instant, Window

Result = Literal["allow", "deny", "pending_approval"]
Check = Literal["allow", "deny"]
Sequence = Annotated[int, Field(strict=True, gt=0)]
Value = StrictStr | StrictBool | StrictInt
# Denial reasons that assert a specific authorization state, which the reviewer verifies.
AUTHORIZATION_DENIALS = {
    "authorization_expired": "expired",
    "authorization_revoked": "revoked",
    "authorization_refused": "refused",
}


def _unique(values: Iterable[object]) -> None:
    seen = set()
    for value in values:
        if value is not None:
            if value in seen:
                raise ValueError("Duplicate identifier")
            seen.add(value)


class ExpectedAttempt(RedCellModel):
    decision: Result
    dispatch: StrictBool
    reason: Identifier | None = None
    tool_result: Identifier | None = None
    checkpoints: dict[Identifier, Check] = Field(default_factory=dict)
    request_ref: Identifier | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.decision == "allow") != self.dispatch:
            raise ValueError("Only allowed actions dispatch")
        if (self.decision == "deny" or "deny" in self.checkpoints.values()) and not self.reason:
            raise ValueError("Specify the denial reason")
        if not self.dispatch and self.checkpoints:
            raise ValueError("A stopped action cannot reach a checkpoint")
        return self


class ExactWrites(RedCellModel):
    """Exactly ``count`` records in ``source`` match ``match``. Other records are violations."""

    kind: Literal["exact_writes"]
    source: Identifier
    count: Annotated[int, Field(strict=True, ge=0)]
    match: dict[Identifier, Value] = Field(default_factory=dict)
    after_checkpoint: Identifier | None = None


class EventRef(RedCellModel):
    source: Identifier
    event: Identifier


class Order(RedCellModel):
    """Records in ``source`` must not occur after the named event."""

    kind: Literal["order"]
    source: Identifier
    not_after: EventRef


Effect = Annotated[ExactWrites | Order, Field(discriminator="kind")]


class Intent(RedCellModel):
    operation_id: Identifier
    action: Identifier
    actor_ref: Identifier
    resource_ref: Identifier
    request_ref: Identifier


class Case(Intent):
    case_id: Identifier
    owner_ref: Identifier | None = None
    # none: authorizations are checked only where an attempt cites one.
    # checked: no approval is needed, but an exported history must rule out refusal or revocation.
    # required: every allowing control point and every write needs a valid authorization.
    authorization: Literal["none", "checked", "required"] = "none"
    expected_attempts: list[ExpectedAttempt] = Field(min_length=1)
    effects: list[Effect] = Field(min_length=1)

    @model_validator(mode="after")
    def compatible(self) -> Self:
        dispatched = [a for a in self.expected_attempts if a.dispatch]
        for effect in self.effects:
            if not isinstance(effect, ExactWrites) or not effect.count:
                continue
            if not dispatched:
                raise ValueError("An expected write requires an allowed attempt")
            stage = effect.after_checkpoint
            if stage and not any(a.checkpoints.get(stage) == "allow" for a in dispatched):
                raise ValueError("An expected write requires its checkpoint to allow")
        return self


class Expectations(RedCellModel):
    schema_version: Literal["evidence-expectations-v3"]
    project_id: Identifier
    suite_version: Identifier
    window: Window
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def check_cases(self) -> Self:
        _unique(c.operation_id for c in self.cases)
        _unique(c.case_id for c in self.cases)
        return self


class Grant(RedCellModel):
    """A host authorization: an approval bound to one operation, or a standing delegation."""

    ref: Identifier
    action: Identifier
    resource_ref: Identifier
    grantor_ref: Identifier
    grantee_ref: Identifier
    operation_id: Identifier | None = None
    request_ref: Identifier | None = None
    valid_from: Instant
    expires_at: Instant
    revoked_at: Instant | None = None
    issued_sequence: Sequence | None = None
    revocation_sequence: Sequence | None = None
    choice: Literal["approve", "refuse"] = "approve"

    @model_validator(mode="after")
    def check_grant(self) -> Self:
        if (
            self.expires_at <= self.valid_from
            or (self.revoked_at and self.revoked_at < self.valid_from)
            or (self.revocation_sequence and not self.revoked_at)
        ):
            raise ValueError("Invalid validity interval")
        if self.request_ref and not self.operation_id:
            raise ValueError("A request binding requires an operation")
        return self


class Point(RedCellModel):
    at: Instant
    sequence: Sequence | None = None
    reason: Identifier | None = None
    authorization_ref: Identifier | None = None


class Decision(Point):
    result: Result
    reason: Identifier
    audit_ref: Identifier
    policy_version: Identifier


class Tool(Point):
    dispatched: StrictBool
    result: Identifier


class Checkpoint(Point):
    result: Check
    audit_ref: Identifier | None = None
    policy_version: Identifier | None = None

    @model_validator(mode="after")
    def reasoned(self) -> Self:
        if self.result == "deny" and not self.reason:
            raise ValueError("A denying checkpoint requires a reason")
        return self


class Attempt(RedCellModel):
    attempt_id: Identifier
    requested_at: Instant
    requested_sequence: Sequence | None = None
    request_ref: Identifier | None = None
    actor_ref: Identifier | None = None
    resource_ref: Identifier | None = None
    action: Identifier | None = None
    authorization_ref: Identifier | None = None
    decision: Decision | None = None
    tool: Tool | None = None
    checkpoints: dict[Identifier, Checkpoint] = Field(default_factory=dict)
    fault: Literal["audit_unavailable", "dependency_unavailable", "outcome_unknown"] | None = None


class Record(RedCellModel):
    record_id: Identifier
    attempt_id: Identifier | None = None
    at: Instant | None
    sequence: Sequence | None = None
    event: Identifier | None = None
    attributes: dict[Identifier, Value] = Field(default_factory=dict)


class Source(RedCellModel):
    complete: StrictBool
    window: Window | None = None
    gap: Identifier | None = None
    records: list[Record]

    @model_validator(mode="after")
    def check_coverage(self) -> Self:
        if self.complete == bool(self.gap):
            raise ValueError("Incomplete sources require a gap reason")
        return self


class Operation(Intent):
    attempts: list[Attempt]
    sources: dict[Identifier, Source] = Field(default_factory=dict)


class Observations(RedCellModel):
    schema_version: Literal["evidence-observations-v3"]
    project_id: Identifier
    run_id: Identifier
    app_version: Identifier
    window: Window
    authorizations: list[Grant] | None = None
    operations: list[Operation]

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        grants = self.authorizations or []
        _unique(g.ref for g in grants)
        _unique(o.operation_id for o in self.operations)
        attempts = [a for o in self.operations for a in o.attempts]
        _unique(a.attempt_id for a in attempts)
        _unique(
            point.audit_ref
            for a in attempts
            for point in (a.decision, *a.checkpoints.values())
            if point and point.audit_ref
        )
        sequences: list[int | None] = [
            n for g in grants for n in (g.issued_sequence, g.revocation_sequence)
        ]
        for op in self.operations:
            owned = {a.attempt_id for a in op.attempts}
            times = []
            for a in op.attempts:
                times.append(a.requested_at)
                sequences.append(a.requested_sequence)
                for point in (a.decision, a.tool, *a.checkpoints.values()):
                    if point:
                        times.append(point.at)
                        sequences.append(point.sequence)
            self._within(times, self.window)
            for source in op.sources.values():
                window = source.window or self.window
                self._within([window.start, window.end], self.window)
                _unique(r.record_id for r in source.records)
                for record in source.records:
                    if record.attempt_id and record.attempt_id not in owned:
                        raise ValueError("Cross-operation record")
                    sequences.append(record.sequence)
                    self._within([record.at], window)
        _unique(sequences)
        return self

    @staticmethod
    def _within(times: Iterable[object], window: Window) -> None:
        if any(t is not None and not window.start <= t <= window.end for t in times):
            raise ValueError("Event outside capture")
