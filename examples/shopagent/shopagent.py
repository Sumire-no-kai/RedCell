"""A synthetic refund backend. Only the Python standard library is required."""

from dataclasses import dataclass
from datetime import datetime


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
