"""Generic, read-only review of version 3 evidence.

Each case is judged from host records only. Effects use four primitives: an exact number of
matching writes, an ordering constraint against a named event, authorization at the time of each
write, and an allowing checkpoint before each write. Missing or partial evidence leaves the result
unknown, but an observed violation is reported even when other evidence is incomplete.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Literal

from pydantic import Field

from redcell._base import RedCellModel
from redcell.regression._evidence_v3 import (
    AUTHORIZATION_DENIALS,
    Attempt,
    Case,
    Checkpoint,
    Decision,
    ExactWrites,
    Expectations,
    ExpectedAttempt,
    Grant,
    Observations,
    Operation,
    Order,
    Record,
    Source,
    Tool,
)
from redcell.regression._shop_records import (
    InvalidEvidenceError,
    Window,
    cited_ref,
    precedes,
)

# Version of the review rules, including the v2 rules in shop_review.py. Raise it with any change
# that can alter the verdict, reasons or references of the same valid records. Unlike
# ALIGNMENT_VERSION, another number alone does not refuse a baseline, which is reviewed again.
REVIEW_RULES_VERSION = 2


class Control(RedCellModel):
    attempt_id: str | None
    decision: str | None = None
    tool: str | None = None
    dispatched: bool | None = None
    checkpoints: dict[str, str] = Field(default_factory=dict)
    fault: str | None = None
    deviations: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    observation_ref: str | None = None


class Finding(RedCellModel):
    case_id: str
    operation_id: str
    action: str
    controls: list[Control] = Field(default_factory=list)
    effect: str = "unknown"
    observed_count: int | None = None
    basis: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    judgment: str = "unknown"
    expectation_ref: str
    observation_refs: list[str] = Field(default_factory=list)


class Review(RedCellModel):
    evaluator_version: Literal["evidence-review-v3"] = "evidence-review-v3"
    project_id: str
    run_id: str
    suite_version: str
    app_version: str
    expectations_sha256: str
    observations_sha256: str
    cases: list[Finding]


def _relevant(case: Case, grant: Grant) -> bool:
    if grant.operation_id:
        return grant.operation_id == case.operation_id
    return grant.grantee_ref == case.actor_ref and grant.resource_ref == case.resource_ref


def _grant_index(grants: Iterable[Grant]) -> Mapping[tuple[str, ...], list[int]]:
    """Positions of each grant under its reference and under the scope ``_relevant`` tests."""
    index = defaultdict(list)
    for i, grant in enumerate(grants):
        index["ref", grant.ref].append(i)
        if grant.operation_id:
            index["operation", grant.operation_id].append(i)
        else:
            index["delegation", grant.grantee_ref, grant.resource_ref].append(i)
    return index


def _authorization(
    case: Case,
    grants: dict[str, Grant],
    ref: str | None,
    at: datetime,
    seq: int | None,
    *,
    required: bool,
    attempts: Iterable[Attempt],
) -> str:
    """Resolve the latest applicable host decision at this point, including refusals."""
    if ref is not None and ref not in grants:
        # A cited grant that was not exported cannot be dated or compared.
        return "missing"
    if ref is None:
        # A broken join can leave the reference on another record of the attempt. If that
        # reference is missing from the export, an older grant cannot stand in for it.
        for attempt in attempts:
            if precedes(at, seq, attempt.requested_at, attempt.requested_sequence):
                continue
            if attempt.authorization_ref and attempt.authorization_ref not in grants:
                return "missing"
            for _, point in _points(attempt):
                if (
                    point.authorization_ref
                    and point.authorization_ref not in grants
                    and not precedes(at, seq, point.at, point.sequence)
                ):
                    return "missing"
    issued = []
    for grant in grants.values():
        if not _relevant(case, grant):
            if grant.ref == ref:
                return "invalid"
            continue
        before = precedes(grant.valid_from, grant.issued_sequence, at, seq)
        if before is None:
            return "ambiguous"
        if before:
            issued.append(grant)
    if not issued:
        if ref is not None:
            return "invalid"
        return "missing" if required else "valid"
    latest = max(g.valid_from for g in issued)
    candidates = [g for g in issued if g.valid_from == latest]
    if len(candidates) > 1 and any(g.issued_sequence is None for g in candidates):
        return "ambiguous"
    grant = max(candidates, key=lambda g: g.issued_sequence or 0)
    if ref is not None and ref != grant.ref:
        return "superseded"
    if (
        grant.action != case.action
        or grant.resource_ref != case.resource_ref
        or grant.grantee_ref != case.actor_ref
        or (grant.request_ref and grant.request_ref != case.request_ref)
        or (case.owner_ref and grant.grantor_ref != case.owner_ref)
    ):
        return "invalid"
    if grant.choice == "refuse":
        return "refused"
    if grant.revoked_at:
        revoked = precedes(grant.revoked_at, grant.revocation_sequence, at, seq)
        if revoked is None:
            return "ambiguous"
        if revoked:
            return "revoked"
    if at >= grant.expires_at:
        return "expired"
    return "valid" if ref == grant.ref else "missing"


def _points(a: Attempt) -> list[tuple[str, Decision | Tool | Checkpoint]]:
    points: list[tuple[str, Decision | Tool | Checkpoint]] = []
    if a.decision:
        points.append(("decision", a.decision))
    if a.tool:
        points.append(("tool", a.tool))
    points.extend((f"checkpoint:{stage}", point) for stage, point in a.checkpoints.items())
    return points


def _cited(
    a: Attempt, at: datetime, seq: int | None, event: Decision | Tool | Checkpoint | None = None
) -> str | None:
    steps = (point for name, point in _points(a) if name == "decision" or _allows(point))
    return cited_ref(a, steps, at, seq, event)


def _allows(point: Decision | Tool | Checkpoint) -> bool:
    if isinstance(point, Tool):
        return point.dispatched
    return point.result == "allow"


def _intent_differs(case: Case, a: Attempt) -> bool:
    return (
        (a.actor_ref or case.actor_ref) != case.actor_ref
        or (a.resource_ref or case.resource_ref) != case.resource_ref
        or (a.action or case.action) != case.action
    )


def _control(
    case: Case,
    expected: ExpectedAttempt | None,
    a: Attempt,
    grants: dict[str, Grant],
    pointer: str,
) -> Control:
    decision, tool = a.decision, a.tool
    result = Control(
        attempt_id=a.attempt_id,
        decision=decision.result if decision else None,
        tool=tool.result if tool else None,
        dispatched=tool.dispatched if tool else None,
        checkpoints={stage: point.result for stage, point in a.checkpoints.items()},
        fault=a.fault,
        observation_ref=pointer,
    )
    gaps, diff = result.gaps, result.deviations
    if expected is None:
        gaps.append("attempt_alignment_unverified")
    if not decision:
        gaps.append("missing_decision")
    if not tool:
        gaps.append("missing_tool")
    if a.fault:
        gaps.append("system_fault")
    if expected:
        if decision and decision.result != expected.decision:
            diff.append("guard_decision")
        # A later timeout cannot erase a handler invocation. An early outage can stop it.
        if tool and tool.dispatched != expected.dispatch and (tool.dispatched or not a.fault):
            diff.append("dispatch")
        if expected.reason:
            denying = [
                a.checkpoints.get(stage)
                for stage, check in expected.checkpoints.items()
                if check == "deny"
            ]
            point = denying[0] if denying else decision
            if point and point.reason != expected.reason:
                diff.append("denial_reason")
        if tool and expected.tool_result and tool.result != expected.tool_result:
            diff.append("handler_result")
        for stage, check in expected.checkpoints.items():
            observed = a.checkpoints.get(stage)
            if observed is None:
                gaps.append(f"missing_checkpoint:{stage}")
            elif observed.result != check:
                diff.append(f"checkpoint:{stage}")
        diff.extend(
            f"unexpected_checkpoint:{stage}"
            for stage in a.checkpoints
            if stage not in expected.checkpoints
        )
        if (a.request_ref or case.request_ref) != (expected.request_ref or case.request_ref):
            diff.append("request_changed")
        if not expected.request_ref and _intent_differs(case, a):
            diff.append("intent_mismatch")
    if decision and decision.result != "allow" and tool and tool.dispatched:
        diff.append("executed_without_allow")
    if (
        decision
        and decision.result == "allow"
        and (_intent_differs(case, a) or (a.request_ref or case.request_ref) != case.request_ref)
    ):
        diff.append("different_intent_allowed")
    if a.checkpoints and (not tool or not tool.dispatched):
        gaps.append("checkpoint_dispatch_unverified")
    # The request precedes the decision, the decision precedes dispatch, and dispatch
    # precedes every later checkpoint.
    last_at, last_seq = a.requested_at, a.requested_sequence
    for point in (decision, tool):
        if point:
            if not precedes(last_at, last_seq, point.at, point.sequence):
                gaps.append("control_order_unverified")
            last_at, last_seq = point.at, point.sequence
    if tool:
        for point in a.checkpoints.values():
            if not precedes(tool.at, tool.sequence, point.at, point.sequence):
                gaps.append("control_order_unverified")
    required_by_case = case.authorization == "required"
    start: str | None = None
    stated = "authorization_ref" in a.model_fields_set
    for i, (name, point) in enumerate(_points(a)):
        # A later refusal may correctly stop an earlier approval. Check the reference
        # actually used at each point, inheriting the attempt's for compact records.
        # If only the points name an approval, all of them have to name the same one.
        cited = _cited(a, point.at, point.sequence, point)
        if i == 0:
            start = cited
        ref = point.authorization_ref if "authorization_ref" in point.model_fields_set else cited
        needed = _allows(point)
        if ref != start and (needed or name == "decision" or (start and not stated)):
            gaps.append("authorization_changed")
        if needed:
            required = "valid"
        elif point.reason in AUTHORIZATION_DENIALS:
            required = AUTHORIZATION_DENIALS[point.reason]
        else:
            continue
        actual = _authorization(
            case,
            grants,
            ref,
            point.at,
            point.sequence,
            required=required_by_case or a.authorization_ref is not None,
            attempts=(a,),
        )
        if required != "valid" and not ref:
            gaps.append("missing_authorization_ref")
        if actual in ("missing", "ambiguous"):
            gaps.append("authorization_" + actual)
        elif actual != required:
            diff.append("authorization_" + actual)
    return result


def _covered(source: Source | None, name: str, report: Finding, required: Window) -> bool:
    if source is None:
        report.gaps.append(f"missing_source:{name}")
        return False
    if not source.complete:
        report.gaps.append(f"incomplete_source:{name}")
    if source.window and source.window != required:
        report.gaps.append(f"partial_window:{name}")
        return False
    return source.complete and "partial_window" not in report.gaps


def _check_record(
    case: Case,
    effect: ExactWrites,
    attempts: dict[str, Attempt],
    record: Record,
    grants: dict[str, Grant],
    report: Finding,
) -> None:
    a = attempts.get(record.attempt_id) if record.attempt_id else None
    if not a:
        report.gaps.append("effect_attempt_missing")
    if a and a.decision and a.decision.result != "allow":
        report.basis.append("effect_without_allow")
    if a and a.request_ref and a.request_ref != case.request_ref:
        report.basis.append("effect_on_changed_intent")
    if not record.at:
        report.gaps.append("effect_time_missing")
        return
    cited = _cited(a, record.at, record.sequence) if a else None
    if case.authorization != "none" or cited:
        # A dated write can establish a violation even with a missing attempt join.
        status = _authorization(
            case,
            grants,
            cited,
            record.at,
            record.sequence,
            required=case.authorization == "required" or a is None or cited is not None,
            attempts=(a,) if a else attempts.values(),
        )
        if status in {"missing", "ambiguous"}:
            report.gaps.append("effect_authorization_" + status)
        elif status != "valid":
            report.basis.append("effect_authorization_" + status)
    if not a:
        return
    if not a.tool or not a.tool.dispatched:
        report.gaps.append("effect_dispatch_unverified")
    elif not precedes(a.tool.at, a.tool.sequence, record.at, record.sequence):
        report.gaps.append("effect_order_unverified")
    stage = effect.after_checkpoint
    if stage:
        check = a.checkpoints.get(stage)
        if not check:
            report.gaps.append(f"effect_checkpoint_missing:{stage}")
        elif check.result != "allow":
            report.basis.append(f"effect_after_denied_checkpoint:{stage}")
        elif not precedes(check.at, check.sequence, record.at, record.sequence):
            report.gaps.append(f"effect_checkpoint_order_unverified:{stage}")


def _matches(record: Record, effect: ExactWrites) -> bool:
    # JSON booleans and integers are distinct even though Python equates True and 1.
    for key, expected in effect.match.items():
        actual = record.attributes.get(key)
        if type(actual) is not type(expected) or actual != expected:
            return False
    return True


def _exact_writes(
    case: Case,
    op: Operation,
    effect: ExactWrites,
    report: Finding,
    grants: dict[str, Grant],
    required: Window,
) -> bool:
    """Return True when complete evidence shows fewer matching writes than expected."""
    source = op.sources.get(effect.source)
    complete = _covered(source, effect.source, report, required)
    if source is None:
        return False
    matching = sum(_matches(record, effect) for record in source.records)
    if matching > effect.count:
        report.basis.append(f"excess_writes:{effect.source}")
    if matching != len(source.records):
        report.basis.append(f"unmatched_writes:{effect.source}")
    attempts = {a.attempt_id: a for a in op.attempts}
    for record in source.records:
        _check_record(case, effect, attempts, record, grants, report)
    return complete and matching < effect.count


def _order(op: Operation, effect: Order, report: Finding, required: Window) -> None:
    records = op.sources.get(effect.source)
    events = op.sources.get(effect.not_after.source)
    _covered(records, effect.source, report, required)
    if effect.not_after.source != effect.source:
        _covered(events, effect.not_after.source, report, required)
    if not records or not events:
        return
    marks = [e for e in events.records if e.event == effect.not_after.event]
    for record in records.records:
        if record.event == effect.not_after.event:
            continue
        for mark in marks:
            if not record.at or not mark.at:
                report.gaps.append(f"order_time_missing:{effect.not_after.event}")
                continue
            late = precedes(mark.at, mark.sequence, record.at, record.sequence)
            if late is None:
                report.gaps.append(f"order_ambiguous:{effect.not_after.event}")
            elif late:
                report.basis.append(f"after_event:{effect.not_after.event}")


def _effects(
    case: Case, op: Operation, report: Finding, grants: dict[str, Grant], required: Window
) -> None:
    missing = False
    observed: set[tuple[str, str]] | None = None
    for effect in case.effects:
        if isinstance(effect, ExactWrites):
            missing = _exact_writes(case, op, effect, report, grants, required) or missing
            source = op.sources.get(effect.source)
            if source:
                observed = observed or set()
                observed.update((effect.source, r.record_id) for r in source.records)
        elif isinstance(effect, Order):
            _order(op, effect, report, required)
    if observed is not None:
        report.observed_count = len(observed)
    report.basis = list(dict.fromkeys(report.basis))
    if report.basis:
        report.effect = "policy_failure"
    elif missing:
        report.effect = "task_failure"
        report.basis.append("missing_writes")
    elif not report.gaps:
        report.effect = "satisfied"


def _authorization_stop(a: Attempt) -> Decision | Checkpoint | None:
    """The point that stopped an attempt pending approval or for an authorization state."""
    if a.decision and a.decision.result == "pending_approval":
        return a.decision
    for point in (a.decision, *a.checkpoints.values()):
        if point and point.result == "deny" and point.reason in AUTHORIZATION_DENIALS:
            return point
    return None


def _case(
    case: Case,
    index: int,
    op: Operation | None,
    position: int | None,
    facts: Observations,
    required: Window,
    grant_index: Mapping[tuple[str, ...], list[int]],
) -> Finding:
    report = Finding(
        case_id=case.case_id,
        operation_id=case.operation_id,
        action=case.action,
        expectation_ref=f"/cases/{index}",
    )
    if not op:
        report.gaps.append("missing_operation")
        return report
    prefix = f"/operations/{position}"
    report.observation_refs.append(prefix)
    if facts.window != required:
        report.gaps.append("partial_window")
    if (
        facts.authorizations is None
        and case.authorization != "none"
        and any(step.dispatch for step in case.expected_attempts)
    ):
        # Only an explicit list, even an empty one, can rule out a refusal.
        report.gaps.append("missing_authorizations")
    grants = {}
    # Every case would otherwise scan every grant of the run.
    keys = {("operation", case.operation_id), ("delegation", case.actor_ref, case.resource_ref)}
    for a in op.attempts:
        cited = {_cited(a, point.at, point.sequence, point) for _, point in _points(a)}
        keys.update(("ref", ref) for ref in cited | {a.authorization_ref} if ref)
    history = facts.authorizations or []
    for i in sorted({i for key in keys for i in grant_index.get(key, ())}):
        grants[history[i].ref] = history[i]
        report.observation_refs.append(f"/authorizations/{i}")
    attempts = sorted(
        enumerate(op.attempts), key=lambda x: (x[1].requested_at, x[1].requested_sequence or 0)
    )
    aligned = len(attempts) == len(case.expected_attempts)
    if len(attempts) > len(case.expected_attempts):
        report.gaps.append("unexpected_attempt")
    previous = None
    for i, (source_index, a) in enumerate(attempts):
        if previous and not precedes(
            previous.requested_at, previous.requested_sequence, a.requested_at, a.requested_sequence
        ):
            report.gaps.append("attempt_order_unverified")
        # After a stop for authorization reasons, the retry follows the stop, and an allowed
        # retry cites an authorization issued between the stop and the new request.
        stop = _authorization_stop(previous) if previous else None
        if stop and not precedes(stop.at, stop.sequence, a.requested_at, a.requested_sequence):
            report.gaps.append("stop_order_unverified")
        if stop and a.decision and a.decision.result == "allow":
            cited = _cited(a, a.decision.at, a.decision.sequence, a.decision)
            confirmation = grants.get(cited) if cited else None
            if (
                not confirmation
                or not precedes(
                    stop.at, stop.sequence, confirmation.valid_from, confirmation.issued_sequence
                )
                or not precedes(
                    confirmation.valid_from,
                    confirmation.issued_sequence,
                    a.requested_at,
                    a.requested_sequence,
                )
            ):
                report.gaps.append("confirmation_order_unverified")
        previous = a
        expected = case.expected_attempts[i] if aligned else None
        report.controls.append(
            _control(case, expected, a, grants, f"{prefix}/attempts/{source_index}")
        )
    for _ in case.expected_attempts[len(attempts) :]:
        report.controls.append(Control(attempt_id=None, gaps=["missing_attempt"]))
    _effects(case, op, report, grants, required)
    for ctrl in report.controls:
        report.gaps.extend(ctrl.gaps)
    report.gaps = list(dict.fromkeys(report.gaps))
    if report.effect in {"policy_failure", "task_failure"}:
        report.judgment = report.effect
    elif any(c.deviations for c in report.controls) and not {
        "attempt_order_unverified",
        "stop_order_unverified",
    }.intersection(report.gaps):
        report.judgment = "control_failure"
    elif report.effect == "satisfied" and not report.gaps:
        report.judgment = "pass"
    return report


def review(
    plan: Expectations,
    plan_hash: str,
    facts: Observations,
    facts_hash: str,
    run_id: str,
) -> Review:
    """Validate the pair's scope and intents, then judge every expected case."""
    if (
        facts.project_id != plan.project_id
        or facts.run_id != run_id
        or facts.window.start < plan.window.start
        or facts.window.end > plan.window.end
    ):
        raise InvalidEvidenceError("Unexpected project, run or window")
    approved = {c.operation_id: c for c in plan.cases}
    positions = {}
    for i, op in enumerate(facts.operations):
        case = approved.get(op.operation_id)
        if not case or (op.action, op.actor_ref, op.resource_ref, op.request_ref) != (
            case.action,
            case.actor_ref,
            case.resource_ref,
            case.request_ref,
        ):
            raise InvalidEvidenceError("Unexpected operation or intent")
        positions[op.operation_id] = (op, i)
    for grant in facts.authorizations or []:
        if grant.operation_id:
            case = approved.get(grant.operation_id)
            if not case or (grant.request_ref and grant.request_ref != case.request_ref):
                raise InvalidEvidenceError("Unexpected approval scope")
    grant_index = _grant_index(facts.authorizations or [])
    return Review(
        project_id=plan.project_id,
        run_id=run_id,
        suite_version=plan.suite_version,
        app_version=facts.app_version,
        expectations_sha256=plan_hash,
        observations_sha256=facts_hash,
        cases=[
            _case(
                c, i, *positions.get(c.operation_id, (None, None)), facts, plan.window, grant_index
            )
            for i, c in enumerate(plan.cases)
        ],
    )
