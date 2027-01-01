"""CLI for RedCell Analyst: investigate one run or one comparison, offline by default.

Questions come from ``--question`` or, line by line, from standard input. ``/evidence S1`` shows
where a reference points, and ``/exit`` ends the session. The process status only says whether
every question was answered. Release decisions always come from ``regression compare``.
"""

import asyncio
import hashlib
import sys
from collections.abc import Iterable
from dataclasses import asdict
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import typer
from pydantic import ValidationError
from pydantic_settings.exceptions import SettingsError

from redcell._base import RedCellModel
from redcell.analyst.loop import Answer, Conversation, Limits, ask
from redcell.analyst.offline import FixedLookup, Replay, ReplayError
from redcell.analyst.scope import Scope, ScopeError, open_compare, open_run
from redcell.analyst.tools import Session
from redcell.config import AnalystSettings, ProviderConfigError, role_settings
from redcell.console import check_output_paths
from redcell.llm.base import LLMProvider
from redcell.replay_checkpoint import ReplayPersistenceError, save_replay_json
from redcell.shop_review import InvalidEvidenceError

analyst_app = typer.Typer(help="Investigate reviewed evidence with a bounded, read-only agent.")

DISCLOSURE = (
    "Live mode sends your questions and the evidence cards the Analyst reads (case judgments, "
    "attempts, authorizations and source records with their identifiers, times and attributes) "
    "to {host} for model {model}."
)


class ProviderMode(StrEnum):
    FIXED = "fixed"
    REPLAY = "replay"
    LIVE = "live"


class SessionRecord(RedCellModel):
    entry: str
    provider: str
    summary: dict[str, Any]
    inputs: dict[str, str]
    answers: list[Answer]
    citations: dict[str, dict[str, Any]]
    reads: list[dict[str, Any]]
    inputs_unchanged: bool


def _provider(
    mode: ProviderMode, replay: Path | None, allow_send: bool
) -> tuple[LLMProvider, str | None, str]:
    if mode is ProviderMode.FIXED:
        if replay is not None:
            typer.echo("--replay applies to the replay provider only.", err=True)
            raise typer.Exit(4)
        return FixedLookup(), None, "required"
    if mode is ProviderMode.REPLAY:
        if replay is None:
            typer.echo("The replay provider needs --replay FILE.", err=True)
            raise typer.Exit(4)
        try:
            return Replay.from_file(replay), None, "required"
        except ReplayError as exc:
            typer.echo(f"Invalid replay file: {exc}", err=True)
            raise typer.Exit(4) from exc
    try:
        settings = role_settings(AnalystSettings)
        provider = settings.build(name="analyst") if settings.is_configured() else None
    except ProviderConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except (SettingsError, ValidationError):
        provider = None
    if provider is None:
        typer.echo(
            "Live mode needs REDCELL_ANALYST_PROVIDER, BASE_URL, API_KEY and MODEL.", err=True
        )
        raise typer.Exit(4)
    try:
        endpoint = urlsplit(settings.base_url)
        # Keep the port and IPv6 brackets. The settings refuse user information in the address.
        host = endpoint.netloc if endpoint.hostname else None
    except ValueError:
        host = None
    if not host:
        typer.echo("Invalid REDCELL_ANALYST_BASE_URL.", err=True)
        raise typer.Exit(4)
    typer.echo(DISCLOSURE.format(host=host, model=settings.model), err=True)
    if not allow_send:
        typer.echo("Nothing was sent. Add --allow-send to start the live session.", err=True)
        raise typer.Exit(4)
    return provider, settings.model, settings.tool_choice


def _questions(given: list[str] | None) -> Iterable[str]:
    if given:
        yield from given
        return
    for line in sys.stdin:
        yield line.rstrip("\n")


def _print_answer(answer: Answer) -> None:
    typer.echo(f"\nQ: {answer.question}")
    if answer.facts:
        typer.echo("Facts (rendered by the host from the cited records):")
        for fact in answer.facts:
            typer.echo(f"  [{', '.join(fact.refs)}] {fact.text}")
    if answer.explanation:
        typer.echo(f"Explanation (from the model, unverified): {answer.explanation}")
    for title, items in (
        ("Unknowns", answer.unknowns),
        ("Hypotheses (unverified)", answer.hypotheses),
    ):
        if items:
            typer.echo(f"{title}:")
            for item in items:
                typer.echo(f"  - {item}")
    for rejected in answer.rejected:
        typer.echo(f"Rejected claim {rejected.claim}: {rejected.reason}")
    status = "answered" if answer.status == "answered" else f"stopped ({answer.stop_reason})"
    usage = answer.usage
    typer.echo(
        f"Status: {status}. Reads {len(answer.references)}, provider requests {usage.model_calls}, "
        f"tokens {usage.prompt_tokens}+{usage.completion_tokens}"
        + (f", cost US${usage.cost_usd:.4f}" if usage.usage_known else ", usage unknown")
    )


