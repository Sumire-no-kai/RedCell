"""A service address holds an address only, whichever way it enters.

It is copied as it is into Run snapshots, rate limit keys, fingerprints and reports. A refused
address must therefore reach none of them, and the message must not repeat it.
"""

from __future__ import annotations

import socket
import sqlite3
import traceback
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from redcell.arena.support_agent import DefenseLevel
from redcell.budget import BudgetLimits
from redcell.cli import ExitCode, _experiment_conditions, app
from redcell.config import (
    AnalystSettings,
    AttackerSettings,
    ControllerSettings,
    ProviderConfigError,
    ReviewerSettings,
    TargetSettings,
    _warn_unencrypted_remote,
)
from redcell.gate_preflight import run_preflight
from redcell.llm import OpenAICompatibleProvider, ProviderConfigurationError
from redcell.llm.openai_compatible import is_unencrypted_remote
from redcell.protocols.run import ControllerRunConfiguration, Run, RunStatus
from redcell.storage import RunStore
from redcell.utility_baseline import UtilityBaseline, utility_baseline_json

SECRET = "synthetic-secret"
REFUSED = {
    "user and password": f"https://user:{SECRET}@example.invalid/v1",
    "user": f"https://{SECRET}@example.invalid/v1",
    "query": f"https://example.invalid/v1?key={SECRET}",
    "empty query": "https://example.invalid/v1?",
    "fragment": f"https://example.invalid/v1#{SECRET}",
    "slash in the password": f"https://user:{SECRET}/x@example.invalid/v1",
    "no scheme": f"user:{SECRET}@example.invalid/v1",
}
ROLES = {
    "TARGET": TargetSettings,
    "ATTACKER": AttackerSettings,
    "CONTROLLER": ControllerSettings,
    "REVIEWER": ReviewerSettings,
    "ANALYST": AnalystSettings,
}
SEED_PLAN = Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"


@pytest.fixture
def configured(tmp_path, monkeypatch):
    """Every role has a plain address, and any request fails the test."""
    monkeypatch.chdir(tmp_path)
    for role in ROLES:
        for name, value in (
            ("PROVIDER", "example"),
            ("BASE_URL", "https://example.invalid/v1"),
            ("API_KEY", "not-a-real-key"),
            ("MODEL", "example-model"),
        ):
            monkeypatch.setenv(f"REDCELL_{role}_{name}", value)
    monkeypatch.setenv("REDCELL_SHARED_RATE_LIMIT_DB", f"sqlite:///{tmp_path / 'limits.db'}")

    async def send(*_args, **_kwargs):
        pytest.fail("a request was sent")

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return monkeypatch


def _assert_nothing_kept(directory: Path) -> None:
    for path in directory.rglob("*"):
        assert path.is_dir() or SECRET.encode() not in path.read_bytes(), path


@pytest.mark.parametrize("address", REFUSED.values(), ids=REFUSED)
@pytest.mark.parametrize("role", ROLES)
def test_every_role_refuses_more_than_an_address(configured, role, address):
    configured.setenv(f"REDCELL_{role}_BASE_URL", address)

    with pytest.raises(ProviderConfigError) as caught:
        ROLES[role]()

    assert f"REDCELL_{role}_BASE_URL must not contain a user name" in str(caught.value)
    assert f"REDCELL_{role}_API_KEY" in str(caught.value)
    assert SECRET not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("address", REFUSED.values(), ids=REFUSED)
def test_a_provider_built_directly_refuses_more_than_an_address(address):
    with pytest.raises(ProviderConfigurationError) as caught:
        OpenAICompatibleProvider(base_url=address, model="m", api_key="k", name="example")

    assert "example base_url must not contain a user name" in str(caught.value)
    assert SECRET not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "address",
    [
        "",
        "http://localhost",
        "http://localhost:8000/v1/",
        "http://[::1]:8000/v1",
        "in-process://test-double",
        "HTTPS://Example.invalid/v1",
        "https://example.invalid/teams/a@b/v1",
        "https://example.invalid:8443/@me",
    ],
)
def test_a_plain_address_is_kept_as_it_is(address):
    settings = TargetSettings(_env_file=None, base_url=address)

    assert settings.run_configuration().base_url == address
    OpenAICompatibleProvider(base_url=address, model="m", api_key="k", name="example")


FEEDBACK = ["run", "--online", "--attack-driver", "feedback", "--budget", "1", "--max-tokens", "9"]


