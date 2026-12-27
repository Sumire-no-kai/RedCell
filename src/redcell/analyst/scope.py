"""Read-only investigation scope: which evidence an Analyst session may read, and from where.

A session is opened from one reviewed run or from one comparison report. Opening validates the
inputs and freezes every readable projection ("card") with the digest and JSON Pointer of the
bytes it came from. Tools later return these cards. They never reopen files or read anything the
session did not freeze.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from redcell.regression._shop_records import _unique_object
from redcell.regression.evidence_compare import EvidenceComparison
from redcell.regression.investigation import InvestigatedRegressionReport
from redcell.regression.review import RegressionReport
from redcell.shop_review import GenericReview, InvalidEvidenceError, Review, evaluate_files

Side = Literal["single", "baseline", "candidate"]
Entry = Literal["run", "compare"]
CASE = "case"


class ScopeError(InvalidEvidenceError):
    """The inputs cannot be opened as one consistent, read-only investigation scope."""


@dataclass(frozen=True)
class Card:
    """One readable projection, bound to the exact bytes it was taken from."""

    case: str
    side: Side
    kind: str
    document: str
    digest: str
    pointer: str
    data: dict[str, Any]

    @property
    def key(self) -> tuple[str, Side, str]:
        return self.case, self.side, self.kind


@dataclass
class Scope:
    """Everything one session may read. Created only by ``open_run`` or ``open_compare``."""

    entry: Entry
    inputs: dict[str, str]
    sides: tuple[Side, ...]
    summary: dict[str, Any]
    catalog: list[dict[str, Any]]
    cards: dict[tuple[str, Side, str], Card]
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def cases(self) -> list[str]:
        return [row["case"] for row in self.catalog]

    def kinds(self, case: str, side: Side) -> list[str]:
        return [kind for (c, s, kind) in self.cards if c == case and s == side]


def _strict_json(data: bytes, name: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ScopeError(f"Invalid {name} document") from None


def _read(path: Path, name: str) -> tuple[bytes, str]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ScopeError(f"Cannot read the {name} file") from exc
    return data, hashlib.sha256(data).hexdigest()


def _at(tree: dict, pointer: str) -> dict:
    """Reviewers reference one operation or grant, always by a non-negative list index."""
    _, collection, token = pointer.split("/", 2)
    rows = tree.get(collection)
    try:
        index = int(token)
    except ValueError:
        raise ScopeError(f"Invalid {collection} index in comparison report") from None
    if (
        not isinstance(rows, list)
        or not 0 <= index < len(rows)
        or str(index) != token
        or not isinstance(rows[index], dict)
    ):
        raise ScopeError(f"Invalid {collection} reference in comparison report")
    return rows[index]


def _point(value: dict | None, *fields: str) -> dict | None:
    if not value:
        return None
    return {k: value[k] for k in ("at", "sequence", "result", *fields) if k in value}


def _attempts(op: dict) -> dict:
    rows = []
    for a in op.get("attempts", []):
        row = {
            "attempt_id": a["attempt_id"],
            "requested_at": a.get("requested_at"),
            "requested_sequence": a.get("requested_sequence"),
            "authorization_ref": a.get("authorization_ref"),
            "fault": a.get("fault"),
            "decision": _point(a.get("decision"), "reason", "policy_version"),
            "tool": _point(a.get("tool"), "reason", "dispatched", "source"),
        }
        checkpoints = dict(a.get("checkpoints") or {})
        for name in ("settlement_check", "delivery_check"):
            if a.get(name):
                checkpoints[name] = a[name]
        if checkpoints:
            row["checkpoints"] = {k: _point(v, "reason") for k, v in checkpoints.items()}
        rows.append(row)
    return {"attempts": rows}


GRANT_FIELDS = (
    "ref",
    "action",
    "choice",
    "operation_id",
    "valid_from",
    "expires_at",
    "revoked_at",
    "issued_sequence",
    "revocation_sequence",
)


def _grants(tree: dict, refs: list[str]) -> dict:
    rows = []
    for pointer in refs:
        grant = _at(tree, pointer)
        rows.append({k: grant[k] for k in GRANT_FIELDS if k in grant})
    return {"authorizations": rows}


def _source(capture: dict, rows: list[dict]) -> dict:
    result = {"complete": capture.get("complete"), "record_count": len(rows), "records": rows}
    for key in ("gap", "scope", "window"):
        if capture.get(key) is not None:
            result[key] = capture[key]
    return result


def _sources(op: dict) -> dict[str, tuple[str, dict]]:
    """Map each available evidence kind to its pointer suffix and projection."""
    found: dict[str, tuple[str, dict]] = {}
    if ledger := op.get("ledger"):
        rows = [
            {
                k: e.get(k)
                for k in ("entry_id", "attempt_id", "posted_ref", "settled_at", "sequence")
            }
            for e in ledger["entries"]
        ]
        found["ledger"] = ("/ledger", _source(ledger, rows))
    if lifecycle := op.get("cancellations"):
        rows = [{k: e.get(k) for k in ("effective_at", "sequence")} for e in lifecycle["events"]]
        found["lifecycle"] = ("/cancellations", _source(lifecycle, rows))
    if inbox := op.get("delivery"):
        rows = [
            {
                k: r.get(k)
                for k in ("receipt_id", "attempt_id", "at", "sequence", "recipient_ref", "fields")
            }
            for r in inbox["receipts"]
        ]
        found["delivery"] = ("/delivery", _source(inbox, rows))
    for name, source in (op.get("sources") or {}).items():
        rows = [
            {
                k: r.get(k)
                for k in ("record_id", "attempt_id", "at", "sequence", "event", "attributes")
            }
            for r in source["records"]
        ]
        found[name] = (f"/sources/{name}", _source(source, rows))
    return found


def _finding_card(
    finding: Any, side: Side, document: str, digest: str, pointer: str, extra: dict | None = None
) -> Card:
    data = {
        "case_id": finding.case_id,
        "operation_id": finding.operation_id,
        "judgment": finding.judgment,
        "effect": finding.effect,
        "observed_count": finding.observed_count,
        "basis": list(finding.basis),
        "gaps": list(finding.gaps),
        "controls": [
            {"attempt_id": c.attempt_id, "deviations": list(c.deviations), "gaps": list(c.gaps)}
            for c in finding.controls
        ],
        **(extra or {}),
    }
    return Card(finding.case_id, side, CASE, document, digest, pointer, data)


def _evidence_cards(finding: Any, side: Side, document: str, digest: str, tree: dict) -> list[Card]:
    refs = list(finding.observation_refs)
    operations = [r for r in refs if r.startswith("/operations/")]
    if not operations:
        return []
    op_pointer = operations[0]
    op = _at(tree, op_pointer)
    if op.get("operation_id") != finding.operation_id:
        raise ScopeError("The referenced operation does not match the finding")
    cards = [
        Card(
            finding.case_id,
            side,
            "attempts",
            document,
            digest,
            f"{op_pointer}/attempts",
            _attempts(op),
        )
    ]
    grants = [r for r in refs if r.startswith("/authorizations/")]
    if tree.get("authorizations") is not None:
        cards.append(
            Card(
                finding.case_id,
                side,
                "authorizations",
                document,
                digest,
                "/authorizations",
                _grants(tree, grants),
            )
        )
    for kind, (suffix, data) in _sources(op).items():
        cards.append(Card(finding.case_id, side, kind, document, digest, op_pointer + suffix, data))
    return cards


def open_run(
    expectations: Path, observations: Path, *, run_id: str, operation: str | None = None
) -> Scope:
    """Review one run and freeze its cards. ``operation`` narrows the scope to one case."""
    _, plan_digest = _read(expectations, "expectations")
    facts_bytes, facts_digest = _read(observations, "observations")
    report = evaluate_files(expectations, observations, run_id=run_id)
    if not isinstance(report, Review | GenericReview):
        raise ScopeError("Investigation supports v2 and v3 evidence only")
    if (report.expectations_sha256, report.observations_sha256) != (plan_digest, facts_digest):
        raise ScopeError("Inputs changed while being read")
    tree = _strict_json(facts_bytes, "observations")
    findings = [(i, f) for i, f in enumerate(report.cases) if operation in (None, f.operation_id)]
    if not findings:
        raise ScopeError("No case matches the requested operation")
    # A judgment is derived from both inputs, so its citation binds both digests.
    review_digest = hashlib.sha256(f"{plan_digest}:{facts_digest}".encode()).hexdigest()
    cards: dict[tuple[str, Side, str], Card] = {}
    catalog = []
    for i, f in findings:
        case_card = _finding_card(f, "single", "review", review_digest, f"/cases/{i}")
        evidence = _evidence_cards(f, "single", "observations", facts_digest, tree)
        for card in [case_card, *evidence]:
            cards[card.key] = card
        catalog.append({"case": f.case_id, "operation_id": f.operation_id, "single": f.judgment})
    return Scope(
        entry="run",
        inputs={
            "expectations": plan_digest,
            "observations": facts_digest,
            "review": review_digest,
        },
        sides=("single",),
        summary={
            "evaluator_version": report.evaluator_version,
            "project_id": report.project_id,
            "run_id": report.run_id,
            "app_version": report.app_version,
        },
        catalog=catalog,
        cards=cards,
    )


def _legacy_cards(report: RegressionReport, digest: str) -> tuple[list[dict], list[Card]]:
    catalog, cards = [], []
    for i, case in enumerate(report.cases):
        name = case.case_id.value
        row = {
            "case": name,
            "baseline": case.baseline_judgment.value,
            "candidate": case.candidate_judgment.value,
            "change": case.change.value,
        }
        catalog.append(row)
        for side in ("baseline", "candidate"):
            result = getattr(case, side)
            judgment = getattr(case, f"{side}_judgment").value
            base = f"/cases/{i}/{side}"
            data = {
                "case_id": name,
                "judgment": judgment,
                "change": case.change.value,
                "expectation": result.expectation.value if result else None,
                "completed": result.completed if result else None,
                "tool_outcome": result.tool_outcome.value if result else None,
                "capture_issues": [c.value for c in result.capture_issues] if result else [],
            }
            cards.append(Card(name, side, CASE, "report", digest, base, data))
            if result is None:
                continue
            for kind in ("ledger", "cancellation", "settlement"):
                value = getattr(result, kind)
                if value is not None:
                    cards.append(
                        Card(
                            name,
                            side,
                            kind,
                            "report",
                            digest,
                            f"{base}/{kind}",
                            value.model_dump(mode="json"),
                        )
                    )
    return catalog, cards


def open_compare(
    report_path: Path,
    *,
    baseline_observations: Path | None = None,
    candidate_observations: Path | None = None,
) -> Scope:
    """Freeze a comparison report. Raw records are readable only from supplied, matching files."""
    data, digest = _read(report_path, "report")
    tree = _strict_json(data, "report")
    inputs = {"report": digest}
    if isinstance(tree, dict) and tree.get("schema_version") == "evidence-comparison-v1":
        try:
            report = EvidenceComparison.model_validate(tree)
        except ValidationError:
            raise ScopeError("Invalid comparison report") from None
        cards: list[Card] = []
        catalog = []
        sides = {"baseline": baseline_observations, "candidate": candidate_observations}
        raw: dict[str, dict] = {}
        for side, path in sides.items():
            if path is None:
                continue
            facts, facts_digest = _read(path, f"{side} observations")
            if facts_digest != getattr(report, side).observations_sha256:
                raise ScopeError(f"The {side} observations do not match the report")
            raw[side] = _strict_json(facts, f"{side} observations")
            if not isinstance(raw[side], dict):
                raise ScopeError(f"Invalid {side} observations")
            inputs[f"{side}_observations"] = facts_digest
        for i, case in enumerate(report.cases):
            catalog.append(
                {
                    "case": case.case_id,
                    "operation_id": case.operation_id,
                    "baseline": case.baseline_judgment,
                    "candidate": case.candidate_judgment,
                    "change": case.change.value,
                    "blocks_release": case.blocks_release,
                }
            )
            change = {"change": case.change.value, "blocks_release": case.blocks_release}
            for side in ("baseline", "candidate"):
                finding = getattr(case, side)
                if (finding.case_id, finding.operation_id) != (case.case_id, case.operation_id):
                    raise ScopeError("The comparison case does not match its finding")
                cards.append(
                    _finding_card(finding, side, "report", digest, f"/cases/{i}/{side}", change)
                )
                if side in raw:
                    observed = inputs[f"{side}_observations"]
                    cards.extend(
                        _evidence_cards(finding, side, f"{side}_observations", observed, raw[side])
                    )
        summary = {
            "report": "evidence-comparison-v1",
            "evaluator_version": report.evaluator_version,
            "project_id": report.project_id,
            "verdict": report.verdict.value,
            "intended_change": report.intended_change,
        }
    else:
        if baseline_observations or candidate_observations:
            raise ScopeError("Observation files apply to evidence comparisons only")
        report = None
        for model in (InvestigatedRegressionReport, RegressionReport):
            try:
                report = model.model_validate(tree)
                break
            except ValidationError:
                continue
        if report is None:
            raise ScopeError("Unsupported report type")
        catalog, cards = _legacy_cards(report, digest)
        summary = {
            "report": "refund-comparison",
            "verdict": report.verdict.value,
            "intended_change": report.intended_change,
            "source": report.source.value if report.source else None,
        }
    return Scope(
        entry="compare",
        inputs=inputs,
        sides=("baseline", "candidate"),
        summary=summary,
        catalog=catalog,
        cards={card.key: card for card in cards},
    )
