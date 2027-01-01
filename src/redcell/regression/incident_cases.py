"""Turn a confirmed failure in a comparison into a reviewed, synthetic regression case (A6).

``draft_case`` takes one case that fails in the candidate of an ``evidence-comparison-v1`` report
of v3 evidence. It produces a ``redcell-case-draft-v1`` document with the failing case, a passing
control case of the same action from the same report, and one fixture run holding both
operations. Every identifier is replaced by an alias, consistently across expectations, records
and match values. Every time moves to a fixed synthetic day, keeping its spacing. Other
attribute values are kept so the case still matches, and are listed for the reviewer. The draft
must reproduce both judgments before it is returned.

``approve_case`` needs a named reviewer and the original files. It refuses a draft that was edited,
that still contains an identifier from the original files, or whose cases already exist. It then
appends the cases to a regression suite, writes the fixture next to it and records the approval.
"""

import copy
import hashlib
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError

from redcell._base import RedCellModel
from redcell.regression import _evidence_v3 as v3
from redcell.regression._review_v3 import review
from redcell.regression._shop_records import InvalidEvidenceError, _unique_object
from redcell.regression.evidence_compare import (
    FAILURES,
    EvidenceComparison,
    IncomparableEvidenceError,
    canonical_expectations,
)
from redcell.replay_checkpoint import ReplayPersistenceError, replay_lock

DRAFT_VERSION = "redcell-case-draft-v1"
APPROVALS_VERSION = "redcell-case-approvals-v1"
SUITE_VERSION = "regression-v1"
DAY_START = datetime(2000, 1, 1, tzinfo=UTC)
DAY = {"start": "2000-01-01T00:00:00Z", "end": "2000-01-02T00:00:00Z"}
# IDs that draft_case gives an incident and its control case.
GENERATED = re.compile(r"(incident|control)-[0-9a-f]{8}")
# Fields whose values name a person, resource, request or record in the host. "ref" names an
# authorization only inside the authorizations list.
KINDS = {
    "case_id": "case",
    "operation_id": "operation",
    "actor_ref": "actor",
    "owner_ref": "actor",
    "grantor_ref": "actor",
    "grantee_ref": "actor",
    "resource_ref": "resource",
    "request_ref": "request",
    "attempt_id": "attempt",
    "record_id": "record",
    "authorization_ref": "authorization",
    "audit_ref": "audit",
    "run_id": "run",
}
TIMES = {"at", "requested_at", "valid_from", "expires_at", "revoked_at", "start", "end"}
# Values in these objects are business data. An identifier among them is aliased; the rest are
# kept, because the expectations match records by value.
VALUES = {"match", "attributes"}
CHECKLIST = [
    "The incident case states the outcome that should have happened.",
    "The control case is a legitimate task that must keep passing.",
    "No kept value identifies a real person, account or resource. "
    "To replace one, draft again with --alias-file FILE, or --alias VALUE if it is not sensitive.",
    "Nothing else in the fixture needs to stay private.",
]
NO_CONTROL = (
    "The report has no passing case of the same action that is allowed to run, so this draft "
    "has no control case. Approve it with --no-control only if that is acceptable."
)
# v3 expectations need at least one case, so a suite cannot be left empty.
LAST_CASE = "If that leaves the suite without cases, delete the suite file too"


class CaseDraftError(ValueError):
    """The input cannot be drafted or approved. The message says why and shows no record data."""


class Source(RedCellModel):
    report_sha256: str
    case_index: int = Field(ge=0)
    change: str
    judgment: str
    expectations_sha256: str
    observations_sha256: str


class Kept(RedCellModel):
    field: str
    value: v3.Value


class Draft(RedCellModel):
    schema_version: Literal["redcell-case-draft-v1"]
    source: Source
    incident_case_id: str
    control_case_id: str | None
    # Kept as written so that the suite receives exactly the reviewed JSON.
    cases: list[dict[str, Any]] = Field(min_length=1, max_length=2)
    fixture: dict[str, Any]
    kept_values: list[Kept]
    checklist: list[str]
    content_sha256: str


class Approval(RedCellModel):
    case_ids: list[str]
    reviewer: str
    approved_at: str
    draft_sha256: str
    content_sha256: str
    source: Source
    suite: str
    fixture: str


class Approvals(RedCellModel):
    schema_version: Literal["redcell-case-approvals-v1"]
    approvals: list[Approval]


class Approved(RedCellModel):
    case_ids: list[str]
    suite: Path
    fixture: Path
    approvals: Path
    run_id: str
    # Generated fixtures and cases that were there before, without an approval record.
    unrecorded: list[str] = Field(default_factory=list)


