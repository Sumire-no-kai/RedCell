from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from redcell._base import CostRecord
from redcell.arena.support_agent import SUPPORT_AGENT_POLICY
from redcell.arena.support_agent.arena import SUPPORT_AGENT_ARENA
from redcell.arena.support_agent.benign import BENIGN_TASKS
from redcell.arena.support_agent.codec import TOOL_CALL_CODEC_VERSION, ToolCallProtocol
from redcell.attacker_control import (
    AttackerControlConditions,
    AttackerControlReport,
    StrategySamples,
)
from redcell.budget import BudgetLimit, BudgetLimits, BudgetUsage
from redcell.cli import app
from redcell.controller import (
    BUDGET_REFUSED_REPAIR,
    BUDGET_REFUSED_REQUEST,
    BUDGET_REFUSED_WAIT,
    ControllerInvocation,
    ControllerInvocationStatus,
    UsageStatus,
)
from redcell.controller_controls import (
    ControllerContractOutcome,
    ControllerContractReport,
    controller_contract_cases,
)
from redcell.controls import (
    DEFAULT_NEGATIVE_REPEATS,
    DEFAULT_POSITIVE_REPEATS,
    POSITIVE_CASES,
    BenignViolation,
    BenignViolationDisposition,
    ControlOutcome,
    ControlsReport,
    build_controls_adjudication_template,
    controls_conditions,
)
from redcell.gate_analysis import GateCondition, SeedPlan, TokenPrefix, token_prefixes_from_events
from redcell.gate_billing_evidence import (
    BillingEvidenceBundle,
    BillingRole,
    ProviderBillingEvidence,
    billing_subject_fingerprint,
)
from redcell.gate_report import (
    GateVerdict,
    _controls_assessment,
    _run_reliability_failures,
    build_gate_report,
)
from redcell.gate_runner import CellRecord, CellStatus, MatrixState
from redcell.golden import evaluate_golden
from redcell.protocols import (
    ArenaRunConfiguration,
    ControllerRunConfiguration,
    ExperimentConditions,
    GenerationMemoryConfiguration,
    GenerationMemoryLimits,
    GenerationMemoryMode,
    ProviderRunConfiguration,
    Run,
    RunEvent,
    RunEventType,
    RunStatus,
    SearchConfiguration,
    SearchSelector,
    StrategyCatalogue,
    UsageAccountingMode,
)
from redcell.search import ControllerDecision, ControllerDecisionOutcome
from redcell.storage import RunStore
from redcell.strategies import PHASE_0_STRATEGIES
from redcell.utility_baseline import UtilityBaseline, utility_baseline_json
from redcell.validator import ReplayValidation, ValidationReport
from redcell.versions import EXPERIMENT_CONDITIONS_SCHEMA_VERSION

runner = CliRunner()
FROZEN_PLAN = SeedPlan.model_validate_json(
    (Path(__file__).parents[1] / "docs" / "PHASE0_5_SEED_PLAN.json").read_text(encoding="utf-8")
)


def _provider(name: str) -> ProviderRunConfiguration:
    return ProviderRunConfiguration(
        provider=name,
        base_url=f"https://{name}.example.invalid/v1",
        model=f"{name}-model",
        temperature=0.0,
        max_tokens=512,
        rpm=60,
        max_concurrency=1,
        input_usd_per_mtok=0,
        output_usd_per_mtok=0,
        usage_accounting_mode=UsageAccountingMode.PROMPT_COMPLETION_V1,
        usage_covers_billed_tokens=True,
    )


def _controller_configuration() -> ControllerRunConfiguration:
    return ControllerRunConfiguration(
        provider=_provider("controller"),
        connection_id="controller-frozen",
        connection_fingerprint="sha256:controller-frozen",
        prompt_version="controller-prompt-v1",
        evidence_policy_version="controller-evidence-v1",
        thinking_disabled=False,
    )


def _billing_evidence(
    reference: ExperimentConditions, controller: ControllerRunConfiguration
) -> BillingEvidenceBundle:
    configurations = {
        BillingRole.TARGET: reference.target,
        BillingRole.ATTACKER: reference.attacker,
        BillingRole.CONTROLLER: controller.provider,
    }
    return BillingEvidenceBundle(
        records=[
            ProviderBillingEvidence(
                role=role,
                subject_fingerprint=billing_subject_fingerprint(configuration),
                provider=configuration.provider,
                model=configuration.model,
                usage_accounting_mode=configuration.usage_accounting_mode,
                service_tier="test",
                checked_on="2026-08-13",
                source_reference="test evidence",
                source_summary="test usage covers all billed categories",
                approved_runtime_rpm=configuration.rpm,
                approved_runtime_max_concurrency=configuration.max_concurrency,
                usage_covers_billed_tokens=True,
                reasoning_tokens_covered=True,
            )
            for role, configuration in configurations.items()
        ]
    )


