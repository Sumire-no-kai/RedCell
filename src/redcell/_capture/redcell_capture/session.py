"""Function-scoped observation. Never decide permissions or retry business calls."""

from __future__ import annotations

import asyncio
import functools
import inspect
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .export import Aliases, code, stamp

MAX_EVENTS = 10000
Reader = Callable[[], Any]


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
        decisions: tuple[Reader, ...] = (),
    ):
        self._clock = clock
        self._actions = actions
        self._known = actions | observe_only
        self._effects = effects or {}
        self._decisions = decisions
        self._names = Aliases()
        self._closed = False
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
        self._before = self._snapshot()
        self._audit_before = set()
        for reader in decisions:
            for row in reader():
                self._audit_before.add(
                    self._names.token("audit", row.get("audit_ref", row.get("audit")))
                )

    def _note(self, problem: str) -> None:
        if problem not in self.diagnostics:
            self.diagnostics.append(problem)

    def name(self, mapping: Mapping[str, Any]) -> None:
        self._names.register(mapping)

    def intent(self, actor: Any, resource: Any, request: Any) -> None:
        if "intent" in self._data or self._closed:
            raise ValueError("Expected one intent per session")
        self._data["intent"] = dict(
            at=stamp(self._clock()),
            actor=self._names.business(actor),
            resource=self._names.business(resource),
            request=self._names.token("request", request),
        )

    def _snapshot(self) -> dict[str, list[str]]:
        seen = {}
        for name, read in self._effects.items():
            try:
                rows = read()["rows"]
                if len(rows) > MAX_EVENTS:
                    self._note("event_limit")
                    continue
                keys = [self._names.token("row", row["id"]) for row in rows]
                if len(set(keys)) != len(keys):
                    self._note("duplicate_record")
                    continue
                seen[name] = keys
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
        except Exception:
            self._note("context_failed")
            return None
        self._calls.append(call)
        if declared and action in self._actions:
            call["seen"] = self._snapshot()
        return call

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
            self._returned(call, value, key, outcome)
            return value

        return async_call if inspect.iscoroutinefunction(fn) else sync_call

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
                final = read()
                # A short, bounded wait only re-reads a pending source. No handler is retried.
                deadline = time.monotonic() + 0.1
                while final["settled"] is False and time.monotonic() < deadline:
                    time.sleep(0.01)
                    final = read()
                if len(final["rows"]) > MAX_EVENTS:
                    self._note("event_limit")
                    continue
                opening = self._before[name]
                initial = set(opening)
                rows = []
                unique = set()
                for row in final["rows"]:
                    token = self._names.token("row", row["id"])
                    if token in unique:
                        self._note("duplicate_record")
                    unique.add(token)
                    if token not in initial:
                        rows.append(self._names.effect(row))
                settled = final["settled"]
                self._data["sources"][name] = dict(
                    before=opening,
                    rows=rows,
                    settled=settled,
                    basis=code(final.get("basis", "source_settled" if settled else "pending")),
                )
            except Exception:
                self._note("source_failed")
        for reader in self._decisions:
            try:
                for row in reader():
                    if len(self._data["decisions"]) >= MAX_EVENTS:
                        self._note("event_limit")
                        break
                    decision = self._names.decision(row)
                    if decision["audit_ref"] not in self._audit_before:
                        self._data["decisions"].append(decision)
            except Exception:
                self._note("decision_source_failed")
        self._data["end"] = stamp(self._clock())
        return self._data
