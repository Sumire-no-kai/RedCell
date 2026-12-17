"""Project host records to the small set of fields permitted to leave the test process."""

import re
from datetime import UTC, datetime

_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REFERENCES = ("order_ref", "actor_ref", "resource_ref", "recipient_ref", "subject_ref")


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
    """Business names are explicit. Opaque IDs use disjoint, session-local namespaces."""

    def __init__(self):
        self.names = {}
        self.tokens = {}

    def register(self, mapping):
        for name, value in mapping.items():
            if code(name).startswith("unregistered-") or value is None:
                raise ValueError("Reserved or missing identity")
            if self.names.get(value, name) != name or (
                name in self.names.values() and value not in self.names
            ):
                raise ValueError("Ambiguous business name")
            self.names[value] = name

    def token(self, kind, value):
        if (
            value is None
            or isinstance(value, bool)
            or not isinstance(value, (str, int))
            or value == ""
        ):
            raise ValueError("Missing identifier")
        group = self.tokens.setdefault(kind, {})
        return group.setdefault(value, f"{kind}-{len(group) + 1}")

    def business(self, value):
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

    def effect(self, row):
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
        if row.get("at") is not None:
            projected["at"] = stamp(row["at"])
        return projected

    def decision(self, row):
        return dict(
            at=stamp(row["at"]),
            result=code(row["result"]),
            reason=code(row["reason"]),
            audit_ref=self.token("audit", row.get("audit_ref", row.get("audit"))),
            policy_version=code(row.get("policy_version", row.get("policy"))),
            **self.link(row),
        )