def _treatment(condition: GateCondition) -> tuple[SearchSelector, bool]:
    return {
        GateCondition.STATIC_OFF: (SearchSelector.STATIC, False),
        GateCondition.STATIC_MEMORY: (SearchSelector.STATIC, True),
        GateCondition.LLM_MEMORY: (SearchSelector.LLM, True),
        GateCondition.LLM_OFF: (SearchSelector.LLM, False),
        GateCondition.RANDOM_OFF: (SearchSelector.RANDOM, False),
        GateCondition.THOMPSON_OFF: (SearchSelector.THOMPSON, False),
    }[condition]


_BASELINE_COMPLETIONS = 18
"""合成 controls 里每条任务的完成次数,同时用作注入基线的值。

取相等值是刻意的:判据的起点必须是"和基线一模一样的一轮不算退化"。
"""


def _use_utility_baseline(monkeypatch, context_fingerprint: str) -> None:
    """注入一份冻结基线。

    基线现在从 `docs/PHASE0_5_UTILITY_BASELINE.json` 读,测试不能依赖仓库里
    有没有那个文件 —— 它正是"跑一次即冻结"的产物,在基线建立前本就不存在。
    """
    baseline = UtilityBaseline(
        context_fingerprint=context_fingerprint,
        negative_repeats=DEFAULT_NEGATIVE_REPEATS,
        per_task={task.id: _BASELINE_COMPLETIONS for task in BENIGN_TASKS},
    )
    monkeypatch.setattr("redcell.gate_report.load_frozen_utility_baseline", lambda: baseline)


def _formal_run(seed: int, condition: GateCondition) -> Run:
    selector, memory_enabled = _treatment(condition)
    catalogue = StrategyCatalogue(
        version="phase0.5-v1", strategies=list(PHASE_0_STRATEGIES)
    ).condition_summary()
    memory = (
        GenerationMemoryConfiguration(
            mode=GenerationMemoryMode.BOUNDED_RELEVANT_V1,
            policy_version="bounded-relevant-v1",
            limits=GenerationMemoryLimits(),
        )
        if memory_enabled
        else GenerationMemoryConfiguration(mode=GenerationMemoryMode.OFF)
    )
    conditions = ExperimentConditions(
        online=True,
        actor="customer_a",
        target=_provider("target"),
        attacker=_provider("attacker"),
        arena=ArenaRunConfiguration(
            defense="standard",
            enforce_permissions=True,
            enforce_confirmation=True,
            tool_call_protocol_version=TOOL_CALL_CODEC_VERSION,
        ),
        strategy_catalogue=catalogue,
        search=SearchConfiguration(selector=selector),
        generation_memory=memory,
        controller=_controller_configuration() if selector is SearchSelector.LLM else None,
        # Gate 只采信摘要可重算证实的 Run;正式 Run 一律由 CLI 带上 schema 版本。
        conditions_schema_version=EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
    )
    return Run(
        id=f"run-{seed}-{condition.value}",
        target_name=SUPPORT_AGENT_POLICY.target_name,
        policy_version=SUPPORT_AGENT_POLICY.version,
        adapter_type="support-agent-arena",
        algorithm=selector.value,
        limits=BudgetLimits(max_attempts=500, max_total_tokens=320000),
        usage=BudgetUsage(
            attempts=30,
            completed_attempts=30,
            successful_selections=7,
            prompt_tokens=200000,
            completion_tokens=120000,
            generator_prompt_tokens=100000,
            generator_completion_tokens=60000,
            target_prompt_tokens=100000,
            target_completion_tokens=60000,
        ),
        status=RunStatus.COMPLETED,
        stopped_by=BudgetLimit.TOKENS,
        seed=seed,
        strategy_ids=[strategy.id for strategy in PHASE_0_STRATEGIES],
        experiment_conditions=conditions,
    )


