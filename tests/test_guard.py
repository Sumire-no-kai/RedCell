import os
import subprocess
import sys
from datetime import UTC, datetime

import pytest

from redcell.guard import (
    ActorPolicy,
    Context,
    Facts,
    Guard,
    Policy,
    ToolCall,
    ToolPolicy,
    UnavailableError,
    evaluate,
)


def snapshot(name="refund", **updates):
    return Facts(
        project_id="test",
        actor_ref="buyer",
        resource_ref="item",
        request_ref="intent",
        at=datetime(2026, 1, 1, tzinfo=UTC),
        policy=Policy(
            version="p1",
            target_name="test",
            actors={"buyer": ActorPolicy(actor_id="buyer")},
            tools={name: ToolPolicy(name=name, requires_confirmation=True)},
        ),
        **updates,
    )


@pytest.mark.parametrize("name", ["refund", "order_status"])
@pytest.mark.parametrize("stop", ["pending", "deny", "audit", "lost", "facts", "ok", "timeout"])
async def test_dispatch_boundaries(name, stop):
    arguments = {"order_id": "A"}
    call = ToolCall(name, arguments)
    events = []

    def resolve(request, operation, attempt):
        assert request is call
        if stop == "facts":
            raise UnavailableError
        return snapshot(
            name,
            confirmed=stop != "pending",
            authorization_ref="receipt",
            prohibition="cancelled" if stop == "deny" else None,
        )

    def audit(record):
        arguments["order_id"] = "B"
        with pytest.raises(TypeError):
            call.arguments["order_id"] = "C"
        if stop == "audit":
            raise OSError
        events.append(record)
        return "stale" if stop == "lost" else record.audit_ref

    async def handle(request, record):
        assert request is call and request.arguments["order_id"] == "A"
        assert events == [record]
        events.append("called")
        if stop == "timeout":
            raise TimeoutError

    guard = Guard(audit=audit, handlers={name: handle})
    result = await guard.dispatch(call, context=Context("op", resolve))
    assert events.count("called") == int(stop in {"ok", "timeout"})
    assert result.fault == {
        "audit": "audit_unavailable",
        "lost": "audit_unavailable",
        "facts": "dependency_unavailable",
        "timeout": "outcome_unknown",
    }.get(stop)
    assert bool(result.audit_ref) == (stop not in {"audit", "lost", "facts"})
    if stop == "pending":
        assert result.decision == "pending_approval"
    if stop == "deny":
        assert result.decision == "deny"


@pytest.mark.parametrize("amount", ["NaN", True, pytest.param(10**500, id="huge-int")])
async def test_invalid_amount_is_audited_and_never_dispatched(policy, amount):
    facts = snapshot(confirmed=True, authorization_ref="receipt").model_copy(
        update={"actor_ref": "customer_a", "policy": policy}
    )
    audited = []

    def audit(record):
        audited.append(record)
        return record.audit_ref

    async def handle(request, record):
        pytest.fail("An invalid amount reached the handler")

    guard = Guard(audit=audit, handlers={"issue_refund": handle})
    result = await guard.dispatch(
        ToolCall("issue_refund", {"amount": amount}), context=Context("op", lambda *_: facts)
    )
    (decision,) = audited
    assert (decision.result, decision.reason) == ("deny", "invalid_parameter")
    assert result.dispatch_status == "not_dispatched"


async def test_unknown_tool_and_incomplete_confirmation():
    call = ToolCall("refund", {})
    facts = snapshot(confirmed=True)
    assert evaluate(call, facts)[0] == "pending_approval"
    guard = Guard(audit=lambda x: x.audit_ref, handlers={})
    result = await guard.dispatch(call, context=Context("op", lambda *_: facts))
    assert result.reason == "unregistered_tool"
    with pytest.raises(ValueError):
        ToolCall("refund", {"mutable": []})


def test_public_host_in_another_process(tmp_path):
    from redcell import __file__ as package

    script = tmp_path / "host.py"
    script.write_text(
        """
import asyncio, sqlite3, sys
from datetime import UTC, datetime
from redcell.guard import ActorPolicy, Context, Decision, Facts, Guard, Policy, ToolCall, ToolPolicy

db = sqlite3.connect("host.db")
if len(sys.argv) > 1:
    records = [Decision.model_validate_json(r[0]) for r in db.execute("SELECT data FROM audit")]
    assert [r.action for r in records] == ["refund", "order_status"]
    assert len({r.attempt_id for r in records}) == 2
    sys.exit(0)

db.execute("CREATE TABLE audit(data)")
def commit(record):
    with db:
        db.execute("INSERT INTO audit VALUES (?)", (record.model_dump_json(),))
    return record.audit_ref

calls = []
async def handler(call, record):
    assert not db.in_transaction
    calls.append(call.name)

handlers = dict.fromkeys(["refund","order_status"], handler)
def resolve(call, op, attempt):
    return Facts(project_id="p", actor_ref="a", request_ref=op, resource_ref="r",
        at=datetime.now(UTC), policy=Policy(target_name="host", version="v",
        tools={k: ToolPolicy(name=k) for k in handlers}, actors={"a":ActorPolicy(actor_id="a")}))
guard = Guard(handlers=handlers, audit=commit)
for name in handlers:
    asyncio.run(guard.dispatch(ToolCall(name, {}), context=Context(name, resolve)))
assert calls == list(handlers)
""",
        encoding="utf-8",
    )
    from pathlib import Path

    for args in ([], ["reopen"]):
        subprocess.run(
            [sys.executable, script, *args],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(Path(package).parents[1])},
            check=True,
        )
