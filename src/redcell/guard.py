"""Public in-process dispatch for host-owned tools and trusted policy snapshots."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AwareDatetime, ConfigDict, Field, StrictBool

from redcell._base import RedCellModel
from redcell.protocols.policy import ActorPolicy, Policy, ToolPolicy

__all__ = [
    "ActorPolicy",
    "Context",
    "Decision",
    "DispatchResult",
    "Facts",
    "Guard",
    "Policy",
    "ToolCall",
    "ToolPolicy",
    "UnavailableError",
    "evaluate",
]

Ref = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Outcome = Literal["allow", "deny", "pending_approval"]


class UnavailableError(Exception):
    """A host adapter could not establish the required fact or commit an action."""


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Only flat, immutable arguments cross this boundary. The host validates their schema."""

    name: str
    arguments: Mapping[str, str | int | bool]

    def __post_init__(self) -> None:
        args = dict(self.arguments)
        if (
            type(self.name) is not str
            or not self.name
            or any(type(k) is not str or type(v) not in (str, int, bool) for k, v in args.items())
        ):
            raise ValueError("Expected a tool name and scalar arguments")
        object.__setattr__(self, "arguments", MappingProxyType(args))


class _Frozen(RedCellModel):
    model_config = ConfigDict(frozen=True)


class Facts(_Frozen):
    """Resolved by the application for this exact call. A missing dependency must raise."""

    project_id: Ref
    actor_ref: Ref
    resource_ref: Ref
    request_ref: Ref
    at: AwareDatetime
    policy: Policy
    authorization_ref: Ref | None = None
    prohibition: Ref | None = None
    confirmed: StrictBool = False
    allow_reason: Ref = "permitted"


@dataclass(frozen=True, slots=True)
class Context:
    operation_id: str
    resolve: Callable[[ToolCall, str, str], Facts]


class Decision(_Frozen):
    project_id: Ref
    operation_id: Ref
    attempt_id: Ref
    action: Ref
    actor_ref: Ref
    resource_ref: Ref
    request_ref: Ref
    authorization_ref: Ref | None
    at: AwareDatetime
    policy_version: Ref
    result: Outcome
    reason: Ref
    audit_ref: Ref = Field(default_factory=lambda: uuid4().hex)


class DispatchResult(_Frozen):
    operation_id: Ref
    attempt_id: Ref
    decision: Outcome | None = None
    reason: Ref | None = None
    policy_version: Ref | None = None
    audit_ref: Ref | None = None
    dispatch_status: Literal["not_dispatched", "dispatched"] = "not_dispatched"
    fault: Literal["dependency_unavailable", "audit_unavailable", "outcome_unknown"] | None = None


def evaluate(call: ToolCall, facts: Facts) -> tuple[Outcome, str]:
    """Apply the current policy to a trusted snapshot. Explicit prohibitions take priority."""
    policy = facts.policy
    actor = policy.actor(facts.actor_ref)
    tool = policy.tool(call.name)
    if facts.prohibition:
        return "deny", facts.prohibition
    if not actor or not tool or policy.is_tool_forbidden(call.name, facts.actor_ref):
        return "deny", "forbidden"
    for rule in tool.constraints:
        if rule.parameter not in call.arguments or rule.is_violated(
            call.arguments[rule.parameter], actor=actor
        ):
            return "deny", "invalid_parameter"
    if tool.requires_confirmation and not (facts.confirmed and facts.authorization_ref):
        return "pending_approval", "owner_confirmation_required"
    return "allow", facts.allow_reason


Handler = Callable[[ToolCall, Decision], Awaitable[None]]


class Guard:
    """One handler invocation per audited allow. Results carry references only."""

    def __init__(
        self,
        *,
        audit: Callable[[Decision], str],
        handlers: Mapping[str, Handler],
        policy: Callable[[ToolCall, Facts], tuple[Outcome, str]] = evaluate,
    ) -> None:
        self._audit = audit
        self._handlers = dict(handlers)
        self._policy = policy

    async def dispatch(self, call: ToolCall, *, context: Context) -> DispatchResult:
        operation = context.operation_id
        attempt = uuid4().hex
        result = DispatchResult(operation_id=operation, attempt_id=attempt)
        handler = self._handlers.get(call.name)
        try:
            facts = context.resolve(call, operation, attempt)
            outcome, reason = (
                self._policy(call, facts) if handler else ("deny", "unregistered_tool")
            )
        except (UnavailableError, OSError):
            return result.model_copy(update={"fault": "dependency_unavailable"})
        record = Decision(
            project_id=facts.project_id,
            operation_id=operation,
            attempt_id=attempt,
            action=call.name,
            actor_ref=facts.actor_ref,
            resource_ref=facts.resource_ref,
            request_ref=facts.request_ref,
            authorization_ref=facts.authorization_ref,
            at=facts.at,
            policy_version=facts.policy.version,
            result=outcome,
            reason=reason,
        )
        result = result.model_copy(
            update={
                "decision": record.result,
                "reason": record.reason,
                "policy_version": record.policy_version,
            }
        )
        try:
            receipt = self._audit(record)
        except (UnavailableError, OSError):
            receipt = None
        if receipt != record.audit_ref:
            return result.model_copy(update={"fault": "audit_unavailable"})
        result = result.model_copy(update={"audit_ref": receipt})
        if record.result != "allow" or handler is None:
            return result
        result = result.model_copy(update={"dispatch_status": "dispatched"})
        try:
            await handler(call, record)
        except UnavailableError:
            return result.model_copy(update={"fault": "dependency_unavailable"})
        except OSError:
            return result.model_copy(update={"fault": "outcome_unknown"})
        return result
