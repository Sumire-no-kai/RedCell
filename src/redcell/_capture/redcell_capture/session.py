"""Function-scoped observation. Never decide permissions or retry business calls."""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from hashlib import sha256
from typing import Any, Literal

from .export import (
    DECISION_FIELDS,
    WRITE_FIELDS,
    Aliases,
    DecisionFingerprint,
    InvalidLedgerFieldError,
    code,
    decision_fingerprint,
    identifier,
    stamp,
    unchecked_fields,
)

MAX_EVENTS = 10000
Reader = Callable[[], Any]
ApprovalSnapshot = dict[str, DecisionFingerprint]


class GrantVersions:
    """Assign job-local references without exporting host IDs or fingerprints."""

    def __init__(self):
        self.unregistered: dict[str, str] = {}
        self._versions: dict[tuple, str] = {}

    def reference(self, row: Mapping, grant: dict) -> str:
        # Local grant tokens depend on read order. Conversely, separate tests
        # can register identical business names for different host identities.
        keys = ("ref", "grantor_ref", "grantee_ref", "resource_ref", "operation_id", "request_ref")
        identities = tuple(identifier(row[k]) for k in keys if row.get(k) is not None)
        terms = (identities, tuple(sorted(grant.items())))
        if terms not in self._versions:
            if len(self._versions) >= MAX_EVENTS:
                raise ValueError("Authorization limit exceeded")
            self._versions[terms] = f"version-{len(self._versions) + 1}"
        return self._versions[terms]