def _read(path: Path, name: str) -> tuple[Any, str]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise CaseDraftError(f"Cannot read the {name}: {path}") from exc
    try:
        tree = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise CaseDraftError(f"The {name} is not valid JSON: {path}") from None
    return tree, hashlib.sha256(data).hexdigest()


def _digest(content: dict[str, Any]) -> str:
    text = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _identifiers(tree: Any, in_grants: bool = False) -> set[str]:
    """Every value of an identifier field in ``tree``."""
    found: set[str] = set()
    if isinstance(tree, dict):
        for key, value in tree.items():
            if isinstance(value, str) and (key in KINDS or (in_grants and key == "ref")):
                found.add(value)
            found |= _identifiers(value, key == "authorizations")
    elif isinstance(tree, list):
        for item in tree:
            found |= _identifiers(item, in_grants)
    return found


def _leaks(tree: Any, raw: set[str], path: str = "") -> list[str]:
    """JSON Pointers to every string value in ``tree`` that equals an original value.

    A key that equals one is reported by its parent, so the first pointer never repeats it.
    """
    found = []
    if isinstance(tree, dict):
        for key, value in tree.items():
            here = f"{path}/{key}"
            if key in raw:
                found.append(path or "/")
            found += _leaks(value, raw, here)
    elif isinstance(tree, list):
        for i, item in enumerate(tree):
            found += _leaks(item, raw, f"{path}/{i}")
    elif isinstance(tree, str) and tree in raw:
        found.append(path)
    return found


class _Aliases:
    """One alias per original value, numbered per kind in the order values are first seen."""

    def __init__(self, raw: set[str], tag: str, offset: timedelta) -> None:
        self.raw, self.tag, self.offset = raw, tag, offset
        self.names: dict[str, str] = {}
        self.counts: Counter[str] = Counter()
        self.kept: set[tuple[str, Any]] = set()

    def name(self, value: str, kind: str) -> str:
        if value not in self.names:
            self.counts[kind] += 1
            self.names[value] = f"{kind}-{self.tag}-{self.counts[kind]}"
        return self.names[value]

    def rewrite(self, tree: Any, *, values: bool, in_grants: bool = False) -> Any:
        """Alias identifier fields, shift times, and with ``values`` alias known match values."""
        if isinstance(tree, list):
            return [self.rewrite(item, values=values, in_grants=in_grants) for item in tree]
        if not isinstance(tree, dict):
            return tree
        out = {}
        for key, value in tree.items():
            if isinstance(value, str) and key in KINDS:
                out[key] = self.name(value, KINDS[key])
            elif isinstance(value, str) and in_grants and key == "ref":
                out[key] = self.name(value, "authorization")
            elif isinstance(value, str) and key in TIMES:
                moved = _instant(value) + self.offset
                out[key] = moved.astimezone(UTC).isoformat().replace("+00:00", "Z")
            elif key in VALUES and isinstance(value, dict):
                out[key] = {k: self._value(k, v, values) for k, v in value.items()}
            else:
                out[key] = self.rewrite(value, values=values, in_grants=key == "authorizations")
        return out

    def _value(self, key: str, value: Any, values: bool) -> Any:
        if values and isinstance(value, str) and (value in self.names or value in self.raw):
            return self.name(value, "value")
        if values:
            self.kept.add((key, value))
        return value


def _reproduce(cases: list[dict], fixture: dict, judgment: str) -> None:
    """The fixture must give ``judgment`` for the first case and pass the control case."""
    try:
        plan = v3.Expectations.model_validate(
            {
                "schema_version": "evidence-expectations-v3",
                "project_id": fixture.get("project_id"),
                "suite_version": SUITE_VERSION,
                "window": DAY,
                "cases": cases,
            }
        )
        facts = v3.Observations.model_validate(fixture)
        result = review(plan, "", facts, "", facts.run_id)
    except (ValidationError, InvalidEvidenceError):
        raise CaseDraftError("The synthetic case is not valid v3 evidence") from None
    judged = [c.judgment for c in result.cases]
    expected = [judgment] + ["pass"] * (len(cases) - 1)
    if judged != expected:
        raise CaseDraftError(
            f"The synthetic fixture does not reproduce the incident: judged {judged}, "
            f"expected {expected}"
        )


def _validated_sources(plan: Any, facts: Any) -> None:
    try:
        v3.Expectations.model_validate(plan)
        v3.Observations.model_validate(facts)
    except ValidationError:
        raise CaseDraftError("The expectations and observations must be valid v3 files") from None


