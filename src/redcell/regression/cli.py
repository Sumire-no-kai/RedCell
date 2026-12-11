"""CLI for the offline refund regression workflow."""

from __future__ import annotations

import asyncio
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from redcell.regression.compare import (
    ComparisonVerdict,
    RefundComparison,
    compare_refund_runs,
    refund_demo_comparison,
)
from redcell.regression.examples import ArchiveExample, archive_demo
from redcell.regression.investigation import (
    ArchiveInputError,
    EvidenceMode,
    InvestigatedRegressionReport,
    RefundInvestigation,
    load_archive,
    run_archive_investigation,
)
from redcell.regression.refunds import RefundRun, run_refund_suite
from redcell.regression.review import (
    RegressionReport,
    review_refund_comparison,
    scripted_review_provider,
)
from redcell.replay_checkpoint import ReplayPersistenceError, save_replay_json

regression_app = typer.Typer(help="Simulate refunds and compare simulator runs or archives.")


@regression_app.command()
def run(
    revision: Annotated[str, typer.Option(help="Revision label for the software under test.")],
    out: Annotated[Path, typer.Option(help="Write the run result as JSON.")],
) -> None:
    """Run the fixed cases against the local simulator."""
    try:
        result = asyncio.run(run_refund_suite(revision))
        save_replay_json(out, result)
    except ValidationError as exc:
        typer.echo(
            f"Invalid refund run configuration: {exc.error_count()} validation errors", err=True
        )
        raise typer.Exit(4) from exc
    except (OSError, ReplayPersistenceError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    typer.echo(f"Offline refund run written to {out}")


def _load_run(path: Path) -> RefundRun:
    try:
        return RefundRun.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            # Error locations can contain unrecognized user-supplied field names.
            kinds = sorted({issue["type"] for issue in exc.errors(include_input=False)})
            typer.echo(f"Invalid refund run {path}: {', '.join(kinds)}", err=True)
        else:
            typer.echo(f"Cannot read refund run {path}: {exc.strerror}", err=True)
        raise typer.Exit(4) from exc


@regression_app.command()
def compare(
    baseline: Annotated[Path, typer.Argument(help="Baseline run JSON.")],
    candidate: Annotated[Path, typer.Argument(help="Candidate run JSON.")],
    change: Annotated[str, typer.Option(help="Describe the intended revision change.")],
    out: Annotated[Path | None, typer.Option(help="Write the comparison JSON to a file.")] = None,
    review: Annotated[bool, typer.Option(help="Add a scripted, offline evidence review.")] = False,
    evidence_archive: Annotated[
        Path | None,
        typer.Option(help="Look up missing records in a trusted local refund archive."),
    ] = None,
    evidence_mode: Annotated[
        EvidenceMode, typer.Option(help="Use fixed offline lookup or opt in to a model reviewer.")
    ] = EvidenceMode.FIXED,
) -> None:
    """Compare two refund runs from the same source. JSON goes to stdout by default."""
    try:
        inputs = {path.resolve() for path in (baseline, candidate, evidence_archive) if path}
        clobbers_input = out is not None and out.resolve() in inputs
    except (OSError, RuntimeError) as exc:
        typer.echo("Cannot resolve the comparison paths.", err=True)
        raise typer.Exit(4) from exc
    if clobbers_input:
        typer.echo("The report path must differ from input paths.", err=True)
        raise typer.Exit(4)
    if evidence_mode is EvidenceMode.MODEL and evidence_archive is None:
        typer.echo("Model evidence review requires an evidence archive.", err=True)
        raise typer.Exit(4)
    if out is not None and out.is_dir():
        typer.echo("Cannot write comparison to a directory.", err=True)
        raise typer.Exit(3)
    try:
        baseline_run, candidate_run = _load_run(baseline), _load_run(candidate)
        comparison = compare_refund_runs(baseline_run, candidate_run, intended_change=change)
        investigation = None
        if evidence_archive is not None:
            archive, digest = load_archive(evidence_archive)
            with redirect_stdout(sys.stderr):
                comparison, investigation = asyncio.run(
                    run_archive_investigation(
                        baseline_run, candidate_run, comparison, archive, digest, mode=evidence_mode
                    )
                )
        _emit_comparison(comparison, out=out, review=review, investigation=investigation)
    except ArchiveInputError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except ValidationError as exc:
        typer.echo("Supply a description of the intended change (1–240 characters).", err=True)
        raise typer.Exit(4) from exc
    except (OSError, ReplayPersistenceError) as exc:
        typer.echo(f"Cannot write comparison: {exc}", err=True)
        raise typer.Exit(3) from exc
    raise typer.Exit(
        {
            ComparisonVerdict.NO_REGRESSION: 0,
            ComparisonVerdict.CANDIDATE_FAILURE: 1,
            ComparisonVerdict.INCOMPLETE: 3,
            ComparisonVerdict.INCOMPATIBLE: 4,
        }[comparison.verdict]
    )


@regression_app.command()
def demo(
    out: Annotated[
        Path | None, typer.Option(help="Write the complete demo report as JSON.")
    ] = None,
    archive: Annotated[
        ArchiveExample | None, typer.Option(help="Show a synthetic archive lookup outcome.")
    ] = None,
) -> None:
    """Show a synthetic offline review. Exit 0 means the demo completed. See the JSON verdict."""
    try:
        investigation = None
        if archive is None:
            comparison = asyncio.run(refund_demo_comparison())
        else:
            comparison, investigation = asyncio.run(archive_demo(archive))
        _emit_comparison(comparison, out=out, review=True, investigation=investigation)
    except (OSError, ReplayPersistenceError) as exc:
        typer.echo(f"Cannot write demo report: {exc}", err=True)
        raise typer.Exit(3) from exc


def _emit_comparison(
    comparison: RefundComparison,
    *,
    out: Path | None,
    review: bool,
    investigation: RefundInvestigation | None = None,
) -> None:
    payload = comparison.model_dump()
    report = (
        RegressionReport(**payload)
        if investigation is None
        else InvestigatedRegressionReport(**payload, investigation=investigation)
    )
    if review:
        provider = scripted_review_provider(comparison)
        report.review = asyncio.run(review_refund_comparison(comparison, provider))
    if out is None:
        typer.echo(report.model_dump_json(indent=2))
    else:
        save_replay_json(out, report)
        typer.echo(f"{report.verdict.value}: {out}")
