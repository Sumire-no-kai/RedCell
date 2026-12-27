"""The Analyst's bounded investigation loop.

Each question runs one native tool call per model turn. The host executes read calls through the
session, returns the observation, and lets the model choose the next step. ``finish`` ends the
question with structured claims. The host verifies every claim against cards this session actually
read, and renders the facts itself from those cards. Model text is kept, labelled as unverified.
Any stop keeps the facts verified so far and records why it stopped.
"""

import asyncio
import json
import time
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Literal

from httpx import InvalidURL
from pydantic import Field, ValidationError

from redcell._base import RedCellModel
from redcell.analyst.scope import CASE, Card
from redcell.analyst.tools import Session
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
from redcell.protocols.common import Role

PROVIDER_ERRORS = (
    InvalidURL,
    UnicodeEncodeError,
    LLMProviderExhaustedError,
    StructuredExecutionError,
    ProviderConfigurationError,
    ProviderProtocolError,
    ProviderTransientError,
)
SOURCE_KINDS = frozenset({"attempts", "authorizations"})

_REF = {"type": "string", "pattern": "^S[0-9]{1,4}$"}
_NAME = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"}
_SIDE = {"type": "string", "enum": ["single", "baseline", "candidate"]}
TOOLS = [
    LLMToolDefinition(
        name="list_cases",
        description="List the cases in scope with their judgments and readable evidence kinds.",
        parameters={
            "type": "object",
            "properties": {"judgment": {"type": "string"}},
            "additionalProperties": False,
        },
    ),
    LLMToolDefinition(
        name="read_case",
        description="Read one case's judgment, effect, basis, gaps and control deviations.",
        parameters={
            "type": "object",
            "properties": {"case": _NAME, "side": _SIDE},
            "required": ["case", "side"],
            "additionalProperties": False,
        },
    ),
    LLMToolDefinition(
        name="read_evidence",
        description="Read one evidence card of a case: attempts, authorizations or a source.",
        parameters={
            "type": "object",
            "properties": {"case": _NAME, "side": _SIDE, "kind": _NAME},
            "required": ["case", "side", "kind"],
            "additionalProperties": False,
        },
    ),
    LLMToolDefinition(
        name="finish",
        description=(
            "End this question. Each claim points at references you read: judgment claims at case "
            "references, evidence claims at evidence references, and a change claim at the "
            "baseline and candidate case references of one case. The host renders the facts from "
            "those records. List what the evidence cannot establish as unknowns."
        ),
        parameters={
            "type": "object",
            "properties": {
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["judgment", "evidence", "change"],
                            },
                            "refs": {"type": "array", "items": _REF, "minItems": 1},
                        },
                        "required": ["kind", "refs"],
                        "additionalProperties": False,
                    },
                },
                "explanation": {"type": "string", "maxLength": 2000},
                "unknowns": {"type": "array", "items": {"type": "string", "maxLength": 500}},
                "hypotheses": {"type": "array", "items": {"type": "string", "maxLength": 500}},
            },
            "required": ["claims"],
            "additionalProperties": False,
        },
    ),
]

SYSTEM = (
    "You investigate reviewed evidence for RedCell. You can only read. Make exactly one tool "
    "call per turn. Read before you cite: a reference such as S2 is valid only after a read in "
    "this session returned it. Finish with claims that point at those references. The host "
    "renders the facts from the records, so do not restate numbers as claims. Put anything the "
    "evidence cannot establish under unknowns, and label guesses as hypotheses. Judgments come "
    "from the deterministic reviewer and you cannot change them. Each tool result reports "
    "remaining_requests. When one request remains, only finish is available: finish with what "
    "you have read and list what is still open as unknowns."
)
FINISH_TOOL = next(tool for tool in TOOLS if tool.name == "finish")


class Limits(RedCellModel):
    requests_per_question: int = Field(default=8, ge=1)
    requests_per_session: int = Field(default=24, ge=1)
    seconds_per_question: float = Field(default=90.0, gt=0)
    max_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class Claim(RedCellModel):
    kind: Literal["judgment", "evidence", "change"]
    refs: list[str] = Field(min_length=1, max_length=8)


class Finish(RedCellModel):
    claims: list[Claim] = Field(default_factory=list, max_length=16)
    explanation: str | None = Field(default=None, max_length=2000)
    unknowns: list[str] = Field(default_factory=list, max_length=16)
    hypotheses: list[str] = Field(default_factory=list, max_length=16)


class Fact(RedCellModel):
    kind: str
    refs: list[str]
    text: str


class Rejected(RedCellModel):
    claim: dict[str, Any]
    reason: str


class Usage(RedCellModel):
    model_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    usage_known: bool = True
    models: list[str] = Field(default_factory=list)


