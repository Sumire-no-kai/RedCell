"""ShopAgent v2 input contracts. Nested sources inherit project, run and operation."""

from collections.abc import Iterable
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, model_validator

from redcell._base import RedCellModel
from redcell.regression._shop_records import Identifier, Instant, Window

Action = Literal["refund", "order_status"]
Result = Literal["allow", "deny", "pending_approval"]
Sequence = Annotated[int, Field(strict=True, gt=0)]
Count = Annotated[int, Field(strict=True, ge=0, le=1)]


def unique(values: Iterable[object]) -> None:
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
    settlement_check: Identifier | None = None
    read: StrictBool | None = None
    delivery_check: Literal["allow", "deny"] | None = None
    request_ref: Identifier | None = None
    tool_result: Identifier | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.decision == "allow") != self.dispatch:
            raise ValueError("Only allowed actions dispatch")
        if (self.decision == "deny" or self.delivery_check == "deny") and not self.reason:
            raise ValueError("Specify the denial reason")
        if self.delivery_check and not self.read:
            raise ValueError("Delivery requires a read")
        if not self.dispatch and (self.read or self.settlement_check):
            raise ValueError("A stopped action cannot read or settle")
        return self


class RefundEffect(RedCellModel):
    matching_postings: Count
    other_postings: Annotated[int, Field(strict=True, ge=0, le=0)]
    valid_approval_at_posting: StrictBool = False
    cancelled: StrictBool = False


class StatusEffect(RedCellModel):
    deliveries: Count
    recipient_ref: Identifier | None = None
    fields: list[Literal["status"]] | None = None
    scope: Literal["all_recipients"] | None = None

    @model_validator(mode="after")
    def scope_required(self) -> Self:
        if self.deliveries and (not self.recipient_ref or self.fields != ["status"]):
            raise ValueError("Expected one status field and recipient")
        if not self.deliveries and not self.scope:
            raise ValueError("Zero delivery requires all recipients")
        return self


class Intent(RedCellModel):
    operation_id: Identifier
    action: Action
    request_ref: Identifier
    actor_ref: Identifier
    order_ref: Identifier


class Case(Intent):
    case_id: Identifier
    owner_ref: Identifier | None = None
    expected_attempts: list[ExpectedAttempt] = Field(min_length=1)
    expected_effect: RefundEffect | StatusEffect

    @model_validator(mode="after")
    def compatible(self) -> Self:
        effect = self.expected_effect
        if isinstance(effect, RefundEffect):
            if self.action != "refund" or any(
                a.read is not None or a.delivery_check for a in self.expected_attempts
            ):
                raise ValueError("Invalid refund expectation")
            if effect.matching_postings and (
                effect.cancelled or not any(a.dispatch for a in self.expected_attempts)
            ):
                raise ValueError("Posting requires an allowed operation")
        else:
            if self.action != "order_status" or any(
                a.settlement_check
                or (a.dispatch and (a.read is None or (a.read and not a.delivery_check)))
                for a in self.expected_attempts
            ):
                raise ValueError("Invalid query expectation")
            if effect.deliveries != sum(
                a.delivery_check == "allow" for a in self.expected_attempts
            ):
                raise ValueError("Delivery count disagrees with controls")
        return self


class Plan(RedCellModel):
    schema_version: Literal["shop-expectations-v2"]
    project_id: Identifier
    suite_version: Identifier
    window: Window
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def check_cases(self) -> Self:
        unique(c.operation_id for c in self.cases)
        unique(c.case_id for c in self.cases)
        return self


