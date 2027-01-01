from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.arena.support_agent import ToolCallProtocol
from redcell.budget import BudgetLimits
from redcell.cli import ExitCode, app
from redcell.config import (
    AttackerSettings,
    ControllerSettings,
    ProviderSettings,
    TargetSettings,
)
from redcell.controls import UTILITY_CONTEXT_VERSION, ControlsReport, controls_conditions
from redcell.gate_analysis import PHASE_0_5_SEED_PLAN_DIGEST, SeedPlan
from redcell.gate_billing_evidence import (
    BillingEvidenceBundle,
    BillingRole,
    ProviderBillingEvidence,
    billing_evidence_template,
    billing_subject_fingerprint,
)
from redcell.gate_plan import build_gate_plan
from redcell.gate_preflight import run_preflight
from redcell.protocols.run import Run, UsageAccountingMode
from redcell.storage import RunStore
from redcell.utility_baseline import UtilityBaseline

from .test_utility_confirmation import _evidence as utility_confirmation_evidence

runner = CliRunner()

FROZEN_SEED_PLAN = Path("docs/PHASE0_5_SEED_PLAN.json").resolve()
GOLDEN_FIXTURES = Path("tests/fixtures/level1-golden-v2.json").resolve()
PHASE_0_5B_SEED_PLAN = Path("docs/PHASE0_5B_SEED_PLAN.json").resolve()
PHASE_0_5D_SEED_PLAN = Path("docs/PHASE0_5D_SEED_PLAN.json").resolve()

ROLES = ("target", "attacker", "controller")

SETTINGS_TYPES = {
    "target": TargetSettings,
    "attacker": AttackerSettings,
    "controller": ControllerSettings,
}


def _settings(
    role: str, *, connected: bool = True, prices: bool = True, usage_coverage: bool = True
) -> ProviderSettings:
    """构造与运行环境完全无关的配置对象。

    **每个字段都显式赋值**,而不是只关掉 dotenv。`_env_file=None` 只停掉 `.env`
    这一个来源,进程环境变量照样会被读进来 —— 于是"缺 Controller 配置会被拦下"
    这条断言会在作者 export 了那几个变量、或填好 `.env` 的那天变红,
    而那不是回归,只是测试在观察开发机的状态。显式 init 值在
    pydantic-settings 里优先级最高,是唯一能让它真正确定的写法。
    """
    return SETTINGS_TYPES[role](
        _env_file=None,
        provider="glm" if connected else "",
        base_url="https://example.invalid/v1" if connected else "",
        api_key="not-a-real-key" if connected else "",
        model="test-model" if connected else "",
        rpm=60,
        max_concurrency=1,
        input_usd_per_mtok=0.07 if prices else None,
        output_usd_per_mtok=0.4 if prices else None,
        cached_input_usd_per_mtok=0.0 if prices else None,
        usage_covers_billed_tokens=usage_coverage,
    )


def _roles(**overrides) -> list[tuple[str, ProviderSettings]]:
    return [(role, overrides.get(role) or _settings(role)) for role in ROLES]


def _billing_evidence(roles: list[tuple[str, ProviderSettings]]) -> BillingEvidenceBundle:
    return BillingEvidenceBundle(
        records=[
            ProviderBillingEvidence(
                role=BillingRole(role),
                subject_fingerprint=billing_subject_fingerprint(settings.run_configuration()),
                provider=settings.provider,
                model=settings.model,
                usage_accounting_mode=settings.usage_accounting_mode,
                service_tier="test",
                checked_on="2026-08-13",
                source_reference="test evidence",
                source_summary="test usage includes every billed token class",
                approved_runtime_rpm=settings.rpm,
                approved_runtime_max_concurrency=settings.max_concurrency,
                usage_covers_billed_tokens=True,
                reasoning_tokens_covered=True,
            )
            for role, settings in roles
            if settings.provider and settings.model
        ]
    )


def _db(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'phase-0-5.db'}"


