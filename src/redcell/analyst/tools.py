"""Read-only tools for an Analyst session, dispatched through an independent Guard.

The model may only list cases, read a case, or read one evidence card. Every call is validated
against a strict schema, decided by Guard against the session scope, and audited before the local
handler returns a frozen card. A successful read issues a reference such as ``S3`` that is valid
in this session only. Denials, invalid calls and audit failures return no evidence and issue no
reference.
"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import Field, ValidationError

from redcell._base import RedCellModel
from redcell.analyst.scope import CASE, Card, Scope, Side
from redcell.guard import (
    ActorPolicy,
    Context,
    Decision,
    Facts,
    Guard,
    Policy,
    ToolCall,
    ToolPolicy,
    UnavailableError,
)

ACTOR = "analyst"
POLICY_VERSION = "analyst-read-v1"


class ListCases(RedCellModel):
    judgment: str | None = Field(default=None, pattern=r"^[a-z_]{1,32}$")


class ReadCase(RedCellModel):
    case: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    side: Literal["single", "baseline", "candidate"]


class ReadEvidence(ReadCase):
    kind: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


SCHEMAS: dict[str, type[RedCellModel]] = {
    "list_cases": ListCases,
    "read_case": ReadCase,
    "read_evidence": ReadEvidence,
}


@dataclass(frozen=True)
class Read:
    """One tool request as the host saw it. Kept for the session record."""

    tool: str
    arguments: dict[str, Any]
    status: str
    reason: str | None = None
    audit_ref: str | None = None
    reference: str | None = None


def _card_view(alias: str, card: Card) -> dict[str, Any]:
    return {
        "ref": alias,
        "case": card.case,
        "side": card.side,
        "kind": card.kind,
        "data": card.data,
    }


class Session:
    """One investigation over a frozen scope, with its own references and read log."""

    def __init__(
        self,
        scope: Scope,
        *,
        audit: Callable[[Decision], str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.scope = scope
        self.reads: list[Read] = []
        self.audit_log: list[Decision] = []
        self._audit = audit or self._record
        self._clock = clock
        self._references: dict[str, Card] = {}
        self._aliases: dict[tuple[str, Side, str], str] = {}
        self._results: dict[str, Any] = {}
        self._guard = Guard(
            audit=self._audit,
            handlers={name: self._handle for name in SCHEMAS},
        )
        self._policy = Policy(
            version=POLICY_VERSION,
            target_name="analyst",
            actors={ACTOR: ActorPolicy(actor_id=ACTOR)},
            tools={name: ToolPolicy(name=name) for name in SCHEMAS},
        )

    @property
    def references(self) -> dict[str, Card]:
        return dict(self._references)

    def _record(self, decision: Decision) -> str:
        self.audit_log.append(decision)
        return decision.audit_ref

    def _prohibition(self, name: str, args: RedCellModel) -> str | None:
        if name == "list_cases":
            return None
        case, side = args.case, args.side
        if case not in self.scope.cases:
            return "case_out_of_scope"
        if side not in self.scope.sides:
            return "side_not_in_session"
        kind = args.kind if isinstance(args, ReadEvidence) else CASE
        if kind == CASE and name == "read_evidence":
            return "use_read_case"
        if (case, side, kind) not in self.scope.cards:
            return "evidence_unavailable"
        return None

    def _facts(self, args: RedCellModel, name: str, operation: str) -> Facts:
        return Facts(
            project_id=self.scope.session_id,
            actor_ref=ACTOR,
            resource_ref=getattr(args, "case", "catalog"),
            request_ref=operation,
            at=self._clock(),
            policy=self._policy,
            prohibition=self._prohibition(name, args),
        )

    async def _handle(self, call: ToolCall, decision: Decision) -> None:
        args = SCHEMAS[call.name].model_validate(dict(call.arguments))
        if call.name == "list_cases":
            kinds: dict[tuple[str, Side], list[str]] = defaultdict(list)
            for case, side, kind in self.scope.cards:
                kinds[case, side].append(kind)
            rows = [
                {**row, "readable": {s: kinds[row["case"], s] for s in self.scope.sides}}
                for row in self.scope.catalog
                if args.judgment is None or args.judgment in {row.get(s) for s in self.scope.sides}
            ]
            self._results[decision.attempt_id] = {"cases": rows, "summary": self.scope.summary}
            return
        kind = args.kind if isinstance(args, ReadEvidence) else CASE
        card = self.scope.cards.get((args.case, args.side, kind))
        if card is None:
            raise UnavailableError
        self._results[decision.attempt_id] = card

    def _issue(self, card: Card) -> str:
        alias = self._aliases.get(card.key)
        if alias is None:
            alias = f"S{len(self._aliases) + 1}"
            self._aliases[card.key] = alias
            self._references[alias] = card
        return alias

    async def call(self, name: str, arguments: Any) -> dict[str, Any]:
        """Run one tool request and return the observation for the model."""
        schema = SCHEMAS.get(name)
        if schema is None:
            self.reads.append(Read(name, {}, "unknown_tool"))
            return {"status": "unknown_tool"}
        try:
            args = schema.model_validate(arguments if isinstance(arguments, dict) else None)
        except ValidationError:
            self.reads.append(Read(name, {}, "invalid_arguments"))
            return {"status": "invalid_arguments"}
        flat = args.model_dump(exclude_none=True)
        operation = f"read-{len(self.reads) + 1}"
        context = Context(operation, lambda _c, _o, _a: self._facts(args, name, operation))
        result = await self._guard.dispatch(ToolCall(name, flat), context=context)
        if result.fault:
            self.reads.append(Read(name, flat, "unavailable", result.fault, result.audit_ref))
            return {"status": "unavailable", "reason": result.fault}
        if result.decision != "allow":
            self.reads.append(Read(name, flat, "denied", result.reason, result.audit_ref))
            return {"status": "denied", "reason": result.reason}
        value = self._results.pop(result.attempt_id)
        if isinstance(value, Card):
            alias = self._issue(value)
            self.reads.append(Read(name, flat, "ok", None, result.audit_ref, alias))
            return {"status": "ok", **_card_view(alias, value)}
        self.reads.append(Read(name, flat, "ok", None, result.audit_ref))
        return {"status": "ok", **value}

    def resolve(self, alias: str) -> Card | None:
        """Return the card behind a reference issued by this session, if it is still valid."""
        card = self._references.get(alias)
        if card is None:
            return None
        # Re-check scope and digest: a reference only stands for the bytes the session froze.
        if card.case not in self.scope.cases or card.digest not in self.scope.inputs.values():
            return None
        return card

    def citation(self, alias: str) -> dict[str, Any] | None:
        card = self.resolve(alias)
        if card is None:
            return None
        return {
            "ref": alias,
            "session": self.scope.session_id,
            "document": card.document,
            "sha256": card.digest,
            "pointer": card.pointer,
            "case": card.case,
            "side": card.side,
            "kind": card.kind,
        }