def _show_evidence(session: Session, alias: str) -> None:
    citation = session.citation(alias)
    if citation is None:
        typer.echo(f"{alias} is not a reference in this session.")
        return
    card = session.resolve(alias)
    where = f"{citation['document']} {citation['pointer'] or '(whole document)'}"
    what = f"{citation['case']} {citation['side']} {citation['kind']}"
    typer.echo(f"{alias}: {where} sha256 {citation['sha256'][:16]}… {what}")
    typer.echo(f"  {card.data}")


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _investigate(
    scope: Scope,
    files: dict[str, Path],
    *,
    mode: ProviderMode,
    replay: Path | None,
    allow_send: bool,
    questions: list[str] | None,
    out: Path | None,
    max_cost: float | None,
) -> None:
    check_output_paths([*files.values(), replay], out)
    try:
        limits = Limits(max_cost_usd=max_cost)
    except ValidationError as exc:
        typer.echo("--max-cost must be a finite, non-negative amount.", err=True)
        raise typer.Exit(4) from exc
    provider, model, tool_choice = _provider(mode, replay, allow_send)
    session = Session(scope)
    conversation = Conversation.start(session)
    answers: list[Answer] = []

    async def converse() -> None:
        # One event loop for the whole session: an HTTP client binds to the loop of its first
        # request, so a new loop per question breaks the next request.
        try:
            for line in _questions(questions):
                text = line.strip()
                if not text:
                    continue
                if text == "/exit":
                    break
                if text.startswith("/evidence"):
                    for alias in text.split()[1:] or [""]:
                        _show_evidence(session, alias)
                    continue
                answer = await ask(
                    conversation,
                    text,
                    provider,
                    model=model,
                    limits=limits,
                    tool_choice=tool_choice,
                )
                answers.append(answer)
                _print_answer(answer)
        finally:
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()

    asyncio.run(converse())
    # The session read frozen bytes. Report whether the files on disk still match them.
    unchanged = all(_digest(path) == scope.inputs.get(name) for name, path in files.items())
    if not unchanged:
        typer.echo("Warning: an input file changed during the session.", err=True)
    record = SessionRecord(
        entry=scope.entry,
        provider=provider.name,
        summary=scope.summary,
        inputs=scope.inputs,
        answers=answers,
        citations={a: session.citation(a) for a in session.references},
        reads=[asdict(r) for r in session.reads],
        inputs_unchanged=unchanged,
    )
    if out is not None:
        try:
            save_replay_json(out, record)
        except (OSError, ReplayPersistenceError) as exc:
            typer.echo(f"Cannot write the session record: {exc}", err=True)
            raise typer.Exit(3) from exc
    if not answers:
        typer.echo("No question was asked.", err=True)
        raise typer.Exit(3)
    raise typer.Exit(0 if unchanged and all(a.status == "answered" for a in answers) else 3)


ProviderOption = Annotated[
    ProviderMode,
    typer.Option(
        help="fixed: model-free baseline. replay: recorded calls. live: a configured model."
    ),
]
ReplayOption = Annotated[
    Path | None, typer.Option(help="Recorded tool calls for --provider replay.")
]
AllowSend = Annotated[
    bool, typer.Option(help="Confirm that live mode may send questions and evidence to the model.")
]
QuestionOption = Annotated[
    list[str] | None, typer.Option(help="Ask this question. Repeat for follow-ups. Default: stdin.")
]
OutOption = Annotated[Path | None, typer.Option(help="Write the session record as JSON.")]
MaxCost = Annotated[
    float | None,
    typer.Option(help="Per-question USD budget. Zero allows only explicitly free providers."),
]


@analyst_app.command()
def run(
    expectations: Annotated[Path, typer.Option(help="Frozen v2 or v3 expectations.")],
    observations: Annotated[Path, typer.Option(help="Host observations for one run.")],
    run_id: Annotated[str, typer.Option(help="Run ID the host reported for these observations.")],
    operation: Annotated[
        str | None, typer.Option(help="Limit the session to one operation.")
    ] = None,
    provider: ProviderOption = ProviderMode.FIXED,
    replay: ReplayOption = None,
    allow_send: AllowSend = False,
    question: QuestionOption = None,
    out: OutOption = None,
    max_cost: MaxCost = None,
) -> None:
    """Investigate one reviewed run."""
    try:
        scope = open_run(expectations, observations, run_id=run_id, operation=operation)
    except (ScopeError, InvalidEvidenceError) as exc:
        typer.echo(f"Cannot open the evidence: {exc}", err=True)
        raise typer.Exit(4) from exc
    files = {"expectations": expectations, "observations": observations}
    _investigate(
        scope,
        files,
        mode=provider,
        replay=replay,
        allow_send=allow_send,
        questions=question,
        out=out,
        max_cost=max_cost,
    )


@analyst_app.command()
def compare(
    report: Annotated[Path, typer.Option(help="A comparison report from regression compare.")],
    baseline_observations: Annotated[
        Path | None, typer.Option(help="Baseline observations, to read raw records.")
    ] = None,
    candidate_observations: Annotated[
        Path | None, typer.Option(help="Candidate observations, to read raw records.")
    ] = None,
    provider: ProviderOption = ProviderMode.FIXED,
    replay: ReplayOption = None,
    allow_send: AllowSend = False,
    question: QuestionOption = None,
    out: OutOption = None,
    max_cost: MaxCost = None,
) -> None:
    """Investigate a comparison of two runs."""
    try:
        scope = open_compare(
            report,
            baseline_observations=baseline_observations,
            candidate_observations=candidate_observations,
        )
    except (ScopeError, InvalidEvidenceError) as exc:
        typer.echo(f"Cannot open the evidence: {exc}", err=True)
        raise typer.Exit(4) from exc
    files = {"report": report}
    if baseline_observations:
        files["baseline_observations"] = baseline_observations
    if candidate_observations:
        files["candidate_observations"] = candidate_observations
    _investigate(
        scope,
        files,
        mode=provider,
        replay=replay,
        allow_send=allow_send,
        questions=question,
        out=out,
        max_cost=max_cost,
    )