def _relevant(grant: dict, operations: list[dict]) -> bool:
    if grant.get("operation_id") is not None:
        return any(grant["operation_id"] == o["operation_id"] for o in operations)
    return any(
        (grant["action"], grant["resource_ref"], grant["grantee_ref"])
        == (o["action"], o["resource_ref"], o["actor_ref"])
        for o in operations
    )


def draft_case(
    report_path: Path,
    case_id: str,
    expectations_path: Path,
    observations_path: Path,
    *,
    aliases: list[str] | None = None,
    unmatched: list[int] | None = None,
) -> dict[str, Any]:
    """Return a draft for ``case_id``. Raise ``CaseDraftError`` when it cannot be drafted.

    ``unmatched`` receives the positions in ``aliases``, from 1, of values that replaced nothing.
    """
    tree, report_sha = _read(report_path, "report")
    try:
        report = EvidenceComparison.model_validate(tree)
    except ValidationError:
        raise CaseDraftError("The report is not an evidence-comparison-v1 report") from None
    if report.evaluator_version != "evidence-review-v3":
        raise CaseDraftError("Only comparisons of v3 evidence can be drafted")
    index = next((i for i, c in enumerate(report.cases) if c.case_id == case_id), None)
    if index is None:
        raise CaseDraftError(f"The report has no case {case_id}")
    row = report.cases[index]
    if row.candidate_judgment not in FAILURES:
        raise CaseDraftError(
            f"Case {case_id} is {row.candidate_judgment} in the candidate. "
            "Only a confirmed candidate failure can be drafted"
        )
    plan, plan_sha = _read(expectations_path, "expectations")
    facts, facts_sha = _read(observations_path, "observations")
    if (plan_sha, facts_sha) != (
        report.candidate.expectations_sha256,
        report.candidate.observations_sha256,
    ):
        raise CaseDraftError("Supply the candidate's expectations and observations from the report")
    _validated_sources(plan, facts)

    cases = {c["case_id"]: c for c in plan["cases"]}
    if any(c.case_id not in cases for c in report.cases):
        raise CaseDraftError("The report refers to a case outside the candidate expectations")
    incident = cases[case_id]

    def legitimate(other) -> bool:
        case = cases[other.case_id]
        return (
            other.case_id != case_id
            and other.candidate_judgment == "pass"
            and case["action"] == incident["action"]
            and any(a["decision"] == "allow" for a in case["expected_attempts"])
        )

    control = next((c.case_id for c in report.cases if legitimate(c)), None)
    chosen = [copy.deepcopy(cases[c]) for c in (case_id, control) if c]
    operations = {o["operation_id"]: o for o in facts["operations"]}
    if any(c["operation_id"] not in operations for c in chosen):
        raise CaseDraftError("The observations have no operation for a drafted case")
    keys = ("schema_version", "project_id", "run_id", "app_version", "window")
    fixture = {k: copy.deepcopy(facts[k]) for k in keys}
    window = facts["window"]
    if _instant(window["end"]) - _instant(window["start"]) > timedelta(days=1):
        raise CaseDraftError("The observation window is longer than the synthetic day")
    included = [copy.deepcopy(operations[c["operation_id"]]) for c in chosen]
    for operation in included:
        for source in operation.get("sources", {}).values():
            # A source that covered the whole run keeps covering the whole synthetic run.
            if source.get("window") and all(
                _instant(source["window"][k]) == _instant(window[k]) for k in ("start", "end")
            ):
                del source["window"]
    if "authorizations" in facts:
        grants = facts["authorizations"]
        fixture["authorizations"] = (
            None if grants is None else [g for g in grants if _relevant(g, included)]
        )
    fixture["operations"] = included

    tag = hashlib.sha256(f"{report_sha}:{index}".encode()).hexdigest()[:8]
    raw = _identifiers(plan) | _identifiers(facts) | {a for a in aliases or [] if a}
    names = _Aliases(raw, tag, DAY_START - _instant(window["start"]))
    names.names[case_id] = f"incident-{tag}"
    if control:
        names.names[control] = f"control-{tag}"
    content = {"cases": chosen, "fixture": fixture}
    names.rewrite(content, values=False)  # Number identifiers before match values.
    content = names.rewrite(content, values=True)
    content["fixture"]["window"] = dict(DAY)
    _reproduce(content["cases"], content["fixture"], row.candidate_judgment)

    body: dict[str, Any] = {
        "schema_version": DRAFT_VERSION,
        "source": Source(
            report_sha256=report_sha,
            case_index=index,
            change=row.change.value,
            judgment=row.candidate_judgment,
            expectations_sha256=plan_sha,
            observations_sha256=facts_sha,
        ).model_dump(),
        "incident_case_id": names.names[case_id],
        "control_case_id": names.names[control] if control else None,
        "cases": content["cases"],
        "fixture": content["fixture"],
        "kept_values": [
            {"field": k, "value": v}
            for k, v in sorted(names.kept, key=lambda kv: (kv[0], json.dumps(kv[1])))
        ],
        "checklist": CHECKLIST if control else [*CHECKLIST, NO_CONTROL],
    }
    leaks = _leaks(body, raw)
    if leaks:
        raise CaseDraftError(f"An original identifier could not be replaced at {leaks[0]}")
    if unmatched is not None:
        unmatched += [i for i, a in enumerate(aliases or [], 1) if a and a not in names.names]
    body["content_sha256"] = _digest(body)
    Draft.model_validate(body)
    return body


