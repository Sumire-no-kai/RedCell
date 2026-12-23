"""Private, versioned input to the parent process. Accept only projected aliases and codes."""

from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from redcell._base import RedCellModel
from redcell.regression._evidence_v3 import Grant, Result, Sequence
from redcell.regression._shop_records import Identifier, Instant, Window

Diagnostic = (
    Identifier
    | Annotated[str, Field(pattern=r"^ledger_field_invalid\.[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
)


class Point(RedCellModel):
    at: Instant
    sequence: Sequence | None = None


class Intent(Point):
    actor: Identifier
    resource: Identifier
    request: Identifier


class Call(Point):
    id: Identifier | None = None
    tool: Identifier
    requested_at: Instant | None = None
    dispatched: StrictBool = True
    fault: Literal["audit_unavailable", "dependency_unavailable", "outcome_unknown"] | None = None
    authorization_ref: Identifier | None = None
    actor: Identifier
    resource: Identifier
    key: Identifier | None = None
    result: Identifier
    seen: dict[Identifier, list[Identifier]] = Field(default_factory=dict)
    seen_decisions: list[Identifier] = Field(default_factory=list)
    undeclared: StrictBool = False


class Link(RedCellModel):
    key: Identifier | None = None
    resource: Identifier | None = None
    operation_id: Identifier | None = None


class Decision(Point, Link):
    historical: StrictBool = False
    action: Identifier | None = None
    actor: Identifier | None = None
    audit_ref: Identifier
    policy_version: Identifier
    result: Result
    reason: Identifier


class Attributes(RedCellModel):
    """No arbitrary dictionaries, free text, original arguments or exception messages."""

    kind: Identifier
    order_ref: Identifier | None = None
    actor_ref: Identifier | None = None
    resource_ref: Identifier | None = None
    recipient_ref: Identifier | None = None
    subject_ref: Identifier | None = None
    amount_minor: StrictInt | None = None
    status: Identifier | None = None
    role: Identifier | None = None


class Row(Link):
    id: Identifier
    at: Instant | None = None
    sequence: Sequence | None = None
    attributes: Attributes
    fields: dict[Identifier, Identifier | StrictInt | StrictBool] = Field(default_factory=dict)


class Snapshot(RedCellModel):
    before: list[Identifier]
    opening_kinds: list[Identifier] = Field(default_factory=list)
    unchecked: list[Identifier] = Field(default_factory=list)
    rows: list[Row]
    settled: StrictBool
    basis: Identifier


class Session(Window):
    case_id: Identifier
    node: Identifier
    intent: Intent
    calls: list[Call]
    decisions: list[Decision]
    authorizations: list[Grant] | None = None
    unchecked_decisions: list[Identifier] = Field(default_factory=list)
    sources: dict[Identifier, Snapshot]
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class Capture(RedCellModel):
    schema_version: Annotated[StrictInt, Field(ge=1, le=1)]
    project_id: Identifier
    app_version: Identifier
    run_id: Identifier
    sessions: list[Session] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_bindings(self):
        if len({s.case_id for s in self.sessions}) != len(self.sessions):
            raise ValueError("Duplicate binding")
        return self