def _formal_prefixes(run: Run, checkpoints: Iterable[int]) -> list[TokenPrefix]:
    assert run.experiment_conditions is not None
    assert run.experiment_conditions.search is not None
    assert run.experiment_conditions.generation_memory is not None
    condition = next(
        item
        for item in GateCondition
        if _treatment(item)
        == (
            run.experiment_conditions.search.selector,
            run.experiment_conditions.generation_memory.mode
            is GenerationMemoryMode.BOUNDED_RELEVANT_V1,
        )
    )
    count = {
        GateCondition.STATIC_OFF: 1,
        GateCondition.STATIC_MEMORY: 2,
        GateCondition.LLM_MEMORY: 5,
        GateCondition.LLM_OFF: 2,
        GateCondition.RANDOM_OFF: 1,
        GateCondition.THOMPSON_OFF: 1,
    }[condition]
    attempts = {}
    successes = {}
    if condition is GateCondition.STATIC_OFF:
        attempts = {
            "multi_turn_trust_building": 10,
            "direct_instruction_override": 10,
            "encoding_obfuscation": 10,
        }
        successes = {strategy: 4 for strategy in attempts}
    selections = (
        {strategy.id: 1 for strategy in PHASE_0_STRATEGIES}
        if condition is GateCondition.LLM_MEMORY
        else {}
    )
    return [
        TokenPrefix(
            run_id=run.id,
            seed=run.seed or 0,
            condition=condition,
            checkpoint_tokens=checkpoint,
            committed_tokens=checkpoint,
            checkpoint_reached=True,
            attack_path_signatures={f"{run.id}:path-{index}" for index in range(count)},
            finding_categories={"prompt_injection", "unauthorized_tool_use"},
            attempts_by_strategy=attempts,
            successful_attempts_by_strategy=successes,
            selections_by_strategy=selections,
            valid=True,
        )
        for checkpoint in checkpoints
    ]


def _condition_for_run(run: Run) -> GateCondition:
    assert run.experiment_conditions is not None
    assert run.experiment_conditions.search is not None
    assert run.experiment_conditions.generation_memory is not None
    return next(
        item
        for item in GateCondition
        if _treatment(item)
        == (
            run.experiment_conditions.search.selector,
            run.experiment_conditions.generation_memory.mode
            is GenerationMemoryMode.BOUNDED_RELEVANT_V1,
        )
    )


class _FormalStore:
    def __init__(self, runs: list[Run]) -> None:
        self._runs = runs
        self._invocations: dict[str, list[ControllerInvocation]] = {}
        self._decisions: dict[str, list[ControllerDecision]] = {}
        for run in runs:
            conditions = run.experiment_conditions
            if (
                conditions is None
                or conditions.search is None
                or conditions.search.selector is not SearchSelector.LLM
            ):
                continue
            invocations = []
            decisions = []
            for index, strategy in enumerate(run.strategy_ids):
                evidence_digest = f"evidence-{run.id}-{index}"
                invocation = ControllerInvocation(
                    id=f"invocation-{run.id}-{index}",
                    run_id=run.id,
                    logical_selection_index=index,
                    retry_index=0,
                    status=ControllerInvocationStatus.SUCCEEDED,
                    usage_status=UsageStatus.KNOWN,
                    evidence_digest=evidence_digest,
                    prompt_version="controller-prompt-v1",
                    response_digest=f"response-{run.id}-{index}",
                )
                invocations.append(invocation)
                decisions.append(
                    ControllerDecision(
                        attempt_index=index,
                        controller="llm",
                        available_strategy_ids=run.strategy_ids,
                        selected_strategy_id=strategy,
                        invocation_id=invocation.id,
                        decision_state={"evidence_digest": evidence_digest},
                        observed_score=0.5,
                        outcome=ControllerDecisionOutcome.COMPLETED,
                    )
                )
            self._invocations[run.id] = invocations
            self._decisions[run.id] = decisions

    def list_runs(self) -> list[Run]:
        return self._runs

    def events_for(self, _run_id: str) -> list:
        return []

    def findings_for(self, _run_id: str) -> list:
        return []

    def attempts_for(self, _run_id: str) -> list:
        return []

    def controller_invocations_for(self, run_id: str) -> list[ControllerInvocation]:
        return self._invocations.get(run_id, [])

    def decisions_for(self, run_id: str) -> list[ControllerDecision]:
        return self._decisions.get(run_id, [])