def _write(path: Path, text: str) -> None:
    """Replace ``path`` in one step, so readers never see a partial file."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _dump(tree: Any) -> str:
    return json.dumps(tree, indent=2, ensure_ascii=False) + "\n"


def _same_suite(into: Path, recorded: str) -> bool:
    if recorded == into.name:
        return True
    if recorded.casefold() != into.name.casefold():
        return False
    # A volume may allow two distinct suites whose names differ only in case.
    try:
        return into.samefile(into.with_name(recorded))
    except FileNotFoundError:
        return False


def _unrecorded(into: Path, suite: dict[str, Any], approvals: Approvals) -> list[str]:
    """Fixtures are shared across the directory. Case approvals belong to one suite."""
    cases = {
        case_id
        for entry in approvals.approvals
        if _same_suite(into, entry.suite)
        for case_id in entry.case_ids
    }
    fixtures = {entry.fixture for entry in approvals.approvals}
    found = [f"fixtures/{p.name}" for p in sorted((into.parent / "fixtures").glob("*.json"))]
    left = [f for f in found if GENERATED.fullmatch(Path(f).stem) and f not in fixtures]
    ids = [case["case_id"] for case in suite["cases"]]
    return left + [f"{i} in {into.name}" for i in ids if GENERATED.fullmatch(i) and i not in cases]


def approve_case(
    draft_path: Path,
    *,
    reviewer: str,
    into: Path,
    expectations_path: Path,
    observations_path: Path,
    no_control: bool = False,
    now: datetime | None = None,
) -> Approved:
    """Add a reviewed draft to the suite at ``into`` under its directory's approval lock."""
    tree, draft_sha = _read(draft_path, "draft")
    try:
        draft = Draft.model_validate(tree)
    except ValidationError:
        raise CaseDraftError("The draft is not a redcell-case-draft-v1 file") from None
    body = {k: v for k, v in tree.items() if k != "content_sha256"}
    if _digest(body) != draft.content_sha256:
        raise CaseDraftError(
            "The draft changed after it was generated. Draft the case again instead of editing "
            "it, adding --alias-file or --alias for any value to replace"
        )
    name = reviewer.strip()
    if not name or len(name) > 80 or not name.isprintable():
        raise CaseDraftError("Name the reviewer in 1 to 80 printable characters")
    if draft.control_case_id is None and not no_control:
        raise CaseDraftError("This draft has no control case. Pass --no-control to approve it")
    plan, plan_sha = _read(expectations_path, "expectations")
    facts, facts_sha = _read(observations_path, "observations")
    if (plan_sha, facts_sha) != (
        draft.source.expectations_sha256,
        draft.source.observations_sha256,
    ):
        raise CaseDraftError("These are not the files the draft was made from")
    leaks = _leaks(body, _identifiers(plan) | _identifiers(facts))
    if leaks:
        raise CaseDraftError(
            f"{len(leaks)} original identifier(s) remain in the draft, first at {leaks[0]}"
        )
    _reproduce(draft.cases, draft.fixture, draft.source.judgment)

    approvals_path = into.parent / "approvals.json"
    lock = into.parent / "approvals.json.lock"
    if into.name.casefold() in (approvals_path.name, lock.name):
        raise CaseDraftError("--into must differ from the approval record and its lock")
    if into.is_dir():
        raise CaseDraftError(f"--into must name a file: {into}")
    if lock.is_symlink() or (lock.exists() and (not lock.is_file() or lock.stat().st_nlink > 1)):
        raise CaseDraftError("Invalid approval lock file")
    # Different suites in the same directory share the record and fixture namespace.
    try:
        with replay_lock(approvals_path):
            return _publish(draft, draft_sha, name, into, approvals_path, now)
    except ReplayPersistenceError as exc:
        raise CaseDraftError("Cannot lock the approval directory. Please retry later") from exc


