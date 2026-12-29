"""CLI to turn a confirmed failure into a reviewed, synthetic regression case."""

import json
import shlex
from pathlib import Path
from typing import Annotated

import typer

from redcell.regression.incident_cases import CaseDraftError, approve_case, draft_case

cases_app = typer.Typer(
    help="Turn a confirmed failure from a comparison into a reviewed regression case."
)
SUITE = Path(".redcell/cases/regression.json")
Expectations = Annotated[
    Path, typer.Option(help="The candidate's expectations, as named in the report.")
]
Observations = Annotated[
    Path, typer.Option(help="The candidate's observations, as named in the report.")
]


@cases_app.command()
def draft(
    report: Annotated[
        Path, typer.Option(help="A comparison report from regression compare --expectations.")
    ],
    case: Annotated[str, typer.Option(help="The case that fails in the candidate.")],
    expectations: Expectations,
    observations: Observations,
    out: Annotated[Path, typer.Option(help="Write the draft here. Existing files are kept.")],
    alias: Annotated[
        list[str] | None,
        typer.Option(
            help="Also replace this value wherever it appears. Repeat for more. "
            "Other local users may see it, so use --alias-file for a sensitive value."
        ),
    ] = None,
    alias_file: Annotated[
        Path | None,
        typer.Option(
            help="Also replace the values in this UTF-8 file, one per line. "
            "Each must occur in the case."
        ),
    ] = None,
) -> None:
    """Draft a synthetic case and a control case for review. Exit 0 when written."""
    aliases = list(alias or [])
    lines: list[str] = []
    if alias_file:
        try:
            # splitlines() would also split at characters that can be part of a value.
            lines = alias_file.read_text(encoding="utf-8-sig").split("\n")
        except (OSError, UnicodeError) as exc:
            typer.echo(f"Cannot read the alias file: {alias_file}", err=True)
            raise typer.Exit(4) from exc
    unmatched: list[int] = []
    try:
        body = draft_case(
            report,
            case,
            expectations,
            observations,
            aliases=lines + aliases,
            unmatched=unmatched,
        )
    except CaseDraftError as exc:
        typer.echo(f"Cannot draft: {exc}", err=True)
        raise typer.Exit(4) from exc
    # The reviewer would trust a draft that still holds the value, so a missed line stops it.
    if missed := [str(i) for i in unmatched if i <= len(lines)]:
        typer.echo(
            f"Cannot draft: {len(missed)} of {sum(map(bool, lines))} values in {alias_file} match "
            f"nothing in this case. See line {', '.join(missed)}. Write each value exactly as in "
            "the evidence, with the same spaces and accents, or remove its line",
            err=True,
        )
        raise typer.Exit(4)
    if unmatched:
        typer.echo(
            f"Warning: {len(unmatched)} of {len(aliases)} --alias values match nothing in this "
            "case and replaced nothing. Write each value exactly as in the evidence.",
            err=True,
        )
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(body, indent=2, ensure_ascii=False) + "\n")
    except FileExistsError as exc:
        typer.echo(f"The draft path already exists: {out}", err=True)
        raise typer.Exit(4) from exc
    except OSError as exc:
        typer.echo(f"Cannot write the draft: {exc.strerror}", err=True)
        raise typer.Exit(3) from exc
    control = body["control_case_id"]
    typer.echo(f"Drafted {body['incident_case_id']} ({body['source']['judgment']}): {out}")
    typer.echo(f"Control case: {control or 'none'}")
    typer.echo(f"Values kept for review: {len(body['kept_values'])}")
    command = ["redcell", "cases", "approve", str(out), "--reviewer", "NAME"]
    command += ["--expectations", str(expectations), "--observations", str(observations)]
    typer.echo("Review the draft, then approve it:")
    typer.echo(shlex.join(command + ([] if control else ["--no-control"])))


@cases_app.command()
def approve(
    draft: Annotated[Path, typer.Argument(help="A draft from cases draft.")],
    reviewer: Annotated[str, typer.Option(help="Who reviewed the draft. Recorded with it.")],
    expectations: Expectations,
    observations: Observations,
    into: Annotated[
        Path, typer.Option(help="The regression suite to add the cases to. Created if missing.")
    ] = SUITE,
    no_control: Annotated[
        bool, typer.Option(help="Approve a draft that has no control case.")
    ] = False,
) -> None:
    """Add a reviewed draft to a regression suite. Exit 0 when approved."""
    try:
        approved = approve_case(
            draft,
            reviewer=reviewer,
            into=into,
            expectations_path=expectations,
            observations_path=observations,
            no_control=no_control,
        )
    except CaseDraftError as exc:
        typer.echo(f"Not approved: {exc}", err=True)
        raise typer.Exit(4) from exc
    except OSError as exc:
        typer.echo(f"Cannot write the approval: {exc.strerror}", err=True)
        raise typer.Exit(3) from exc
    typer.echo(f"Approved {', '.join(approved.case_ids)} into {approved.suite}")
    typer.echo(f"Fixture: {approved.fixture}")
    typer.echo(f"Approval record: {approved.approvals}")
    if approved.unrecorded:
        typer.echo(
            f"Warning: no approval record for {', '.join(approved.unrecorded)}. "
            "An earlier approval was probably interrupted. Check these before you commit.",
            err=True,
        )
    command = ["redcell", "regression", "compare", str(approved.fixture), "candidate.json"]
    command += ["--expectations", str(approved.suite)]
    command += ["--baseline-run-id", approved.run_id, "--candidate-run-id", "CANDIDATE_RUN_ID"]
    command += ["--change", f"Verify the fix for {approved.case_ids[0]}"]
    typer.echo("Compare an independent run. Replace candidate.json and CANDIDATE_RUN_ID:")
    typer.echo(shlex.join(command))
