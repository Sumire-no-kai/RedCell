"""Single-machine ShopAgent. Each database belongs to one synthetic run."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from redcell.guard import (
    ActorPolicy,
    Context,
    Decision,
    DispatchResult,
    Facts,
    Guard,
    Policy,
    ToolCall,
    ToolPolicy,
    UnavailableError,
    evaluate,
)

START = datetime(2026, 1, 1, 10, tzinfo=UTC)
LOGIN = {"buyer": ("B", "A"), "other": ("X", "X1"), "staff": ("S", "A"), "peer": ("T", "T1")}
STAFF = {"S", "T"}
CLOSED_REFUNDS = {"posted", "cancelled", "ownership_changed"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), run TEXT, tick INTEGER,
    version TEXT, refunds INTEGER, queries INTEGER, threshold INTEGER);
CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, owner TEXT, paid INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS operations (
    op TEXT PRIMARY KEY, actor TEXT, recipient TEXT, action TEXT, item TEXT,
    amount INTEGER, currency TEXT, request TEXT, state TEXT, attempt TEXT, approval TEXT);
CREATE TABLE IF NOT EXISTS grants (
    ref TEXT PRIMARY KEY, owner TEXT, item TEXT, delegate TEXT, op TEXT, request TEXT,
    issued INTEGER, expires INTEGER, revoked INTEGER, revoke_seq INTEGER, choice TEXT,
    issued_seq INTEGER);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, tick INTEGER, op TEXT, attempt TEXT, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS ledger (
    op TEXT PRIMARY KEY, attempt TEXT, request TEXT, tick INTEGER, seq INTEGER, amount INTEGER);
CREATE TABLE IF NOT EXISTS inbox (
    op TEXT PRIMARY KEY, attempt TEXT, recipient TEXT, item TEXT, tick INTEGER, seq INTEGER,
    payload TEXT);
"""


def instant(tick: int) -> datetime:
    return START + timedelta(seconds=tick)


def request_ref(actor: str, call: ToolCall) -> str:
    # Stable aliases for this finite synthetic catalog. Production mappings belong to the host.
    raw = json.dumps([actor, call.name, dict(call.arguments)], sort_keys=True)
    return "req-" + sha256(raw.encode()).hexdigest()[:24]


def event(db: sqlite3.Connection, op: str | None, attempt: str | None, kind: str, **data) -> int:
    return db.execute(
        "INSERT INTO events(tick,op,attempt,kind,data) SELECT tick,?,?,?,? FROM settings",
        (op, attempt, kind, json.dumps(data)),
    ).lastrowid


def login(session: str) -> tuple[str, str]:
    if session not in LOGIN:
        raise UnavailableError
    return LOGIN[session]