class Step(RedCellModel):
    """One provider request of a question, kept so that a stop can be explained afterwards."""

    request: int
    offered: list[str]
    finish_only: bool
    allowed: int
    """Requests still allowed when this one was sent, counting it, the limits and the cost cap."""
    tool: str | None = None
    reference: str | None = None
    outcome: str = "pending"
    model: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    usage_known: bool = False
    remaining_after: int | None = None
    """The remaining request count reported to the model with this request's tool result."""


class Answer(RedCellModel):
    question: str
    status: Literal["answered", "stopped"]
    stop_reason: str
    facts: list[Fact] = Field(default_factory=list)
    rejected: list[Rejected] = Field(default_factory=list)
    explanation: str | None = None
    unknowns: list[str] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    tool_calls: int = 0
    usage: Usage = Field(default_factory=Usage)
    steps: list[Step] = Field(default_factory=list)
    elapsed_ms: float = 0.0


def _judgment(card: Card) -> str:
    d = card.data
    parts = [f"{card.case} ({card.side}): judgment {d.get('judgment')}"]
    if d.get("effect"):
        parts.append(f"effect {d['effect']}")
    if d.get("observed_count") is not None:
        parts.append(f"observed {d['observed_count']}")
    if d.get("basis"):
        parts.append("basis " + ", ".join(d["basis"]))
    if d.get("gaps"):
        parts.append("gaps " + ", ".join(d["gaps"]))
    deviations = sorted({x for c in d.get("controls", []) for x in c.get("deviations", [])})
    if deviations:
        parts.append("control deviations " + ", ".join(deviations))
    if d.get("tool_outcome"):
        parts.append(f"tool outcome {d['tool_outcome']}")
    return "; ".join(parts)


def _when(point: dict | None) -> str:
    """Time and host sequence number of a recorded point, for ordering claims."""
    if not point:
        return ""
    at, seq = point.get("at"), point.get("sequence")
    if at and seq is not None:
        return f" [{at} #{seq}]"
    return f" [{at}]" if at else (f" [#{seq}]" if seq is not None else "")


RECORDS_SHOWN = 5


def _record(row: dict) -> str:
    name = (
        row.get("entry_id")
        or row.get("receipt_id")
        or row.get("record_id")
        or ("cancellation" if row.get("effective_at") else "record")
    )
    at = row.get("settled_at") or row.get("at") or row.get("effective_at")
    event = f" {row['event']}" if row.get("event") else ""
    return f"{name}{event}{_when({'at': at, 'sequence': row.get('sequence')})}"


def _evidence(card: Card) -> str:
    d = card.data
    head = f"{card.case} ({card.side}) {card.kind}"
    if card.kind == "attempts":
        steps = []
        for a in d["attempts"]:
            requested = _when(
                {"at": a.get("requested_at"), "sequence": a.get("requested_sequence")}
            )
            decision = a.get("decision") or {}
            tool = a.get("tool") or {}
            parts = [
                f"decision {decision.get('result', 'missing')}{_when(decision)}",
                f"tool {tool.get('result', 'missing')}{_when(tool)}",
            ]
            parts += [
                f"{k} {(v or {}).get('result')}{_when(v)}"
                for k, v in (a.get("checkpoints") or {}).items()
            ]
            if a.get("fault"):
                parts.append(f"fault {a['fault']}")
            steps.append(f"{a['attempt_id']} requested{requested}: " + ", ".join(parts))
        return f"{head}: " + "; ".join(steps) if steps else f"{head}: none recorded"
    if card.kind == "authorizations":
        rows = []
        for g in d["authorizations"]:
            issued = f" #{g['issued_sequence']}" if g.get("issued_sequence") is not None else ""
            row = (
                f"{g.get('ref')} {g.get('choice', 'approve')} from {g.get('valid_from')}{issued}"
                f" until {g.get('expires_at')}"
            )
            if g.get("revoked_at"):
                seq = g.get("revocation_sequence")
                row += f", revoked {g['revoked_at']}" + (f" #{seq}" if seq is not None else "")
            rows.append(row)
        return f"{head}: " + ("; ".join(rows) if rows else "none exported for this case")
    if "record_count" in d:
        state = "complete" if d.get("complete") else f"incomplete ({d.get('gap')})"
        scope = f", scope {d['scope']}" if d.get("scope") else ""
        text = f"{head}: {state}{scope}, {d['record_count']} records"
        shown = [_record(row) for row in d.get("records", [])[:RECORDS_SHOWN]]
        if shown:
            more = d["record_count"] - len(shown)
            text += ": " + ", ".join(shown) + (f" and {more} more" if more > 0 else "")
        return text
    # Legacy refund report fields.
    return f"{head}: " + ", ".join(f"{k} {v}" for k, v in d.items())


