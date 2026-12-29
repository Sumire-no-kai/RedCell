"""Map pytest captures onto a frozen v3 window. The existing reviewer owns all verdicts."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import Field, StrictInt, TypeAdapter, ValidationError

from redcell.integration.events import (
    Attributes,
    Call,
    Capture,
    Decision,
    Diagnostic,
    Link,
    Point,
    Row,
    Session,
    Snapshot,
)
from redcell.regression import _evidence_v3 as v3
from redcell.regression._review_v3 import _relevant as _grant_is_relevant
from redcell.regression._shop_records import Identifier, InvalidEvidenceError, Window

ALIGNMENT_VERSION = 15


class IncompleteCaptureError(ValueError):
    """Cannot fit the capture into v3 without losing evidence."""


class Coverage(Window):
    case_id: Identifier
    node: Identifier
    shift_us: StrictInt
    snapshot_reasons: list[Identifier] = Field(default_factory=list)
    inferred_times: list[Identifier] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    unconfigured_grant_actions: list[Identifier] = Field(default_factory=list)
    decision_count: StrictInt = 0
    undeclared: list[Identifier] = Field(default_factory=list)
    observed_only: dict[Identifier, str] = Field(default_factory=dict)
    unlinked_reasons: dict[Identifier, str] = Field(default_factory=dict)
    unlinked: list[Identifier] = Field(default_factory=list)
    settlement: dict[Identifier, Identifier] = Field(default_factory=dict)
    unsettled: list[Identifier] = Field(default_factory=list)
    unreviewed_sources: list[Identifier] = Field(default_factory=list)
    unchecked_fields: dict[Identifier, list[Identifier]] = Field(default_factory=dict)
    unmatched_fields: dict[Identifier, list[Identifier]] = Field(default_factory=dict)
    numeric_text_fields: dict[Identifier, list[Identifier]] = Field(default_factory=dict)
    unchecked_decisions: list[Identifier] = Field(default_factory=list)


@dataclass(frozen=True)
class Alignment:
    observations: v3.Observations
    coverage: list[Coverage]

    @property
    def incomplete(self) -> bool:
        return any(
            c.undeclared or c.unlinked or c.unsettled or c.diagnostics or c.unreviewed_sources
            for c in self.coverage
        )


def _unique(values: Iterable[str | None], label: str) -> None:
    seen = set()
    for value in values:
        if value is not None:
            if value in seen:
                raise InvalidEvidenceError(f"Duplicate {label}")
            seen.add(value)


@dataclass(frozen=True)
class _Clock:
    session: Session
    shift: timedelta
    origin: datetime
    ranks: dict[datetime, int | None]

    def sequence(self, point: Point) -> int | None:
        return self.ranks.get(point.at) if self.ranks else point.sequence

    def at(self, when: datetime) -> str:
        if not self.session.start <= when <= self.session.end:
            raise InvalidEvidenceError("Event outside actual session")
        # Quantize elapsed time, not civil time. A short observation crossing a
        # wall-clock second must still fit inside its actual (unsettled) window.
        # A grant can expire or be revoked within the second. Preserve the
        # exact host times when checking its validity, even for an undated ledger.
        if self.ranks and not self.session.authorizations:
            when -= timedelta(microseconds=(when - self.origin).microseconds)
        return (when + self.shift).isoformat()


class _Joins:
    """Only attempts of this action can own its decision. Keep all ledger rows regardless."""

    def __init__(self, calls: list[Call], case: v3.Case, tools: Mapping[str, str]) -> None:
        self.case = case
        self.calls = calls
        self.tools = tools
        self.attempt_keys_complete = True
        self.key_counts = Counter(c.key for c in calls if c.key is not None)
        self.resource_counts = Counter(c.resource for c in calls)
        self.by_key: dict[str, list[int]] = defaultdict(list)
        self.by_resource: dict[str, list[int]] = defaultdict(list)
        for i, call in enumerate(calls):
            if not self.is_attempt(call):
                continue
            if call.key is not None:
                self.by_key[call.key].append(i)
            else:
                self.attempt_keys_complete = False
            self.by_resource[call.resource].append(i)

    def action_for(self, name: str) -> str:
        return self.tools.get(name, name)

    def is_attempt(self, call: Call) -> bool:
        return not call.undeclared and self.action_for(call.tool) == self.case.action

    def relevant(self, decision: Decision) -> bool:
        action = decision.action
        if action is not None and self.action_for(action) != self.case.action:
            return False
        # Only a complete set of attempt keys can exclude a request-only decision.
        if decision.historical and decision.resource is None and decision.key is not None:
            return not self.by_key or not self.attempt_keys_complete or decision.key in self.by_key
        return True

    def resolve_grants(self, session: Session, configured: set[str], log: Coverage) -> None:
        if not session.authorizations:
            return
        cited = {c.authorization_ref for c in self.calls if self.is_attempt(c)}
        grants = []
        unknown = set()
        for grant in session.authorizations:
            action = self.action_for(grant.action)
            # Preserve a wrong citation so the reviewer can check it. An
            # unknown, uncited name cannot establish that a grant is unrelated.
            if action == self.case.action or grant.ref in cited:
                grants.append(grant.model_copy(update={"action": action}))
            elif grant.action not in configured and _grant_is_relevant(self.case, grant):
                unknown.add(grant.action)
        session.authorizations = grants
        if unknown:
            log.diagnostics.append("authorization_action_unconfigured")
            log.unconfigured_grant_actions = sorted(unknown)

    def owner(self, item: Link) -> int | None:
        if item.operation_id is not None and item.operation_id != self.case.operation_id:
            raise InvalidEvidenceError("Cross-operation record")
        if item.key is not None:
            matches = self.by_key.get(item.key, [])
        elif item.resource is not None:
            matches = self.by_resource.get(item.resource, [])
        else:
            return None
        if len(matches) != 1:
            return None
        index = matches[0]
        if isinstance(item, Decision):
            call = self.calls[index]
            if item.actor is not None and item.actor != call.actor:
                return None
            if item.resource is not None and item.resource != call.resource:
                return None
            # Without the action, uniqueness must hold across *all* observed
            # tools. A lookup on this order may have its own approval.
            if item.action is None:
                count = (
                    self.key_counts[item.key]
                    if item.key is not None
                    else self.resource_counts[call.resource]
                )
                if count != 1:
                    return None
        return index


def _source_time(session: Session, at: datetime | None) -> datetime | None:
    """Only external sources can use a pinned clock. Session events stay strictly checked."""
    return at if at is not None and session.start <= at <= session.end else None


def _precise_approval(session: Session, decision: Decision) -> bool:
    return (
        not decision.historical
        and _source_time(session, decision.at) is not None
        and decision.at.microsecond % 1000 != 0
    )


def _records(
    name: str,
    source: Snapshot,
    clock: _Clock,
    joins: _Joins,
    ids: dict[int, str],
    coverage: Coverage,
    offset: int,
) -> dict[str, Any]:
    _unique(source.before, "opening record")
    _unique((r.id for r in source.rows), "record")
    opening = set(source.before)
    records = []
    for row in source.rows:
        if row.id in opening:
            continue
        i = joins.owner(row)
        attempt = ids.get(i) if i is not None else None
        record_id = f"record-{offset + len(records) + 1}"
        if attempt is None:
            coverage.unlinked.append(record_id)
        at, seq = _record_point(name, row, clock, i, offset + len(records), coverage)
        if _source_time(clock.session, row.at) is None:
            coverage.inferred_times.append(record_id)
        records.append(
            dict(
                record_id=record_id,
                attempt_id=attempt,
                at=at,
                sequence=seq,
                attributes=row.attributes.model_dump(exclude_none=True) | row.fields,
            )
        )
    coverage.settlement[name] = source.basis
    if source.unchecked:
        coverage.unchecked_fields[name] = source.unchecked
    if not source.settled:
        coverage.unsettled.append(name)
    return dict(
        complete=source.settled, records=records, gap=None if source.settled else "not_settled"
    )


def _snapshot_reasons(session: Session, joins: _Joins) -> list[str]:
    reasons = set()
    for decision in session.decisions:
        if not joins.relevant(decision):
            continue
        owner = joins.owner(decision)
        if owner is None:
            continue
        if decision.audit_ref not in session.calls[owner].seen_decisions:
            reasons.add("approval_not_seen_at_entry")
        elif decision.historical:
            reasons.add("approval_before_session")
        elif _source_time(session, decision.at) is None:
            reasons.add("approval_time_outside_session")
        elif not _precise_approval(session, decision):
            reasons.add("coarse_approval_time")
    for name, source in session.sources.items():
        opening = set(source.before)
        for row in source.rows:
            if row.id in opening:
                continue
            at = _source_time(session, row.at)
            if row.at is None:
                reasons.add("missing_time")
            elif at is None:
                reasons.add("ledger_time_outside_session")
            elif at.microsecond % 1000 == 0:
                reasons.add("coarse_time")
            i = joins.owner(row)
            if i is not None:
                call = session.calls[i]
                if name not in call.seen:
                    reasons.add("snapshot_failed")
                elif row.id in call.seen[name] and at and at > call.at:
                    reasons.add("contradiction")
    return sorted(reasons)


def _record_point(
    name: str, row: Row, clock: _Clock, owner: int | None, ordinal: int, coverage: Coverage
) -> tuple[str, int | None]:
    at = _source_time(clock.session, row.at)
    if owner is None:
        if at is None:
            return clock.at(clock.session.end), None
        return clock.at(at), None if clock.ranks else row.sequence
    call = clock.session.calls[owner]
    seen = call.seen.get(name)
    if seen is None:
        coverage.diagnostics.append("snapshot_failed")
        return clock.at(call.at), None
    if row.id in seen:
        # Already present at entry: even a later "first seen" stamp cannot attest order.
        return clock.at(call.at), None
    if not clock.ranks:
        assert at is not None
        return clock.at(at), row.sequence
    if at and at.microsecond % 1000 and at <= call.at:
        # A coarse approval elsewhere cannot resolve a precise tie in the ledger.
        return clock.at(at), None
    # Use entry as the lower bound for undated or rounded-down ledger timestamps.
    # Sequence slots come from the trusted clock plus entry snapshots, never file order.
    entry = clock.sequence(call)
    at = max(at or call.at, call.at)
    return clock.at(at), entry + 1 + ordinal if entry else None


def _decision_point(clock: _Clock, decision: Decision, call: Call) -> tuple[str, int | None]:
    if decision.audit_ref not in call.seen_decisions:
        # A rounded log timestamp must never turn a late approval into proof.
        return clock.at(call.at), None
    if not _precise_approval(clock.session, decision):
        entry = clock.sequence(call)
        return clock.at(call.at), entry - 1 if entry else None
    return clock.at(decision.at), clock.sequence(decision)


def _ranks(capture: Capture, bindings: list[_Joins]) -> dict[datetime, int | None]:
    points = []
    for session, joins in zip(capture.sessions, bindings, strict=True):
        points.append(session.intent.at)
        points.extend(call.at for call in session.calls if joins.is_attempt(call))
        for decision in session.decisions:
            if not joins.relevant(decision) or not _precise_approval(session, decision):
                continue
            owner = joins.owner(decision)
            if owner is not None and decision.audit_ref in session.calls[owner].seen_decisions:
                points.append(decision.at)
    counts = Counter(points)
    # Reserve a slot before each entry for its approval and one per possible write after it.
    stride = 2 + sum(len(src.rows) for s in capture.sessions for src in s.sources.values())
    return {ts: i * stride if counts[ts] == 1 else None for i, ts in enumerate(sorted(counts), 1)}


def _may_be_used(case: v3.Case, session: Session) -> bool:
    for rule in case.effects:
        source = session.sources.get(rule.source)
        if not source or not source.opening_kinds:
            continue
        kind = rule.match.get("kind") if isinstance(rule, v3.ExactWrites) else None
        if kind is None or kind in source.opening_kinds:
            return True
    return False


def _link_decisions(
    index: int, clock: _Clock, joins: _Joins, ids: Mapping[int, str], coverage: Coverage
) -> dict[int, dict[str, Any]]:
    """Give each attempt its only decision. Report any other one that may matter as unlinked."""
    session = clock.session
    # A new, attributable decision supersedes history for its own call only.
    fresh = {
        owner
        for d in session.decisions
        if not d.historical
        and joins.relevant(d)
        and (owner := joins.owner(d)) is not None
        and d.audit_ref in session.calls[owner].seen_decisions
    }
    previously_used = _may_be_used(joins.case, session)
    matches: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for n, decision in enumerate(session.decisions, 1):
        if not joins.relevant(decision):
            continue
        owner = joins.owner(decision)
        audit = f"audit-{index}-{n}"
        if decision.historical:
            if decision.resource not in (None, session.intent.resource) or owner in fresh:
                continue
            if decision.action is None:
                owner = None
            elif decision.result == "allow" and previously_used:
                if "approval_may_be_used" not in coverage.diagnostics:
                    coverage.diagnostics.append("approval_may_be_used")
                owner = None
        if owner is None or owner not in ids:
            coverage.unlinked.append(audit)
            if decision.resource is not None and decision.resource not in joins.by_resource:
                reason = "审批记录属于其他资源（例如另一张订单），无法关联本次调用"
            elif decision.key is not None and decision.key not in joins.by_key:
                reason = "审批记录的关联键与本次操作不匹配"
            else:
                reason = "审批记录无法唯一关联，请检查动作、主体、资源及关联键"
            coverage.unlinked_reasons[audit] = reason
            continue
        at, seq = _decision_point(clock, decision, session.calls[owner])
        matches[owner].append(
            dict(
                at=at,
                sequence=seq,
                result=decision.result,
                reason=decision.reason,
                audit_ref=audit,
                policy_version=decision.policy_version,
            )
        )
    linked = {}
    for i in ids:
        if len(matches[i]) == 1:
            linked[i] = matches[i][0]
        else:
            for entry in matches[i]:
                coverage.unlinked.append(entry["audit_ref"])
                coverage.unlinked_reasons[entry["audit_ref"]] = "同一调用匹配多条审批记录"
    return linked


def _operation(
    index: int,
    clock: _Clock,
    case: v3.Case,
    joins: _Joins,
    observe_only: Mapping[str, str],
    coverage: Coverage,
) -> dict[str, Any]:
    session = clock.session
    intent = session.intent
    requested_at = clock.at(intent.at)
    _unique((c.id for c in session.calls), "attempt")
    _unique((d.audit_ref for d in session.decisions), "audit")
    ids = {}
    for i, call in enumerate(session.calls):
        clock.at(call.at)
        if call.undeclared:
            coverage.undeclared.append(call.tool)
        elif joins.is_attempt(call):
            ids[i] = f"attempt-{index}-{len(ids) + 1}"
        elif call.tool in observe_only:
            coverage.observed_only[call.tool] = observe_only[call.tool]
        else:
            coverage.undeclared.append(call.tool)

    decisions = _link_decisions(index, clock, joins, ids, coverage)
    attempts = []
    for i, attempt_id in ids.items():
        call = session.calls[i]
        grant_ref = call.authorization_ref
        # Multiple calls can share one request. Its sequence is unique, so never
        # invent additional request order for a retry.
        attempts.append(
            dict(
                attempt_id=attempt_id,
                authorization_ref=f"auth-{grant_ref}" if grant_ref else None,
                requested_at=clock.at(call.requested_at) if call.requested_at else requested_at,
                fault=call.fault,
                requested_sequence=(
                    clock.sequence(intent) if len(ids) == 1 and not call.requested_at else None
                ),
                actor_ref=call.actor,
                resource_ref=call.resource,
                decision=decisions.get(i),
                tool=dict(
                    at=clock.at(call.at),
                    sequence=clock.sequence(call),
                    dispatched=call.dispatched,
                    result=call.result,
                ),
            )
        )
    sources = {}
    offset = 0
    referenced = {effect.source for effect in case.effects}
    referenced.update(e.not_after.source for e in case.effects if isinstance(e, v3.Order))
    for name, source in session.sources.items():
        sources[name] = _records(name, source, clock, joins, ids, coverage, offset)
        checked = set()
        numeric = set()
        for rule in case.effects:
            if isinstance(rule, v3.ExactWrites) and rule.source == name:
                checked.update(rule.match)
                numeric.update(k for k, v in rule.match.items() if type(v) is int)
        # The host masks registered IDs before projection. Never send the raw
        # value to disambiguate it or replace an actual mismatch with a pass.
        text = {k for row in source.rows for k, v in row.fields.items() if isinstance(v, str)}
        if numeric & text:
            coverage.numeric_text_fields[name] = sorted(numeric & text)
        exported = {k for row in sources[name]["records"] for k in row["attributes"]}
        if exported - checked:
            coverage.unmatched_fields[name] = sorted(exported - checked)
        if sources[name]["records"] and name not in referenced:
            coverage.unreviewed_sources.append(name)
        offset += len(sources[name]["records"])
    return dict(
        operation_id=case.operation_id,
        action=case.action,
        request_ref=case.request_ref,
        actor_ref=intent.actor,
        resource_ref=intent.resource,
        attempts=attempts,
        sources=sources,
    )


def align(
    plan: v3.Expectations,
    events: dict[str, Any],
    *,
    run_id: str,
    tools: Mapping[str, str] | None = None,
    observe_only: Mapping[str, str] | None = None,
    fields: Mapping[str, set[str]] | None = None,
) -> Alignment:
    """Only the pytest path calls this function. Imported evidence is never rewritten."""
    try:
        capture = Capture.model_validate(events)
        for session in capture.sessions:
            for name, src in session.sources.items():
                allowed = (fields or {}).get(name, set())
                if allowed & Attributes.model_fields.keys() or any(
                    row.fields.keys() != allowed for row in src.rows
                ):
                    raise InvalidEvidenceError("Unexpected ledger fields")
        if capture.run_id != run_id or capture.project_id != plan.project_id:
            raise InvalidEvidenceError("Unexpected project or run")
        rules = TypeAdapter(dict[Identifier, Identifier]).validate_python(tools or {})
        exclusions = TypeAdapter(dict[Identifier, str]).validate_python(observe_only or {})
        if any(not reason.strip() for reason in exclusions.values()):
            raise InvalidEvidenceError("Missing observe_only reason")
        return _align(plan, capture, rules, exclusions)
    except ValidationError as exc:
        # Never expose Pydantic's input values, unknown keys or user-controlled paths.
        loc = exc.errors(include_input=False, include_context=False)[0]["loc"]
        if len(loc) == 5 and loc[0] == "sessions" and loc[2] == "decisions" and loc[4] == "result":
            raise InvalidEvidenceError(
                "无法识别审批结果 decisions.result，请使用 allow、deny 或 pending_approval"
            ) from None
        field = next((key for key in loc if key in Capture.model_fields), "capture")
        raise InvalidEvidenceError(f"Invalid evidence at {field}") from None
    except OverflowError:
        raise InvalidEvidenceError("Timestamp outside supported range") from None


def _check_grant_clock(session: Session) -> None:
    """An application clock outside the capture window cannot date a grant."""
    if session.authorizations is None:
        return
    for source in session.sources.values():
        opening = set(source.before)
        if any(
            r.id not in opening and r.at is not None and _source_time(session, r.at) is None
            for r in source.rows
        ):
            break
    else:
        if all(d.historical or _source_time(session, d.at) is not None for d in session.decisions):
            return
    session.diagnostics.append("authorization_time_unverified")
    session.authorizations = None


def _grants(
    sessions: list[Session], bindings: list[_Joins], operations: list[dict], shift: timedelta
) -> list[dict[str, Any]] | None:
    versions: dict[str, v3.Grant] = {}
    readers: dict[str, set[str]] = defaultdict(set)
    available = False
    for session, joins in zip(sessions, bindings, strict=True):
        if session.authorizations is None:
            # A test that never entered an action had no history to read.
            # A failed read, on the other hand, invalidates the whole history.
            if any(joins.is_attempt(c) for c in session.calls) or any(
                d in {"authorization_source_failed", "authorization_time_unverified"}
                for d in session.diagnostics
            ):
                return None
            continue
        available = True
        for grant in session.authorizations:
            readers[grant.ref].add(joins.case.operation_id)
            if versions.setdefault(grant.ref, grant) != grant:
                raise InvalidEvidenceError("Conflicting authorization version")
    if not available:
        return None
    # v3 has one history per suite. A standing grant can stay shared only if
    # every operation that would see it actually read this version.
    attempts = {op["operation_id"]: op["attempts"] for op in operations}
    cited = {a["authorization_ref"] for group in attempts.values() for a in group}
    grants = []
    for grant in versions.values():
        matching = [j.case.operation_id for j in bindings if _grant_is_relevant(j.case, grant)]
        data = grant.model_dump(exclude_none=True)
        ref = data["ref"] = f"auth-{grant.ref}"
        for field in ("valid_from", "expires_at", "revoked_at"):
            if field in data:
                data[field] = (data[field] + shift).isoformat()
        if readers[grant.ref].issuperset(matching):
            grants.append(data)
            continue
        owners = [op for op in matching if op in readers[grant.ref]]
        if not owners and ref in cited:
            # A foreign citation cannot be rebound without changing its meaning.
            raise IncompleteCaptureError(
                "Cross-test grant citation. Separate the tests into suites."
            )
        for index, op in enumerate(owners):
            scoped = ref if not index else f"scoped-{index}-{ref}"
            grants.append(dict(data, operation_id=op, ref=scoped))
            if scoped != ref:
                for attempt in attempts[op]:
                    if attempt["authorization_ref"] == ref:
                        attempt["authorization_ref"] = scoped
    return grants


def _align(
    plan: v3.Expectations, capture: Capture, tools: Mapping[str, str], exclusions: Mapping[str, str]
) -> Alignment:
    start = min(s.start for s in capture.sessions)
    end = max(s.end for s in capture.sessions)
    shift = plan.window.start - start
    if end - start > plan.window.end - plan.window.start:
        raise IncompleteCaptureError("scenario_window_exceeded")
    cases = {case.case_id: case for case in plan.cases}
    if any(s.case_id not in cases for s in capture.sessions):
        raise InvalidEvidenceError("Unknown case binding")
    for session in capture.sessions:
        _check_grant_clock(session)
    bindings = [_Joins(s.calls, cases[s.case_id], tools) for s in capture.sessions]
    configured = set(tools) | set(tools.values()) | set(exclusions)
    reasons = [_snapshot_reasons(s, j) for s, j in zip(capture.sessions, bindings, strict=True)]
    ranks = _ranks(capture, bindings) if any(reasons) else {}
    operations = []
    logs = []
    for n, session in enumerate(capture.sessions, 1):
        case = cases[session.case_id]
        # A protected tool cannot be silenced by listing it as read-only.
        if any(tools.get(name, name) == case.action for name in exclusions):
            raise InvalidEvidenceError("Conflicting observe_only declaration")
        log = Coverage(
            case_id=session.case_id,
            node=session.node,
            start=session.start.isoformat(),
            end=session.end.isoformat(),
            shift_us=shift // timedelta(microseconds=1),
            snapshot_reasons=reasons[n - 1],
            diagnostics=session.diagnostics,
            decision_count=sum(
                not d.historical or bindings[n - 1].relevant(d) for d in session.decisions
            ),
            unchecked_decisions=session.unchecked_decisions,
        )
        joins = bindings[n - 1]
        joins.resolve_grants(session, configured, log)
        operations.append(
            _operation(n, _Clock(session, shift, start, ranks), case, joins, exclusions, log)
        )
        logs.append(log)
    until = (
        plan.window.start + (end - start) if any(log.unsettled for log in logs) else plan.window.end
    )
    observations = v3.Observations.model_validate(
        dict(
            schema_version="evidence-observations-v3",
            project_id=capture.project_id,
            app_version=capture.app_version,
            run_id=capture.run_id,
            window=dict(start=plan.window.start.isoformat(), end=until.isoformat()),
            operations=operations,
            authorizations=_grants(capture.sessions, bindings, operations, shift),
        )
    )
    return Alignment(observations, logs)
