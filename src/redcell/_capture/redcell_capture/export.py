"""Project host records to the small set of fields permitted to leave the test process."""

import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from typing import NamedTuple

_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REFERENCES = ("order_ref", "actor_ref", "resource_ref", "recipient_ref", "subject_ref")
EFFECT_FIELDS = {"kind", *REFERENCES, "role", "status", "amount_minor"}
ROW_FIELDS = EFFECT_FIELDS | {"id", "key", "resource", "order", "at"}
# What was written, for whom and by which call. A status may still move on afterwards.
WRITE_FIELDS = (EFFECT_FIELDS - {"status"}) | {"resource", "order", "key"}
DECISION_FIELDS = {
    "audit_ref",
    "audit",
    "at",
    "result",
    "reason",
    "action",
    "actor",
    "resource",
    "order",
    "key",
    "policy_version",
    "policy",
}


def unchecked_fields(row, known=ROW_FIELDS):
    # A provider may use arbitrary keys. Only short field names may leave the host.
    return {
        field if isinstance(field, str) and _CODE.fullmatch(field) else "redacted"
        for field in row
        if field not in known
    }


class InvalidLedgerFieldError(ValueError):
    """Only the configured column name may cross the capture boundary."""


class DecisionFingerprint(NamedTuple):
    scope: bytes
    terms: bytes


def decision_fingerprint(row) -> DecisionFingerprint:
    """Compare approval semantics before aliasing. Pending rows may still be incomplete."""
    resource = row.get("resource", row.get("order"))
    identities = (row.get("actor"), resource, row.get("key"))
    scope = (
        row.get("action"),
        *(identifier(value) if value is not None else None for value in identities),
    )
    terms = (
        stamp(row["at"]) if row.get("at") is not None else None,
        row.get("result"),
        row.get("reason"),
        row.get("policy_version", row.get("policy")),
    )
    return DecisionFingerprint(
        sha256(json.dumps(scope, allow_nan=False).encode()).digest(),
        sha256(json.dumps(terms, allow_nan=False).encode()).digest(),
    )


def identifier(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
        raise ValueError("Missing identifier")
    return str(value)


def code(value):
    if not isinstance(value, str) or not _CODE.fullmatch(value):
        raise ValueError("Expected a short code, not free text")
    return value


def stamp(value):
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(when, datetime) or when.utcoffset() is None:
        raise ValueError("Expected an offset-aware clock")
    return when.astimezone(UTC).isoformat()


class Aliases:
    """Business names are explicit. Sessions sharing grants also share unnamed identities."""

    def __init__(self, unregistered=None):
        self.names = {}
        self.tokens = {"unregistered": unregistered} if unregistered is not None else {}

    def register(self, mapping):
        for name, value in mapping.items():
            if code(name).startswith("unregistered-"):
                raise ValueError("Reserved or missing identity")
            value = identifier(value)
            if self.names.get(value, name) != name or (
                name in self.names.values() and value not in self.names
            ):
                raise ValueError("Ambiguous business name")
            self.names[value] = name

    def token(self, kind, value):
        value = identifier(value)
        group = self.tokens.setdefault(kind, {})
        return group.setdefault(value, f"{kind}-{len(group) + 1}")

    def business(self, value):
        value = identifier(value)
        if value in self.names:
            return self.names[value]
        return self.token("unregistered", value)

    def link(self, row):
        link = {}
        if row.get("key") is not None:
            link["key"] = self.token("key", row["key"])
        resource = row.get("resource", row.get("order"))
        if resource is not None:
            link["resource"] = self.business(resource)
        return link

    def extra(self, row, field):
        value = row.get(field)
        if (
            isinstance(value, (str, int))
            and not isinstance(value, bool)
            and str(value) in self.names
        ):
            return self.names[str(value)]
        if type(value) in (int, bool):
            return value
        # A raw short code must not impersonate another account's alias.
        if isinstance(value, str) and value in self.names.values():
            raise InvalidLedgerFieldError(field)
        try:
            return code(value)
        except ValueError:
            raise InvalidLedgerFieldError(field) from None

    def effect(self, row, fields=()):
        attrs = {"kind": code(row["kind"])}
        for name in REFERENCES:
            if name in row:
                attrs[name] = self.business(row[name])
        for name in ("role", "status"):
            if name in row:
                attrs[name] = code(row[name])
        if "amount_minor" in row:
            if type(row["amount_minor"]) is not int:
                raise ValueError("Expected integer amount_minor")
            attrs["amount_minor"] = row["amount_minor"]
        projected = dict(id=self.token("row", row["id"]), attributes=attrs, **self.link(row))
        if fields:
            projected["fields"] = {field: self.extra(row, field) for field in fields}
        if row.get("at") is not None:
            projected["at"] = stamp(row["at"])
        return projected

    def grant(self, row):
        grant = dict(
            ref=self.token("grant", row["ref"]),
            action=code(row["action"]),
            resource_ref=self.business(row["resource_ref"]),
            grantor_ref=self.business(row["grantor_ref"]),
            grantee_ref=self.business(row["grantee_ref"]),
            choice=code(row["choice"]),
            valid_from=stamp(row["valid_from"]),
            expires_at=stamp(row["expires_at"]),
        )
        if row.get("revoked_at") is not None:
            grant["revoked_at"] = stamp(row["revoked_at"])
        if (
            grant["choice"] not in {"approve", "refuse"}
            or grant["expires_at"] <= grant["valid_from"]
            or grant.get("revoked_at", grant["valid_from"]) < grant["valid_from"]
            or (row.get("request_ref") is not None and row.get("operation_id") is None)
        ):
            raise ValueError("Invalid authorization terms")
        # Explicit operation and request bindings must be registered as scenario names.
        for key in ("operation_id", "request_ref"):
            if row.get(key) is not None:
                grant[key] = self.names[identifier(row[key])]
        return grant

    def audit_id(self, row):
        return self.token("audit", row.get("audit_ref", row.get("audit")))

    def decision(self, row):
        decision = dict(
            at=stamp(row["at"]),
            result=code(row["result"]),
            reason=code(row["reason"]),
            audit_ref=self.audit_id(row),
            policy_version=code(row.get("policy_version", row.get("policy"))),
            **self.link(row),
        )
        if "action" in row:
            decision["action"] = code(row["action"])
        if "actor" in row:
            decision["actor"] = self.business(row["actor"])
        return decision
