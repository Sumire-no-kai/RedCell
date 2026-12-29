"""M3.2 step 2d: the Analyst commands, offline modes and live-mode consent."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import redcell
from redcell.cli import app
from redcell.config import _warn_unencrypted_remote

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shopagent"
ACCESS = ROOT / "examples" / "access"
PLAN = SHOP / "expectations-v2.json"


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> dict[str, Path]:
    work = tmp_path_factory.mktemp("runs")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(SHOP / name, work / name)
    env = {"PYTHONPATH": str(Path(redcell.__file__).parents[1]), "PATH": os.environ["PATH"]}
    paths = {}
    for run_id in ("base-1", "cand-1"):
        paths[run_id] = work / f"{run_id}.json"
        paths[run_id].write_text(
            subprocess.run(
                [sys.executable, "run_guard.py", run_id],
                cwd=work,
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout,
            encoding="utf-8",
        )
    paths["comparison"] = work / "comparison.json"
    CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(paths["base-1"]),
            str(paths["cand-1"]),
            "--change",
            "Repeat collection",
            "--expectations",
            str(PLAN),
            "--baseline-run-id",
            "base-1",
            "--candidate-run-id",
            "cand-1",
            "--out",
            str(paths["comparison"]),
        ],
    )
    paths["legacy"] = work / "legacy.json"
    CliRunner().invoke(app, ["regression", "demo", "--out", str(paths["legacy"])])
    return paths


def analyst(*args, stdin=None):
    return CliRunner().invoke(app, ["analyst", *map(str, args)], input=stdin)


def run_args(runs, *extra):
    return (
        "run",
        "--expectations",
        PLAN,
        "--observations",
        runs["base-1"],
        "--run-id",
        "base-1",
        *extra,
    )


def test_fixed_lookup_answers_offline_and_writes_a_session_record(runs, tmp_path):
    out = tmp_path / "session.json"
    result = analyst(*run_args(runs, "--question", "Why was Q1 not delivered?", "--out", out))
    assert result.exit_code == 0, result.output
    assert (
        "revoked-after-read (single) delivery: complete, scope all_recipients, 0 records"
        in result.output
    )
    assert "delivery_check deny" in result.output
    record = json.loads(out.read_text())
    assert record["provider"] == "fixed-lookup" and record["inputs_unchanged"] is True
    assert record["citations"]["S2"]["pointer"] == "/operations/4/delivery"
    assert all(read["status"] == "ok" for read in record["reads"])
    (answer,) = record["answers"]
    assert len(answer["steps"]) == answer["usage"]["model_calls"]
    assert answer["steps"][-1]["tool"] == "finish" and answer["steps"][-1]["outcome"] == "finished"
    assert {"offered", "finish_only", "allowed", "cost_usd", "remaining_after"} <= set(
        answer["steps"][0]
    )


@pytest.mark.parametrize("provider", ["fixed", "replay"])
def test_zero_budget_keeps_offline_providers_available(runs, tmp_path, provider):
    args = ["--provider", provider, "--max-cost", "0", "--question", "Why?"]
    if provider == "replay":
        script = tmp_path / "replay.json"
        script.write_text('{"turns": [[{"tool": "finish", "arguments": {"claims": []}}]]}')
        args.extend(["--replay", script])
    result = analyst(*run_args(runs, *args))
    assert result.exit_code == 0, result.output


def test_questions_and_commands_from_standard_input(runs):
    stdin = "What happened to R3?\n/evidence S1 S99\n/exit\nNot asked\n"
    result = analyst(*run_args(runs), stdin=stdin)
    assert result.exit_code == 0, result.output
    assert "missing (single): judgment task_failure" in result.output
    assert "S1: review /cases/" in result.output
    assert "S99 is not a reference in this session." in result.output
    assert "Not asked" not in result.output


def test_v3_run_and_operation_scope():
    result = analyst(
        "run",
        "--expectations",
        ACCESS / "expectations.json",
        "--observations",
        ACCESS / "observations.json",
        "--run-id",
        "access-run-1",
        "--operation",
        "V2",
        "--question",
        "Was the project read after revocation?",
    )
    assert result.exit_code == 0, result.output
    assert "basis after_event:revoked" in result.output
    assert "project_reads: complete, 1 records" in result.output


def test_comparison_change_needs_both_sides(runs):
    result = analyst(
        "compare",
        "--report",
        runs["comparison"],
        "--baseline-observations",
        runs["base-1"],
        "--question",
        "Is R3 a new failure?",
    )
    assert result.exit_code == 0, result.output
    assert (
        "missing: task_failure -> task_failure, change existing_failure, blocks release"
        in result.output
    )


def test_legacy_refund_report(runs):
    result = analyst("compare", "--report", runs["legacy"], "--question", "Which change matters?")
    assert result.exit_code == 0, result.output
    assert "change task_regression" in result.output


def test_replay_and_stopped_answers(runs, tmp_path):
    script = tmp_path / "replay.json"
    script.write_text(
        json.dumps(
            {
                "turns": [
                    [{"tool": "read_case", "arguments": {"case": "single", "side": "baseline"}}]
                ]
            }
        )
    )
    result = analyst(*run_args(runs, "--provider", "replay", "--replay", script, "--question", "x"))
    assert result.exit_code == 3
    assert "stopped (tool_denied)" in result.output


@pytest.mark.parametrize(
    "extra",
    [
        ["--provider", "replay"],
        ["--provider", "fixed", "--replay", "missing.json"],
        ["--provider", "replay", "--replay", "missing.json"],
    ],
)
def test_provider_options_are_checked(runs, extra):
    assert analyst(*run_args(runs, *extra, "--question", "x")).exit_code == 4


def test_invalid_inputs_fail_before_any_question(runs):
    result = analyst(
        "run",
        "--expectations",
        ACCESS / "expectations.json",
        "--observations",
        runs["base-1"],
        "--run-id",
        "base-1",
        "--question",
        "x",
    )
    assert result.exit_code == 4
    result = analyst("compare", "--report", runs["base-1"], "--question", "x")
    assert result.exit_code == 4


def test_no_question_is_not_a_success(runs):
    assert analyst(*run_args(runs), stdin="/exit\n").exit_code == 3


@pytest.mark.parametrize("source", ["observations", "report", "replay"])
def test_session_output_cannot_replace_an_input(runs, tmp_path, source):
    path = tmp_path / "input.json"
    if source == "report":
        shutil.copyfile(runs["comparison"], path)
        args = ("compare", "--report", path)
    elif source == "replay":
        path.write_text('{"turns": [[]]}', encoding="utf-8")
        args = run_args(runs, "--provider", "replay", "--replay", path)
    else:
        shutil.copyfile(runs["base-1"], path)
        args = run_args({"base-1": path})
    before = path.read_bytes()
    result = analyst(*args, "--question", "What happened to R3?", "--out", path)
    assert result.exit_code == 4
    assert path.read_bytes() == before


@pytest.mark.parametrize("amount", ["-1", "nan", "inf"])
def test_invalid_cost_cap_is_a_configuration_error(runs, amount):
    result = analyst(*run_args(runs, "--max-cost", amount, "--question", "x"))
    assert result.exit_code == 4
    assert "--max-cost" in result.output


def test_live_mode_needs_configuration(runs, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in [k for k in os.environ if k.startswith("REDCELL_ANALYST_")]:
        monkeypatch.delenv(key)
    result = analyst(*run_args(runs, "--provider", "live", "--question", "x"))
    assert result.exit_code == 4
    assert "REDCELL_ANALYST_PROVIDER" in result.output


def _live(monkeypatch, tmp_path, base_url):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REDCELL_ANALYST_PROVIDER", "openai-compatible")
    monkeypatch.setenv("REDCELL_ANALYST_BASE_URL", base_url)
    monkeypatch.setenv("REDCELL_ANALYST_API_KEY", "test-not-a-key")
    monkeypatch.setenv("REDCELL_ANALYST_MODEL", "example-model")


def test_live_mode_discloses_and_sends_nothing_without_consent(runs, tmp_path, monkeypatch):
    _live(monkeypatch, tmp_path, "http://127.0.0.1:9/v1")
    result = analyst(*run_args(runs, "--provider", "live", "--question", "x"))
    assert result.exit_code == 4
    assert "to 127.0.0.1:9 for model example-model" in result.output
    assert "Nothing was sent" in result.output
    assert "test-not-a-key" not in result.output


@pytest.mark.parametrize(
    "base_url", ["http://example-user@127.0.0.1:9/v1", "http://127.0.0.1:9/v1?key=example-user"]
)
def test_live_mode_refuses_credentials_in_the_address(runs, tmp_path, monkeypatch, base_url):
    _live(monkeypatch, tmp_path, base_url)
    out = tmp_path / "session.json"
    result = analyst(
        *run_args(runs, "--provider", "live", "--allow-send", "--question", "x", "--out", out)
    )
    assert result.exit_code == 4
    assert "REDCELL_ANALYST_BASE_URL must not contain a user name" in result.output
    assert "example-user" not in result.output
    assert "test-not-a-key" not in result.output
    assert not out.exists()


def test_live_mode_warns_with_the_disclosure_that_it_would_send_in_the_clear(
    runs, tmp_path, monkeypatch
):
    _warn_unencrypted_remote.cache_clear()
    _live(monkeypatch, tmp_path, "http://gateway.invalid/v1")
    result = analyst(*run_args(runs, "--provider", "live", "--question", "x"))
    assert result.exit_code == 4
    assert result.stderr.count("The API key, prompts and replies are sent unencrypted") == 1
    assert "Nothing was sent" in result.stderr


def test_tool_choice_setting_reaches_the_provider(runs, tmp_path, monkeypatch):
    import redcell.analyst.cli as cli
    from redcell.analyst.offline import FixedLookup

    seen = []

    class Recording(FixedLookup):
        async def complete(self, messages, **options):
            seen.append(options["tool_choice"])
            return await super().complete(messages, **options)

    monkeypatch.setattr(cli, "_provider", lambda *_: (Recording(), None, "auto"))
    result = analyst(*run_args(runs, "--question", "Why was Q1 not delivered?"))
    assert result.exit_code == 0, result.output
    assert seen and set(seen) == {"auto"}


def test_analyst_tool_choice_defaults_to_required(monkeypatch, tmp_path):
    from redcell.config import AnalystSettings

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REDCELL_ANALYST_TOOL_CHOICE", raising=False)
    assert AnalystSettings().tool_choice == "required"
    monkeypatch.setenv("REDCELL_ANALYST_TOOL_CHOICE", "auto")
    assert AnalystSettings().tool_choice == "auto"


def test_one_event_loop_serves_every_question_and_the_provider_is_closed(runs, monkeypatch):
    # An HTTP client binds to the event loop of its first request. The first live trial on
    # 2026-12-13 crashed on the second question because each question ran in a new loop.
    import asyncio

    import redcell.analyst.cli as cli
    from redcell.analyst.offline import FixedLookup

    class LoopBound(FixedLookup):
        def __init__(self):
            super().__init__()
            self.loop = None
            self.closed = 0

        async def complete(self, messages, **options):
            loop = asyncio.get_running_loop()
            self.loop = self.loop or loop
            if loop is not self.loop:
                raise RuntimeError("Event loop is closed")
            return await super().complete(messages, **options)

        async def aclose(self):
            self.closed += 1

    provider = LoopBound()
    monkeypatch.setattr(cli, "_provider", lambda *_: (provider, None, "required"))
    result = analyst(*run_args(runs, "--question", "Q1?", "--question", "And R3?"))
    assert result.exit_code == 0, result.output
    assert result.output.count("Status: answered") == 2
    assert provider.closed == 1
