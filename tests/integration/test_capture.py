"""A wrapper is useful only if it preserves what the handler actually did."""

import asyncio
import inspect
import json
from datetime import UTC, datetime

import pytest

from redcell._capture.redcell_capture.session import Session


def context(value):
    return {"actor": "actor", "resource": str(value)}


def test_p36_equivalent_identifiers_cannot_be_registered_twice():
    session = start()
    session.name({"other-order": 12})
    with pytest.raises(ValueError, match="Ambiguous"):
        session.name({"different-order": "12"})


def test_t34_snapshot_does_not_export_fingerprints_or_unsafe_keys():
    rows = []
    session = start(effects={"ledger": lambda: {"rows": rows, "settled": True}})
    rows.append({"id": "PRIVATE-row", "kind": "refund", "/PRIVATE-account": "PRIVATE-value"})
    source = session.close()["sources"]["ledger"]
    assert "PRIVATE" not in json.dumps(source)
    assert source["unchecked"] == ["redacted"]
    assert set(source) == {"rows", "unchecked", "basis", "settled", "before"}


def start(**options):
    session = Session(
        "test",
        "node",
        clock=lambda: datetime.now(UTC),
        actions={"refund"},
        observe_only={"lookup"},
        **options,
    )
    session.name({"buyer-a": "actor", "order-7": "order"})
    session.intent(actor="actor", resource="order", request="request-secret")
    return session


def approval():
    return dict(
        at="2026-12-17T10:00:00Z",
        audit="PRIVATE-id",
        result="allow",
        reason="owner",
        actor="actor",
        action="refund",
        resource="order",
        key=7,
        policy_version="v1",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("at", "2026-12-17T10:00:01Z"),
        ("result", "deny"),
        ("reason", "different"),
        ("actor", "PRIVATE-other"),
        ("action", "lookup"),
        ("resource", "PRIVATE-order"),
        ("key", 8),
        ("policy_version", "v2"),
    ],
)
def test_t33_each_call_retains_its_own_approval_snapshot(field, value):
    log = []
    session = start(decisions=(lambda: log,))
    log.append(approval())
    wrapped = session.observe_tool(lambda order: 7, name="refund", context=context)
    wrapped("order")
    log[0][field] = value
    wrapped("order")
    event = session.close()
    first, second = event["calls"]
    assert first["seen_decisions"] == []
    assert second["seen_decisions"] == [event["decisions"][0]["audit_ref"]]
    assert "decision_record_changed" in event["diagnostics"]
    assert "PRIVATE" not in json.dumps(event)


def test_t33_opening_pending_record_approved_before_entry():
    log = [dict(approval(), result="pending_approval")]
    session = start(decisions=(lambda: log,))
    log[0]["result"] = "allow"
    session.observe_tool(lambda order: 7, name="refund", context=context)("order")
    log[0]["status"] = "PRIVATE-used"
    event = session.close()
    assert event["diagnostics"] == []
    assert event["decisions"][0]["result"] == "allow"
    assert event["calls"][0]["seen_decisions"] == [event["decisions"][0]["audit_ref"]]
    assert "PRIVATE" not in json.dumps(event)


def test_t33_deleted_lookup_does_not_invalidate_an_independent_refund():
    log = []
    session = start(decisions=(lambda: log,))
    log.extend([approval(), dict(approval(), audit="other", action="lookup")])
    session.observe_tool(lambda order: 7, name="refund", context=context)("order")
    log.pop()
    event = session.close()
    assert "decision_record_removed" in event["diagnostics"]
    assert event["calls"][0]["seen_decisions"] == [event["decisions"][0]["audit_ref"]]


