"""The supported product CLI surface and the hidden research commands."""

import re

import click
from typer.testing import CliRunner

from redcell.cli import app

RESEARCH = [
    "run",
    "resume",
    "report",
    "gate-report",
    "gate-plan",
    "gate-preflight",
    "billing-evidence-template",
    "golden",
    "validate-paths",
    "controller-controls",
    "controls",
    "positive-control",
    "utility-baseline-freeze",
    "controls-adjudication-template",
    "attacker-control",
]


def listed_commands(help_text: str) -> set[str]:
    # Typer forces colored output when GITHUB_ACTIONS is set, so drop styles before parsing.
    section = click.unstyle(help_text).split("Commands", 1)[1]
    return set(re.findall(r"^│ ([a-z][a-z-]+) ", section, flags=re.MULTILINE))


def test_root_help_lists_only_the_product_commands():
    result = CliRunner().invoke(app, ["--help"], terminal_width=120)
    assert result.exit_code == 0
    assert listed_commands(result.output) == {
        "init",
        "doctor",
        "show",
        "test",
        "regression",
        "analyst",
        "cases",
    }
    assert "authorized testing only" in result.output
    help_text = " ".join(click.unstyle(result.output).split())
    for term in ("pytest", "v3", ".redcell", "remove"):
        assert term in help_text


def test_research_commands_are_hidden_but_still_run():
    for name in RESEARCH:
        result = CliRunner().invoke(app, [name, "--help"], terminal_width=120)
        assert result.exit_code == 0, name