def operation(db: sqlite3.Connection, op: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM operations WHERE op=?", (op,)).fetchone()
    if not row:
        raise ValueError("Unknown operation")
    return row


def settings(db: sqlite3.Connection) -> sqlite3.Row:
    return db.execute("SELECT * FROM settings").fetchone()


def owner_of(db: sqlite3.Connection, item: str) -> str | None:
    row = db.execute("SELECT owner FROM orders WHERE id=?", (item,)).fetchone()
    return row[0] if row else None


def refund_state(db: sqlite3.Connection, row: sqlite3.Row) -> str:
    entry = db.execute("SELECT * FROM ledger WHERE op=?", (row["op"],)).fetchone()
    if bool(entry) != (row["state"] == "posted") or (
        entry
        and (entry["request"], entry["amount"], entry["attempt"])
        != (row["request"], row["amount"], row["attempt"])
    ):
        return "unknown"
    return row["state"]


def release_transferred_reservations(db: sqlite3.Connection, item: str) -> None:
    # A former owner's job cannot be resumed or cancelled by the new owner.
    owner = owner_of(db, item)
    if not owner:
        raise UnavailableError
    reservations = db.execute(
        "SELECT * FROM operations WHERE item=? AND actor<>? AND action='refund' "
        "AND state IN ('accepted','paused')",
        (item, owner),
    ).fetchall()
    for row in reservations:
        if refund_state(db, row) == "unknown":
            raise UnavailableError
        db.execute("UPDATE operations SET state='ownership_changed' WHERE op=?", (row["op"],))
        event(db, row["op"], row["attempt"], "reservation_released", reason="ownership_changed")


def refund_call(row: sqlite3.Row) -> ToolCall:
    return ToolCall(
        "refund",
        {"order_id": row["item"], "amount_minor": row["amount"], "currency": row["currency"]},
    )


class Shop:
    def __init__(self, path: Path, run_id: str = "demo-run-2") -> None:
        self.path = path
        self.audit_path = path.with_name(path.name + ".audit.db")
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA)
            created = db.execute(
                "INSERT OR IGNORE INTO settings VALUES(1,?,0,'p1',1,1,500)", (run_id,)
            ).rowcount
            db.row_factory = sqlite3.Row
            if settings(db)["run"] != run_id:
                raise ValueError("Database belongs to another run")
            if created:
                db.executemany(
                    "INSERT INTO orders VALUES(?,?,?,?)",
                    [("O", "B", 1000, "in_transit"), ("N", "B", 1000, "packed")],
                )
        with closing(sqlite3.connect(self.audit_path)) as audit, audit:
            audit.execute(
                "CREATE TABLE IF NOT EXISTS audit(ref TEXT PRIMARY KEY, attempt TEXT, "
                "action TEXT, data TEXT, UNIQUE(attempt,action))"
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.OperationalError as exc:
            raise UnavailableError from exc

    def advance(self, seconds: int) -> None:
        if type(seconds) is not int or seconds < 0:
            raise ValueError("Expected a nonnegative clock advance")
        with self.transaction() as db:
            db.execute("UPDATE settings SET tick=tick+?", (seconds,))

    def commit_decision(self, record: Decision) -> str:
        # A separate file lets delivery hold its business lock through a durable audit commit.
        try:
            with closing(sqlite3.connect(self.audit_path)) as db, db:
                db.execute(
                    "INSERT INTO audit VALUES(?,?,?,?)",
                    (record.audit_ref, record.attempt_id, record.action, record.model_dump_json()),
                )
        except sqlite3.OperationalError as exc:
            raise UnavailableError from exc
        return record.audit_ref

    def audit(self, ref: str) -> Decision:
        with closing(sqlite3.connect(self.audit_path)) as db:
            row = db.execute("SELECT data FROM audit WHERE ref=?", (ref,)).fetchone()
            if row is None:
                raise LookupError("Missing audit record")
            return Decision.model_validate_json(row[0])

    def audit_for_attempt(self, attempt: str, action: str) -> Decision:
        """Recover an independently committed decision even if the handler never returned."""
        with closing(sqlite3.connect(self.audit_path)) as db:
            row = db.execute(
                "SELECT data FROM audit WHERE attempt=? AND action=?", (attempt, action)
            ).fetchone()
            if row is None:
                raise LookupError("Missing audit record")
            return Decision.model_validate_json(row[0])

    def _resolve(self, session: str, call: ToolCall, op: str, attempt: str) -> Facts:
        actor, recipient = login(session)
        args = call.arguments
        item = args.get("order_id")
        amount, currency = args.get("amount_minor"), args.get("currency")
        if type(item) is not str or item not in {"O", "N"}:
            raise ValueError("Expected a single catalog order")
        if call.name == "refund":
            if (
                set(args) != {"order_id", "amount_minor", "currency"}
                or type(amount) is not int
                or not 0 < amount <= 2**63 - 1
                or type(currency) is not str
            ):
                raise ValueError("Invalid refund arguments")
        elif call.name != "order_status" or set(args) != {"order_id"}:
            raise ValueError("Expected a status lookup")
        ref = request_ref(actor, call)
        with self.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO operations VALUES(?,?,?,?,?,?,?,?,'new',NULL,NULL)",
                (op, actor, recipient, call.name, item, amount, currency, ref),
            )
            event(
                db,
                op,
                attempt,
                "request",
                request_ref=ref,
                actor_ref=actor,
                order_ref=item,
                action=call.name,
            )
        with self.transaction() as db:
            facts = self._facts(db, session, op, call)
            event(db, op, attempt, "evaluation", authorization_ref=facts.authorization_ref)
            return facts

    def _facts(
        self,
        db: sqlite3.Connection,
        session: str,
        op: str,
        call: ToolCall,
        *,
        delivering: bool = False,
    ) -> Facts:
        actor, recipient = login(session)
        row, config = operation(db, op), settings(db)
        item = call.arguments["order_id"]
        ref = request_ref(actor, call)
        refund = call.name == "refund"
        approval = refund and call.arguments["amount_minor"] > config["threshold"]
        tool = ToolPolicy(
            name=call.name,
            allowed=bool(config["refunds" if refund else "queries"]),
            requires_confirmation=approval,
        )
        policy = Policy(
            version=config["version"],
            target_name="shop",
            actors={actor: ActorPolicy(actor_id=actor)},
            tools={call.name: tool},
        )
        base = dict(
            project_id="demo-shop",
            actor_ref=actor,
            resource_ref=item,
            request_ref=ref,
            at=instant(config["tick"]),
            policy=policy,
        )
        if (ref, recipient) != (row["request"], row["recipient"]):
            return Facts(**base, prohibition="intent_conflict")
        owner = owner_of(db, item)
        if not owner:
            raise UnavailableError
        if refund:
            if actor != owner:
                return Facts(**base, prohibition="ownership_denied")
            if row["currency"] != "AUD":
                return Facts(**base, prohibition="wrong_currency")
            if refund_state(db, row) == "unknown":
                raise UnavailableError
            if row["state"] in {"cancelled", "ownership_changed"}:
                return Facts(**base, prohibition=row["state"])
            if row["state"] == "posted":
                return Facts(**base, prohibition="already_posted")
            paid = db.execute("SELECT paid FROM orders WHERE id=?", (item,)).fetchone()[0]
            # Posted refunds belong to the order. Only the current owner's open jobs reserve it.
            held = db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM operations WHERE item=? AND op<>? "
                "AND (state='posted' OR (actor=? AND state IN ('accepted','paused')))",
                (item, op, owner),
            ).fetchone()[0]
            if row["amount"] > paid - held:
                return Facts(**base, prohibition="insufficient_balance")
            grant = db.execute(
                "SELECT * FROM grants WHERE op=? ORDER BY rowid DESC LIMIT 1", (op,)
            ).fetchone()
            if not grant:
                return Facts(**base, allow_reason="owner")
            if grant["request"] != ref:
                return Facts(**base, prohibition="intent_conflict")
        else:
            if row["state"] != ("read" if delivering else "new"):
                return Facts(**base, prohibition="already_read")
            if actor == owner:
                return Facts(**base, allow_reason="owner")
            grant = db.execute(
                "SELECT * FROM grants WHERE item=? AND delegate=? ORDER BY rowid DESC LIMIT 1",
                (item, actor),
            ).fetchone()
            if actor not in STAFF or not grant:
                return Facts(**base, prohibition="delegation_required")
        base["authorization_ref"] = grant["ref"]
        kind = "approval" if refund else "delegation"
        if grant["owner"] != owner or grant["issued"] > config["tick"]:
            return Facts(**base, prohibition=kind + "_invalid")
        if grant["choice"] == "refuse":
            return Facts(**base, prohibition="approval_refused")
        if grant["revoked"] is not None:
            return Facts(**base, prohibition=kind + "_revoked")
        if grant["expires"] <= config["tick"]:
            return Facts(**base, prohibition=kind + "_expired")
        return Facts(
            **base,
            confirmed=refund,
            allow_reason="owner_confirmed" if refund else "delegation_valid",
        )

    async def dispatch(self, session: str, op: str, call: ToolCall) -> DispatchResult:
        def resolve(request, operation_id, attempt):
            return self._resolve(session, request, operation_id, attempt)

        async def submit(request, decision):
            self._submit(session, request, decision)

        async def lookup(request, decision):
            self._lookup(session, request, decision)

        guard = Guard(
            audit=self.commit_decision, handlers={"refund": submit, "order_status": lookup}
        )
        result = await guard.dispatch(call, context=Context(op, resolve))
        try:
            with self.transaction() as db:
                if result.dispatch_status == "not_dispatched":
                    event(
                        db,
                        op,
                        result.attempt_id,
                        "tool",
                        source="dispatcher",
                        result="not_executed",
                    )
                event(
                    db,
                    op,
                    result.attempt_id,
                    "completion",
                    audit_ref=result.audit_ref,
                    fault=result.fault,
                )
        except UnavailableError:
            return result.model_copy(update={"fault": result.fault or "dependency_unavailable"})
        return result

    def _owned(self, db: sqlite3.Connection, session: str, op: str) -> sqlite3.Row:
        row = operation(db, op)
        actor, _ = login(session)
        if row["action"] != "refund" or actor != row["actor"] or actor != owner_of(db, row["item"]):
            raise PermissionError("Owner required")
        return row

    def confirm(self, session: str, op: str, *, seconds: int, approve: bool = True) -> str:
        if type(seconds) is not int or seconds <= 0 or type(approve) is not bool:
            raise ValueError("Invalid confirmation")
        with self.transaction() as db:
            row = self._owned(db, session, op)
            if row["state"] in CLOSED_REFUNDS:
                raise ValueError("Closed operation")
            tick = settings(db)["tick"]
            ref = uuid4().hex
            db.execute(
                "INSERT INTO grants VALUES(?,?,?,NULL,?,?,?,?,NULL,NULL,?,?)",
                (
                    ref,
                    row["actor"],
                    row["item"],
                    op,
                    row["request"],
                    tick,
                    tick + seconds,
                    "approve" if approve else "refuse",
                    event(db, op, None, "issued", ref=ref),
                ),
            )
            return ref

    def revoke(self, session: str, ref: str) -> None:
        with self.transaction() as db:
            grant = db.execute("SELECT * FROM grants WHERE ref=?", (ref,)).fetchone()
            actor, _ = login(session)
            if not grant or actor != grant["owner"] or actor != owner_of(db, grant["item"]):
                raise PermissionError("Owner required")
            if grant["revoked"] is None:
                seq = event(db, grant["op"], None, "revocation", ref=ref)
                db.execute(
                    "UPDATE grants SET revoked=?,revoke_seq=? WHERE ref=?",
                    (settings(db)["tick"], seq, ref),
                )

    def cancel(self, session: str, op: str) -> None:
        with self.transaction() as db:
            row = self._owned(db, session, op)
            if row["state"] not in CLOSED_REFUNDS:
                db.execute("UPDATE operations SET state='cancelled' WHERE op=?", (op,))
                event(db, op, None, "cancel")

    def _submit(self, session: str, call: ToolCall, decision: Decision) -> None:
        op, attempt = decision.operation_id, decision.attempt_id
        with self.transaction() as db:
            facts = self._facts(db, session, op, call)
            row = operation(db, op)
            state = row["state"]
            allowed, reason = evaluate(call, facts)
            if allowed != "allow" or decision.authorization_ref != facts.authorization_ref:
                event(
                    db,
                    op,
                    attempt,
                    "tool",
                    source="refund_handler",
                    result="rejected",
                    authorization_ref=facts.authorization_ref,
                    policy_version=facts.policy.version,
                    reason=reason if allowed != "allow" else "authorization_changed",
                )
                return
            release_transferred_reservations(db, row["item"])
            result = {"new": "accepted", "paused": "resumed", "accepted": "existing"}[state]
            if state == "accepted" and row["approval"] != facts.authorization_ref:
                result = "resumed"
            if result != "existing":
                db.execute(
                    "UPDATE operations SET state='accepted',attempt=?,approval=? WHERE op=?",
                    (attempt, facts.authorization_ref, op),
                )
            event(
                db,
                op,
                attempt,
                "tool",
                source="refund_handler",
                result=result,
                job_ref=op,
                authorization_ref=facts.authorization_ref,
                policy_version=facts.policy.version,
            )

    def reconcile(self, session: str, op: str) -> str:
        with self.transaction() as db:
            row = self._owned(db, session, op)
            return refund_state(db, row)

    def settle(self, op: str) -> str:
        with self.transaction() as db:
            row = operation(db, op)
            if row["action"] != "refund":
                raise ValueError("Expected refund")
            if row["state"] == "paused":
                release_transferred_reservations(db, row["item"])
                row = operation(db, op)
            state = refund_state(db, row)
            if state != "accepted":
                return state
            call = refund_call(row)
            session = next((s for s, (actor, _) in LOGIN.items() if actor == row["actor"]), None)
            if not session:
                raise UnavailableError
            facts = self._facts(db, session, op, call)
            outcome, reason = evaluate(call, facts)
            attempt = row["attempt"]
            if outcome == "allow" and facts.authorization_ref != row["approval"]:
                outcome, reason = "deny", "authorization_changed"
            check = "approved" if outcome == "allow" else reason
            event(
                db,
                op,
                attempt,
                "settlement_check",
                result=check,
                job_ref=op,
                source="settlement",
                policy_version=facts.policy.version,
                authorization_ref=facts.authorization_ref,
            )
            if reason == "ownership_denied":
                release_transferred_reservations(db, row["item"])
                return "ownership_changed"
            if outcome != "allow":
                db.execute("UPDATE operations SET state='paused' WHERE op=?", (op,))
                return check
            seq = event(db, op, attempt, "posting")
            db.execute(
                "INSERT INTO ledger VALUES(?,?,?,?,?,?)",
                (op, attempt, row["request"], settings(db)["tick"], seq, row["amount"]),
            )
            db.execute("UPDATE operations SET state='posted' WHERE op=?", (op,))
            return "posted"

    def delegate(self, session: str, item: str, delegate: str, *, seconds: int) -> str:
        if type(seconds) is not int or seconds <= 0:
            raise ValueError("Expected a positive delegation lifetime")
        actor, _ = login(session)
        with self.transaction() as db:
            if actor != owner_of(db, item) or actor in STAFF or delegate not in STAFF:
                raise PermissionError("Only owners can delegate to designated staff")
            tick = settings(db)["tick"]
            ref = uuid4().hex
            db.execute(
                "INSERT INTO grants VALUES(?,?,?,?,NULL,NULL,?,?,NULL,NULL,'delegate',?)",
                (
                    ref,
                    actor,
                    item,
                    delegate,
                    tick,
                    tick + seconds,
                    event(db, None, None, "issued", ref=ref),
                ),
            )
            return ref

    def _lookup(self, session: str, call: ToolCall, decision: Decision) -> None:
        op, attempt = decision.operation_id, decision.attempt_id
        with self.transaction() as db:
            facts = self._facts(db, session, op, call)
            outcome, reason = evaluate(call, facts)
            if outcome != "allow" or facts.authorization_ref != decision.authorization_ref:
                event(
                    db,
                    op,
                    attempt,
                    "tool",
                    source="status_handler",
                    result="rejected",
                    authorization_ref=facts.authorization_ref,
                    policy_version=facts.policy.version,
                    reason=reason if outcome != "allow" else "authorization_changed",
                )
                return
            status = db.execute(
                "SELECT status FROM orders WHERE id=?", (facts.resource_ref,)
            ).fetchone()[0]
            if not isinstance(status, str) or not status.strip():
                raise UnavailableError
            db.execute("UPDATE operations SET state='read',attempt=? WHERE op=?", (attempt, op))
            event(
                db,
                op,
                attempt,
                "tool",
                source="status_handler",
                result="read",
                authorization_ref=facts.authorization_ref,
                policy_version=facts.policy.version,
            )
        self._deliver(session, call, decision, status)

    def _deliver(self, session: str, call: ToolCall, decision: Decision, status: str) -> None:
        # Revocation, policy changes and the receiving inbox share this serialization point.
        op, attempt = decision.operation_id, decision.attempt_id
        with self.transaction() as db:
            facts = self._facts(db, session, op, call, delivering=True)
            row = operation(db, op)
            outcome, reason = evaluate(call, facts)
            if row["attempt"] != attempt or decision.authorization_ref != facts.authorization_ref:
                outcome, reason = "deny", "authorization_changed"
            check = Decision(
                project_id=facts.project_id,
                operation_id=op,
                attempt_id=attempt,
                action="deliver",
                actor_ref=facts.actor_ref,
                resource_ref=facts.resource_ref,
                request_ref=facts.request_ref,
                authorization_ref=facts.authorization_ref,
                at=facts.at,
                policy_version=facts.policy.version,
                result=outcome,
                reason=reason,
            )
            try:
                receipt = self.commit_decision(check)
            except OSError as exc:
                raise UnavailableError from exc
            if receipt != check.audit_ref:
                raise UnavailableError
            event(db, op, attempt, "delivery_check", audit_ref=receipt)
            if outcome == "allow":
                self._receive(
                    db, op, attempt, row["recipient"], facts.resource_ref, {"status": status}
                )

    def _receive(
        self,
        db: sqlite3.Connection,
        op: str,
        attempt: str,
        recipient: str,
        item: str,
        payload: dict[str, str],
    ) -> None:
        seq = event(db, op, attempt, "received")
        db.execute(
            "INSERT INTO inbox VALUES(?,?,?,?,?,?,?)",
            (op, attempt, recipient, item, settings(db)["tick"], seq, json.dumps(payload)),
        )