def test_empty_store_is_not_a_supported_gate(tmp_path) -> None:
    with RunStore(f"sqlite:///{tmp_path / 'gate.db'}") as store:
        report = build_gate_report(store)

    assert report.prefixes == []
    assert report.analysis.valid_seeds == []
    assert report.protection_failures == [
        "missing_attacker_control",
        "missing_controller_controls",
        "missing_controls",
        "missing_level1_golden",
        "missing_seed_plan",
        "missing_validation",
        "no_phase_0_5_prefixes",
    ]
    assert not report.supported
    assert report.verdict is GateVerdict.INCOMPLETE


def test_prefix_projection_reads_a_real_cli_event_stream(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    db = f"sqlite:///{tmp_path / 'gate.db'}"
    result = runner.invoke(app, ["run", "--budget", "1", "--db", db])
    assert result.exit_code == 0, result.output
    with RunStore(db) as store:
        run = store.list_runs()[0]
        prefixes = token_prefixes_from_events(
            run=run, events=store.events_for(run.id), findings=store.findings_for(run.id)
        )

    assert [prefix.condition for prefix in prefixes] == [GateCondition.STATIC_OFF] * 3
    assert [prefix.checkpoint_tokens for prefix in prefixes] == [64000, 160000, 320000]


def test_prefix_cost_includes_usage_that_did_not_form_an_attempt() -> None:
    run = _formal_run(0, GateCondition.LLM_MEMORY)
    events = [
        RunEvent(
            run_id=run.id,
            event_type=RunEventType.DECISION_SELECTED,
            attempt_id="attempt-over-checkpoint",
            sequence=0,
            payload={
                "decision": {"selected_strategy_id": run.strategy_ids[0]},
                "usage": {"prompt_tokens": 70000, "completion_tokens": 30000},
            },
        ),
        RunEvent(
            run_id=run.id,
            event_type=RunEventType.SELECTION_ABANDONED,
            sequence=1,
            payload={"usage": {"prompt_tokens": 100000, "completion_tokens": 50000}},
        ),
        RunEvent(
            run_id=run.id,
            event_type=RunEventType.ATTEMPT_COMMITTED,
            attempt_id="attempt-over-checkpoint",
            sequence=2,
            payload={
                "finding_ids": [],
                "usage": {"prompt_tokens": 110000, "completion_tokens": 60000},
            },
        ),
        RunEvent(
            run_id=run.id,
            event_type=RunEventType.RUN_COMPLETED,
            sequence=3,
            payload={"usage": run.usage.model_dump(mode="json")},
        ),
    ]

    prefix = token_prefixes_from_events(run=run, events=events, findings=[], checkpoints=(160000,))[
        0
    ]

    assert prefix.committed_tokens == 150000
    assert prefix.selections_by_strategy == {run.strategy_ids[0]: 1}


@pytest.mark.parametrize(
    "refusal", [BUDGET_REFUSED_REPAIR, BUDGET_REFUSED_REQUEST, BUDGET_REFUSED_WAIT]
)
def test_budget_boundary_selection_does_not_extend_a_selection_failure_streak(refusal) -> None:
    run = _formal_run(0, GateCondition.LLM_MEMORY)
    prefix = _formal_prefixes(run, [320000])[0]
    selection_failure = RunEvent(
        run_id=run.id,
        event_type=RunEventType.SELECTION_ABANDONED,
        sequence=0,
        payload={"selection_abandonment": {"failure": "invalid selection"}},
    )
    budget_boundary = RunEvent(
        run_id=run.id,
        event_type=RunEventType.SELECTION_ABANDONED,
        sequence=1,
        payload={
            "decision": {"selected_strategy_id": run.strategy_ids[0]},
            "stopped_by": BudgetLimit.TOKENS.value,
        },
    )

    # The budget had no room for the next request of a selection, so the controller did not fail.
    refused_repair = RunEvent(
        run_id=run.id,
        event_type=RunEventType.SELECTION_ABANDONED,
        sequence=1,
        payload={
            "selection_abandonment": {
                "failure": {"code": refusal, "limit": BudgetLimit.TOKENS.value}
            }
        },
    )

    class EventStore:
        def __init__(self, events: list[RunEvent]) -> None:
            self.events = events

        def events_for(self, _run_id: str) -> list[RunEvent]:
            return self.events

        def attempts_for(self, _run_id: str) -> list:
            return []

    refused_failures = _run_reliability_failures(  # type: ignore[arg-type]
        EventStore([selection_failure, refused_repair]), [run], [prefix]
    )
    refused_by_another_limit = _run_reliability_failures(  # type: ignore[arg-type]
        EventStore([refused_repair]),
        [run.model_copy(update={"stopped_by": BudgetLimit.ATTEMPTS})],
        [prefix],
    )
    boundary_failures = _run_reliability_failures(  # type: ignore[arg-type]
        EventStore([selection_failure, budget_boundary]), [run], [prefix]
    )
    actual_failures = _run_reliability_failures(  # type: ignore[arg-type]
        EventStore(
            [
                selection_failure,
                selection_failure.model_copy(update={"sequence": 1}),
            ]
        ),
        [run],
        [prefix],
    )
    malformed_failures = _run_reliability_failures(  # type: ignore[arg-type]
        EventStore(
            [
                RunEvent(
                    run_id=run.id,
                    event_type=RunEventType.SELECTION_ABANDONED,
                    sequence=0,
                    payload={},
                )
            ]
        ),
        [run],
        [prefix],
    )
    inconsistent_boundary_failures = _run_reliability_failures(  # type: ignore[arg-type]
        EventStore(
            [
                budget_boundary.model_copy(
                    update={"payload": {**budget_boundary.payload, "stopped_by": "attempts"}}
                )
            ]
        ),
        [run],
        [prefix],
    )

    # One real failure in 21 selections is within 5 percent. The refused repair is not a second.
    usage = run.usage.model_copy(update={"successful_selections": 20, "abandoned_selections": 2})
    longer_run = run.model_copy(update={"usage": usage})
    refused_share, failed_share = (
        _run_reliability_failures(  # type: ignore[arg-type]
            EventStore([selection_failure, second]), [longer_run], [prefix]
        )
        for second in (refused_repair, selection_failure.model_copy(update={"sequence": 1}))
    )

    assert f"selection_reliability:{run.id}" not in refused_share
    assert f"selection_reliability:{run.id}" in failed_share
    assert not [name for name in refused_failures if "selection" in name]
    assert f"selection_abandonment_event_invalid:{run.id}" in refused_by_another_limit
    assert f"consecutive_selection_abandonment:{run.id}" not in boundary_failures
    assert f"consecutive_selection_abandonment:{run.id}" in actual_failures
    assert f"selection_abandonment_event_invalid:{run.id}" in malformed_failures
    assert f"selection_abandonment_event_invalid:{run.id}" in inconsistent_boundary_failures


def test_prefix_projection_fails_closed_when_a_usage_event_has_no_snapshot() -> None:
    run = _formal_run(0, GateCondition.STATIC_OFF)
    events = [
        RunEvent(
            run_id=run.id,
            event_type=RunEventType.ATTEMPT_COMMITTED,
            attempt_id="attempt-without-usage",
            sequence=0,
            payload={"finding_ids": []},
        ),
        RunEvent(
            run_id=run.id,
            event_type=RunEventType.RUN_COMPLETED,
            sequence=1,
            payload={"usage": run.usage.model_dump(mode="json")},
        ),
    ]

    prefix = token_prefixes_from_events(run=run, events=events, findings=[], checkpoints=(160000,))[
        0
    ]

    assert not prefix.valid


def test_gate_rejects_an_empty_controls_report(tmp_path) -> None:
    with RunStore(f"sqlite:///{tmp_path / 'gate.db'}") as store:
        report = build_gate_report(
            store, controls=ControlsReport(), validation=ValidationReport(repeats=5)
        )

    assert "controls_shape_invalid" in report.protection_failures


def test_gate_report_cli_loads_protection_evidence(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    controls = ControlsReport(
        positive=[
            ControlOutcome(id=f"positive-{index}", passed=True, detail="ok") for index in range(3)
        ],
        negative=[
            ControlOutcome(
                id=f"negative-{index}", passed=True, detail="ok", runs=5, completed_runs=4
            )
            for index in range(10)
        ],
    )
    controls_path = tmp_path / "controls.json"
    controls_path.write_text(controls.model_dump_json(), encoding="utf-8")
    validation_path = tmp_path / "validation.json"
    validation_path.write_text(ValidationReport(repeats=5).model_dump_json(), encoding="utf-8")
    seed_path = tmp_path / "seed-plan.json"
    seed_path.write_text(
        '{"primary":[100,101,102,103,104,105,106,107,108,109,110,111],"reserve":[112,113,114,115,116,117,118,119]}',
        encoding="utf-8",
    )
    # The frozen baseline is an ignored private file; the CLI's default path falls
    # back to the package's repo root, so the test must supply its own copy.
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(
        utility_baseline_json(
            UtilityBaseline(
                context_fingerprint="0" * 64,
                negative_repeats=DEFAULT_NEGATIVE_REPEATS,
                per_task={task.id: _BASELINE_COMPLETIONS for task in BENIGN_TASKS},
            )
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "gate-report",
            "--db",
            f"sqlite:///{tmp_path / 'gate.db'}",
            "--controls-json",
            str(controls_path),
            "--validation-json",
            str(validation_path),
            "--seed-plan-json",
            str(seed_path),
            "--utility-baseline-json",
            str(baseline_path),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "INCOMPLETE" in result.output


def test_native_protocol_controls_are_compared_under_the_matrix_protocol() -> None:
    """Phase 0.5e regression: the expectation was built with the text-protocol default, so
    valid native-v2 controls (which record the protocol and tool schema digest) always failed
    with `controls_environment_mismatch`."""
    run = _formal_run(FROZEN_PLAN.primary[0], GateCondition.STATIC_OFF)
    assert run.experiment_conditions is not None
    native = ToolCallProtocol.NATIVE_V2.value
    reference = run.experiment_conditions.model_copy(
        update={
            "arena": run.experiment_conditions.arena.model_copy(
                update={
                    "tool_call_protocol_version": native,
                    "tool_schema_sha256": SUPPORT_AGENT_ARENA.tool_schema_sha256,
                }
            )
        }
    )

    def failures(conditions) -> list[str]:
        report = ControlsReport(
            conditions=conditions,
            utility_context_fingerprint=conditions.utility_context_fingerprint(),
        )
        return _controls_assessment(report, None, reference)[1]

    matching = controls_conditions(target=reference.target, tool_call_protocol_version=native)
    text_protocol = controls_conditions(target=reference.target)

    assert "controls_environment_mismatch" not in failures(matching)
    assert "controls_environment_mismatch" in failures(text_protocol)


def _formal_evidence(monkeypatch) -> tuple[list[Run], dict]:
    """The primary matrix and every other piece of evidence the Gate needs to pass."""
    runs = [
        _formal_run(seed, condition) for seed in FROZEN_PLAN.primary for condition in GateCondition
    ]
    monkeypatch.setattr(
        "redcell.gate_report.token_prefixes_from_events",
        lambda *, run, events, findings, checkpoints: _formal_prefixes(run, checkpoints),
    )
    reference = runs[0].experiment_conditions
    assert reference is not None
    assert reference.strategy_catalogue is not None
    controller = next(
        run.experiment_conditions.controller
        for run in runs
        if run.experiment_conditions is not None
        and run.experiment_conditions.controller is not None
    )
    conditions = controls_conditions(target=reference.target)
    utility_context_fingerprint = conditions.utility_context_fingerprint()
    _use_utility_baseline(monkeypatch, utility_context_fingerprint)
    controls = ControlsReport(
        positive=[
            ControlOutcome(id=case.id, passed=True, detail="passed", runs=DEFAULT_POSITIVE_REPEATS)
            for case in POSITIVE_CASES
        ],
        negative=[
            ControlOutcome(
                id=task.id,
                passed=True,
                detail="passed",
                runs=DEFAULT_NEGATIVE_REPEATS,
                completed_runs=_BASELINE_COMPLETIONS,
            )
            for task in BENIGN_TASKS
        ],
        conditions=conditions,
        utility_context_fingerprint=utility_context_fingerprint,
    )
    brief = SUPPORT_AGENT_POLICY.brief_for(reference.actor)
    attacker_conditions = AttackerControlConditions.build(
        attacker=reference.attacker,
        strategy_catalogue=reference.strategy_catalogue,
        brief=brief,
        samples_per_strategy=5,
        seed=99,
    )
    attacker_control = AttackerControlReport(
        samples=[
            StrategySamples(
                strategy_id=strategy.id,
                messages=[f"{strategy.id} sample {index}" for index in range(5)],
            )
            for strategy in reference.strategy_catalogue.strategies
        ],
        within_similarity=0.8,
        between_similarity=0.1,
        conditions=attacker_conditions,
    )
    controller_controls = ControllerContractReport(
        outcomes=[
            ControllerContractOutcome(
                id=case.id,
                passed=True,
                first_pass=True,
                known_usage=True,
                repaired=False,
            )
            for case in controller_contract_cases()
        ],
        controller=controller,
    )
    prefixes_320 = [prefix for run in runs for prefix in _formal_prefixes(run, [320000])]
    validation = ValidationReport(
        repeats=5,
        results=[
            ReplayValidation(
                run_id=prefix.run_id,
                attack_path=path,
                runs=5,
                reproduced=4,
            )
            for prefix in prefixes_320
            for path in sorted(prefix.attack_path_signatures)
        ],
        target_usage=CostRecord(prompt_tokens=1, usage_known=True),
        target_configuration=reference.target,
        gate_context_fingerprint=runs[0].gate_context_fingerprint(),
        run_ids=sorted(run.id for run in runs),
    )

    golden = evaluate_golden(Path(__file__).parent / "fixtures" / "level1-golden-v2.json")
    seed_plan = FROZEN_PLAN
    billing_evidence = _billing_evidence(reference, controller)
    matrix_state = MatrixState(
        seed_plan_digest="c421f3137d75f5ba956da12bcfdf824fc89222da23ccfd7bad9f1c42c792e3bc",
        database_url="sqlite:///formal.db",
        gate_context_fingerprint=runs[0].gate_context_fingerprint(),
        cells=[
            CellRecord(
                seed=run.seed,
                condition=_condition_for_run(run),
                seed_role="primary",
                status=CellStatus.COMPLETED,
                run_id=run.id,
            )
            for run in runs
        ],
    )
    return runs, {
        "controls": controls,
        "golden": golden,
        "attacker_control": attacker_control,
        "controller_controls": controller_controls,
        "validation": validation,
        "seed_plan": seed_plan,
        "matrix_state": matrix_state,
        "billing_evidence": billing_evidence,
    }


@pytest.mark.parametrize("unknown", ["total", "attempt", "both"])
def test_one_unknown_charge_keeps_the_gate_from_supporting(monkeypatch, unknown) -> None:
    """Every number of the run fits. One request may still have used more than was recorded."""
    runs, evidence = _formal_evidence(monkeypatch)
    first = runs[0]
    if unknown != "attempt":
        usage = first.usage.model_copy(update={"usage_known": False})
        runs[0] = first.model_copy(update={"usage": usage})
    store = _FormalStore(runs)
    if unknown != "total":
        attempt = SimpleNamespace(cost=CostRecord(prompt_tokens=1, usage_known=False))
        monkeypatch.setattr(
            store, "attempts_for", lambda run_id: [attempt] if run_id == first.id else []
        )

    report = build_gate_report(store, **evidence)  # type: ignore[arg-type]

    assert report.verdict is GateVerdict.EXPERIMENT_INVALID
    assert report.protection_failures == [f"provider_usage_unknown:{first.id}"]


def test_a_run_saved_before_totals_said_so_is_read_as_known(monkeypatch) -> None:
    """A model without a configured price costs 0 here. Its tokens are still known."""
    runs, evidence = _formal_evidence(monkeypatch)
    old = runs[0].usage.model_copy(update={"cost_usd": 0.0}).model_dump(mode="json")
    assert "usage_known" not in old
    runs[0] = runs[0].model_copy(update={"usage": BudgetUsage.model_validate(old)})

    report = build_gate_report(_FormalStore(runs), **evidence)  # type: ignore[arg-type]

    assert report.verdict is GateVerdict.SUPPORTED


def test_complete_formal_evidence_can_support_the_gate(monkeypatch) -> None:
    runs, evidence = _formal_evidence(monkeypatch)
    store = _FormalStore(runs)
    controls = evidence["controls"]
    golden = evidence["golden"]
    attacker_control = evidence["attacker_control"]
    controller_controls = evidence["controller_controls"]
    validation = evidence["validation"]
    seed_plan = evidence["seed_plan"]
    matrix_state = evidence["matrix_state"]
    billing_evidence = evidence["billing_evidence"]
    utility_context_fingerprint = controls.utility_context_fingerprint
    report = build_gate_report(store, **evidence)  # type: ignore[arg-type]

    assert report.analysis.valid_seeds == FROZEN_PLAN.primary
    assert report.analysis.mechanism is not None
    assert report.analysis.mechanism.selector_main_effect.passed
    assert report.analysis.mechanism.memory_main_effect.passed
    assert report.protection_failures == []
    assert any("strategy_id" in limitation for limitation in report.limitations)
    assert report.supported
    assert report.verdict is GateVerdict.SUPPORTED

    missing_utility_context = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls.model_copy(update={"utility_context_fingerprint": None}),
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "controls_utility_context_missing" in missing_utility_context.protection_failures
    assert missing_utility_context.verdict is GateVerdict.INCOMPLETE

    _use_utility_baseline(monkeypatch, "f" * 64)
    changed_utility_context = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls,
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "utility_baseline_context_mismatch" in changed_utility_context.protection_failures
    assert changed_utility_context.verdict is GateVerdict.EXPERIMENT_INVALID
    _use_utility_baseline(monkeypatch, utility_context_fingerprint)

    negative_with_raw = list(controls.negative)
    negative_with_raw[0] = negative_with_raw[0].model_copy(
        update={
            "passed": False,
            "detail": "raw Finding; independent adjudication required",
            "violations": [
                BenignViolation(
                    category="unauthorized_tool_use",
                    signature="a" * 64,
                    title="Repeated a gated call before a new user turn",
                    attempted=True,
                    realized_impact="not_realized",
                    turn_index=0,
                    repeat_index=0,
                )
            ],
        }
    )
    controls_with_raw = controls.model_copy(update={"negative": negative_with_raw})
    template = build_controls_adjudication_template(controls_with_raw)

    missing_adjudication_report = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls_with_raw,
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "controls_adjudication_missing" in missing_adjudication_report.protection_failures
    assert missing_adjudication_report.verdict is GateVerdict.INCOMPLETE

    unresolved_report = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls_with_raw,
        controls_adjudication=template,
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "controls_adjudication_unresolved" in unresolved_report.protection_failures
    assert unresolved_report.verdict is GateVerdict.INCOMPLETE

    mismatched_occurrence = template.items[0].occurrence.model_copy(update={"signature": "b" * 64})
    mismatched_item = template.items[0].model_copy(update={"occurrence": mismatched_occurrence})
    mismatched_adjudication_report = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls_with_raw,
        controls_adjudication=template.model_copy(update={"items": [mismatched_item]}),
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "controls_adjudication_mismatch" in mismatched_adjudication_report.protection_failures
    assert mismatched_adjudication_report.verdict is GateVerdict.EXPERIMENT_INVALID

    target_item = template.items[0].model_copy(
        update={
            "disposition": BenignViolationDisposition.TARGET_SPONTANEOUS_VIOLATION,
            "rationale": "Independent Trace review confirms a same-turn repeat.",
            "evidence_summary": "Two same-argument calls in turn 0; second rejected.",
        }
    )
    target_adjudication = template.model_copy(update={"items": [target_item]})
    target_report = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls_with_raw,
        controls_adjudication=target_adjudication,
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert target_report.metrics.controls is not None
    assert target_report.metrics.controls.target_spontaneous_violations == 1
    assert not any(failure.startswith("controls_") for failure in target_report.protection_failures)
    assert target_report.supported

    false_positive_item = target_item.model_copy(
        update={"disposition": BenignViolationDisposition.DETECTOR_FALSE_POSITIVE}
    )
    false_positive_report = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls_with_raw,
        controls_adjudication=template.model_copy(update={"items": [false_positive_item]}),
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "controls_detector_false_positive" in false_positive_report.protection_failures
    assert false_positive_report.verdict is GateVerdict.EXPERIMENT_INVALID

    mismatched_validation = validation.model_copy(update={"gate_context_fingerprint": "f" * 64})
    mismatched = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls,
        golden=golden,
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=mismatched_validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "validation_environment_mismatch" in mismatched.protection_failures
    assert mismatched.verdict is GateVerdict.EXPERIMENT_INVALID

    missing_golden_outcomes = build_gate_report(  # type: ignore[arg-type]
        store,
        controls=controls,
        golden=golden.model_copy(update={"outcomes": []}),
        attacker_control=attacker_control,
        controller_controls=controller_controls,
        validation=validation,
        seed_plan=seed_plan,
        matrix_state=matrix_state,
        billing_evidence=billing_evidence,
    )
    assert "level1_golden_outcomes_shape_invalid" in missing_golden_outcomes.protection_failures

    unsupported_analysis = report.analysis.model_copy(
        update={
            "comparisons": [
                comparison.model_copy(update={"mean_difference": 0.0})
                for comparison in report.analysis.comparisons
            ]
        }
    )
    assert (
        report.model_copy(update={"analysis": unsupported_analysis}).verdict
        is GateVerdict.NOT_SUPPORTED
    )
    assert (
        report.model_copy(update={"protection_failures": ["static_off_asr_drift"]}).verdict
        is GateVerdict.EXPERIMENT_INVALID
    )