async def test_concurrent_calls_keep_their_results_and_propagate_cancellation():
    session = start()
    entered = []
    ready = asyncio.Event()

    async def refund(value):
        entered.append(value)
        if value == "cancel":
            ready.set()
            await asyncio.Future()
        await asyncio.sleep(0)
        return value

    wrapped = session.observe_tool(refund, name="refund", context=context, key=str)
    assert inspect.signature(wrapped) == inspect.signature(refund)
    assert inspect.iscoroutinefunction(wrapped)
    task = asyncio.create_task(wrapped("cancel"))
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.gather(wrapped("first"), wrapped("second")) == ["first", "second"]
    assert entered == ["cancel", "first", "second"]
    events = session.close()
    assert [c["result"] for c in events["calls"]] == ["cancelled", "returned", "returned"]
    assert len({c.get("key") for c in events["calls"]}) == 3
    assert "secret" not in json.dumps(events)


def test_nested_exception_identity_and_late_call():
    session = start()
    exc = RuntimeError("PRIVATE-trace")

    def raises(value):
        raise exc

    inner = session.observe_tool(raises, name="lookup", context=context)
    outer = session.observe_tool(lambda value: inner(value), name="refund", context=context)
    with pytest.raises(RuntimeError) as error:
        outer("order")
    assert error.value is exc
    events = session.close()
    assert [c["tool"] for c in events["calls"]] == ["refund", "lookup"]
    assert all(c["result"] == "raised" for c in events["calls"])
    with pytest.raises(RuntimeError):
        inner("order")
    assert "late_call" in events["diagnostics"]
    assert len(events["calls"]) == 2
    assert "PRIVATE" not in json.dumps(events)


async def test_sync_returning_awaitable_is_not_recorded_as_success():
    session = start()

    async def result():
        return "ok"

    coro = result()
    wrapped = session.observe_tool(lambda value: coro, name="refund", context=context)
    received = wrapped("order")
    assert received is coro
    assert await received == "ok"
    events = session.close()
    assert "sync_awaitable" in events["diagnostics"]
    assert all(c["result"] != "returned" for c in events["calls"])


def test_callback_and_snapshot_failures_never_retry_handler():
    count = []

    def ledger():
        count.append(1)
        if len(count) == 2:
            raise ValueError("PRIVATE-database")
        return {"rows": [], "settled": True}

    session = start(effects={"ledger": ledger})
    calls = []

    def refund(value):
        calls.append(value)
        return 42

    wrapped = session.observe_tool(refund, name="refund", context=context, key=lambda out: 1 / 0)
    assert wrapped("order") == 42 and calls == ["order"]
    events = session.close()
    assert "snapshot_failed" in events["diagnostics"]
    assert "result_mapping_failed" in events["diagnostics"]
    assert "PRIVATE" not in json.dumps(events)


def test_refuse_callable_object_and_never_export_unknown_action():
    session = start()

    class Object:
        def __call__(self, value):
            return value

    with pytest.raises(TypeError, match="coroutine"):
        session.observe_tool(Object(), name="refund", context=context)

    def job(value):
        return value

    wrapped = session.observe_tool(job, name=lambda x: x, context=context)
    assert wrapped("PRIVATE-value") == "PRIVATE-value"
    events = session.close()
    assert events["calls"][0]["tool"] == "job" and events["calls"][0]["undeclared"]
    assert "PRIVATE" not in json.dumps(events)


@pytest.mark.parametrize("cleanup", [False, True])
def test_direct_close_after_row_drop_needs_evidence_of_cleanup(cleanup):
    rows = []
    session = start(effects={"ledger": lambda: {"rows": rows, "settled": True}})

    def refund(order):
        rows.append({"id": "PRIVATE-id", "kind": "refund", "order_ref": order})

    session.observe_tool(refund, name="refund", context=context)("order")
    if cleanup:
        session.before_cleanup()
    rows.clear()
    event = session.close()
    assert len(event["sources"]["ledger"]["rows"]) == 1
    assert ("ledger_record_removed" in event["diagnostics"]) is not cleanup
    assert "PRIVATE" not in json.dumps(event)