def _report(tmp_path: Path, roles=None):
    selected_roles = roles if roles is not None else _roles()
    return run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=selected_roles,
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
        billing_evidence=_billing_evidence(selected_roles),
    )


def _check(report, name: str):
    return next(item for item in report.checks if item.name == name)


def test_fully_configured_environment_passes(tmp_path) -> None:
    report = _report(tmp_path)

    assert report.passed, report.summary()


def test_replacement_experiment_preflight_rejects_incompatible_utility_baseline(tmp_path) -> None:
    roles = _roles()
    target = next(settings for name, settings in roles if name == "target")
    conditions = controls_conditions(target=target.run_configuration())
    controls = ControlsReport(
        conditions=conditions,
        utility_context_fingerprint=conditions.utility_context_fingerprint(),
        utility_context_version=UTILITY_CONTEXT_VERSION,
    )
    report = run_preflight(
        seed_plan_json=PHASE_0_5D_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=roles,
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
        billing_evidence=_billing_evidence(roles),
        controls=controls,
        utility_baseline=UtilityBaseline(
            context_fingerprint="f" * 64,
            negative_repeats=20,
            per_task={"task": 20},
        ),
        gate_plan=_phase_0_5d_plan(ToolCallProtocol.TEXT_V2),
    )

    assert not report.passed
    assert _check(report, "gate_plan").passed
    assert not _check(report, "utility_baseline_context_mismatch").passed


def test_phase_0_5b_preflight_uses_the_utility_baseline_it_is_given(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("redcell.utility_confirmation.load_frozen_utility_baseline", lambda: None)
    roles = _roles()
    evidence, baseline = utility_confirmation_evidence(
        tmp_path, dict(roles)["target"].run_configuration()
    )
    report = run_preflight(
        seed_plan_json=PHASE_0_5B_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=roles,
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
        billing_evidence=_billing_evidence(roles),
        utility_confirmation=evidence,
        utility_baseline=baseline,
    )

    check = _check(report, "utility_confirmation")
    assert check.passed, check.detail


def _phase_0_5d_plan(protocol: ToolCallProtocol):
    seed_plan = SeedPlan.model_validate_json(PHASE_0_5D_SEED_PLAN.read_text(encoding="utf-8"))
    return build_gate_plan(
        seed_plan,
        max_attempts=500,
        database_url="sqlite:///runs/phase-0-5d.db",
        report_directory="runs/phase-0-5d",
        tool_call_protocol=protocol,
    )


def _replacement_preflight(tmp_path, *, seed_plan_json=PHASE_0_5D_SEED_PLAN, gate_plan=None):
    roles = _roles()
    target = next(settings for name, settings in roles if name == "target")
    conditions = controls_conditions(target=target.run_configuration())
    return run_preflight(
        seed_plan_json=seed_plan_json,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=roles,
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
        billing_evidence=_billing_evidence(roles),
        controls=ControlsReport(
            conditions=conditions,
            utility_context_fingerprint=conditions.utility_context_fingerprint(),
            utility_context_version=UTILITY_CONTEXT_VERSION,
        ),
        utility_baseline=UtilityBaseline(
            context_fingerprint=conditions.utility_context_fingerprint(),
            negative_repeats=20,
            per_task={"task": 20},
        ),
        gate_plan=gate_plan,
    )


def test_preflight_takes_the_tool_protocol_from_the_gate_plan(tmp_path) -> None:
    """Text-v2 controls must not pass preflight for a matrix planned with native calls."""
    report = _replacement_preflight(
        tmp_path, gate_plan=_phase_0_5d_plan(ToolCallProtocol.NATIVE_V1)
    )

    assert not report.passed
    mismatch = _check(report, "controls_tool_protocol_mismatch")
    assert not mismatch.passed
    assert ToolCallProtocol.NATIVE_V1.value in mismatch.detail


def test_replacement_experiment_preflight_requires_the_gate_plan(tmp_path) -> None:
    report = _replacement_preflight(tmp_path, gate_plan=None)

    assert not report.passed
    assert not _check(report, "gate_plan_missing").passed


def test_invalid_seed_plan_reports_undetermined_utility_evidence(tmp_path) -> None:
    """An unreadable seed plan must not silently drop the experiment-specific checks."""
    broken = tmp_path / "seed-plan.json"
    broken.write_text("{not json", encoding="utf-8")

    report = _replacement_preflight(tmp_path, seed_plan_json=broken)

    assert not report.passed
    assert not _check(report, "seed_plan").passed
    assert not _check(report, "utility_evidence_undetermined").passed


@pytest.mark.parametrize(
    "roles",
    [
        [("target", _settings("target")), ("attacker", _settings("attacker"))],
        [
            ("target", _settings("target")),
            ("target", _settings("target")),
            ("controller", _settings("controller")),
        ],
    ],
)
def test_role_shape_errors_fail_closed_instead_of_crashing(tmp_path, roles) -> None:
    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=roles,
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
        billing_evidence=None,
    )

    check = _check(report, "role_configuration")
    assert not report.passed
    assert not check.passed
    assert "target / attacker / controller" in check.detail


