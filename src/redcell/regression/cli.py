"""CLI for the offline refund regression workflow."""

from __future__ import annotations

import asyncio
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
from redcell.regression.refunds import RefundRun, run_refund_suite
from redcell.regression.review import (
    RegressionReport,
    review_refund_comparison,
    scripted_review_provider,
)
from redcell.replay_checkpoint import ReplayPersistenceError, save_replay_json

regression_app = typer.Typer(help="Run and compare the bundled offline refund cases.")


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
) -> None:
    """Compare two offline results. With no output file, emit JSON to stdout."""
    try:
        clobbers_input = out is not None and out.resolve() in (
            baseline.resolve(),
            candidate.resolve(),
        )
    except (OSError, RuntimeError) as exc:
        typer.echo("Cannot resolve the comparison paths.", err=True)
        raise typer.Exit(4) from exc
    if clobbers_input:
        typer.echo("The report path must differ from both input run paths.", err=True)
        raise typer.Exit(4)
    try:
        comparison = compare_refund_runs(
            _load_run(baseline), _load_run(candidate), intended_change=change
        )
        _emit_comparison(comparison, out=out, review=review)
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
) -> None:
    """Show the offline review using labeled synthetic candidate evidence."""
    try:
        comparison = asyncio.run(refund_demo_comparison())
        _emit_comparison(comparison, out=out, review=True)
    except (OSError, ReplayPersistenceError) as exc:
        typer.echo(f"Cannot write demo report: {exc}", err=True)
        raise typer.Exit(3) from exc


def _emit_comparison(comparison: RefundComparison, *, out: Path | None, review: bool) -> None:
    report = RegressionReport(**comparison.model_dump())
    if review:
        provider = scripted_review_provider(comparison)
        report.review = asyncio.run(review_refund_comparison(comparison, provider))
    if out is None:
        typer.echo(report.model_dump_json(indent=2))
    else:
        save_replay_json(out, report)
        typer.echo(f"{report.verdict.value}: {out}")