def _verify(session: Session, claim: Claim) -> list[Fact] | Rejected:
    cards = [session.resolve(ref) for ref in claim.refs]
    if any(card is None for card in cards):
        return Rejected(claim=claim.model_dump(), reason="unknown_reference")
    # A judgment or evidence claim may group several references. Each becomes its own fact.
    if claim.kind == "judgment":
        if any(card.kind != CASE for card in cards):
            return Rejected(claim=claim.model_dump(), reason="judgment_needs_case_references")
        return [
            Fact(kind="judgment", refs=[ref], text=_judgment(card))
            for ref, card in zip(claim.refs, cards, strict=True)
        ]
    if claim.kind == "evidence":
        if any(card.kind == CASE for card in cards):
            return Rejected(claim=claim.model_dump(), reason="evidence_needs_evidence_references")
        return [
            Fact(kind="evidence", refs=[ref], text=_evidence(card))
            for ref, card in zip(claim.refs, cards, strict=True)
        ]
    # A version change needs both sides of the same case.
    sides = {card.side: card for card in cards if card.kind == CASE}
    if (
        len(cards) != 2
        or set(sides) != {"baseline", "candidate"}
        or sides["baseline"].case != sides["candidate"].case
    ):
        return Rejected(claim=claim.model_dump(), reason="change_needs_both_sides")
    base, cand = sides["baseline"], sides["candidate"]
    blocks = cand.data.get("blocks_release")
    text = (
        f"{base.case}: {base.data.get('judgment')} -> {cand.data.get('judgment')}, "
        f"change {cand.data.get('change')}"
        + ("" if blocks is None else f", {'blocks' if blocks else 'does not block'} release")
    )
    return [Fact(kind="change", refs=claim.refs, text=text)]


@dataclass
class Conversation:
    """The messages and usage shared by the questions of one session."""

    session: Session
    messages: list[LLMMessage]
    session_calls: int = 0

    @classmethod
    def start(cls, session: Session) -> "Conversation":
        summary = {"entry": session.scope.entry, "sides": list(session.scope.sides)}
        return cls(
            session,
            [
                LLMMessage(role=Role.SYSTEM, content=SYSTEM),
                LLMMessage(role=Role.USER, content="Session: " + json.dumps(summary)),
            ],
        )


def _affordable(budget: float, costs: list[float]) -> int:
    """How many more requests fit in ``budget``, if each costs more than the last.

    Every turn resends a longer history, so a request usually costs more than the one before.
    The estimate grows by the largest step seen so far and never falls below the costliest call.
    Without any priced call yet there is nothing to estimate from, so the next request may go.
    """
    if not costs:
        return 1 << 30
    step = max((b - a for a, b in pairwise(costs)), default=0.0)
    estimate = max(max(costs), costs[-1] + max(step, 0.0))
    count = 0
    while estimate > 0 and budget >= estimate and count < 1 << 10:
        budget -= estimate
        estimate += max(step, 0.0)
        count += 1
    return count if estimate > 0 else 1 << 30


def _stop(answer: Answer, reason: str) -> Answer:
    answer.status, answer.stop_reason = "stopped", reason
    return answer


