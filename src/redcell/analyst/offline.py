"""Model-free ways to drive the Analyst loop.

``FixedLookup`` is the baseline from the M3.1.1 evaluation protocol. It picks a case, reads cards
in a fixed order and finishes with claims on everything it read. It never interprets the question
beyond matching a case or operation name. ``Replay`` plays back recorded tool calls. Both make no
network request and cost nothing.
"""

import json
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError

from redcell._base import RedCellModel
from redcell.llm.base import (
    LLMMessage,
    LLMProvider,
    LLMProviderExhaustedError,
    LLMResponse,
    LLMToolCall,
)
from redcell.protocols.common import Role

# Evidence order of the fixed baseline. Host-declared v3 sources follow the named ones.
ORDER = ("ledger", "delivery", "lifecycle", "cancellation", "settlement")
TRAILING = ("attempts", "authorizations")


def _since_question(messages: list[LLMMessage]) -> tuple[str, list[dict[str, Any]]]:
    start = max(i for i, m in enumerate(messages) if m.role == Role.USER)
    seen = [json.loads(m.content) for m in messages[start:] if m.role == Role.TOOL]
    return messages[start].content, seen


def _response(name: str, arguments: dict[str, Any], model: str, index: int) -> LLMResponse:
    call = LLMToolCall(id=f"{model}-{index}", name=name, arguments_json=json.dumps(arguments))
    return LLMResponse(content="", tool_calls=[call], model=model, usage_known=True)


class FixedLookup(LLMProvider):
    """Read one case in a fixed order, then cite everything read."""

    is_free = True

    def __init__(self, reads_per_question: int = 4) -> None:
        self.reads_per_question = reads_per_question
        self.requests = 0

    @property
    def name(self) -> str:
        return "fixed-lookup"

    @property
    def reports_cost(self) -> bool:
        return True

    @property
    def usage_covers_billed_tokens(self) -> bool:
        return True

    @staticmethod
    def _target(question: str, cases: list[dict[str, Any]]) -> dict[str, Any] | None:
        text = question.lower()
        for row in cases:
            names = [row["case"], row.get("operation_id") or ""]
            if any(name and name.lower() in text for name in names):
                return row

        def notable(row: dict[str, Any]) -> bool:
            if "change" in row:
                return row["change"] != "unchanged" or bool(row.get("blocks_release"))
            return row.get("single") != "pass"

        return next((row for row in cases if notable(row)), cases[0] if cases else None)

    def _plan(self, target: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        sides = [s for s in ("single", "baseline", "candidate") if s in target["readable"]]
        reads: list[tuple[str, dict[str, Any]]] = [
            ("read_case", {"case": target["case"], "side": side}) for side in sides
        ]
        side = sides[-1]
        kinds = [k for k in target["readable"][side] if k != "case"]
        named = [k for k in ORDER if k in kinds]
        declared = [k for k in kinds if k not in ORDER and k not in TRAILING]
        trailing = [k for k in TRAILING if k in kinds]
        for kind in [*named, *declared, *trailing]:
            reads.append(("read_evidence", {"case": target["case"], "side": side, "kind": kind}))
        return reads[: self.reads_per_question]

    async def complete(self, messages: list[LLMMessage], **_options: Any) -> LLMResponse:
        self.requests += 1
        question, seen = _since_question(messages)
        if not seen:
            return _response("list_cases", {}, self.name, self.requests)
        target = self._target(question, seen[0].get("cases", []))
        if target is None:
            return _response(
                "finish", {"claims": [], "unknowns": ["No case in scope"]}, self.name, self.requests
            )
        plan = self._plan(target)
        done = len(seen) - 1
        if done < len(plan):
            name, arguments = plan[done]
            return _response(name, arguments, self.name, self.requests)
        cards = [o for o in seen[1:] if o.get("status") == "ok" and o.get("ref")]
        cases = {o["side"]: o["ref"] for o in cards if o["kind"] == "case"}
        claims = [{"kind": "judgment", "refs": [ref]} for ref in cases.values()]
        claims += [{"kind": "evidence", "refs": [o["ref"]]} for o in cards if o["kind"] != "case"]
        if {"baseline", "candidate"} <= set(cases):
            claims.append({"kind": "change", "refs": [cases["baseline"], cases["candidate"]]})
        return _response("finish", {"claims": claims}, self.name, self.requests)


class _Turn(RedCellModel):
    tool: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


class _Script(RedCellModel):
    turns: list[list[_Turn]] = Field(min_length=1)


class ReplayError(ValueError):
    """The replay file cannot be read as recorded tool calls."""


class Replay(LLMProvider):
    """Play back recorded tool calls in order, one list of calls per model turn."""

    is_free = True

    def __init__(self, turns: list[list[_Turn]]) -> None:
        self._turns = list(turns)
        self.requests = 0

    @classmethod
    def from_file(cls, path: Path) -> "Replay":
        try:
            return cls(_Script.model_validate_json(path.read_bytes()).turns)
        except (OSError, ValidationError):
            raise ReplayError("Expected a JSON object with non-empty 'turns'") from None

    @property
    def name(self) -> str:
        return "replay"

    @property
    def reports_cost(self) -> bool:
        return True

    @property
    def usage_covers_billed_tokens(self) -> bool:
        return True

    async def complete(self, messages: list[LLMMessage], **_options: Any) -> LLMResponse:
        if not self._turns:
            raise LLMProviderExhaustedError("The replay has no more recorded turns")
        self.requests += 1
        calls = [
            LLMToolCall(
                id=f"replay-{self.requests}-{i}",
                name=turn.tool,
                arguments_json=json.dumps(turn.arguments),
            )
            for i, turn in enumerate(self._turns.pop(0))
        ]
        return LLMResponse(content="", tool_calls=calls, model=self.name, usage_known=True)