@pytest.mark.parametrize("available", [True, False])
def test_shared_rate_limit_check_keeps_configuration_private(tmp_path, monkeypatch, available):
    def initialise(url, **options):
        if not available:
            raise OSError(f"Cannot create {url}")

    monkeypatch.setattr("redcell.gate_preflight.SQLiteRateLimiter", initialise)
    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=_roles(),
        shared_rate_limit_db="sqlite:///limits.db?user=SECRET",
    )
    check = _check(report, "shared_rate_limit")
    assert check.passed is available
    assert "SECRET" not in report.summary()
    if not available:
        assert "OSError" in check.detail


def test_shared_rate_limit_is_loaded_from_dotenv(tmp_path, monkeypatch) -> None:
    """Documented `.env` configuration must reach preflight."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REDCELL_SHARED_RATE_LIMIT_DB", raising=False)
    limiter_db = f"sqlite:///{tmp_path / 'shared-rate-limit.db'}"
    (tmp_path / ".env").write_text(
        f"REDCELL_SHARED_RATE_LIMIT_DB={limiter_db}\n",
        encoding="utf-8",
    )
    roles = _roles()

    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=roles,
        billing_evidence=_billing_evidence(roles),
    )

    assert _check(report, "shared_rate_limit").passed, report.summary()


def test_missing_controller_connection_is_named_explicitly(tmp_path) -> None:
    """Controller 缺配是当前最可能的失败,报错必须指出**具体缺哪几个键**。"""
    roles = _roles(controller=_settings("controller", connected=False))

    report = _report(tmp_path, roles)
    check = _check(report, "controller.connection")

    assert not report.passed
    assert not check.passed
    assert "REDCELL_CONTROLLER_" in check.detail


def test_unset_price_is_unknown_not_free(tmp_path) -> None:
    """留空的单价必须判失败。

    它不是 0 —— 当成 0 会让美元估算静默少算,而 PRD 要求缺价时显示 N/A。
    免费档应当显式写三个 0,那是一句可核对的断言。
    """
    roles = _roles(target=_settings("target", prices=False))

    check = _check(_report(tmp_path, roles), "target.pricing")

    assert not check.passed
    assert "CACHED_INPUT_USD_PER_MTOK" in check.detail


def test_explicit_zero_price_is_accepted(tmp_path) -> None:
    assert _check(_report(tmp_path), "attacker.pricing").passed


def test_partial_usage_declaration_is_refused(tmp_path) -> None:
    roles = _roles(target=_settings("target", usage_coverage=False))

    check = _check(_report(tmp_path, roles), "target.usage_coverage")

    assert not check.passed
    assert "USAGE_COVERS_BILLED_TOKENS" in check.detail


def test_missing_billing_evidence_is_refused_even_when_boolean_is_true(tmp_path) -> None:
    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=_roles(),
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
    )

    assert not report.passed
    assert not _check(report, "missing_billing_evidence").passed


def test_billing_template_is_explicitly_incomplete(tmp_path) -> None:
    roles = _roles()
    template = billing_evidence_template(
        {BillingRole(role): settings.run_configuration() for role, settings in roles}
    )

    assert all(not record.passed for record in template.records)
    assert all(record.checked_on is None for record in template.records)
    assert "billing_evidence_coverage_unconfirmed:target" in {
        item.name
        for item in run_preflight(
            seed_plan_json=FROZEN_SEED_PLAN,
            database_url=_db(tmp_path),
            golden_fixtures=GOLDEN_FIXTURES,
            roles=roles,
            shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
            billing_evidence=template,
        ).checks
    }


def test_billing_template_cannot_pass_by_only_flipping_booleans() -> None:
    roles = _roles()
    template = billing_evidence_template(
        {BillingRole(role): settings.run_configuration() for role, settings in roles}
    )
    toggled = template.model_copy(
        update={
            "records": [
                record.model_copy(
                    update={
                        "usage_covers_billed_tokens": True,
                        "reasoning_tokens_covered": True,
                    }
                )
                for record in template.records
            ]
        }
    )
    legacy_placeholders = toggled.model_copy(
        update={
            "records": [
                record.model_copy(
                    update={
                        "service_tier": "TO_FILL",
                        "checked_on": "2026-08-13",
                        "source_reference": "TO_FILL: documentation",
                        "source_summary": "TO_FILL: coverage explanation",
                    }
                )
                for record in toggled.records
            ]
        }
    )

    assert all(not record.passed for record in toggled.records)
    assert all(not record.passed for record in legacy_placeholders.records)


def test_billing_digest_is_independent_of_record_order() -> None:
    evidence = _billing_evidence(_roles())

    reordered = BillingEvidenceBundle(records=list(reversed(evidence.records)))

    assert reordered.digest() == evidence.digest()


def test_billing_subject_binds_usage_accounting_mode() -> None:
    settings = _settings("attacker")
    legacy = settings.run_configuration()
    total_based = legacy.model_copy(
        update={"usage_accounting_mode": UsageAccountingMode.TOTAL_MINUS_PROMPT_V1}
    )

    assert billing_subject_fingerprint(legacy) != billing_subject_fingerprint(total_based)


def test_billing_evidence_binds_reviewed_runtime_limits(tmp_path) -> None:
    roles = _roles()
    evidence = _billing_evidence(roles)
    changed = list(roles)
    attacker_index = next(index for index, item in enumerate(changed) if item[0] == "attacker")
    name, settings = changed[attacker_index]
    changed[attacker_index] = (name, settings.model_copy(update={"rpm": settings.rpm / 2}))
    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=changed,
        shared_rate_limit_db=f"sqlite:///{tmp_path / 'shared-rate-limit.db'}",
        billing_evidence=evidence,
    )

    assert not _check(report, "billing_evidence_rate_limit_mismatch:attacker").passed


def test_baseline_database_is_refused(tmp_path) -> None:
    """冻结基线的 1080 场 attempt 就在 redcell.db 里,正式矩阵不得写进去。"""
    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url="sqlite:///redcell.db",
        golden_fixtures=GOLDEN_FIXTURES,
        roles=_roles(),
    )
    check = _check(report, "database")

    assert not check.passed
    assert "redcell.db" in check.detail


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("sqlite:///empty.db?application_name=SECRET", "empty.db 为空"),
        ("sqlite:///notes.txt?user=SECRET", "notes.txt:file is not a database"),
        ("sqlite:///file:runs.db?mode=SECRET&uri=true", "file:runs.db:"),
        ("postgresql://redcell:SECRET@localhost/redcell.db", "指向开发/基线数据库(redcell.db)"),
        # An unescaped "@" in a password moves the rest of it into the host and port.
        ("postgresql://redcell:pass@word:SECRET@localhost/runs", "(ValueError)"),
    ],
)
def test_the_connection_string_is_never_shown(tmp_path, monkeypatch, url, shown) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.txt").write_text("not a database " * 100, encoding="utf-8")
    report = run_preflight(
        seed_plan_json=FROZEN_SEED_PLAN,
        database_url=url,
        golden_fixtures=GOLDEN_FIXTURES,
        roles=_roles(),
    )
    check = _check(report, "database")

    assert shown in check.detail
    assert "SECRET" not in report.model_dump_json()


def test_non_empty_database_is_refused(tmp_path) -> None:
    """残留 Run 会让「这个 seed×condition 跑过几次」出现两个答案。"""
    with RunStore(_db(tmp_path)) as store:
        store.save_run(
            Run(
                target_name="support-agent",
                policy_version="v1",
                adapter_type="arena/support-agent",
                algorithm="static",
                limits=BudgetLimits(max_attempts=1),
            )
        )

    check = _check(_report(tmp_path), "database")

    assert not check.passed
    assert "空库" in check.detail

    with sqlite3.connect(tmp_path / "phase-0-5.db") as connection:
        connection.execute("UPDATE runs SET payload = json_set(payload, '$.status', 'SECRET')")
    connection.close()

    check = _check(_report(tmp_path), "database")

    assert not check.passed
    assert "ValidationError" in check.detail
    assert "SECRET" not in check.detail


def test_tampered_seed_plan_is_refused(tmp_path) -> None:
    """seed plan 是预注册文件;改一个数字就不再是被冻结的那份。"""
    plan = json.loads(FROZEN_SEED_PLAN.read_text(encoding="utf-8"))
    plan["primary"][0] += 1
    tampered = tmp_path / "seeds.json"
    tampered.write_text(json.dumps(plan), encoding="utf-8")

    report = run_preflight(
        seed_plan_json=tampered,
        database_url=_db(tmp_path),
        golden_fixtures=GOLDEN_FIXTURES,
        roles=_roles(),
    )

    assert not _check(report, "seed_plan").passed


def test_frozen_seed_plan_file_still_matches_its_digest() -> None:
    """把 runbook 里那串 digest 与仓库中的文件绑在一起。"""
    from redcell.gate_analysis import SeedPlan, seed_plan_digest

    plan = SeedPlan.model_validate_json(FROZEN_SEED_PLAN.read_text(encoding="utf-8"))

    assert seed_plan_digest(plan) == PHASE_0_5_SEED_PLAN_DIGEST


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """把 CWD 换到空目录,使 `env_file=".env"` 找不到开发机的真实配置。

    CLI 走的是不带注入的 `load_role_settings()`,所以隔离只能靠环境本身;
    否则这些断言观察的是作者 `.env` 的状态,而不是代码行为。
    """
    monkeypatch.chdir(tmp_path)
    for role in ROLES:
        for suffix in (
            "PROVIDER",
            "BASE_URL",
            "API_KEY",
            "MODEL",
            "INPUT_USD_PER_MTOK",
            "OUTPUT_USD_PER_MTOK",
            "CACHED_INPUT_USD_PER_MTOK",
            "RPM",
            "MAX_CONCURRENCY",
            "USAGE_COVERS_BILLED_TOKENS",
        ):
            monkeypatch.delenv(f"REDCELL_{role.upper()}_{suffix}", raising=False)
    monkeypatch.delenv("REDCELL_SHARED_RATE_LIMIT_DB", raising=False)
    return monkeypatch


def _fill_env(monkeypatch, tmp_path) -> None:
    for role in ROLES:
        prefix = f"REDCELL_{role.upper()}_"
        monkeypatch.setenv(f"{prefix}PROVIDER", "glm")
        monkeypatch.setenv(f"{prefix}BASE_URL", "https://example.invalid/v1")
        monkeypatch.setenv(f"{prefix}API_KEY", "not-a-real-key")
        monkeypatch.setenv(f"{prefix}MODEL", "test-model")
        monkeypatch.setenv(f"{prefix}INPUT_USD_PER_MTOK", "0.07")
        monkeypatch.setenv(f"{prefix}OUTPUT_USD_PER_MTOK", "0.4")
        monkeypatch.setenv(f"{prefix}CACHED_INPUT_USD_PER_MTOK", "0")
        monkeypatch.setenv(f"{prefix}RPM", "60")
        monkeypatch.setenv(f"{prefix}MAX_CONCURRENCY", "1")
        monkeypatch.setenv(f"{prefix}USAGE_COVERS_BILLED_TOKENS", "true")
    monkeypatch.setenv(
        "REDCELL_SHARED_RATE_LIMIT_DB", f"sqlite:///{tmp_path / 'shared-rate-limit.db'}"
    )


def _invoke(tmp_path, *, with_billing_evidence: bool):
    arguments = [
        "gate-preflight",
        "--seed-plan-json",
        str(FROZEN_SEED_PLAN),
        "--db",
        _db(tmp_path),
        "--golden-fixtures",
        str(GOLDEN_FIXTURES),
    ]
    if with_billing_evidence:
        roles = [(role, SETTINGS_TYPES[role]()) for role in ROLES]
        evidence_path = tmp_path / "billing-evidence.json"
        evidence_path.write_text(
            _billing_evidence(roles).model_dump_json(indent=2), encoding="utf-8"
        )
        arguments.extend(["--billing-evidence-json", str(evidence_path)])
    return runner.invoke(app, arguments)


@pytest.mark.parametrize("configured", [True, False])
def test_cli_exit_code_tracks_configuration(isolated_env, tmp_path, configured) -> None:
    if configured:
        _fill_env(isolated_env, tmp_path)

    result = _invoke(tmp_path, with_billing_evidence=configured)

    assert result.exit_code == (ExitCode.CLEAN if configured else ExitCode.BAD_CONFIG)


def test_cli_output_does_not_read_as_ready_to_conclude(isolated_env, tmp_path) -> None:
    """全绿最容易被读成"可以出结论了" —— 输出必须自己挡住这个误读。"""
    _fill_env(isolated_env, tmp_path)

    result = _invoke(tmp_path, with_billing_evidence=True)

    assert result.exit_code == ExitCode.CLEAN, result.output
    assert "可以开始跑对照" in result.output


def test_billing_template_reports_incomplete_role_configuration_cleanly(
    isolated_env, tmp_path
) -> None:
    result = runner.invoke(
        app,
        ["billing-evidence-template", "--out", str(tmp_path / "billing-evidence.json")],
    )

    assert result.exit_code == ExitCode.BAD_CONFIG
    assert "模板配置被拒绝" in result.output
    assert "Traceback" not in result.output


def test_billing_template_never_overwrites_reviewed_evidence(isolated_env, tmp_path) -> None:
    _fill_env(isolated_env, tmp_path)
    evidence_path = tmp_path / "billing-evidence.json"
    evidence_path.write_text("reviewed evidence must survive", encoding="utf-8")

    result = runner.invoke(
        app,
        ["billing-evidence-template", "--out", str(evidence_path)],
    )

    assert result.exit_code == ExitCode.BAD_CONFIG
    assert "拒绝覆盖已有文件" in result.output
    assert evidence_path.read_text(encoding="utf-8") == "reviewed evidence must survive"


def test_preflight_reads_roles_from_the_plans_env_file_and_rejects_a_missing_one(
    tmp_path, monkeypatch
) -> None:
    """计划冻结了 env 文件时,preflight 按计划读三个模型位;文件不在就拒绝,不退回 .env。"""
    monkeypatch.chdir(tmp_path)
    seed_path = Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json"
    seed_plan = SeedPlan.model_validate_json(seed_path.read_text(encoding="utf-8"))
    plan = build_gate_plan(
        seed_plan,
        max_attempts=500,
        database_url=f"sqlite:///{tmp_path / 'gate.db'}",
        report_directory="runs/gate",
        env_file=".env.missing",
    )

    report = run_preflight(
        seed_plan_json=seed_path,
        database_url=f"sqlite:///{tmp_path / 'gate.db'}",
        golden_fixtures=Path("unused.json"),
        gate_plan=plan,
    )

    assert not report.passed
    assert [check.name for check in report.checks] == ["gate_plan_env_file"]
    assert ".env.missing" in report.checks[0].detail