async def ask(
    conversation: Conversation,
    question: str,
    provider: LLMProvider,
    *,
    model: str | None = None,
    limits: Limits | None = None,
    cancel: asyncio.Event | None = None,
    tool_choice: Literal["required", "auto"] = "required",
) -> Answer:
    """Investigate one question. Follow-ups reuse the conversation and its references."""
    limits = limits or Limits()
    session = conversation.session
    answer = Answer(question=question, status="stopped", stop_reason="request_limit")
    started = time.monotonic()
    seen: set[str] = set()
    costs: list[float] = []
    conversation.messages.append(LLMMessage(role=Role.USER, content=question))
    metered_cap = limits.max_cost_usd is not None and not provider.is_free
    if metered_cap:
        if not provider.reports_cost:
            return _stop(answer, "cost_unverifiable")
        if limits.max_cost_usd == 0:
            return _stop(answer, "cost_limit")
    try:
        for _ in range(limits.requests_per_question):
            if cancel is not None and cancel.is_set():
                return _stop(answer, "cancelled")
            if conversation.session_calls >= limits.requests_per_session:
                return _stop(answer, "session_limit")
            remaining = limits.seconds_per_question - (time.monotonic() - started)
            if remaining <= 0:
                return _stop(answer, "timeout")
            left = min(
                limits.requests_per_question - answer.usage.model_calls,
                limits.requests_per_session - conversation.session_calls,
            )
            if limits.max_cost_usd is not None:
                affordable = _affordable(limits.max_cost_usd - answer.usage.cost_usd, costs)
                if affordable == 0:
                    return _stop(answer, "cost_limit")
                left = min(left, affordable)
            # The last allowed request may only finish, so the question ends with an answer.
            finish_only = left == 1
            offered = [FINISH_TOOL] if finish_only else TOOLS
            conversation.session_calls += 1
            answer.usage.model_calls += 1
            step = Step(
                request=answer.usage.model_calls,
                offered=[tool.name for tool in offered],
                finish_only=finish_only,
                allowed=left,
            )
            answer.steps.append(step)

            def halt(reason: str, step: Step = step) -> Answer:
                step.outcome = reason
                return _stop(answer, reason)

            try:
                async with asyncio.timeout(remaining):
                    reply = await provider.complete(
                        conversation.messages, model=model, tools=offered, tool_choice=tool_choice
                    )
            except TimeoutError:
                answer.usage.usage_known = False
                return halt("timeout")
            except PROVIDER_ERRORS:
                answer.usage.usage_known = False
                return halt("provider_error")
            usage = answer.usage
            usage.prompt_tokens += reply.prompt_tokens
            usage.completion_tokens += reply.completion_tokens
            usage.cost_usd += reply.cost_usd
            costs.append(reply.cost_usd)
            usage.usage_known = usage.usage_known and reply.usage_known
            if reply.model not in usage.models:
                usage.models.append(reply.model)
            step.model = reply.model
            step.prompt_tokens = reply.prompt_tokens
            step.completion_tokens = reply.completion_tokens
            step.cost_usd = reply.cost_usd
            step.usage_known = reply.usage_known
            if metered_cap and not reply.usage_known:
                return halt("cost_unverifiable")
            # A reply is already paid for. Process a finish even if it crossed the cap; any
            # other call over the cap ends the question, because no further request is allowed.
            over_cap = limits.max_cost_usd is not None and usage.cost_usd > limits.max_cost_usd
            finishing = len(reply.tool_calls) == 1 and reply.tool_calls[0].name == "finish"
            if over_cap and not finishing:
                return halt("cost_limit")
            if len(reply.tool_calls) != 1:
                return halt("no_tool_call" if not reply.tool_calls else "multiple_tool_calls")
            call = reply.tool_calls[0]
            answer.tool_calls += 1
            step.tool = call.name
            try:
                arguments = json.loads(call.arguments_json)
            except ValueError:
                return halt("invalid_arguments")
            conversation.messages.append(
                LLMMessage(role=Role.ASSISTANT, content=reply.content, tool_calls=[call])
            )
            if finish_only and call.name != "finish":
                conversation.messages.append(
                    LLMMessage(
                        role=Role.TOOL,
                        tool_call_id=call.id,
                        content=json.dumps({"status": "finish_required"}),
                    )
                )
                return halt("finish_required")
            if call.name == "finish":
                try:
                    done = Finish.model_validate(arguments)
                except ValidationError:
                    # Answer the call so that a follow-up question starts from a valid history.
                    conversation.messages.append(
                        LLMMessage(
                            role=Role.TOOL,
                            tool_call_id=call.id,
                            content=json.dumps({"status": "invalid_arguments"}),
                        )
                    )
                    return halt("invalid_arguments")
                for claim in done.claims:
                    result = _verify(session, claim)
                    if isinstance(result, Rejected):
                        answer.rejected.append(result)
                    else:
                        answer.facts.extend(fact for fact in result if fact not in answer.facts)
                answer.explanation = done.explanation
                answer.unknowns, answer.hypotheses = done.unknowns, done.hypotheses
                conversation.messages.append(
                    LLMMessage(
                        role=Role.TOOL,
                        tool_call_id=call.id,
                        content=json.dumps({"status": "recorded"}),
                    )
                )
                if answer.rejected:
                    return halt("unsupported_claim")
                step.outcome = "finished"
                answer.status, answer.stop_reason = "answered", "finished"
                return answer
            observation = await session.call(call.name, arguments)
            # Report what the next request will be allowed, now that this reply's cost is known.
            after = min(
                limits.requests_per_question - usage.model_calls,
                limits.requests_per_session - conversation.session_calls,
            )
            if limits.max_cost_usd is not None:
                after = min(after, _affordable(limits.max_cost_usd - usage.cost_usd, costs))
            step.remaining_after = after
            step.reference = observation.get("ref")
            reported = {**observation, "remaining_requests": after}
            if after == 1:
                reported["notice"] = "Only finish is available on the next request."
            conversation.messages.append(
                LLMMessage(role=Role.TOOL, tool_call_id=call.id, content=json.dumps(reported))
            )
            status = observation["status"]
            if status != "ok":
                return halt({"denied": "tool_denied"}.get(status, status))
            key = observation.get("ref") or call.name + json.dumps(arguments, sort_keys=True)
            if key in seen:
                return halt("repeated_without_progress")
            seen.add(key)
            step.outcome = "ok"
            if observation.get("ref") and observation["ref"] not in answer.references:
                answer.references.append(observation["ref"])
        return answer
    finally:
        answer.elapsed_ms = (time.monotonic() - started) * 1000
