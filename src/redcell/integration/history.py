"""Read committed local results. No application loading, retry, or implicit baseline."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from redcell.integration.align import ALIGNMENT_VERSION
from redcell.integration.artifacts import Manifest, _name, bounded, decode, verify
from redcell.integration.project import Settings, input_path
from redcell.integration.status import effects_comparison_code
from redcell.regression._review_v3 import REVIEW_RULES_VERSION
from redcell.regression._shop_records import InvalidEvidenceError
from redcell.shop_review import GenericReview, evaluate_files

if TYPE_CHECKING:
    from redcell.regression.evidence_compare import EvidenceComparison


@dataclass(frozen=True)
class Baseline:
    path: Path
    manifest: Manifest
    change: str


def baseline_for(
    root: Path, settings: Settings, path: Path | None, change: str | None
) -> Baseline | None:
    if path is None and change is None:
        return None
    if (
        path is None
        or not change
        or not change.strip()
        or not change.isprintable()
        or len(change) > 240
    ):
        raise InvalidEvidenceError("Use --baseline <manifest> with --change <1–240 characters>")
    if path.is_absolute():
        if not path.is_relative_to(root):
            raise InvalidEvidenceError("Baseline path outside project")
        path = path.relative_to(root)
    try:
        path = input_path(root, path.as_posix())
    except InvalidEvidenceError as exc:
        # The shared messages speak of configured inputs, and this path is an option.
        raise InvalidEvidenceError(
            "--baseline must name an existing manifest file in this project, such as "
            ".redcell/runs/<run ID>/manifest.json, and no part of the path may be a link"
        ) from exc
    m = verify(path)
    if m.project_id != settings.project_id or set(m.suites) != {s.name for s in settings.suites}:
        raise InvalidEvidenceError("Baseline project or suites differ from .redcell/config.toml")
    if m.mode != settings.mode:
        raise InvalidEvidenceError("Baseline mode differs from .redcell/config.toml")
    if "alignment_version" not in m.model_fields_set or m.alignment_version != ALIGNMENT_VERSION:
        raise InvalidEvidenceError(
            "Incomparable baseline: missing or incompatible alignment version. Recapture it."
        )
    for suite in settings.suites:
        info = m.suites[suite.name]
        if info.check != suite.check:
            raise InvalidEvidenceError("Baseline check setting differs from .redcell/config.toml")
        if info.scope_sha256 != settings.select(suite).scope_digest():
            raise InvalidEvidenceError(
                "Baseline binding or capture scope changed. Recapture baseline."
            )
        if info.execution_status not in (None, "passed", "failed", "imported"):
            raise InvalidEvidenceError("Incomplete baseline execution. Recapture it.")
        folder = path.parent / suite.name
        review = evaluate_files(
            folder / "expectations.json", folder / "observations.json", run_id=info.run_id
        )
        saved = decode(bounded(folder / "review.json"), GenericReview)
        if (
            not isinstance(review, GenericReview)
            or review.project_id != m.project_id
            or review.app_version != info.app_version
            or review.suite_version != saved.suite_version
        ):
            raise InvalidEvidenceError("Baseline identity mismatch")
        if review != saved:
            rules = m.review_rules_version
            raise InvalidEvidenceError(
                f"Saved review of {suite.name} differs from this build's result "
                f"({_changed_cases(saved, review)}). Review rules version: saved "
                f"{'unknown' if rules is None else rules}, this build {REVIEW_RULES_VERSION}. "
                "The review rules changed, or the saved files were edited together. "
                "Keep the saved run and review both versions with one build."
            )
    return Baseline(path, m, change)


def _changed_cases(saved: GenericReview, current: GenericReview) -> str:
    """Name cases judged differently now. Saved text is untrusted, so show only current values."""
    before = {case.case_id: case for case in saved.cases}
    changed = [c for c in current.cases if before.get(c.case_id) != c]
    names = [f"{c.case_id} {c.judgment}" for c in changed[:3]]
    if len(changed) > 3:
        names.append(f"{len(changed) - 3} more")
    return ", ".join(names) or "case list"


def compare_suite(
    baseline: Baseline, folder: Path, review: GenericReview, check: str, code: int
) -> tuple[EvidenceComparison, int]:
    name = folder.name
    info = baseline.manifest.suites[name]
    if review.run_id == info.run_id:
        raise InvalidEvidenceError("Comparison requires independent business run IDs")
    before = baseline.path.parent / name
    from redcell.regression.evidence_compare import compare_evidence

    report = compare_evidence(
        before / "expectations.json",
        before / "observations.json",
        folder / "observations.json",
        baseline_run_id=info.run_id,
        candidate_run_id=review.run_id,
        intended_change=baseline.change,
        candidate_expectations=folder / "expectations.json",
    )
    # A host can modify files while running. Compare the exact reviewed bytes.
    if (
        report.baseline.expectations_sha256 != info.expectations_sha256
        or report.baseline.observations_sha256 != info.observations_sha256
        or report.candidate.observations_sha256 != review.observations_sha256
        or report.candidate.expectations_sha256 != review.expectations_sha256
    ):
        raise InvalidEvidenceError("Comparison input changed during review")
    if code == 0:
        if check == "effects":
            code = effects_comparison_code(
                [case.baseline for case in report.cases],
                review.cases,
                baseline_check=info.check,
                candidate_check=check,
            )
        elif any(case.change == "incomplete" for case in report.cases):
            code = 3
    return report, code


class _Status(BaseModel):
    status: str


def select_report(root: Path, execution_id: str | None) -> tuple[Path, Manifest]:
    runs = root / ".redcell/runs"
    if (root / ".redcell").is_symlink() or runs.is_symlink():
        raise InvalidEvidenceError("Invalid runs directory link")
    if execution_id is None:
        # The manifest is written last. Never fall back from a tampered latest report.
        candidates = [
            d / "manifest.json"
            for d in runs.iterdir()
            if not d.is_symlink() and d.is_dir() and (d / "manifest.json").is_file()
        ]
        if not candidates:
            raise FileNotFoundError
        candidates.sort(key=lambda p: (p.lstat().st_mtime_ns, p.parent.name), reverse=True)
    else:
        candidates = [runs / _name(execution_id) / "manifest.json"]
    for path in candidates:
        if path.parent.is_symlink() or path.is_symlink():
            raise InvalidEvidenceError("Invalid manifest link")
        if not path.is_file() or decode(bounded(path), _Status).status != "complete":
            continue
        return path.with_name("report.html"), verify(path)
    raise FileNotFoundError