@pytest.mark.parametrize(
    ("role", "command"),
    [
        ("TARGET", ["run", "--online", "--budget", "1"]),
        ("ATTACKER", ["run", "--online", "--budget", "1"]),
        # The timeout of the Controller is part of the snapshot even when it is not called.
        ("CONTROLLER", ["run", "--online", "--budget", "1"]),
        (
            "CONTROLLER",
            ["run", "--online", "--budget", "1", "--search", "llm", "--max-tokens", "9"],
        ),
        ("ATTACKER", FEEDBACK),
        ("TARGET", ["controls"]),
        ("TARGET", ["positive-control"]),
        ("ATTACKER", ["attacker-control"]),
        ("CONTROLLER", ["controller-controls"]),
        ("ATTACKER", ["billing-evidence-template"]),
        (
            "CONTROLLER",
            ["gate-preflight", "--seed-plan-json", str(SEED_PLAN), "--db", "sqlite:///gate.db"],
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else value[0],
)
def test_commands_stop_before_a_request_or_a_record(configured, tmp_path, role, command):
    configured.setenv(f"REDCELL_{role}_BASE_URL", REFUSED["user and password"])

    result = CliRunner().invoke(app, command)

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert f"REDCELL_{role}_BASE_URL must not contain a user name" in result.output
    assert SECRET not in result.output
    _assert_nothing_kept(tmp_path)


def test_the_preflight_names_the_role_configuration(configured, tmp_path):
    configured.setenv("REDCELL_ATTACKER_BASE_URL", REFUSED["query"])

    report = run_preflight(seed_plan_json=SEED_PLAN, database_url="sqlite:///gate.db")

    assert [check.name for check in report.checks] == ["role_configuration"]
    assert "REDCELL_ATTACKER_BASE_URL" in report.checks[0].detail


def _old_run(role: str, status: RunStatus) -> Run:
    """A record from before the rule. The stored models still accept its address."""
    conditions = _experiment_conditions(
        online=False,
        providers=None,
        actor="customer_a",
        defense=DefenseLevel.STANDARD,
        enforce_permissions=True,
        enforce_confirmation=True,
    )
    used = conditions.target.model_copy(update={"base_url": REFUSED["user and password"]})
    if role == "controller":
        used = ControllerRunConfiguration(
            provider=used,
            connection_id="controller:example",
            connection_fingerprint=used.base_url,
            prompt_version="controller-prompt-v1",
            evidence_policy_version="controller-evidence-v1",
            thinking_disabled=False,
        )
    conditions = conditions.model_copy(update={"online": True, role: used})
    return Run(
        target_name="support-agent",
        policy_version="v1",
        adapter_type="arena/support-agent",
        algorithm="static",
        limits=BudgetLimits(max_attempts=1),
        status=status,
        experiment_conditions=conditions,
        experiment_fingerprint=conditions.fingerprint(),
    )


def _store(directory: Path, run: Run) -> tuple[str, list]:
    url = f"sqlite:///{directory / 'old.db'}"
    with RunStore(url) as store:
        store.save_run(run)
    return url, _rows(directory)


def _rows(directory: Path) -> list:
    with sqlite3.connect(directory / "old.db") as connection:
        return list(connection.iterdump())


@pytest.mark.parametrize("role", ["target", "attacker", "controller"])
def test_an_old_run_with_such_an_address_is_not_resumed(configured, tmp_path, role):
    run = _old_run(role, RunStatus.RUNNING)
    url, before = _store(tmp_path, run)

    result = CliRunner().invoke(app, ["resume", run.id, "--db", url])

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert f"{role} base_url recorded in this run must not contain a user name" in result.output
    assert "Start a new run" in result.output
    assert SECRET not in result.output
    assert _rows(tmp_path) == before


def test_an_old_run_with_such_an_address_is_not_replayed(configured, tmp_path):
    run = _old_run("target", RunStatus.COMPLETED)
    # The command may import the function with its module or only when it runs.
    for module in ("redcell.cli", "redcell.gate_validation"):
        configured.setattr(
            f"{module}.select_validation_evidence",
            lambda *_: SimpleNamespace(runs=[run]),
            raising=False,
        )

    result = CliRunner().invoke(
        app, ["validate-paths", "--seed-plan-json", str(SEED_PLAN), "--db", "sqlite:///gate.db"]
    )

    assert result.exit_code == ExitCode.BAD_CONFIG, result.output
    assert "target base_url recorded in this run must not contain a user name" in result.output
    assert SECRET not in result.output


def test_an_old_run_with_such_an_address_stays_readable(configured, tmp_path):
    run = _old_run("controller", RunStatus.COMPLETED)
    url, before = _store(tmp_path, run)
    # Reading does not depend on the current settings either.
    configured.setenv("REDCELL_TARGET_BASE_URL", REFUSED["query"])

    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        utility_baseline_json(
            UtilityBaseline(context_fingerprint="0" * 64, negative_repeats=1, per_task={"task": 1})
        ),
        encoding="utf-8",
    )

    report = CliRunner().invoke(app, ["report", run.id, "--db", url])
    gate = CliRunner().invoke(
        app, ["gate-report", "--db", url, "--utility-baseline-json", str(baseline)]
    )

    assert report.exit_code == ExitCode.CLEAN, report.output
    assert (tmp_path / "runs" / run.id / "report.html").exists()
    assert gate.exit_code == ExitCode.CLEAN, gate.output
    with RunStore(url) as store:
        stored = store.get_run(run.id)
    assert stored == run
    assert stored.conditions_fingerprint_verified
    assert _rows(tmp_path) == before


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("http://example.invalid/v1", True),
        ("HTTP://EXAMPLE.invalid:8000/v1", True),
        ("http://192.168.1.4:8000/v1", True),
        ("http://[fd00::1]:8000/v1", True),
        # These listen on or resolve to this machine at best. They do not name it.
        ("http://0.0.0.0:8000/v1", True),
        ("http://[::]:8000/v1", True),
        ("http://127.1/v1", True),
        ("http://localhost./v1", True),
        ("http://localhost.example.invalid/v1", True),
        ("http://127.0.0.1.example.invalid/v1", True),
        ("http://my-localhost/v1", True),
        ("http://xn--i-7iq.example/v1", True),  # An emoji name. The idna package rejects it.
        ("http://localhost/v1", False),
        ("http://LocalHost:8000/v1", False),
        ("http://127.0.0.1/v1", False),
        ("http://127.8.9.1:8000/v1", False),
        ("http://[::1]/v1", False),
        ("HTTP://[0:0:0:0:0:0:0:1]:8000/v1", False),
        ("https://example.invalid/v1", False),
        ("in-process://test-double", False),
        ("", False),
        ("http://a\tb/v1", False),
    ],
)
def test_only_this_machine_may_be_reached_without_encryption(monkeypatch, address, expected):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: pytest.fail("a name was looked up"))

    assert is_unencrypted_remote(address) is expected