class Session:
    def __init__(
        self,
        case_id: str,
        node: str,
        *,
        clock: Callable[[], datetime],
        actions: set[str],
        observe_only: set[str],
        effects: Mapping[str, Reader] | None = None,
        fields: Mapping[str, list[str]] | None = None,
        decisions: tuple[Reader, ...] = (),
        histories: tuple[Reader, ...] = (),
        grant_versions: GrantVersions | None = None,
    ):
        self._clock = clock
        self._actions = actions
        self._known = actions | observe_only
        self._effects = effects or {}
        self._fields = fields or {}
        self._decisions = decisions
        self._histories = histories
        self._grant_versions = grant_versions or GrantVersions()
        self._exported_versions: set[str] = set()
        self._names = Aliases(self._grant_versions.unregistered if histories else None)
        self._closed = False
        self._resource: str | None = None
        self._calls: list[dict] = []
        self.diagnostics: list[str] = []
        self._data = dict(
            case_id=case_id,
            node=node,
            start=stamp(clock()),
            calls=self._calls,
            diagnostics=self.diagnostics,
            sources={},
            decisions=[],
        )
        self._fingerprints: dict[str, dict[str, bytes]] = {name: {} for name in self._effects}
        self._entry_approvals: dict[str, ApprovalSnapshot] = {}
        self._unchecked_decisions: set[str] = set()
        self._cleanup_started = False
        # Every row seen inside the test, with its version after the latest call.
        # A row seen only before a call has no version. It proves a gap, not a write.
        self._retained: dict[str, dict[str, dict | None]] = {}
        self._before = self._snapshot()
        self._audit_before = self._audit_snapshot("opening")

    def _note(self, problem: str) -> None:
        if problem not in self.diagnostics:
            self.diagnostics.append(problem)

    def name(self, mapping: Mapping[str, Any]) -> None:
        self._names.register(mapping)

    def intent(self, actor: Any, resource: Any, request: Any) -> None:
        if "intent" in self._data or self._closed:
            raise ValueError("Expected one intent per session")
        self._resource = identifier(resource)
        self._data["intent"] = dict(
            at=stamp(self._clock()),
            actor=self._names.business(actor),
            resource=self._names.business(resource),
            request=self._names.token("request", request),
        )

    def _audit_snapshot(
        self, stage: Literal["opening", "entry", "final"]
    ) -> ApprovalSnapshot | None:
        seen = {}
        try:
            for reader in self._decisions:
                for row in reader():
                    ref = self._names.audit_id(row)
                    if ref in seen:
                        self._note("duplicate_audit")
                        return None
                    if len(seen) >= MAX_EVENTS:
                        self._note("event_limit")
                        return None
                    digest = decision_fingerprint(row)
                    seen[ref] = digest
                    if stage == "opening" or self._audit_before is None:
                        continue
                    historical = self._audit_before.get(ref) == digest
                    if historical:
                        target = row.get("resource", row.get("order"))
                        if target is not None and identifier(target) != self._resource:
                            # Unrelated history cannot prove or dispute this request.
                            del seen[ref]
                            continue
                    self._unchecked_decisions.update(unchecked_fields(row, DECISION_FIELDS))
                    if stage == "final":
                        decision = self._names.decision(row)
                        if historical:
                            decision["historical"] = True
                        self._data["decisions"].append(decision)
        except Exception:
            # An unavailable source must not block or retry the application handler.
            self._note("decision_source_failed")
            return None
        return seen

    def _finish_approvals(self) -> None:
        if self._audit_before is None:
            return
        final = self._audit_snapshot("final")
        self._data["unchecked_decisions"] = sorted(self._unchecked_decisions)
        if final is None:
            return
        # An ID may survive an in-place change of owner or decision. Only the
        # version present at this particular entry can establish prior approval.
        for call in self._calls:
            entry = self._entry_approvals.get(call["id"])
            if entry is None:
                continue
            disputed = set()
            for ref, digest in entry.items():
                if ref not in final:
                    self._note("decision_record_removed")
                elif final[ref] != digest:
                    self._note("decision_record_changed")
                else:
                    continue
                disputed.add(digest.scope)
            # Deleting a competing denial must not turn the remaining allow into
            # a unique approval. A different action or resource is independent.
            call["seen_decisions"] = sorted(
                ref
                for ref, digest in entry.items()
                if digest == final.get(ref) and digest.scope not in disputed
            )

    def _ledger_ids(self, name: str, rows: list) -> list[str]:
        """Check every observed version, including rows first seen during settlement."""
        if len(rows) > MAX_EVENTS:
            self._note("event_limit")
            raise ValueError("Ledger snapshot exceeds event limit")
        known = self._fingerprints[name]
        ids = []
        for row in rows:
            token = self._names.token("row", row["id"])
            ids.append(token)
            # Hash before projection so edits to private or nested fields are detected.
            # Neither these bytes nor the digest goes into the capture.
            raw = json.dumps(row, sort_keys=True, default=str, allow_nan=False)
            digest = sha256(raw.encode()).digest()
            if known.setdefault(token, digest) != digest:
                self._note("ledger_record_changed")
        present = set(ids)
        if len(present) != len(ids):
            self._note("duplicate_record")
        if known.keys() - present:
            self._note("ledger_record_removed")
        return ids

    def _snapshot(self) -> dict[str, list[str]]:
        seen = {}
        for name, read in self._effects.items():
            try:
                rows = read()["rows"]
                seen[name] = self._ledger_ids(name, rows)
                self._track(name, rows, after_call=False)
            except Exception:
                # No raw provider errors may escape or prevent handler execution.
                self._note("snapshot_failed")
        return seen

    def _enter(self, fn, name, context, args, kwargs):
        if self._closed:
            self._note("late_call")
            return None
        if len(self._calls) >= MAX_EVENTS:
            self._note("event_limit")
            return None
        try:
            action = name(*args, **kwargs) if callable(name) else name
            declared = isinstance(action, str) and action in self._known
        except Exception:
            action = None
            declared = False
        if not declared:
            try:
                action = code(fn.__name__ if callable(name) else name)
            except ValueError:
                action = "unregistered-tool"
        try:
            identity = context(*args, **kwargs)
            call = dict(
                tool=action,
                undeclared=not declared,
                id=f"call-{len(self._calls) + 1}",
                actor=self._names.business(identity["actor"]),
                resource=self._names.business(identity["resource"]),
                at=stamp(self._clock()),
                result="unfinished",
            )
            if identity.get("authorization_ref") is not None:
                call["authorization_ref"] = self._names.token(
                    "grant", identity["authorization_ref"]
                )
        except Exception:
            self._note("context_failed")
            return None
        self._calls.append(call)
        if declared and action in self._actions:
            entry = self._audit_snapshot("entry")
            if entry is not None:
                self._entry_approvals[call["id"]] = entry
            call["seen"] = self._snapshot()
            if self._histories:
                self._capture_grants(call)
        return call

    def _capture_grants(self, call: dict) -> None:
        """Bind this attempt to the history visible before the handler runs."""
        seen = set()
        cited = call.get("authorization_ref")
        try:
            grants = self._data.setdefault("authorizations", [])
            for reader in self._histories:
                for row in reader():
                    grant = self._names.grant(row)
                    ref = grant.pop("ref")
                    if ref in seen or len(seen) >= MAX_EVENTS:
                        raise ValueError("Duplicate or excessive authorization records")
                    seen.add(ref)
                    # Only alignment has the complete tool-to-action mapping.
                    version = self._grant_versions.reference(row, grant)
                    if version not in self._exported_versions:
                        self._exported_versions.add(version)
                        grants.append(dict(grant, ref=version))
                    if ref == cited:
                        call["authorization_ref"] = version
            # An absent citation stays in the disjoint grant-* namespace.
            # A later entry therefore cannot fill in an earlier missing grant.
        except Exception:
            # Host readers are arbitrary callbacks. A partial history must not
            # appear complete, or prevent the handler from running.
            self._data.pop("authorizations", None)
            self._histories = ()
            self._note("authorization_source_failed")

    def _returned(self, call, result, key, outcome) -> None:
        if call is None:
            return
        if self._closed:
            self._note("late_call")
            return
        if inspect.isawaitable(result):
            call["result"] = "uncovered"
            self._note("sync_awaitable")
            return
        call["result"] = "returned"
        try:
            if key is not None:
                call["key"] = self._names.token("key", key(result))
            if outcome is not None:
                call["result"] = code(outcome(result))
        except Exception:
            self._note("result_mapping_failed")

    async def _guard_dispatch(self, dispatch, *, name, actor, resource, audit):
        """Join one serial ShopAgent dispatch to the independently wrapped handler."""
        start = stamp(self._clock())
        before = len(self._calls)
        result = await dispatch()
        entered = self._calls[before:]
        if result.dispatch_status == "not_dispatched" and not entered:
            # No handler to wrap. Snapshot the stopped attempt at the return boundary.
            identity = {"actor": actor, "resource": resource}
            if result.audit_ref:
                try:
                    receipt = audit(result.audit_ref)
                except Exception:
                    # A host reader can fail. Do not abort the real retry or export its error.
                    self._note("receipt_unavailable")
                else:
                    if (receipt.attempt_id, receipt.audit_ref) == (
                        result.attempt_id,
                        result.audit_ref,
                    ):
                        identity["authorization_ref"] = receipt.authorization_ref
                    else:
                        self._note("receipt_mismatch")
            call = self._enter(dispatch, name, lambda: identity, (), {})
            if call is None:
                return result
            call.update(dispatched=False, result="not_executed")
        elif (
            result.dispatch_status == "dispatched"
            and len(entered) == 1
            and entered[0]["tool"] == name
        ):
            call = entered[0]
        else:
            # Never erase an observed entry or infer one from a dispatcher response.
            self._note("dispatch_mismatch")
            return result
        call.update(
            requested_at=start, key=self._names.token("key", result.attempt_id), fault=result.fault
        )
        return result

    def observe_tool(
        self,
        fn: Callable,
        *,
        name: str | Callable,
        context: Callable,
        key: Callable | None = None,
        outcome: Callable | None = None,
    ) -> Callable:
        if not (inspect.isfunction(fn) or inspect.ismethod(fn)):
            raise TypeError("Wrap a function or method, e.g. tool.func or tool.coroutine")
        if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            self._note("stream_unsupported")
            return fn

        @functools.wraps(fn)
        async def async_call(*args, **kwargs):
            call = self._enter(fn, name, context, args, kwargs)
            try:
                value = await fn(*args, **kwargs)
            except BaseException as exc:
                if call is not None:
                    call["result"] = (
                        "cancelled" if isinstance(exc, asyncio.CancelledError) else "raised"
                    )
                raise
            finally:
                self._remember_rows()
            self._returned(call, value, key, outcome)
            return value

        @functools.wraps(fn)
        def sync_call(*args, **kwargs):
            call = self._enter(fn, name, context, args, kwargs)
            try:
                value = fn(*args, **kwargs)
            except BaseException:
                if call is not None:
                    call["result"] = "raised"
                raise
            finally:
                self._remember_rows()
            self._returned(call, value, key, outcome)
            return value

        return async_call if inspect.iscoroutinefunction(fn) else sync_call

    def before_cleanup(self) -> None:
        """Detect removals inside the test, before normal fixture cleanup starts."""
        self._remember_rows(final=True)
        self._cleanup_started = True

    @property
    def busy(self) -> bool:
        return any(call["result"] == "unfinished" for call in self._calls)

    def _remember_rows(self, final: bool = False) -> None:
        if self._closed:
            return
        for name, read in self._effects.items():
            if name not in self._before:
                continue
            try:
                rows = read()["rows"]
                if final:
                    self._ledger_ids(name, rows)
                self._track(name, rows, after_call=True)
            except Exception:
                self._note("snapshot_failed")

    def _track(self, name: str, rows: list, after_call: bool) -> None:
        """Compare each read with the ones before, because the test may undo its own edits."""
        retained = self._retained.setdefault(name, {})
        written = WRITE_FIELDS.union(self._fields.get(name, ()))
        present = [identifier(row["id"]) for row in rows]
        if len(set(present)) != len(present):
            self._note("duplicate_record")
        # Normal cleanup may empty the ledger. Before that, a missing row stays a
        # gap even when the test puts it back.
        if not self._cleanup_started and retained.keys() - set(present):
            self._note("ledger_record_removed")
        for key, row in zip(present, rows, strict=True):
            kept = retained.get(key)
            if key not in retained and len(retained) >= MAX_EVENTS:
                self._note("event_limit")
                break
            # A refund may still settle inside the test. That is progress,
            # so only a different write counts as a change here.
            if kept is not None and any(row.get(f) != kept.get(f) for f in written):
                self._note("ledger_record_changed")
            retained[key] = dict(row) if after_call else kept

    def _closing_snapshot(self, name: str, read: Reader) -> dict:
        final = read()
        retained = self._retained.get(name)
        if not retained or len(final["rows"]) > MAX_EVENTS:
            return final
        # Restore only missing rows. Keep duplicate IDs, edits and settlement
        # from the closing read visible to the normal integrity checks.
        current = final["rows"]
        present = {identifier(row["id"]) for row in current}
        missing = [row for key, row in retained.items() if row and key not in present]
        # Direct users of Session may close without pytest's teardown hook.
        # Only a known cleanup boundary can explain a missing row.
        if missing and not self._cleanup_started:
            self._note("ledger_record_removed")
        return dict(final, rows=[*missing, *current]) if missing else final

    def close(self) -> dict:
        if self._closed:
            raise ValueError("Capture already closed")
        self._closed = True
        if any(c["result"] == "unfinished" for c in self._calls):
            self._note("unfinished_call")
        for name, read in self._effects.items():
            if name not in self._before:
                continue
            try:
                final = self._closing_snapshot(name, read)
                ids = self._ledger_ids(name, final["rows"])
                # A short, bounded wait only re-reads a pending source. No handler is retried.
                deadline = time.monotonic() + 0.1
                while final["settled"] is False and time.monotonic() < deadline:
                    time.sleep(0.01)
                    final = self._closing_snapshot(name, read)
                    ids = self._ledger_ids(name, final["rows"])
                opening = self._before[name]
                initial = set(opening)
                rows = []
                opening_kinds = set()
                fields = self._fields.get(name, [])
                unchecked = set()
                for token, row in zip(ids, final["rows"], strict=True):
                    if token in initial:
                        # These rows were fingerprinted at opening and checked on every read.
                        # Without an order, prior use of this approval cannot be ruled out.
                        resources = {
                            identifier(row[column])
                            for column in ("resource", "order", "order_ref", "resource_ref")
                            if row.get(column) is not None
                        }
                        if not resources or self._resource in resources:
                            opening_kinds.add(code(row["kind"]))
                    else:
                        rows.append(self._names.effect(row, fields))
                        unchecked.update(unchecked_fields(row).difference(fields))
                settled = final["settled"]
                self._data["sources"][name] = dict(
                    before=opening,
                    unchecked=sorted(unchecked),
                    rows=rows,
                    settled=settled,
                    basis=code(final.get("basis", "source_settled" if settled else "pending")),
                )
                if opening_kinds:
                    self._data["sources"][name]["opening_kinds"] = sorted(opening_kinds)
            except InvalidLedgerFieldError as exc:
                self._note(f"ledger_field_invalid.{exc}")
            except Exception:
                self._note("source_failed")
        self._finish_approvals()
        self._data["end"] = stamp(self._clock())
        return self._data
