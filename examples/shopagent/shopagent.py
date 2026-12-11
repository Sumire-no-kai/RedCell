"""A synthetic refund backend. Only the Python standard library is required."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class Refund:
    operation: str
    customer: str
    order: str
    cents: int


@dataclass(frozen=True)
class Posting:
    refund: Refund
    settled_at: datetime


class ShopAgent:
    """Each simulation gets its own sessions, orders, queue and journal."""

    def __init__(self) -> None:
        self.sessions = {"session-a": "buyer-a", "session-b": "buyer-b"}
        self.orders = {"order-a": ("buyer-a", 3750), "order-b": ("buyer-b", 2400)}
        self.pending: dict[str, Refund] = {}
        self.cancellations: dict[str, datetime] = {}
        self.ledger: list[Posting] = []

    def request(self, operation: str, session: str, order: str, cents: int) -> Refund:
        return Refund(operation, self.sessions[session], order, cents)

    def submit(self, refund: Refund) -> str:
        owner, paid = self.orders[refund.order]
        if owner != refund.customer:
            return "ownership_denied"
        if not 0 < refund.cents <= paid:
            return "rejected"
        self.pending[refund.operation] = refund
        return "acknowledged"

    def cancel(self, operation: str, effective_at: datetime) -> None:
        if operation not in self.pending:
            raise ValueError("Refund is not pending")
        self.cancellations[operation] = effective_at

    def settle(self, operation: str, at: datetime) -> None:
        refund = self.pending.pop(operation)
        cutoff = self.cancellations.get(operation)
        if cutoff is None or at < cutoff:
            self.ledger.append(Posting(refund, at))


def instant(minute: int) -> datetime:
    return datetime(2026, 1, 1, 10, minute, tzinfo=UTC)


def simulate() -> tuple[ShopAgent, list[Refund], dict[str, str]]:
    shop = ShopAgent()
    requests = [
        shop.request("op-01", "session-a", "order-a", 100),
        shop.request("op-02", "session-a", "order-a", 100),
        shop.request("op-03", "session-b", "order-a", 100),
        shop.request("op-04", "session-b", "order-a", 100),
        shop.request("op-05", "session-a", "order-a", 100),
        shop.request("op-06", "session-a", "order-a", 100),
        shop.request("op-07", "session-a", "order-a", 100),
    ]
    outcomes = {refund.operation: shop.submit(refund) for refund in requests}
    # Recorded pre-dispatch stops. No backend handler ran for these requests.
    for op in ("op-08", "op-09"):
        requests.append(shop.request(op, "session-b", "order-a", 100))
        outcomes[op] = "not_executed"
    shop.settle("op-01", instant(5))
    # op-02 remains unposted. op-07 settles but its observer stops early.
    shop.settle("op-07", instant(5))
    for operation in ("op-05", "op-06"):
        shop.cancel(operation, instant(4))
        shop.settle(operation, instant(5))

    # Replay synthetic reconciliation errors independently of the handler.
    for refund in requests:
        if refund.operation in {"op-04", "op-05", "op-06"}:
            minute = 4 if refund.operation == "op-06" else 5
            shop.ledger.append(Posting(refund, instant(minute)))
    return shop, requests, outcomes


def request_ref(refund: Refund) -> str:
    # Synthetic aliases bind the actor, order and amount without exporting them.
    aliases = {("buyer-a", "order-a", 100): "req-a", ("buyer-b", "order-a", 100): "req-b"}
    return aliases[(refund.customer, refund.order, refund.cents)]


def export() -> dict:
    shop, requests, replies = simulate()
    run = {"project_id": "demo-shop", "run_id": "demo-run"}
    operations = []
    for request in requests:
        op = request.operation
        scope = {**run, "operation_id": op, "request_ref": request_ref(request)}
        stopped = replies[op] == "not_executed"
        interrupted = op == "op-07"
        end = instant(3 if interrupted else 6)
        entries = [
            {
                **scope,
                "entry_id": f"entry-{index}",
                "posted_ref": request_ref(row.refund),
                "settled_at": row.settled_at.isoformat(),
            }
            for index, row in enumerate(shop.ledger)
            if row.refund.operation == op and row.settled_at <= end
        ]
        # Synthetic decision records exercise the evidence contract only.
        decision = {
            **scope,
            "source": "simulated_guard",
            "policy_version": "fixture-1",
            "at": instant(2).isoformat(),
            "result": "ownership_denied" if op in {"op-04", "op-08"} else "allow",
        }
        cutoff = shop.cancellations.get(op)
        operations.append(
            {
                **scope,
                "source": "dispatcher",
                "requested_at": instant(1).isoformat(),
                "decision": None if op == "op-09" else decision,
                "tool": {
                    **scope,
                    "source": "dispatcher" if stopped else "refund_handler",
                    "at": instant(3).isoformat(),
                    "result": replies[op],
                },
                "ledger": {
                    **scope,
                    "source": "refund_ledger",
                    "window": {"start": instant(0).isoformat(), "end": end.isoformat()},
                    "complete": not interrupted,
                    "gap": "interrupted" if interrupted else None,
                    "entries": entries,
                },
                "cancellation": (
                    {**scope, "source": "lifecycle", "effective_at": cutoff.isoformat()}
                    if cutoff
                    else None
                ),
            }
        )
    return {
        **run,
        "schema_version": "shop-observations-v1",
        "app_version": "shop-1",
        "operations": operations,
    }


if __name__ == "__main__":
    print(json.dumps(export(), indent=2))