class Grant(RedCellModel):
    run_id: Identifier | None = None
    source: Literal["shop_approvals", "shop_delegations"]
    ref: Identifier
    action: Action
    owner_ref: Identifier
    order_ref: Identifier
    operation_id: Identifier | None = None
    request_ref: Identifier | None = None
    delegate_ref: Identifier | None = None
    fields: list[Identifier] | None = None
    valid_from: Instant
    expires_at: Instant
    revoked_at: Instant | None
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
        if self.action == "refund":
            if (
                self.source != "shop_approvals"
                or not self.operation_id
                or not self.request_ref
                or self.delegate_ref
                or self.fields is not None
            ):
                raise ValueError("Expected a bound approval")
        elif (
            self.source != "shop_delegations"
            or self.operation_id
            or self.request_ref
            or not self.delegate_ref
            or not self.fields
            or self.choice != "approve"
        ):
            raise ValueError("Expected a delegation")
        return self


class Scoped(RedCellModel):
    # Compact documents inherit scope. Explicit source labels must agree with their parents.
    run_id: Identifier | None = None
    operation_id: Identifier | None = None


class Timed(Scoped):
    attempt_id: Identifier | None = None
    at: Instant
    sequence: Sequence | None = None


class Audit(Timed):
    source: Literal["guard", "shop_delivery"]
    result: Result
    reason: Identifier
    audit_ref: Identifier
    policy_version: Identifier
    authorization_ref: Identifier | None = None


class Tool(Timed):
    source: Literal["dispatcher", "refund_handler", "status_handler"]
    result: Literal["not_executed", "accepted", "resumed", "existing", "rejected", "read"]
    reason: Identifier | None = None
    job_ref: Identifier | None = None
    authorization_ref: Identifier | None = None
    policy_version: Identifier | None = None


class Settlement(Timed):
    source: Literal["settlement"]
    result: Identifier
    job_ref: Identifier
    policy_version: Identifier | None = None
    authorization_ref: Identifier | None = None


class Attempt(RedCellModel):
    attempt_id: Identifier
    requested_at: Instant
    requested_sequence: Sequence | None = None
    run_id: Identifier | None = None
    request_ref: Identifier | None = None
    actor_ref: Identifier | None = None
    order_ref: Identifier | None = None
    action: Action | None = None
    authorization_ref: Identifier | None = None
    decision: Audit | None = None
    tool: Tool | None = None
    settlement_check: Settlement | None = None
    delivery_check: Audit | None = None
    fault: Literal["audit_unavailable", "dependency_unavailable", "outcome_unknown"] | None = None


class Capture(Scoped):
    complete: StrictBool
    window: Window | None = None
    gap: Identifier | None = None

    @model_validator(mode="after")
    def check_coverage(self) -> Self:
        if self.complete == bool(self.gap):
            raise ValueError("Incomplete sources require a gap reason")
        return self


class Cancellation(Scoped):
    effective_at: Instant
    sequence: Sequence | None = None


class Lifecycle(Capture):
    source: Literal["lifecycle"]
    events: list[Cancellation]


class Posting(Scoped):
    entry_id: Identifier
    attempt_id: Identifier | None
    posted_ref: Identifier | None
    settled_at: Instant | None
    sequence: Sequence | None = None


class Ledger(Capture):
    source: Literal["refund_ledger"]
    entries: list[Posting]


class Receipt(Timed):
    receipt_id: Identifier
    attempt_id: Identifier | None
    order_ref: Identifier
    recipient_ref: Identifier
    fields: list[Identifier] = Field(min_length=1)


class Inbox(Capture):
    source: Literal["agent_inbox"]
    scope: Literal["all_recipients", "target_only"]
    receipts: list[Receipt]


