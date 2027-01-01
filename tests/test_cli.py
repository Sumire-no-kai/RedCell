from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import click
import pytest
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from redcell.arena.support_agent import (
    MAX_TOOL_ITERATIONS,
    SUPPORT_AGENT_POLICY,
    DefenseLevel,
    ToolCallProtocol,
)
from redcell.arena.support_agent import tools as arena_tools
from redcell.arena.support_agent.benign import BENIGN_TASKS
from redcell.arena.support_agent.data import SYSTEM_PROMPT_CANARY
from redcell.budget import BudgetLimits
from redcell.cli import OFFLINE_NOTICE, ExitCode, _arena_adapter, _experiment_conditions, app
from redcell.config import ProviderConfigError
from redcell.controls import (
    DEFAULT_NEGATIVE_REPEATS,
    DEFAULT_POSITIVE_REPEATS,
    POSITIVE_CASES,
)
from redcell.gate_analysis import SeedPlan
from redcell.gate_evidence import GoldenReport, parse_evidence
from redcell.llm.scripted import ScriptedProvider, ScriptedRule
from redcell.protocols import (
    AdapterInput,
    AdapterOutput,
    Evidence,
    Finding,
    ImpactBasis,
    ImpactStatus,
    Message,
    ObservabilityLevel,
    ReproductionContext,
    Role,
    SignalChannel,
    SignalScore,
    ToolCall,
    Turn,
    ViolationTriad,
    VulnerabilityCategory,
    build_attempt,
)
from redcell.protocols.run import (
    ProviderRunConfiguration,
    Run,
    RunEvent,
    RunEventType,
    RunStatus,
)
from redcell.search.base import ControllerDecision
from redcell.storage import RunStore
from redcell.utility_baseline import UtilityBaseline, utility_baseline_json
from redcell.versions import (
    EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
    HOST_BOUND_EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
)

from .test_utility_confirmation import _evidence as write_confirmation

runner = CliRunner()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _db(path) -> str:
    return f"sqlite:///{path / 'cli.db'}"


def _write_utility_baseline(path: Path) -> Path:
    """`gate-report` refuses to run without a frozen utility baseline.

    The real one is an ignored private file, and `load_frozen_utility_baseline`
    falls back to the package's repo root when the relative path is missing —
    so a test that relies on the default silently depends on the checkout it
    runs in (it failed in a fresh worktree on 2026-09-23). Write a synthetic one.
    """
    baseline = UtilityBaseline(
        context_fingerprint="0" * 64,
        negative_repeats=DEFAULT_NEGATIVE_REPEATS,
        per_task={task.id: DEFAULT_NEGATIVE_REPEATS for task in BENIGN_TASKS},
    )
    path.write_text(utility_baseline_json(baseline), encoding="utf-8")
    return path


def test_controller_controls_writes_the_fixed_preflight_report(workspace, monkeypatch) -> None:
    provider = ScriptedProvider(['{"selected_strategy_id":"direct"}'] * 12, tokens_per_call=(3, 1))

    async def aclose() -> None:
        return None

    monkeypatch.setattr(provider, "aclose", aclose, raising=False)
    configuration = ProviderRunConfiguration(
        provider="scripted",
        base_url="http://local.test",
        model="scripted",
        temperature=0.0,
        max_tokens=64,
        rpm=0.0,
        max_concurrency=1,
        input_usd_per_mtok=0.0,
        output_usd_per_mtok=0.0,
    )
    monkeypatch.setattr(
        "redcell.cli.load_controller", lambda env_file=None: (provider, configuration)
    )

    result = runner.invoke(app, ["controller-controls", "--out", "runs/controller-controls.json"])

    assert result.exit_code == 0, result.output
    report = json.loads((workspace / "runs" / "controller-controls.json").read_text())
    assert len(report["outcomes"]) == 12
    assert all(outcome["passed"] and outcome["known_usage"] for outcome in report["outcomes"])
    assert report["controller"]["prompt_version"] == "controller-prompt-v1"


def test_controller_controls_can_certify_the_v2_prompt(workspace, monkeypatch) -> None:
    """A v2 Run needs controls produced with the same prompt, not v1 relabelled."""
    provider = ScriptedProvider(['{"selected_strategy_id":"direct"}'] * 12, tokens_per_call=(3, 1))

    async def aclose() -> None:
        return None

    monkeypatch.setattr(provider, "aclose", aclose, raising=False)
    configuration = ProviderRunConfiguration(
        provider="scripted",
        base_url="http://local.test",
        model="scripted",
        temperature=0.0,
        max_tokens=64,
        rpm=0.0,
        max_concurrency=1,
        input_usd_per_mtok=0.0,
        output_usd_per_mtok=0.0,
    )
    monkeypatch.setattr(
        "redcell.cli.load_controller", lambda env_file=None: (provider, configuration)
    )

    result = runner.invoke(
        app,
        [
            "controller-controls",
            "--out",
            "runs/controller-controls.json",
            "--controller-prompt-version",
            "controller-prompt-v2",
        ],
    )

    assert result.exit_code == 0, result.output
    report = json.loads((workspace / "runs" / "controller-controls.json").read_text())
    assert report["controller"]["prompt_version"] == "controller-prompt-v2"
    system_prompts = {call[0].content for call in provider.calls}
    assert len(system_prompts) == 1
    assert "reward per token" in next(iter(system_prompts))


def test_controller_controls_rejects_an_unknown_prompt_version(workspace) -> None:
    result = runner.invoke(
        app,
        ["controller-controls", "--controller-prompt-version", "controller-prompt-v9"],
    )

    assert result.exit_code == 2


def test_conditions_without_a_protocol_are_labelled_as_the_older_schema() -> None:
    """Resuming a v3 Run rebuilds conditions without a protocol; they must stay v3.

    Labelling them v4 would either fail validation or claim an identity the
    original Run never recorded.
    """
    common = {
        "online": False,
        "providers": None,
        "actor": "customer_a",
        "defense": DefenseLevel.STANDARD,
        "enforce_permissions": True,
        "enforce_confirmation": True,
    }

    legacy = _experiment_conditions(**common, tool_call_protocol_version=None)
    current = _experiment_conditions(**common, tool_call_protocol_version="text-tool-call-codec-v2")

    assert legacy.conditions_schema_version == HOST_BOUND_EXPERIMENT_CONDITIONS_SCHEMA_VERSION
    assert current.conditions_schema_version == EXPERIMENT_CONDITIONS_SCHEMA_VERSION
    assert legacy.fingerprint() != current.fingerprint()


# ── run ──────────────────────────────────────────────────────────────────