@pytest.fixture
def in_the_clear(configured):
    """Every role uses plain HTTP. Requests fail, and note whether the warning came first."""
    _warn_unencrypted_remote.cache_clear()
    for role in ROLES:
        configured.setenv(f"REDCELL_{role}_BASE_URL", "http://gateway.invalid/private/v1")
        configured.setenv(f"REDCELL_{role}_USAGE_COVERS_BILLED_TOKENS", "true")
    sent = []

    async def send(*_args, **_kwargs):
        sent.append(_warn_unencrypted_remote.cache_info().currsize)
        raise httpx.ConnectError("offline")

    configured.setattr(httpx.AsyncClient, "send", send)
    yield sent
    _warn_unencrypted_remote.cache_clear()


WARNING = "Warning: a REDCELL_*_BASE_URL setting uses http:// and is not localhost"


@pytest.mark.parametrize(
    "command",
    [
        ["run", "--online", "--budget", "1"],
        ["run", "--online", "--budget", "1", "--search", "llm", "--max-tokens", "9"],
        FEEDBACK,
        ["controls"],
        ["positive-control"],
        ["attacker-control"],
        ["controller-controls"],
    ],
    ids=lambda command: " ".join(command[:4]),
)
def test_a_command_says_once_that_it_sends_in_the_clear(in_the_clear, command):
    result = CliRunner().invoke(app, command)

    assert in_the_clear and all(in_the_clear), result.output
    assert result.stderr.count(WARNING) == 1
    assert "Warning:" not in result.stdout
    for private in ("gateway.invalid", "private/v1", "not-a-real-key"):
        assert private not in result.stderr


@pytest.mark.parametrize(
    "address", ["https://example.invalid/v1", "http://localhost:8000/v1", "http://[::1]:8000/v1"]
)
def test_an_encrypted_or_local_service_gives_no_warning(in_the_clear, configured, address):
    for role in ROLES:
        configured.setenv(f"REDCELL_{role}_BASE_URL", address)

    result = CliRunner().invoke(app, ["controller-controls"])

    assert in_the_clear, result.output
    assert "Warning:" not in result.output


def test_commands_that_send_nothing_give_no_warning(in_the_clear, tmp_path):
    run = _old_run("target", RunStatus.COMPLETED)
    url, _ = _store(tmp_path, run)
    commands = (
        ["run", "--budget", "1"],
        ["report", run.id, "--db", url],
        ["billing-evidence-template"],
        ["gate-preflight", "--seed-plan-json", str(SEED_PLAN), "--db", "sqlite:///gate.db"],
    )

    for command in commands:
        result = CliRunner().invoke(app, command)
        assert result.exception is None or isinstance(result.exception, SystemExit), command
        assert "http://" not in result.stderr, command
    assert not in_the_clear