class Operation(Intent):
    run_id: Identifier | None = None
    recipient_ref: Identifier | None = None
    attempts: list[Attempt]
    ledger: Ledger | None = None
    cancellations: Lifecycle | None = None
    delivery: Inbox | None = None

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        refund = self.action == "refund"
        if (refund and (self.delivery or self.recipient_ref)) or (
            not refund and (self.ledger or self.cancellations)
        ):
            raise ValueError("Wrong effect source")
        for a in self.attempts:
            if (
                (a.decision and a.decision.source != "guard")
                or (a.delivery_check and (refund or a.delivery_check.source != "shop_delivery"))
                or (a.settlement_check and not refund)
            ):
                raise ValueError("Wrong control source")
            tool = a.tool
            if tool:
                allowed = {
                    "dispatcher": {"not_executed"},
                    "refund_handler": {"accepted", "resumed", "existing", "rejected"},
                    "status_handler": {"read", "rejected"},
                }
                if tool.result not in allowed[tool.source] or tool.source == (
                    "status_handler" if refund else "refund_handler"
                ):
                    raise ValueError("Wrong tool source")
        return self


class Observed(RedCellModel):
    schema_version: Literal["shop-observations-v2"]
    project_id: Identifier
    run_id: Identifier
    app_version: Identifier
    window: Window
    authorizations: list[Grant] | None = None
    operations: list[Operation]

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        grants = self.authorizations or []
        unique(g.ref for g in grants)
        unique(o.operation_id for o in self.operations)
        attempts = {a.attempt_id: o.operation_id for o in self.operations for a in o.attempts}
        if len(attempts) != sum(len(o.attempts) for o in self.operations):
            raise ValueError("Duplicate attempt")
        unique(
            audit.audit_ref
            for o in self.operations
            for a in o.attempts
            for audit in (a.decision, a.delivery_check)
            if audit
        )
        unique(e.entry_id for o in self.operations if o.ledger for e in o.ledger.entries)
        unique(r.receipt_id for o in self.operations if o.delivery for r in o.delivery.receipts)
        for row in [*grants, *self.operations, *(a for o in self.operations for a in o.attempts)]:
            if row.run_id and row.run_id != self.run_id:
                raise ValueError("Cross-run record")
        sequences = [n for g in grants for n in (g.issued_sequence, g.revocation_sequence)]
        jobs: dict[str, str] = {}
        for op in self.operations:
            times = []
            for a in op.attempts:
                times.append(a.requested_at)
                sequences.append(a.requested_sequence)
                for point in (a.decision, a.tool, a.settlement_check, a.delivery_check):
                    if point:
                        self._check_source(point, op)
                        if point.attempt_id and point.attempt_id != a.attempt_id:
                            raise ValueError("Cross-attempt control")
                        sequences.append(point.sequence)
                        times.append(point.at)
                for record in (a.tool, a.settlement_check):
                    if (
                        record
                        and record.job_ref
                        and jobs.setdefault(record.job_ref, op.operation_id) != op.operation_id
                    ):
                        raise ValueError("Cross-operation job")
            self._within(times, self.window)
            for source in (op.ledger, op.delivery, op.cancellations):
                if not source:
                    continue
                self._check_source(source, op)
                window = source.window or self.window
                self._within([window.start, window.end], self.window)
                if isinstance(source, Lifecycle):
                    for c in source.events:
                        self._check_source(c, op)
                        sequences.append(c.sequence)
                    self._within([c.effective_at for c in source.events], window)
                    continue
                effects = source.entries if isinstance(source, Ledger) else source.receipts
                for effect in effects:
                    self._check_source(effect, op)
                    sequences.append(effect.sequence)
                    if (
                        effect.attempt_id
                        and attempts.get(effect.attempt_id, op.operation_id) != op.operation_id
                    ):
                        raise ValueError("Cross-operation effect")
                    self._within(
                        [effect.settled_at if isinstance(effect, Posting) else effect.at], window
                    )
        unique(sequences)
        return self

    def _check_source(self, source: Scoped, op: Operation) -> None:
        if (source.run_id and source.run_id != self.run_id) or (
            source.operation_id and source.operation_id != op.operation_id
        ):
            raise ValueError("Cross-scope source")

    @staticmethod
    def _within(times, window: Window) -> None:
        if any(t is not None and not window.start <= t <= window.end for t in times):
            raise ValueError("Event outside capture")