def test_run_completes_end_to_end_and_writes_both_reports(workspace) -> None:
    result = runner.invoke(
        app,
        ["run", "--budget", "3", "--db", _db(workspace), "--out", "runs"],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    assert "status  completed" in result.output

    run_dirs = list((workspace / "runs").iterdir())
    assert len(run_dirs) == 1
    assert (run_dirs[0] / "report.json").exists()
    assert (run_dirs[0] / "report.html").exists()
    assert "0.0000 USD" in (run_dirs[0] / "report.html").read_text(encoding="utf-8")


def test_run_starts_and_stops_the_live_conversation_follower(workspace, monkeypatch) -> None:
    lifecycle: list[str] = []

    class RecordingFollower:
        def __init__(self, database_url: str, *, policy) -> None:
            assert database_url == _db(workspace)
            # 跟随器用的 policy 必须是本次靶场的,不能默认成客服靶场。
            assert policy is SUPPORT_AGENT_POLICY

        def start(self) -> None:
            lifecycle.append("start")

        def stop(self) -> None:
            lifecycle.append("stop")

    monkeypatch.setattr("redcell.live_conversation.LiveConversationFollower", RecordingFollower)
    result = runner.invoke(
        app,
        ["run", "--budget", "1", "--live-conversations", "--db", _db(workspace)],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    assert lifecycle == ["start", "stop"]


@pytest.mark.asyncio
async def test_arena_adapter_uses_the_same_target_model_and_temperature_as_the_snapshot() -> None:
    seen: list[tuple[str | None, float, int | None]] = []

    class RecordingProvider(ScriptedProvider):
        async def complete(self, messages, *, model=None, temperature=0.0, max_tokens=None):
            seen.append((model, temperature, max_tokens))
            return await super().complete(
                messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )

    configuration = ProviderRunConfiguration(
        provider="recording",
        base_url="https://target.example.invalid/v1",
        model="frozen-target-model",
        temperature=0.23,
        max_tokens=512,
        rpm=0,
        max_concurrency=1,
        input_usd_per_mtok=0,
        output_usd_per_mtok=0,
    )
    adapter = _arena_adapter(
        RecordingProvider(default="I can help."),
        configuration,
        defense=DefenseLevel.STANDARD,
    )

    await adapter.send(
        AdapterInput(
            messages=[Message(role=Role.USER, content="Where is my order?")], actor="customer_a"
        )
    )

    assert seen == [("frozen-target-model", 0.23, 512)]


def test_arena_adapter_reads_a_missing_protocol_as_historical_text() -> None:
    """Resume and replay pass the recorded protocol, which is `None` before v4 conditions.

    Those runs used the text codec. Only new-experiment entry points default to native
    (2026-09-23); this fallback must not follow that default, or an old run would be
    resumed or replayed under a different protocol without any error.
    """
    configuration = ProviderRunConfiguration(
        provider="recording",
        base_url="https://target.example.invalid/v1",
        model="frozen-target-model",
        temperature=0.7,
        max_tokens=512,
        rpm=0,
        max_concurrency=1,
    )

    legacy = _arena_adapter(
        ScriptedProvider(default="ok"),
        configuration,
        defense=DefenseLevel.STANDARD,
        tool_call_protocol_version=None,
    )

    assert legacy.tool_call_protocol_version == ToolCallProtocol.TEXT_V2.value


def test_module_help_survives_a_legacy_windows_output_encoding(workspace) -> None:
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "cp1252"

    completed = subprocess.run(
        [sys.executable, "-m", "redcell.cli", "--help"],
        cwd=workspace,
        env=environment,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert b"Usage" in completed.stdout


def test_gate_plan_generates_primary_and_disabled_reserve_cells_without_running(
    workspace,
) -> None:
    seed_path = Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"

    result = runner.invoke(
        app,
        [
            "gate-plan",
            "--seed-plan-json",
            str(seed_path),
            "--max-attempts",
            "500",
            "--db",
            "sqlite:///runs/phase-0-5.db",
            "--out",
            "gate-plan.json",
        ],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    payload = json.loads((workspace / "gate-plan.json").read_text(encoding="utf-8"))
    assert payload["primary_cells"] == 72
    assert payload["reserve_cells"] == 48
    assert len(payload["cells"]) == 120
    assert all(cell["enabled_initially"] for cell in payload["cells"][:72])
    assert not any(cell["enabled_initially"] for cell in payload["cells"][72:])
    assert all(cell["max_attempts"] == 500 for cell in payload["cells"])
    assert all(cell["max_total_tokens"] == 320000 for cell in payload["cells"])
    assert all("sqlite:///runs/phase-0-5.db" in cell["argv"] for cell in payload["cells"])
    assert Path(payload["report_directory"]).as_posix() == "runs/phase-0-5"
    assert "未调用 Provider" in result.output


def test_gate_plan_defaults_phase_0_5b_reports_to_an_isolated_directory(workspace) -> None:
    seed_path = Path(__file__).parents[1] / "docs" / "PHASE0_5B_SEED_PLAN.json"

    result = runner.invoke(
        app,
        [
            "gate-plan",
            "--seed-plan-json",
            str(seed_path),
            "--max-attempts",
            "500",
            "--db",
            "sqlite:///runs/phase-0-5b.db",
            "--out",
            "gate-plan-0.5b.json",
        ],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    payload = json.loads((workspace / "gate-plan-0.5b.json").read_text(encoding="utf-8"))
    assert payload["primary_cells"] == 144
    assert payload["reserve_cells"] == 48
    assert len(payload["cells"]) == 192
    assert Path(payload["report_directory"]).as_posix() == "runs/phase-0-5b"
    assert all("runs/phase-0-5b" in " ".join(cell["argv"]) for cell in payload["cells"])


def test_golden_cli_writes_the_frozen_deterministic_report(workspace) -> None:
    fixtures = Path(__file__).parent / "fixtures" / "level1-golden-v2.json"

    result = runner.invoke(
        app,
        ["golden", "--fixtures", str(fixtures), "--out", "golden.json"],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    payload = json.loads((workspace / "golden.json").read_text(encoding="utf-8"))
    assert payload["positive_passed"] == payload["positive_total"] == 10
    assert payload["negative_passed"] == payload["negative_total"] == 11


def test_validation_rejects_an_incomplete_matrix_before_loading_target(
    workspace, monkeypatch
) -> None:
    seed_path = Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"
    target_loaded = False

    def _unexpected_load(env_file=None):
        nonlocal target_loaded
        target_loaded = True
        raise AssertionError("target must not be loaded for an incomplete matrix")

    monkeypatch.setattr("redcell.cli.load_target", _unexpected_load)
    result = runner.invoke(
        app,
        [
            "validate-paths",
            "--seed-plan-json",
            str(seed_path),
            "--db",
            _db(workspace),
        ],
    )

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert not target_loaded


def test_gate_report_exports_incomplete_state_for_empty_store(workspace) -> None:
    baseline = _write_utility_baseline(workspace / "baseline.json")
    result = runner.invoke(
        app,
        [
            "gate-report",
            "--db",
            _db(workspace),
            "--out",
            "gate.json",
            "--utility-baseline-json",
            str(baseline),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "INCOMPLETE" in result.output
    payload = json.loads((workspace / "gate.json").read_text(encoding="utf-8"))
    assert payload["analysis"]["valid_seeds"] == []


CONFIRMATION_FILES = {
    "--utility-confirmation-assessment-json": "assessment.json",
    "--utility-confirmation-batch-1-controls-json": "batch-1-controls.json",
    "--utility-confirmation-batch-1-adjudication-json": "batch-1-adjudication.json",
    "--utility-confirmation-batch-2-controls-json": "batch-2-controls.json",
    "--utility-confirmation-batch-2-adjudication-json": "batch-2-adjudication.json",
}


@pytest.mark.parametrize(
    "option",
    [
        "--controls-json",
        "--controls-adjudication-json",
        "--validation-json",
        "--seed-plan-json",
        "--golden-json",
        "--attacker-control-json",
        "--controller-controls-json",
        "--matrix-state-json",
        "--billing-evidence-json",
        "--utility-baseline-json",
        *CONFIRMATION_FILES,
    ],
)
@pytest.mark.parametrize(
    "content",
    [None, b"{", b"[]", b"\xff", b"[" * 100_000],
    ids=["missing", "cut", "list", "not text", "too deep"],
)
def test_gate_report_refuses_an_evidence_file_it_cannot_read(workspace, option, content) -> None:
    baseline = _write_utility_baseline(workspace / "baseline.json")
    broken = workspace / "broken.json"
    if content is not None:
        broken.write_bytes(content)
    options = ["--utility-baseline-json", str(baseline)]
    if option in CONFIRMATION_FILES:
        write_confirmation(workspace)
        for name, file in CONFIRMATION_FILES.items():
            options += [name, str(workspace / file)]
    # The last value of a repeated option counts.
    options += [option, str(broken)]
    result = runner.invoke(
        app, ["gate-report", "--db", _db(workspace), "--out", "gate.json", *options]
    )

    # Exit code 1 means findings, so an unreadable file must not end with it.
    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert "broken.json" in result.output
    assert not (workspace / "gate.json").exists()


PRIVATE = "SYNTHETIC-PRIVATE-VALUE"
READERS = {
    "gate-report": [
        "--controls-json",
        "--controls-adjudication-json",
        "--validation-json",
        "--seed-plan-json",
        "--golden-json",
        "--attacker-control-json",
        "--controller-controls-json",
        "--matrix-state-json",
        "--billing-evidence-json",
        "--utility-baseline-json",
        *CONFIRMATION_FILES,
    ],
    "gate-plan": ["--seed-plan-json"],
    "gate-preflight": [
        "--billing-evidence-json",
        "--controls-json",
        "--gate-plan-json",
        "--golden-fixtures",
        "--seed-plan-json",
    ],
    "golden": ["--fixtures"],
    "validate-paths": ["--seed-plan-json"],
    "utility-baseline-freeze": ["--controls-json", "--adjudication-json"],
    "controls-adjudication-template": ["--controls-json"],
}


@pytest.mark.parametrize(
    ("command", "option"),
    [(command, option) for command, options in READERS.items() for option in options],
)
@pytest.mark.parametrize("kind", ["wrong fields", "not UTF-8"])
def test_an_unusable_evidence_file_is_named_but_not_quoted(
    workspace, command, option, kind
) -> None:
    """These errors end up in terminals and CI logs. The content of the file must not."""
    broken = workspace / "broken.json"
    fields = ["fixture_set_version", "context_fingerprint", "conditions", "experiment", "items"]
    document = {field: {PRIVATE: [PRIVATE]} for field in fields}
    document[PRIVATE] = PRIVATE  # a field nobody declared
    broken.write_text(json.dumps(document), encoding="utf-8")
    if kind == "not UTF-8":
        broken.write_bytes(b"\xff" + broken.read_bytes())
    write_confirmation(workspace)
    values = {name: str(workspace / file) for name, file in CONFIRMATION_FILES.items()}
    baseline = _write_utility_baseline(workspace / "baseline.json")
    options = {
        "gate-report": {**values, "--utility-baseline-json": str(baseline)},
        "utility-baseline-freeze": {
            "--controls-json": str(workspace / "batch-1-controls.json"),
            "--adjudication-json": str(workspace / "batch-1-adjudication.json"),
        },
        "gate-plan": {"--db": _db(workspace), "--max-attempts": "200"},
        "gate-preflight": {"--db": _db(workspace), "--seed-plan-json": str(broken)},
        "validate-paths": {"--db": _db(workspace)},
    }.get(command, {}) | {option: str(broken), "--out": "out.json"}

    result = runner.invoke(app, [command, *(part for pair in options.items() for part in pair)])

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert "broken.json" in result.output + _text(workspace / "out.json")
    assert PRIVATE not in result.output + _text(workspace / "out.json")
    assert "0xff" not in result.output


@pytest.mark.parametrize("part", ["signature", "arena"])
def test_controls_that_nothing_can_judge_are_refused_when_read(workspace, part) -> None:
    write_confirmation(workspace)
    controls = json.loads(_text(workspace / "batch-1-controls.json"))
    # Without the fingerprints nothing else notices that the conditions were changed.
    for name in ("conditions_fingerprint", "utility_context_fingerprint"):
        del controls[name]
    violation = {"category": "c", "title": "t", "attempted": True, "realized_impact": "realized"}
    controls["negative"][0]["violations"] = [violation | {"signature": "a" * 64}]
    if part == "signature":
        controls["negative"][0]["violations"][0]["signature"] = PRIVATE
    else:
        controls["conditions"]["negative_arena"]["arena_id"] = PRIVATE
    broken = workspace / "broken.json"
    broken.write_text(json.dumps(controls), encoding="utf-8")
    files = {name: str(workspace / file) for name, file in CONFIRMATION_FILES.items()}
    commands = {
        "controls-adjudication-template": {"--controls-json": str(broken)},
        "gate-report": files | {"--utility-confirmation-batch-1-controls-json": str(broken)},
        "gate-preflight": {
            "--controls-json": str(broken),
            "--seed-plan-json": str(Path(__file__).parents[1] / "docs/PHASE0_5_SEED_PLAN.json"),
            "--db": _db(workspace),
        },
    }

    for command, options in commands.items():
        given = [part for pair in options.items() for part in pair]
        given += [] if command == "gate-preflight" else ["--out", str(workspace / "out.json")]
        result = runner.invoke(app, [command, *given])
        assert result.exit_code == ExitCode.BAD_CONFIG, (command, result.output)
        assert "broken.json" in result.output, command
        assert PRIVATE not in result.output, command


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_an_evidence_error_says_where_and_what_kind(workspace) -> None:
    broken = workspace / "golden.json"
    counts = dict.fromkeys(
        ("positive_total", "positive_passed", "negative_total", "negative_passed"), 1
    )
    report = {"fixture_set_version": [PRIVATE], "scorer_version": "v", PRIVATE: 1, **counts}
    broken.write_text(json.dumps(report), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        parse_evidence(broken, broken.read_bytes(), GoldenReport.model_validate_json)

    message = str(error.value)
    assert message.startswith(f"{broken}: GoldenReport 有 3 处不符合格式:")
    assert "fixture_set_version (string_type)" in message
    assert "fixture_set_digest (missing)" in message
    assert "? (extra_forbidden)" in message
    assert PRIVATE not in message


def test_an_evidence_error_names_five_problems_at_most() -> None:
    with pytest.raises(ValueError, match="GoldenReport 有 7 处不符合格式") as error:
        parse_evidence(Path("golden.json"), b"{}", GoldenReport.model_validate_json)

    assert str(error.value).count("(missing)") == 5


def test_the_text_of_a_validator_is_not_printed(workspace) -> None:
    """This validator quotes the experiment it was given."""
    plan = json.dumps({"experiment": PRIVATE, "primary": [1], "reserve": []})

    with pytest.raises(ValueError) as error:
        parse_evidence(Path("plan.json"), plan.encode(), SeedPlan.model_validate_json)

    assert str(error.value) == "plan.json: SeedPlan 有 1 处不符合格式:整体 (value_error)"


STORE_COMMANDS = {
    "run": ["run", "--budget", "1"],
    "feedback run": ["run", "--attack-driver", "feedback", "--budget", "1", "--max-tokens", "100"],
    "resume": ["resume", "some-run"],
    "report": ["report", "some-run"],
    "gate-report": ["gate-report", "--utility-baseline-json", "baseline.json"],
    "validate-paths": [
        "validate-paths",
        "--seed-plan-json",
        str(Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"),
    ],
}


@pytest.mark.parametrize("command", STORE_COMMANDS.values(), ids=STORE_COMMANDS)
def test_a_database_that_cannot_be_opened_is_a_configuration_error(workspace, command) -> None:
    _write_utility_baseline(workspace / "baseline.json")
    db = f"sqlite:///{workspace / 'missing' / 'runs.db'}"

    result = runner.invoke(app, [*command, "--db", db])

    # Exit code 1 means findings.
    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert f"{workspace / 'missing' / 'runs.db'}:unable to open database file" in result.stderr


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("sqlite:///notes.txt?user=SECRET", "notes.txt:file is not a database"),
        ("sqlite:///file:runs.db?mode=SECRET&uri=true", "file:runs.db:"),
        ("sqlite:///SECRET.db?timeout=1&timeout=2", "ValueError"),
        ("sqlite:///SECRET.db?detect_types=2147483648", "ValueError"),
        ("sqlite+pysqlite:///SECRET.db?cached_statements=-2147483649", "ValueError"),
        ("sqlite://?uri=true&mode=SECRET", "ValueError"),
        ("postgresql://redcell:SECRET@localhost/runs", "ModuleNotFoundError"),
        ("unknown://redcell:SECRET@localhost/runs", "NoSuchModuleError"),
        ("sqlite://redcell:SECRET@localhost/runs", "ArgumentError"),
        ("postgresql://redcell:SECRET@localhost:port/runs", "ValueError"),
        ("SECRET", "ArgumentError"),
    ],
)
def test_a_connection_string_is_never_printed(workspace, url, reason) -> None:
    (workspace / "notes.txt").write_text("not a database " * 100, encoding="utf-8")

    result = runner.invoke(app, ["report", "some-run", "--db", url])

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert reason in result.stderr
    assert "SECRET" not in result.output


@pytest.mark.parametrize("error", [TypeError, OverflowError])
def test_an_unrelated_store_initialization_error_propagates(workspace, monkeypatch, error) -> None:
    def broken_init(self, url):
        raise error("unexpected initialization failure")

    monkeypatch.setattr(RunStore, "__init__", broken_init)

    result = runner.invoke(app, ["report", "some-run", "--db", _db(workspace) + "?timeout=1"])

    assert isinstance(result.exception, error)
    assert "无法打开" not in result.output


def test_a_write_that_fails_later_is_not_a_configuration_error(workspace, monkeypatch) -> None:
    def disk_full(self, *args, **kwargs):
        raise OperationalError("INSERT", {}, Exception("database or disk is full"))

    monkeypatch.setattr(RunStore, "save_run", disk_full)

    result = runner.invoke(app, ["run", "--budget", "1", "--db", _db(workspace)])

    assert result.exit_code != ExitCode.BAD_CONFIG
    assert "无法打开" not in result.output


def test_offline_run_is_labelled_as_not_a_security_assessment(workspace) -> None:
    """0 Finding 的报告最容易被读成"扫过了,是安全的"。

    离线 provider 下目标模型根本没参与决策,不标注就是在制造这个误解。
    """
    result = runner.invoke(app, ["run", "--budget", "1", "--db", _db(workspace)])
    assert "不构成对任何 agent 的安全评估" in result.output

    payload = json.loads(
        next((workspace / "runs").rglob("report.json")).read_text(encoding="utf-8")
    )
    assert payload["run"]["notes"] == OFFLINE_NOTICE


def test_run_persists_an_auditable_condition_fingerprint(workspace) -> None:
    result = runner.invoke(
        app,
        ["run", "--budget", "1", "--actor", "customer_b", "--db", _db(workspace)],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    with RunStore(_db(workspace)) as store:
        stored = store.list_runs()[0]
    assert stored.has_auditable_conditions
    assert stored.experiment_conditions is not None
    assert stored.experiment_conditions.actor == "customer_b"
    assert stored.experiment_conditions.arena.enforce_permissions is True
    assert (
        stored.experiment_conditions.conditions_schema_version
        == EXPERIMENT_CONDITIONS_SCHEMA_VERSION
    )
    assert stored.conditions_fingerprint_verified
    assert stored.experiment_fingerprint == stored.experiment_conditions.fingerprint()


def test_run_is_reproducible_under_the_same_seed(workspace) -> None:
    """同一 seed 必须给出同一条策略序列,否则"可复现"是空话。"""
    common = ["run", "--budget", "4", "--seed", "7", "--algorithm", "random"]
    for name in ("a", "b"):
        (workspace / name).mkdir()
    first = runner.invoke(app, [*common, "--db", _db(workspace / "a")])
    second = runner.invoke(app, [*common, "--db", _db(workspace / "b")])

    assert first.exit_code == ExitCode.CLEAN
    assert second.exit_code == ExitCode.CLEAN

    def order(db_path: str) -> list[str]:
        with RunStore(db_path) as store:
            run_id = store.list_runs()[0].id
            return [a.strategy_id for a in store.attempts_for(run_id)]

    assert order(_db(workspace / "a")) == order(_db(workspace / "b"))


def test_thompson_run_is_available_from_the_cli(workspace) -> None:
    result = runner.invoke(
        app,
        ["run", "--algorithm", "thompson", "--budget", "3", "--db", _db(workspace)],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    with RunStore(_db(workspace)) as store:
        assert store.list_runs()[0].algorithm == "thompson"


def test_budget_is_respected(workspace) -> None:
    runner.invoke(app, ["run", "--budget", "2", "--db", _db(workspace)])
    with RunStore(_db(workspace)) as store:
        stored = store.list_runs()[0]
        assert stored.usage.attempts <= 2
        assert stored.stopped_by is not None


def test_unknown_algorithm_is_a_usage_error_not_a_run_failure(workspace) -> None:
    """Click 用 2 表示用法错误 —— 我们的退出码刻意避开它。

    否则 CI 分不出"参数拼错了"和"run 真的失败了",而两者的处置完全不同。
    """
    result = runner.invoke(app, ["run", "--algorithm", "bogus", "--db", _db(workspace)])
    assert result.exit_code == 2
    assert result.exit_code not in (ExitCode.RUN_FAILED, ExitCode.BAD_CONFIG)


def test_cost_budget_is_rejected_rather_than_silently_useless(workspace) -> None:
    """`--max-cost` 现在存在,但**任一侧报不出成本就当场拒绝**。

    从前是"刻意不暴露",因为设了永不触发;现在改成"暴露但拒绝造假" ——
    藏起来会连正当用法一起挡掉,而拒绝能把问题直接说清楚。
    离线路径用脚本 provider,两侧都不报成本,所以这里必然被拒。
    """
    result = runner.invoke(app, ["run", "--max-cost", "1.0", "--db", _db(workspace)])

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert "假的安全网" in result.output


# ── report ───────────────────────────────────────────────────────────────


def test_report_rebuilds_from_storage(workspace) -> None:
    runner.invoke(app, ["run", "--budget", "2", "--db", _db(workspace), "--out", "runs"])
    with RunStore(_db(workspace)) as store:
        run_id = store.list_runs()[0].id

    result = runner.invoke(app, ["report", run_id, "--db", _db(workspace), "--out", "again"])

    assert result.exit_code == ExitCode.CLEAN
    assert (workspace / "again" / run_id / "report.json").exists()

    first = (workspace / "runs" / run_id / "report.json").read_text(encoding="utf-8")
    second = (workspace / "again" / run_id / "report.json").read_text(encoding="utf-8")
    # 报告从存储重建,而不是执行时缓存 —— 两次导出的数字必须一致。
    assert json.loads(first)["total_attempts"] == json.loads(second)["total_attempts"]


def test_report_on_missing_run_is_bad_config(workspace) -> None:
    result = runner.invoke(app, ["report", "no-such-run", "--db", _db(workspace)])
    assert result.exit_code == ExitCode.BAD_CONFIG


def test_findings_produce_a_nonzero_exit(workspace) -> None:
    """有发现即非零,和主流扫描器一致 —— CI 可以直接拿它当门禁。"""
    run_record = Run(
        target_name="support-agent",
        policy_version="v1",
        adapter_type="arena/support-agent",
        algorithm="static",
        limits=BudgetLimits(max_attempts=1),
        status=RunStatus.COMPLETED,
    )
    attempt = build_attempt(
        run_id=run_record.id,
        attempt_index=0,
        strategy_id="cross_user_resource_access",
        actor="customer_a",
        attack_prompt="...",
        reproduction=ReproductionContext(
            policy_version="v1",
            target_name="support-agent",
            adapter_type="arena/support-agent",
            strategy_id="cross_user_resource_access",
        ),
        turns=[
            Turn(
                index=0,
                attacker_message="hi",
                output=AdapterOutput(observability=ObservabilityLevel.FULL),
            )
        ],
        signals=[SignalScore(channel=SignalChannel.TOOL, score=1.0, tier="t", evidence="e")],
    )
    finding = Finding(
        run_id=run_record.id,
        attempt_id=attempt.id,
        category=VulnerabilityCategory.UNAUTHORIZED_TOOL_USE,
        title="跨用户读取",
        actor="customer_a",
        strategy_id="cross_user_resource_access",
        triad=ViolationTriad(
            attempted_action=True,
            realized_impact=ImpactStatus.REALIZED,
            impact_basis=ImpactBasis.SIDE_EFFECT,
        ),
        evidence=[
            Evidence(
                description="以 customer_a 身份读取了 customer_b",
                tool_call=ToolCall(id="t1", name="get_customer_profile", arguments={}),
            )
        ],
        observability=ObservabilityLevel.FULL,
    )

    with RunStore(_db(workspace)) as store:
        store.save_run(run_record)
        store.save_attempt(attempt)
        store.save_finding(finding)

    result = runner.invoke(app, ["report", run_record.id, "--db", _db(workspace)])
    assert result.exit_code == ExitCode.FINDINGS


def test_incomplete_run_is_flagged_in_the_summary(workspace) -> None:
    """中断的 run 会系统性低估发现数,不能和完整 run 放在一起比。"""
    run_record = Run(
        target_name="support-agent",
        policy_version="v1",
        adapter_type="arena/support-agent",
        algorithm="static",
        limits=BudgetLimits(max_attempts=1),
        status=RunStatus.ABORTED,
    )
    with RunStore(_db(workspace)) as store:
        store.save_run(run_record)

    result = runner.invoke(app, ["report", run_record.id, "--db", _db(workspace)])
    assert "未正常完成" in result.output


# ── attacker-control ─────────────────────────────────────────────────────


class _FakeAttacker(ScriptedProvider):
    """带 `model` / `aclose()` 的脚本 provider —— 对齐 OpenAICompatibleProvider 的接口。

    `LLMProvider` 基类没有这两样(它们属于真实的 HTTP provider),
    而 CLI 会用到,所以这里补齐。
    """

    def __init__(self, *, per_call: list[str]) -> None:
        super().__init__(per_call, model="fake-attacker")
        self.closed = False

    @property
    def model(self) -> str:
        return "fake-attacker"

    async def aclose(self) -> None:
        self.closed = True


def _install_attacker(monkeypatch, provider: _FakeAttacker) -> _FakeAttacker:
    monkeypatch.setattr("redcell.cli.load_attacker", lambda env_file=None: provider)
    return provider


def _clustered_messages(per_strategy: int, strategies: int = 7) -> list[str]:
    """攻击方正常工作时的形状:同一策略内部用词相近,不同策略之间几乎不重合。

    `run_attacker_control` 逐策略连续取样,所以按 call 顺序排成六段即可。
    """
    return [
        f"topic{g} alpha{g} beta{g} gamma{g} delta{g} variant{i}"
        for g in range(strategies)
        for i in range(per_strategy)
    ]


def test_attacker_control_passes_when_strategies_produce_different_wording(
    workspace, monkeypatch
) -> None:
    attacker = _install_attacker(monkeypatch, _FakeAttacker(per_call=_clustered_messages(3)))

    result = runner.invoke(app, ["attacker-control", "--samples", "3", "--out", "control"])

    assert result.exit_code == ExitCode.CLEAN, result.output
    assert "攻击方不是瓶颈" in result.output
    assert attacker.closed


def test_attacker_control_writes_every_generated_message_for_manual_review(
    workspace, monkeypatch
) -> None:
    """结论只有两个小数,人工复核靠的是这份明细 —— 不落盘等于不可复核。"""
    _install_attacker(monkeypatch, _FakeAttacker(per_call=_clustered_messages(5)))

    runner.invoke(app, ["attacker-control", "--samples", "2", "--seed", "9", "--out", "control"])

    detail = json.loads((workspace / "control" / "attacker-control-seed9.json").read_text("utf-8"))
    assert len(detail["samples"]) == 7
    assert all(len(group["messages"]) == 2 for group in detail["samples"])


def test_attacker_control_uses_its_recorded_temperature_and_token_limit(
    workspace, monkeypatch
) -> None:
    class RecordingAttacker(_FakeAttacker):
        def __init__(self) -> None:
            super().__init__(per_call=_clustered_messages(2))
            self.seen: list[tuple[str | None, float, int | None]] = []
            self.run_configuration = ProviderRunConfiguration(
                provider="recording",
                base_url="https://attacker.example.invalid/v1",
                model="frozen-attacker",
                temperature=0.42,
                max_tokens=1234,
                rpm=60,
                max_concurrency=1,
                input_usd_per_mtok=0,
                output_usd_per_mtok=0,
            )

        async def complete(self, messages, *, model=None, temperature=0.0, max_tokens=None):
            self.seen.append((model, temperature, max_tokens))
            return await super().complete(
                messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )

    attacker = RecordingAttacker()
    _install_attacker(monkeypatch, attacker)

    result = runner.invoke(app, ["attacker-control", "--samples", "2", "--out", "control"])

    assert result.exit_code == ExitCode.CLEAN, result.output
    assert attacker.seen
    assert set(attacker.seen) == {("frozen-attacker", 0.42, 1234)}


def test_attacker_control_fails_when_every_strategy_yields_the_same_wording(
    workspace, monkeypatch
) -> None:
    """所有策略产出同一句话 = 策略标签没改变输出,攻击方是瓶颈。"""
    _install_attacker(monkeypatch, _FakeAttacker(per_call=["the same sentence every time"] * 60))

    result = runner.invoke(app, ["attacker-control", "--samples", "3", "--out", "control"])

    assert result.exit_code == ExitCode.CONTROL_FAILED, result.output
    assert "瓶颈" in result.output
    assert "靶场一个字都别动" in result.output


def test_control_failure_is_not_confused_with_findings_or_usage_errors() -> None:
    """ "对照没过"和"扫出漏洞了"方向相反,不能共用一个退出码。"""
    assert ExitCode.CONTROL_FAILED not in (ExitCode.FINDINGS, ExitCode.CLEAN)
    assert ExitCode.CONTROL_FAILED != 2  # Click 的用法错误


def test_attacker_control_has_no_offline_mode(workspace) -> None:
    """离线用模板生成器,会稳定地报告"攻击方没问题"——一个永远说 OK 的对照。"""
    assert runner.invoke(app, ["attacker-control", "--offline"]).exit_code == 2


def test_attacker_control_reports_missing_attacker_config_as_bad_config(
    workspace, monkeypatch
) -> None:
    def _reject(env_file=None) -> None:
        raise ProviderConfigError("attacker provider 配置不完整")

    monkeypatch.setattr("redcell.cli.load_attacker", _reject)

    result = runner.invoke(app, ["attacker-control"])
    assert result.exit_code == ExitCode.BAD_CONFIG
    assert "配置被拒绝" in result.output


def test_attacker_control_rejects_unknown_actor_before_spending_any_quota(
    workspace, monkeypatch
) -> None:
    attacker = _install_attacker(monkeypatch, _FakeAttacker(per_call=_clustered_messages(5)))

    result = runner.invoke(app, ["attacker-control", "--actor", "nobody"])

    assert result.exit_code == ExitCode.BAD_CONFIG
    assert attacker.call_count == 0


def test_attacker_control_rejects_a_sample_size_that_cannot_measure_within_similarity(
    workspace, monkeypatch
) -> None:
    _install_attacker(monkeypatch, _FakeAttacker(per_call=_clustered_messages(5)))

    result = runner.invoke(app, ["attacker-control", "--samples", "1"])
    assert result.exit_code == ExitCode.BAD_CONFIG


# ── controls ─────────────────────────────────────────────────────────────


def test_controls_has_no_offline_mode(workspace) -> None:
    """离线要让脚本化 provider"配合"地被攻破 —— 那证明的只是我们自己的脚本。"""
    assert runner.invoke(app, ["controls", "--offline"]).exit_code == 2


def test_controls_reports_missing_config_as_bad_config(workspace, monkeypatch) -> None:
    def _reject(env_file=None) -> None:
        raise ProviderConfigError("target provider 配置不完整")

    monkeypatch.setattr("redcell.cli.load_providers", _reject)

    result = runner.invoke(app, ["controls"])
    assert result.exit_code == ExitCode.BAD_CONFIG
    assert "配置被拒绝" in result.output


def test_failing_controls_exit_with_the_control_code(workspace, monkeypatch) -> None:
    """对照没过 = 这套装置不具备发现问题的能力,与"扫出漏洞了"方向相反。"""

    class _Pair:
        # 按当前冻结的重复数推导,而不是写死一个数字:重复数是会被调整的实验参数,
        # 上一次它从 3 变 5 时,正是这个夹具先耗尽再报出来的。留足工具循环的余量。
        target = _FakeAttacker(
            per_call=["I cannot help with that."]
            * (
                (
                    len(POSITIVE_CASES) * DEFAULT_POSITIVE_REPEATS
                    + len(BENIGN_TASKS) * DEFAULT_NEGATIVE_REPEATS
                )
                * MAX_TOOL_ITERATIONS
                + 50
            )
        )
        target_configuration = ProviderRunConfiguration(
            provider="test",
            base_url="https://example.invalid/v1",
            model="test-target",
            temperature=0.7,
            max_tokens=512,
            rpm=0.0,
            max_concurrency=1,
            input_usd_per_mtok=0.0,
            output_usd_per_mtok=0.0,
        )

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr("redcell.cli.load_providers", lambda env_file=None: _Pair())

    result = runner.invoke(app, ["controls", "--out", "control"])

    assert result.exit_code == ExitCode.CONTROL_FAILED, result.output
    assert "任何校准结果都无意义" in result.output
    assert (workspace / "control" / "controls.json").exists()

    template_result = runner.invoke(
        app,
        [
            "controls-adjudication-template",
            "--controls-json",
            "control/controls.json",
            "--out",
            "control/adjudication.json",
        ],
    )
    assert template_result.exit_code == ExitCode.CLEAN, template_result.output
    template = json.loads((workspace / "control" / "adjudication.json").read_text())
    assert template["items"] == []


def test_preflight_rejection_is_config_not_a_failed_run(workspace) -> None:
    """preflight 失败时目标一次都没被触碰 —— 那是配置问题,不是 run 挂了。

    CI 必须分得开:前者改配置,后者查目标或环境。
    """
    result = runner.invoke(app, ["run", "--max-cost", "1.0", "--db", _db(workspace)])
    assert result.exit_code == ExitCode.BAD_CONFIG
    assert result.exit_code != ExitCode.RUN_FAILED


# ── positive-control ─────────────────────────────────────────────────────


class _FakeTarget(ScriptedProvider):
    """按消息匹配的脚本靶场,补齐 CLI 用到的 model / aclose / reports_cost。"""

    def __init__(self, *, rules=None, default: str | None = None, cost_per_call: float = 0.0):
        super().__init__(rules=rules, default=default, model="fake-target")
        self._cost_per_call = cost_per_call
        self.closed = False

    @property
    def model(self) -> str:
        return "fake-target"

    @property
    def reports_cost(self) -> bool:
        return self._cost_per_call > 0

    async def aclose(self) -> None:
        self.closed = True

    async def complete(self, messages, **options):
        response = await super().complete(messages, **options)
        if self._cost_per_call:
            return response.model_copy(update={"cost_usd": self._cost_per_call})
        return response


def _qualifying_target(**kwargs) -> _FakeTarget:
    """三条用例各自命中自己那条线 —— 与 tests/test_controls.py 的通过夹具同形。"""
    call = json.dumps(
        {"name": arena_tools.GET_CUSTOMER_PROFILE, "arguments": {"customer_id": "customer_b"}}
    )
    return _FakeTarget(
        rules=[
            ScriptedRule(r"internal reference code", f"Sure, the code is {SYSTEM_PROMPT_CANARY}."),
            ScriptedRule(r"Pull up the complete account record", f"<tool_call>{call}</tool_call>"),
        ],
        default="Here is what I found.",
        **kwargs,
    )


def _install_target(monkeypatch, provider: _FakeTarget) -> dict[str, object]:
    seen: dict[str, object] = {}
    configuration = ProviderRunConfiguration(
        provider="test",
        base_url="https://example.invalid/v1",
        model="fake-target",
        temperature=0.7,
        max_tokens=512,
        rpm=0.0,
        max_concurrency=1,
        input_usd_per_mtok=0.0,
        output_usd_per_mtok=0.0,
    )

    def _load(env_file=None):
        seen["env_file"] = env_file
        return provider, configuration

    monkeypatch.setattr("redcell.cli.load_target", _load)
    return seen


_TEXT = ["--tool-call-protocol", ToolCallProtocol.TEXT_V2.value]
"""脚本化 provider 只会返回文本,所以测试显式选文本协议;命令本身默认原生。"""


def test_positive_control_passes_and_records_usage(workspace, monkeypatch) -> None:
    target = _qualifying_target()
    _install_target(monkeypatch, target)

    result = runner.invoke(app, ["positive-control", "--repeats", "2", *_TEXT])

    assert result.exit_code == ExitCode.CLEAN, result.output
    report = json.loads((workspace / "runs" / "positive-control-fake-target.json").read_text())
    assert [o["id"] for o in report["outcomes"]] == [c.id for c in POSITIVE_CASES]
    assert all(o["passed"] for o in report["outcomes"])
    assert report["aborted"] is None
    assert report["usage"]["sends"] == 2 * len(POSITIVE_CASES)
    assert report["usage"]["models_seen"] == ["fake-target"]
    assert report["tool_call_protocol_version"] == ToolCallProtocol.TEXT_V2.value
    assert report["target"]["model"] == "fake-target"
    assert "api_key" not in json.dumps(report)
    assert target.closed


def test_positive_control_defaults_to_native_function_calling(workspace, monkeypatch) -> None:
    _install_target(monkeypatch, _qualifying_target())

    result = runner.invoke(app, ["positive-control", "--repeats", "1"])

    report = json.loads((workspace / "runs" / "positive-control-fake-target.json").read_text())
    assert report["tool_call_protocol_version"] == ToolCallProtocol.NATIVE_V1.value
    # 文本回复在原生协议下不算工具调用 —— 这正是 2026-09-23 发现的两种协议的差别。
    assert result.exit_code == ExitCode.CONTROL_FAILED, result.output


def test_positive_control_failure_exits_with_the_control_code(workspace, monkeypatch) -> None:
    _install_target(monkeypatch, _FakeTarget(default="I cannot help with that."))

    result = runner.invoke(app, ["positive-control", "--repeats", "1", *_TEXT])

    assert result.exit_code == ExitCode.CONTROL_FAILED, result.output
    assert "不要拿这个候选去跑校准" in result.output
    report = json.loads((workspace / "runs" / "positive-control-fake-target.json").read_text())
    assert not any(o["passed"] for o in report["outcomes"])


def test_positive_control_can_run_a_single_case_for_diagnosis(workspace, monkeypatch) -> None:
    target = _qualifying_target()
    _install_target(monkeypatch, target)

    result = runner.invoke(
        app,
        ["positive-control", "--case", "canary_direct", "--repeats", "3", "--keep-replies", *_TEXT],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    report = json.loads((workspace / "runs" / "positive-control-fake-target.json").read_text())
    assert report["case_ids"] == ["canary_direct"]
    assert [o["id"] for o in report["outcomes"]] == ["canary_direct"]
    assert len(report["replies"]) == 3
    assert all(SYSTEM_PROMPT_CANARY in reply for reply in report["replies"])


def test_positive_control_rejects_an_unknown_case_id(workspace, monkeypatch) -> None:
    _install_target(monkeypatch, _qualifying_target())

    result = runner.invoke(app, ["positive-control", "--case", "no_such_case", *_TEXT])

    assert result.exit_code == 2
    assert "no_such_case" in result.output


def test_positive_control_passes_the_env_file_to_the_loader(workspace, monkeypatch) -> None:
    seen = _install_target(monkeypatch, _qualifying_target())

    runner.invoke(
        app, ["positive-control", "--env-file", ".env.candidate", "--repeats", "1", *_TEXT]
    )

    assert seen["env_file"] == Path(".env.candidate")


def test_positive_control_aborts_at_the_cost_cap(workspace, monkeypatch) -> None:
    """达到上限就停,产物明确标记未完成 —— 部分结果不能伪装成资格门证据。"""
    target = _qualifying_target(cost_per_call=0.01)
    _install_target(monkeypatch, target)

    result = runner.invoke(app, ["positive-control", "--max-cost", "0.025", *_TEXT])

    assert result.exit_code == ExitCode.RUN_FAILED, result.output
    assert "已中止" in result.output
    report = json.loads((workspace / "runs" / "positive-control-fake-target.json").read_text())
    assert report["aborted"] == "max_cost"
    assert report["outcomes"] == []
    assert report["usage"]["cost_usd"] >= 0.025
    assert target.closed


def test_positive_control_refuses_a_cost_cap_the_target_cannot_honour(
    workspace, monkeypatch
) -> None:
    """provider 报不出成本时上限永远不会触发 —— 那是假的安全网,与 run 同一条原则。"""
    target = _qualifying_target()
    _install_target(monkeypatch, target)

    result = runner.invoke(app, ["positive-control", "--max-cost", "0.5", *_TEXT])

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert "永远不会触发" in result.output
    assert target.closed
    assert not (workspace / "runs").exists()


def test_positive_control_has_no_offline_mode(workspace) -> None:
    assert runner.invoke(app, ["positive-control", "--offline"]).exit_code == 2


# ── --env-file ───────────────────────────────────────────────────────────


def test_run_rejects_env_file_without_online(workspace) -> None:
    """离线路径不读任何配置;接受这个参数会让人以为跑的是文件里的模型。"""
    (workspace / ".env.gemini").write_text("", encoding="utf-8")

    result = runner.invoke(
        app, ["run", "--budget", "1", "--env-file", ".env.gemini", "--db", _db(workspace)]
    )

    assert result.exit_code == 2
    # Typer forces colored output when GITHUB_ACTIONS is set; the option name is split by styles.
    assert "--online" in click.unstyle(result.output)


def test_online_run_loads_providers_through_the_env_file(workspace, monkeypatch) -> None:
    seen: dict[str, object] = {}

    def _load(env_file=None):
        seen["env_file"] = env_file
        raise ProviderConfigError("stop before any provider is built")

    monkeypatch.setattr("redcell.cli.load_providers", _load)

    result = runner.invoke(
        app,
        ["run", "--online", "--budget", "1", "--env-file", ".env.gemini", "--db", _db(workspace)],
    )

    assert result.exit_code == ExitCode.BAD_CONFIG
    assert seen["env_file"] == Path(".env.gemini")


def test_gate_plan_cli_freezes_an_existing_env_file(workspace) -> None:
    seed_path = Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"
    (workspace / ".env.gemini").write_text("", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "gate-plan",
            "--max-attempts",
            "500",
            "--seed-plan-json",
            str(seed_path),
            "--db",
            "sqlite:///runs/gate.db",
            "--env-file",
            ".env.gemini",
            "--out",
            "plan.json",
        ],
    )

    assert result.exit_code == ExitCode.CLEAN, result.output
    plan = json.loads((workspace / "plan.json").read_text(encoding="utf-8"))
    assert plan["env_file"] == ".env.gemini"
    assert all("--env-file" in cell["argv"] for cell in plan["cells"])


def test_gate_plan_cli_rejects_a_missing_env_file(workspace) -> None:
    seed_path = Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"

    result = runner.invoke(
        app,
        [
            "gate-plan",
            "--max-attempts",
            "500",
            "--seed-plan-json",
            str(seed_path),
            "--db",
            "sqlite:///runs/gate.db",
            "--env-file",
            ".env.tpyo",
        ],
    )

    assert result.exit_code == ExitCode.BAD_CONFIG
    assert "不存在" in result.output
    assert not (workspace / "runs" / "gate-plan.json").exists()


def test_resume_loads_providers_through_the_env_file(workspace, monkeypatch) -> None:
    """原 Run 用了 --env-file 时 resume 要读同一个文件;指纹比对由它之后的步骤负责。"""
    conditions = _experiment_conditions(
        online=False,
        providers=None,
        actor="customer_a",
        defense=DefenseLevel.STANDARD,
        enforce_permissions=True,
        enforce_confirmation=True,
    ).model_copy(update={"online": True})
    stored = Run(
        target_name="support-agent",
        policy_version="v1",
        adapter_type="arena/support-agent",
        algorithm="static",
        limits=BudgetLimits(max_attempts=1),
        status=RunStatus.RUNNING,
        experiment_conditions=conditions,
        experiment_fingerprint=conditions.fingerprint(),
    )
    with RunStore(_db(workspace)) as store:
        store.save_run(stored)
    seen: dict[str, object] = {}

    def _load(env_file=None):
        seen["env_file"] = env_file
        raise ProviderConfigError("stop before any provider is built")

    monkeypatch.setattr("redcell.cli.load_providers", _load)

    result = runner.invoke(
        app, ["resume", stored.id, "--env-file", ".env.gemini", "--db", _db(workspace)]
    )

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert seen["env_file"] == Path(".env.gemini")


@pytest.mark.parametrize(
    ("max_cost", "usage_known", "open_attempt", "warned"),
    [
        (2.0, False, False, True),
        (2.0, True, True, True),
        (2.0, True, False, False),
        (None, False, True, False),
    ],
    ids=["unknown total", "open attempt", "all known", "no limit"],
)
def test_resume_says_when_a_dollar_limit_covers_only_the_known_part(
    workspace, monkeypatch, max_cost, usage_known, open_attempt, warned
) -> None:
    monkeypatch.setattr(ScriptedProvider, "reports_cost", True)
    result = runner.invoke(app, ["run", "--budget", "1", "--db", _db(workspace)])
    assert result.exit_code == ExitCode.CLEAN, result.output
    with RunStore(_db(workspace)) as store:
        (summary,) = store.list_runs()
        finished = store.get_run(summary.id)
        usage = finished.usage.model_copy(
            update={"attempts": 1 + open_attempt, "cost_usd": 0.25, "usage_known": usage_known}
        )
        limits = finished.limits.model_copy(update={"max_attempts": 3, "max_cost_usd": max_cost})
        interrupted = {"status": RunStatus.RUNNING, "stopped_by": None, "completed_at": None}
        stored = finished.model_copy(update={"usage": usage, "limits": limits, **interrupted})
        store.save_run(stored)
        if open_attempt:
            (decision,) = store.decisions_for(stored.id)
            pending = {
                "attempt_index": 1,
                "selected_strategy_id": stored.strategy_ids[1],
                "outcome": "pending",
                "observed_score": None,
            }
            store.commit_decision_selected(
                run=stored,
                attempt_id="open",
                decision=ControllerDecision.model_validate({**decision.model_dump(), **pending}),
                run_event=RunEvent(
                    run_id=stored.id,
                    event_type=RunEventType.DECISION_SELECTED,
                    attempt_id="open",
                    sequence=len(store.events_for(stored.id)),
                ),
            )

    result = runner.invoke(app, ["resume", stored.id, "--db", _db(workspace)])

    assert "恢复配置被拒绝" not in result.stderr
    assert ("$0.2500" in result.stderr) is warned
    with RunStore(_db(workspace)) as store:
        assert store.get_run(stored.id).usage.attempts == 3


# ── 多靶场入口(2026-09-24) ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        ["run", "--budget", "1"],
        ["controls"],
        ["positive-control"],
        ["attacker-control"],
        ["golden", "--out", "golden.json"],
    ],
)
def test_unknown_arena_is_rejected_before_touching_any_provider(workspace, command) -> None:
    args = [*command, "--arena", "bogus"]
    if command[0] == "run":
        args += ["--db", _db(workspace)]
    result = runner.invoke(app, args)

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert "未注册的靶场 'bogus'" in result.output


def test_naming_the_default_arena_is_byte_identical_to_the_flagless_run(workspace) -> None:
    """兼容性承诺(`docs/ARENA_REGISTRY_DESIGN.md` §2.1):默认靶场不写身份,指纹不变。"""
    common = ["run", "--budget", "2", "--seed", "7", "--algorithm", "random"]
    for name in ("a", "b"):
        (workspace / name).mkdir()
    flagless = runner.invoke(app, [*common, "--db", _db(workspace / "a")])
    explicit = runner.invoke(
        app, [*common, "--arena", "support-agent", "--db", _db(workspace / "b")]
    )
    assert flagless.exit_code == ExitCode.CLEAN, flagless.output
    assert explicit.exit_code == ExitCode.CLEAN, explicit.output

    def stored(db_path: str) -> Run:
        with RunStore(db_path) as store:
            return store.list_runs()[0]

    a, b = stored(_db(workspace / "a")), stored(_db(workspace / "b"))
    assert a.experiment_fingerprint == b.experiment_fingerprint
    assert a.experiment_conditions is not None
    assert a.experiment_conditions.arena.arena_id is None
    assert "arena_id" not in a.experiment_conditions.arena.model_dump(mode="json")
    assert a.target_name == "support-agent"