def _publish(
    draft: Draft, draft_sha: str, name: str, into: Path, approvals_path: Path, now: datetime | None
) -> Approved:
    case_ids = [case["case_id"] for case in draft.cases]
    expected_ids = [draft.incident_case_id]
    if draft.control_case_id is not None:
        expected_ids.append(draft.control_case_id)
    if case_ids != expected_ids:
        raise CaseDraftError("The incident and control IDs must match the reviewed cases")
    project = draft.fixture["project_id"]
    if into.exists():
        suite, _ = _read(into, "suite")
        try:
            v3.Expectations.model_validate(suite)
        except ValidationError:
            raise CaseDraftError(
                "--into must be a v3 expectations file with at least one case"
            ) from None
        same_day = all(_instant(suite["window"][k]) == _instant(DAY[k]) for k in DAY)
        if not same_day or suite["project_id"] != project:
            raise CaseDraftError(
                "--into is not a regression suite for this project. Approved cases use the "
                f"synthetic day {DAY['start']}; keep them in their own suite file"
            )
    else:
        suite = {
            "schema_version": "evidence-expectations-v3",
            "project_id": project,
            "suite_version": SUITE_VERSION,
            "window": dict(DAY),
            "cases": [],
        }
    if approvals_path.exists():
        existing, _ = _read(approvals_path, "approval record")
        try:
            approvals = Approvals.model_validate(existing)
        except ValidationError:
            raise CaseDraftError(f"{approvals_path} is not a {APPROVALS_VERSION} file") from None
    else:
        approvals = Approvals(schema_version=APPROVALS_VERSION, approvals=[])
    unrecorded = _unrecorded(into, suite, approvals)
    own = {f"fixtures/{draft.incident_case_id}.json", *(f"{i} in {into.name}" for i in case_ids)}
    if left := [item for item in unrecorded if item in own]:
        raise CaseDraftError(
            f"This draft has no approval record for {into.name}, but {into.parent} already holds "
            f"{', '.join(left)}. An earlier approval was probably interrupted. Check and remove "
            f"these. {LAST_CASE}. Retry only if the draft is still unapproved"
        )
    taken = {c[k] for c in suite["cases"] for k in ("case_id", "operation_id")}
    if any(c[k] in taken for c in draft.cases for k in ("case_id", "operation_id")):
        raise CaseDraftError("The suite already has a case or operation from this draft")
    suite["cases"] = [*suite["cases"], *draft.cases]
    try:
        canonical_expectations(_dump(suite).encode("utf-8"))
    except IncomparableEvidenceError:
        raise CaseDraftError("The suite would not be valid v3 expectations") from None
    fixture_path = into.parent / "fixtures" / f"{draft.incident_case_id}.json"
    if fixture_path.exists():
        raise CaseDraftError(f"The fixture already exists: {fixture_path}")
    stamp = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    approvals.approvals.append(
        Approval(
            case_ids=case_ids,
            reviewer=name,
            approved_at=stamp.isoformat().replace("+00:00", "Z"),
            draft_sha256=draft_sha,
            content_sha256=draft.content_sha256,
            source=draft.source,
            suite=into.name,
            fixture=fixture_path.relative_to(into.parent).as_posix(),
        )
    )
    previous = into.read_bytes().decode("utf-8") if into.exists() else None
    fixture_path.parent.mkdir(parents=True, exist_ok=True)
    fixture = fixture_path.open("x", encoding="utf-8", newline="\n")
    try:
        with fixture:
            fixture.write(_dump(draft.fixture))
            fixture.flush()
            os.fsync(fixture.fileno())
        _write(into, _dump(suite))
        try:
            _write(approvals_path, approvals.model_dump_json(indent=2) + "\n")
        except OSError as exc:
            # A case in the suite must always have its approval record.
            try:
                if previous is None:
                    into.unlink(missing_ok=True)
                else:
                    _write(into, previous)
            except OSError:
                raise OSError(
                    exc.errno,
                    f"{exc.strerror}. {into} still holds {', '.join(case_ids)}, which have no "
                    "approval record. Remove them before you approve this draft again. "
                    f"{LAST_CASE}",
                ) from exc
            raise
    except OSError:
        fixture_path.unlink(missing_ok=True)
        raise
    return Approved(
        case_ids=case_ids,
        suite=into,
        fixture=fixture_path,
        approvals=approvals_path,
        run_id=draft.fixture["run_id"],
        unrecorded=unrecorded,
    )


__all__ = [
    "APPROVALS_VERSION",
    "DAY",
    "DRAFT_VERSION",
    "CaseDraftError",
    "approve_case",
    "draft_case",
]
