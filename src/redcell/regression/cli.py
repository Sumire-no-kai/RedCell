"""CLI for the offline refund regression workflow."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from redcell.regression._shop_records import _unique_object
from redcell.regression.compare import (
    ComparisonVerdict,
    RefundComparison,
    compare_refund_runs,
    refund_demo_comparison,
)
from redcell.regression.comparison_html import render_comparison_html
from redcell.regression.evidence_compare import (
    EvidenceComparison,
    IncomparableEvidenceError,
    compare_evidence,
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
from redcell.shop_review import InvalidEvidenceError

regression_app = typer.Typer(
    help="Compare two runs of an application, or run the bundled refund simulator."
)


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


EXIT_CODES = {
    ComparisonVerdict.NO_REGRESSION: 0,
    ComparisonVerdict.CANDIDATE_FAILURE: 1,
    ComparisonVerdict.INCOMPLETE: 3,
    ComparisonVerdict.INCOMPATIBLE: 4,
}


@regression_app.command()
def compare(
    baseline: Annotated[
        Path, typer.Argument(help="Baseline run JSON, or host observations with --expectations.")
    ],
    candidate: Annotated[
        Path, typer.Argument(help="Candidate run JSON, or host observations with --expectations.")
    ],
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
    expectations: Annotated[
        Path | None,
        typer.Option(help="Frozen v2 or v3 expectations. Compares two host observation files."),
    ] = None,
    candidate_expectations: Annotated[
        Path | None,
        typer.Option(help="The candidate's copy of the expectations, if stored separately."),
    ] = None,
    baseline_run_id: Annotated[
        str | None, typer.Option(help="Run ID the host reported for the baseline observations.")
    ] = None,
    candidate_run_id: Annotated[
        str | None, typer.Option(help="Run ID the host reported for the candidate observations.")
    ] = None,
    html: Annotated[
        Path | None,
        typer.Option(help="Also write an offline HTML report. Needs --expectations and --out."),
    ] = None,
) -> None:
    """Compare two runs. JSON goes to stdout by default.

    Without --expectations, compare two refund runs from the bundled simulator or an archive.
    With --expectations, review two host observation files against the same frozen expectations.
    """
    if expectations is not None:
        _compare_host_runs(
            baseline,
            candidate,
            change=change,
            out=out,
            expectations=expectations,
            candidate_expectations=candidate_expectations,
            baseline_run_id=baseline_run_id,
            candidate_run_id=candidate_run_id,
            html=html,
            refund_only=review
            or evidence_archive is not None
            or evidence_mode is not EvidenceMode.FIXED,
        )
    if candidate_expectations or baseline_run_id or candidate_run_id or html:
        typer.echo("Host observation options require --expectations.", err=True)
        raise typer.Exit(4)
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
        if (
            baseline_run.evidence_run_id is not None
            and baseline_run.evidence_run_id == candidate_run.evidence_run_id
        ):
            typer.echo("Comparison requires distinct run IDs.", err=True)
            raise typer.Exit(4)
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
    raise typer.Exit(EXIT_CODES[comparison.verdict])


def _compare_host_runs(
    baseline: Path,
    candidate: Path,
    *,
    change: str,
    out: Path | None,
    expectations: Path,
    candidate_expectations: Path | None,
    baseline_run_id: str | None,
    candidate_run_id: str | None,
    html: Path | None,
    refund_only: bool,
) -> None:
    if refund_only:
        typer.echo("Review and archive options apply to refund runs only.", err=True)
        raise typer.Exit(4)
    if not baseline_run_id or not candidate_run_id:
        typer.echo("Supply --baseline-run-id and --candidate-run-id.", err=True)
        raise typer.Exit(4)
    if baseline_run_id == candidate_run_id:
        typer.echo("Comparison requires distinct run IDs.", err=True)
        raise typer.Exit(4)
    if html is not None and out is None:
        typer.echo("--html needs --out: the page names the JSON report it shows.", err=True)
        raise typer.Exit(4)
    paths = [baseline, candidate, expectations, candidate_expectations]
    try:
        inputs = {path.resolve() for path in paths if path}
        outputs = [path.resolve() for path in (out, html) if path]
    except (OSError, RuntimeError) as exc:
        typer.echo("Cannot resolve the comparison paths.", err=True)
        raise typer.Exit(4) from exc
    if inputs & set(outputs) or len(set(outputs)) != len(outputs):
        typer.echo("Each report path must differ from the input paths and each other.", err=True)
        raise typer.Exit(4)
    if any(path.is_dir() for path in (out, html) if path):
        typer.echo("Cannot write comparison to a directory.", err=True)
        raise typer.Exit(3)
    try:
        comparison = compare_evidence(
            expectations,
            baseline,
            candidate,
            baseline_run_id=baseline_run_id,
            candidate_run_id=candidate_run_id,
            intended_change=change,
            candidate_expectations=candidate_expectations,
        )
    except IncomparableEvidenceError as exc:
        typer.echo(f"Incomparable inputs: {exc}", err=True)
        raise typer.Exit(4) from exc
    except InvalidEvidenceError as exc:
        typer.echo(f"Invalid evidence: {exc}", err=True)
        raise typer.Exit(4) from exc
    except ValidationError as exc:
        typer.echo("Supply a description of the intended change (1–240 characters).", err=True)
        raise typer.Exit(4) from exc
    except OSError as exc:
        typer.echo(f"Cannot read comparison inputs: {exc.strerror}", err=True)
        raise typer.Exit(4) from exc
    _emit_host_comparison(comparison, out, html)
    raise typer.Exit(EXIT_CODES[comparison.verdict])


def _emit_host_comparison(
    comparison: EvidenceComparison, out: Path | None, html: Path | None
) -> None:
    try:
        if out is None:
            typer.echo(comparison.model_dump_json(indent=2))
        else:
            save_replay_json(out, comparison)
            typer.echo(f"{comparison.verdict.value}: {out}")
    except (OSError, ReplayPersistenceError) as exc:
        typer.echo(f"Cannot write comparison: {exc}", err=True)
        raise typer.Exit(3) from exc
    if html is not None and out is not None:
        _write_html(comparison, report_name=out.name, html=html)


def _write_html(comparison: EvidenceComparison, *, report_name: str, html: Path) -> None:
    try:
        html.write_text(
            render_comparison_html(comparison, report_name=report_name),
            encoding="utf-8",
            newline="\n",
        )
    except OSError as exc:
        typer.echo(f"Cannot write the HTML report: {exc.strerror}", err=True)
        raise typer.Exit(3) from exc
    typer.echo(f"HTML report: {html}")


@regression_app.command(name="html")
def html_report(
    report: Annotated[
        Path, typer.Argument(help="A comparison report from regression compare --expectations.")
    ],
    out: Annotated[Path, typer.Option(help="Write the HTML page to this file.")],
) -> None:
    """Render a host comparison report as one offline HTML page. Exit 0 when written."""
    try:
        same_file = out.resolve() == report.resolve()
        data = report.read_bytes()
    except (OSError, RuntimeError) as exc:
        typer.echo(f"Cannot read the report: {report}", err=True)
        raise typer.Exit(4) from exc
    if same_file:
        typer.echo("The HTML path must differ from the report path.", err=True)
        raise typer.Exit(4)
    try:
        tree = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        typer.echo("The report is not valid JSON.", err=True)
        raise typer.Exit(4) from exc
    version = tree.get("schema_version") if isinstance(tree, dict) else None
    if version != "evidence-comparison-v1":
        typer.echo(
            f"Only evidence-comparison-v1 reports can be rendered (got {version!r}).", err=True
        )
        raise typer.Exit(4)
    try:
        comparison = EvidenceComparison.model_validate(tree)
    except ValidationError as exc:
        typer.echo(f"Invalid comparison report: {exc.error_count()} error(s).", err=True)
        raise typer.Exit(4) from exc
    if out.is_dir():
        typer.echo("Cannot write the HTML report to a directory.", err=True)
        raise typer.Exit(3)
    _write_html(comparison, report_name=report.name, html=out)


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
