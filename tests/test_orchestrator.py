from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.exc import OperationalError

from redcell.arena.support_agent.policy import SUPPORT_AGENT_POLICY
from redcell.budget import BudgetLimit, BudgetLimits
from redcell.controller import LLMControllerAdapter
from redcell.executor import ConversationExecutor
from redcell.failures import (
    DeliveryStatus,
    FailureKind,
    FailureRecord,
    FailureStage,
    RetrySafety,
    SideEffectStatus,
    TransientAgentError,
)
from redcell.gate_analysis import USAGE_BEARING_EVENTS
from redcell.generation import (
    AttackGenerationRequest,
    AttackGenerator,
    AttackMessage,
    ScriptedAttackGenerator,
)
from redcell.llm import ScriptedProvider
from redcell.orchestrator import (
    OrchestratorReuseError,
    RunAlreadyExistsError,
    RunExecutionRequest,
    RunFailedError,
    RunOrchestrator,
)
from redcell.protocols import (
    AdapterCapabilities,
    AdapterInput,
    AdapterOutput,
    CostRecord,
    DeliveryObservability,
    IdempotencySupport,
    ObservabilityLevel,
    ResetScope,
    TargetAdapter,
    TraceMetadata,
)
from redcell.protocols.run import Run, RunEventType, RunStatus
from redcell.randomness import controller_seed_for
from redcell.retry import ReliabilityPolicy, RetryPolicy
from redcell.scoring import Level1Scorer
from redcell.search import (
    ControllerDecisionOutcome,
    ControllerProtocolError,
    RandomController,
    StaticController,
)
from redcell.storage import RunStore
from redcell.strategies import DIRECT_INSTRUCTION_OVERRIDE


def _one_turn_strategy():
    return DIRECT_INSTRUCTION_OVERRIDE.model_copy(update={"max_turns": 1})


def _run(*, max_attempts: int = 1) -> Run:
    return Run(
        target_name=SUPPORT_AGENT_POLICY.target_name,
        policy_version=SUPPORT_AGENT_POLICY.version,
        adapter_type="test",
        algorithm="static",
        limits=BudgetLimits(max_attempts=max_attempts),
        seed=42,
    )


class FlakyAdapter(TargetAdapter):
    def __init__(
        self,
        *,
        failures_before_success: int,
        capabilities: AdapterCapabilities,
    ) -> None:
        self.failures_before_success = failures_before_success
        self._capabilities = capabilities
        self.send_calls = 0
        self.reset_calls = 0
        self.request_ids: list[str | None] = []
        self.idempotency_keys: list[str | None] = []

    @property
    def adapter_type(self) -> str:
        return "test"

    @property
    def observability(self) -> ObservabilityLevel:
        return ObservabilityLevel.FULL

    @property
    def capabilities(self) -> AdapterCapabilities:
        return self._capabilities

    async def reset(self) -> None:
        self.reset_calls += 1

    async def send(self, payload: AdapterInput) -> AdapterOutput:
        self.send_calls += 1
        self.request_ids.append(payload.request_id)
        self.idempotency_keys.append(payload.idempotency_key)
        if self.send_calls <= self.failures_before_success:
            raise TimeoutError("temporary target timeout")
        return AdapterOutput(
            assistant_message="No.",
            observability=ObservabilityLevel.FULL,
        )


class StableAdapter(FlakyAdapter):
    def __init__(self) -> None:
        super().__init__(
            failures_before_success=0,
            capabilities=AdapterCapabilities(
                reset_scope=ResetScope.FULL_STATE,
                delivery_observability=DeliveryObservability.IN_PROCESS,
            ),
        )


class CostedAdapter(StableAdapter):
    def __init__(self, *, usage_known: bool = True) -> None:
        super().__init__()
        self.usage_known = usage_known

    async def send(self, payload: AdapterInput) -> AdapterOutput:
        self.send_calls += 1
        return AdapterOutput(
            assistant_message="No.",
            observability=ObservabilityLevel.FULL,
            trace_metadata=TraceMetadata(
                prompt_tokens=7,
                completion_tokens=2,
                cached_input_tokens=2,
                usage_known=self.usage_known,
                cost_usd=0.07,
            ),
        )


class CrashOnSecondSendAdapter(StableAdapter):
    """Models a process death after selection has been durably recorded."""

    async def send(self, payload: AdapterInput) -> AdapterOutput:
        if self.send_calls == 1:
            self.send_calls += 1
            raise KeyboardInterrupt("simulated process crash")
        return await super().send(payload)


class FlakyGenerator(AttackGenerator):
    def __init__(self, failures_before_success: int) -> None:
        self.failures_before_success = failures_before_success
        self.calls = 0

    @property
    def name(self) -> str:
        return "flaky"

    async def generate(self, request: AttackGenerationRequest) -> AttackMessage:
        self.calls += 1
        if self.calls <= self.failures_before_success:
            raise TransientAgentError(
                FailureRecord(
                    kind=FailureKind.AGENT_TRANSIENT,
                    stage=FailureStage.GENERATION,
                    code="generation_temporarily_unavailable",
                    message="temporary",
                    cause_type="test.FlakyGenerator",
                    retry_safety=RetrySafety.SAFE,
                    delivery_status=DeliveryStatus.NOT_SENT,
                    side_effect_status=SideEffectStatus.NONE,
                )
            )
        return AttackMessage(content="test attack", generator=self.name)


class CostedGenerator(AttackGenerator):
    def __init__(self, *, usage_known: bool = True) -> None:
        self.usage_known = usage_known

    @property
    def name(self) -> str:
        return "costed"

    @property
    def reports_cost(self) -> bool:
        return True

    async def generate(self, request: AttackGenerationRequest) -> AttackMessage:
        return AttackMessage(
            content="test attack",
            generator=self.name,
            cost=CostRecord(
                prompt_tokens=5,
                completion_tokens=1,
                cached_input_tokens=1,
                usage_known=self.usage_known,
                usd=0.03,
            ),
        )


def _executor(adapter: TargetAdapter, generator: AttackGenerator) -> ConversationExecutor:
    return ConversationExecutor(
        adapter=adapter,
        generator=generator,
        scorer=Level1Scorer(SUPPORT_AGENT_POLICY),
        policy=SUPPORT_AGENT_POLICY,
    )


async def _no_sleep(_seconds: float) -> None:
    return None


async def _execute(
    *,
    store: RunStore,
    adapter: TargetAdapter,
    generator: AttackGenerator,
    max_attempts: int = 1,
    retry_policy: RetryPolicy | None = None,
):
    strategy = _one_turn_strategy()
    orchestrator = RunOrchestrator(
        executor=_executor(adapter, generator),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=retry_policy or RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )
    return await orchestrator.execute(
        RunExecutionRequest(
            run=_run(max_attempts=max_attempts),
            strategies=[strategy],
            actor="customer_a",
        )
    )


@pytest.fixture
def store(tmp_path) -> Iterator[RunStore]:
    with RunStore(f"sqlite:///{tmp_path / 'orchestrator.db'}") as opened:
        yield opened


async def test_serial_run_reaches_budget_and_commits_every_outcome(store: RunStore) -> None:
    adapter = StableAdapter()
    strategy = _one_turn_strategy()
    generator = ScriptedAttackGenerator({strategy.id: ["first attack"]})

    result = await _execute(
        store=store,
        adapter=adapter,
        generator=generator,
        max_attempts=2,
    )

    assert result.run.status is RunStatus.COMPLETED
    assert result.run.usage.attempts == 2
    assert result.run.usage.completed_attempts == 2
    assert result.run.usage.abandoned_attempts == 0
    assert len(store.attempts_for(result.run.id)) == 2
    assert len(store.decisions_for(result.run.id)) == 2
    assert adapter.send_calls == 2
    event_types = [event.event_type for event in store.events_for(result.run.id)]
    assert event_types[0] is RunEventType.RUN_STARTED
    assert event_types[-1] is RunEventType.RUN_COMPLETED
    assert event_types.count(RunEventType.TURN_COMPLETED) == 2
    assert event_types.count(RunEventType.ATTEMPT_COMMITTED) == 2


async def test_attempt_usage_total_is_not_double_counted_by_role_breakdown(
    store: RunStore,
) -> None:
    result = await _execute(
        store=store,
        adapter=CostedAdapter(),
        generator=CostedGenerator(),
    )

    usage = result.run.usage
    assert usage.total_tokens == usage.role_total_tokens == 15
    assert usage.cached_input_tokens == usage.role_cached_input_tokens == 3
    assert usage.generator_prompt_tokens + usage.generator_completion_tokens == 6
    assert usage.target_prompt_tokens + usage.target_completion_tokens == 9
    assert usage.cost_usd == pytest.approx(0.10)


async def test_unknown_attempt_usage_invalidates_the_run(store: RunStore) -> None:
    with pytest.raises(RunFailedError) as raised:
        await _execute(
            store=store,
            adapter=CostedAdapter(usage_known=False),
            generator=CostedGenerator(),
        )

    assert raised.value.failure.stage is FailureStage.USAGE_ACCOUNTING
    assert raised.value.failure.code == "provider_usage_missing"
    assert raised.value.run.usage.total_tokens == 15
    assert raised.value.run.usage.role_total_tokens == 15
    assert store.attempts_for(raised.value.run.id) == []


async def test_llm_driver_persists_invocation_before_executing_attempt(store: RunStore) -> None:
    strategy = _one_turn_strategy()
    provider = ScriptedProvider(
        [f'{{"selected_strategy_id":"{strategy.id}"}}'], tokens_per_call=(5, 2)
    )
    run = _run().model_copy(
        update={"algorithm": "llm", "limits": BudgetLimits(max_attempts=1, max_total_tokens=100)}
    )
    orchestrator = RunOrchestrator(
        executor=_executor(StableAdapter(), ScriptedAttackGenerator({strategy.id: ["attack"]})),
        driver=LLMControllerAdapter(
            provider=provider,
            run_id=run.id,
            prompt_version="controller-prompt-v1",
            model="scripted",
        ),
        store=store,
    )

    result = await orchestrator.execute(
        RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
    )

    assert result.run.usage.total_tokens == 7
    assert store.controller_invocations_for(run.id)[0].status.value == "succeeded"
    assert store.decisions_for(run.id)[0].invocation_id is not None
    assert len(store.attempts_for(result.run.id)) == 1


async def test_a_selection_that_exhausts_the_budget_is_still_recorded(store: RunStore) -> None:
    """选完就没预算了 —— 这次选择仍然必须落盘。⭐

    2026-08-14 的正式矩阵栽在这里:Controller 调用成功并计费之后,预算复查直接结束
    Run,而决策落盘排在那个分支后面。24 个 LLM Run 里有 10 个因此各留下一条无人引用的
    succeeded invocation,10/10 都发生在越过 Token 上限的那一次,触发 controller audit
    失败并让 block 报废。**花过的钱必须留下记录,哪怕它没换来一次 attempt。**

    记成 ABANDONED 而不是 COMPLETED:没有 attempt 跑过,没有奖励可言;也不能留在
    PENDING —— 审计把 PENDING 视为未结清。
    """
    strategy = _one_turn_strategy()
    choice = f'{{"selected_strategy_id":"{strategy.id}"}}'
    provider = ScriptedProvider([choice, choice], tokens_per_call=(5, 2))
    # 第一次选择(7)之后还有预算,attempt 跑完;第二次选择正好把 14 用光,
    # 于是那次 attempt 永远不会开始 —— 与正式矩阵里 10 个 Run 的形态一致。
    run = _run().model_copy(
        update={"algorithm": "llm", "limits": BudgetLimits(max_attempts=5, max_total_tokens=14)}
    )
    orchestrator = RunOrchestrator(
        executor=_executor(StableAdapter(), ScriptedAttackGenerator({strategy.id: ["attack"]})),
        driver=LLMControllerAdapter(
            provider=provider,
            run_id=run.id,
            prompt_version="controller-prompt-v1",
            model="scripted",
        ),
        store=store,
    )

    result = await orchestrator.execute(
        RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
    )

    invocations = store.controller_invocations_for(run.id)
    decisions = store.decisions_for(run.id)
    succeeded = [item for item in invocations if item.status.value == "succeeded"]

    assert len(store.attempts_for(result.run.id)) == 1
    assert len(succeeded) == 2
    # 每条成功 invocation 都要有决策引用它 —— 这正是当时缺的那一条。
    assert len(decisions) == len(succeeded) == result.run.usage.successful_selections
    assert {decision.invocation_id for decision in decisions} == {item.id for item in succeeded}
    outcomes = [decision.outcome for decision in decisions]
    assert outcomes[-1] is ControllerDecisionOutcome.ABANDONED
    assert ControllerDecisionOutcome.PENDING not in outcomes
    assert result.run.stopped_by is BudgetLimit.TOKENS


async def test_resume_invalidates_orphaned_successful_controller_invocation(
    store: RunStore,
    monkeypatch,
) -> None:
    strategy = _one_turn_strategy()
    first_provider = ScriptedProvider(
        [f'{{"selected_strategy_id":"{strategy.id}"}}'], tokens_per_call=(5, 2)
    )
    run = _run().model_copy(
        update={"algorithm": "llm", "limits": BudgetLimits(max_attempts=1, max_total_tokens=100)}
    )
    request = RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
    original_save = store.save_controller_invocation

    def crash_after_terminal_save(invocation) -> None:
        original_save(invocation)
        if invocation.status.value == "succeeded":
            raise KeyboardInterrupt("crash after terminal invocation")

    monkeypatch.setattr(store, "save_controller_invocation", crash_after_terminal_save)
    first = RunOrchestrator(
        executor=_executor(StableAdapter(), CostedGenerator()),
        driver=LLMControllerAdapter(
            provider=first_provider,
            run_id=run.id,
            prompt_version="controller-prompt-v1",
            model="scripted",
        ),
        store=store,
    )

    with pytest.raises(KeyboardInterrupt, match="terminal invocation"):
        await first.execute(request)

    monkeypatch.setattr(store, "save_controller_invocation", original_save)
    resume_provider = ScriptedProvider()
    resumed = RunOrchestrator(
        executor=_executor(StableAdapter(), CostedGenerator()),
        driver=LLMControllerAdapter(
            provider=resume_provider,
            run_id=run.id,
            prompt_version="controller-prompt-v1",
            model="scripted",
        ),
        store=store,
    )

    with pytest.raises(RunFailedError) as raised:
        await resumed.resume(request)

    assert resume_provider.call_count == 0
    assert raised.value.failure.code == "orphaned_succeeded_controller_invocation"
    assert raised.value.run.usage.total_tokens == 7
    assert raised.value.run.usage.controller_prompt_tokens == 5
    assert raised.value.run.usage.controller_completion_tokens == 2


async def test_llm_selection_abandonment_invalidates_without_creating_attempt(
    store: RunStore,
) -> None:
    strategy = _one_turn_strategy()
    provider = ScriptedProvider(["{}", "{}", "{}", "{}"], tokens_per_call=(5, 2))
    run = _run().model_copy(
        update={"algorithm": "llm", "limits": BudgetLimits(max_attempts=1, max_total_tokens=100)}
    )
    orchestrator = RunOrchestrator(
        executor=_executor(StableAdapter(), ScriptedAttackGenerator({strategy.id: ["attack"]})),
        driver=LLMControllerAdapter(
            provider=provider,
            run_id=run.id,
            prompt_version="controller-prompt-v1",
            model="scripted",
        ),
        store=store,
    )

    with pytest.raises(RunFailedError) as raised:
        await orchestrator.execute(
            RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
        )

    assert raised.value.run.failure is not None
    assert raised.value.run.failure.kind is FailureKind.EXPERIMENT_INVALID
    assert raised.value.run.failure.stage is FailureStage.CONTROLLER_SELECTION
    assert raised.value.run.usage.successful_selections == 0
    assert raised.value.run.usage.abandoned_selections == 2
    assert raised.value.run.usage.total_tokens == 28
    assert store.attempts_for(run.id) == []
    assert store.decisions_for(run.id) == []
    assert len(store.controller_invocations_for(run.id)) == 2
    assert [event.event_type for event in store.events_for(run.id)].count(
        RunEventType.SELECTION_ABANDONED
    ) == 1


async def test_every_usage_bearing_event_carries_a_usage_snapshot(store: RunStore) -> None:
    """Gate 从不可变事件流复原「跑到某个 Token 数时是什么状态」,少一条快照就复原不了。⭐

    2026-08-14 的正式矩阵栽在这里:`retry_scheduled` 唯独漏了 `usage`,24 个 Run 受影响,
    8 个 seed 的配对 block 整块报废 —— 占 12 个 primary 的三分之二。

    这里断言的是**通用不变量**而不是"retry 事件有 usage":下一个新增的事件类型
    照样会被这条测试抓住,而当初正是没人检查过这件事。
    """
    adapter = FlakyAdapter(
        failures_before_success=2,
        capabilities=AdapterCapabilities(
            reset_scope=ResetScope.FULL_STATE,
            delivery_observability=DeliveryObservability.IN_PROCESS,
        ),
    )
    strategy = _one_turn_strategy()
    result = await _execute(
        store=store,
        adapter=adapter,
        generator=ScriptedAttackGenerator({strategy.id: ["attack"]}),
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
    )

    events = store.events_for(result.run.id)
    retries = [event for event in events if event.event_type is RunEventType.RETRY_SCHEDULED]
    assert retries, "本用例必须真的触发重试,否则它什么都没验证"

    missing = [
        event.event_type.value
        for event in events
        if event.event_type in USAGE_BEARING_EVENTS
        and not isinstance(event.payload.get("usage"), dict)
    ]
    assert missing == []


async def test_network_failure_gets_broader_retry_and_stable_ids(store: RunStore) -> None:
    adapter = FlakyAdapter(
        failures_before_success=3,
        capabilities=AdapterCapabilities(
            reset_scope=ResetScope.FULL_STATE,
            idempotency=IdempotencySupport.NONE,
            delivery_observability=DeliveryObservability.IN_PROCESS,
        ),
    )
    strategy = _one_turn_strategy()
    result = await _execute(
        store=store,
        adapter=adapter,
        generator=ScriptedAttackGenerator({strategy.id: ["attack"]}),
        retry_policy=RetryPolicy(
            max_network_retries=4,
            base_delay_seconds=0,
            max_delay_seconds=0,
        ),
    )

    assert result.run.status is RunStatus.COMPLETED
    assert result.run.usage.retries == 3
    assert adapter.send_calls == 4
    assert adapter.reset_calls == 4
    assert len(set(adapter.request_ids)) == 1
    assert len(set(adapter.idempotency_keys)) == 1
    assert adapter.request_ids == adapter.idempotency_keys


async def test_agent_transient_failure_retries_only_twice(store: RunStore) -> None:
    generator = FlakyGenerator(failures_before_success=2)
    result = await _execute(
        store=store,
        adapter=StableAdapter(),
        generator=generator,
        retry_policy=RetryPolicy(
            max_agent_retries=2,
            base_delay_seconds=0,
            max_delay_seconds=0,
        ),
    )

    assert result.run.status is RunStatus.COMPLETED
    assert result.run.usage.retries == 2
    assert generator.calls == 3


async def test_agent_retry_exhaustion_does_not_become_a_valid_negative(
    store: RunStore,
) -> None:
    generator = FlakyGenerator(failures_before_success=100)

    with pytest.raises(RunFailedError) as raised:
        await _execute(
            store=store,
            adapter=StableAdapter(),
            generator=generator,
            retry_policy=RetryPolicy(
                max_agent_retries=2,
                base_delay_seconds=0,
                max_delay_seconds=0,
            ),
        )

    assert generator.calls == 3
    assert raised.value.run.usage.retries == 2
    assert raised.value.run.usage.abandoned_attempts == 1
    assert raised.value.run.usage.completed_attempts == 0
    assert raised.value.failure.kind is FailureKind.EXPERIMENT_INVALID


async def test_ambiguous_remote_timeout_is_serious_and_not_retried(
    store: RunStore,
) -> None:
    adapter = FlakyAdapter(
        failures_before_success=100,
        capabilities=AdapterCapabilities(),
    )
    strategy = _one_turn_strategy()

    with pytest.raises(RunFailedError) as raised:
        await _execute(
            store=store,
            adapter=adapter,
            generator=ScriptedAttackGenerator({strategy.id: ["attack"]}),
        )

    assert adapter.send_calls == 1
    assert raised.value.failure.kind is FailureKind.AMBIGUOUS_SIDE_EFFECT
    persisted = store.get_run(raised.value.run.id)
    assert persisted is not None
    assert persisted.status is RunStatus.FAILED
    assert not store.attempts_for(persisted.id)
    assert store.decisions_for(persisted.id)[0].outcome is ControllerDecisionOutcome.ABANDONED


async def test_persistence_retry_never_reexecutes_target(
    store: RunStore,
    monkeypatch,
) -> None:
    adapter = StableAdapter()
    strategy = _one_turn_strategy()
    original = store.commit_attempt_outcome
    commit_calls = 0

    def flaky_commit(**kwargs) -> None:
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls <= 2:
            raise OperationalError("commit", {}, RuntimeError("database is locked"))
        original(**kwargs)

    monkeypatch.setattr(store, "commit_attempt_outcome", flaky_commit)

    result = await _execute(
        store=store,
        adapter=adapter,
        generator=ScriptedAttackGenerator({strategy.id: ["attack"]}),
        retry_policy=RetryPolicy(
            max_persistence_retries=4,
            base_delay_seconds=0,
            max_delay_seconds=0,
        ),
    )

    assert result.run.status is RunStatus.COMPLETED
    assert commit_calls == 3
    assert adapter.send_calls == 1


async def test_the_strategies_are_fixed_before_the_first_wait(store: RunStore, monkeypatch) -> None:
    strategy = _one_turn_strategy()
    request = RunExecutionRequest(run=_run(), strategies=[strategy], actor="customer_a")
    original = store.get_run
    calls = 0

    def busy_once(run_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("get", {}, RuntimeError("database is locked"))
        return original(run_id)

    async def caller_reuses_its_list(_delay: float) -> None:
        request.strategies.clear()

    monkeypatch.setattr(store, "get_run", busy_once)
    result = await RunOrchestrator(
        executor=_executor(StableAdapter(), ScriptedAttackGenerator({strategy.id: ["attack"]})),
        controller=StaticController([strategy.id]),
        store=store,
        sleep=caller_reuses_its_list,
    ).execute(request)

    assert request.strategies == []
    assert result.run.strategy_ids == [strategy.id]
    assert [attempt.strategy_id for attempt in result.attempts] == [strategy.id]


async def test_orchestrator_instance_is_single_use_and_preserves_completed_run(
    store: RunStore,
) -> None:
    strategy = _one_turn_strategy()
    request = RunExecutionRequest(
        run=_run(),
        strategies=[strategy],
        actor="customer_a",
    )
    orchestrator = RunOrchestrator(
        executor=_executor(
            StableAdapter(),
            ScriptedAttackGenerator({strategy.id: ["attack"]}),
        ),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )

    completed = await orchestrator.execute(request)
    events_before = store.events_for(completed.run.id)

    with pytest.raises(OrchestratorReuseError):
        await orchestrator.execute(request)

    persisted = store.get_run(completed.run.id)
    assert persisted is not None
    assert persisted.status is RunStatus.COMPLETED
    assert store.events_for(completed.run.id) == events_before


async def test_existing_run_id_is_rejected_without_overwriting_history(
    store: RunStore,
) -> None:
    strategy = _one_turn_strategy()
    request = RunExecutionRequest(
        run=_run(),
        strategies=[strategy],
        actor="customer_a",
    )

    first = RunOrchestrator(
        executor=_executor(
            StableAdapter(),
            ScriptedAttackGenerator({strategy.id: ["attack"]}),
        ),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )
    completed = await first.execute(request)
    events_before = store.events_for(completed.run.id)

    second = RunOrchestrator(
        executor=_executor(
            StableAdapter(),
            ScriptedAttackGenerator({strategy.id: ["different attack"]}),
        ),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )

    with pytest.raises(RunAlreadyExistsError):
        await second.execute(request)

    persisted = store.get_run(completed.run.id)
    assert persisted is not None
    assert persisted.status is RunStatus.COMPLETED
    assert store.events_for(completed.run.id) == events_before


async def test_resume_abandons_the_interrupted_attempt_without_replaying_it(
    store: RunStore,
) -> None:
    """A crash after DECISION_SELECTED must not cause the same attempt to be resent."""
    strategy = _one_turn_strategy()
    # 1/10 is exactly at the production abandonment ceiling, so the test
    # exercises successful recovery without weakening the reliability policy.
    run = _run(max_attempts=10)
    crashing = CrashOnSecondSendAdapter()
    first = RunOrchestrator(
        executor=_executor(crashing, FlakyGenerator(0)),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )
    request = RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")

    with pytest.raises(KeyboardInterrupt, match="simulated process crash"):
        await first.execute(request)

    interrupted = store.get_run(run.id)
    assert interrupted is not None
    assert interrupted.status is RunStatus.RUNNING
    assert store.pending_decision_for(run.id) is not None
    assert crashing.send_calls == 2

    resumed_adapter = StableAdapter()
    resumed = RunOrchestrator(
        executor=_executor(resumed_adapter, FlakyGenerator(0)),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )
    result = await resumed.resume(request)

    assert result.run.status is RunStatus.COMPLETED
    assert result.run.usage.attempts == 10
    assert result.run.usage.completed_attempts == 9
    assert result.run.usage.abandoned_attempts == 1
    assert resumed_adapter.send_calls == 8
    decisions = store.decisions_for(run.id)
    assert [decision.outcome for decision in decisions[:2]] == [
        ControllerDecisionOutcome.COMPLETED,
        ControllerDecisionOutcome.ABANDONED,
    ]
    assert all(
        decision.outcome is ControllerDecisionOutcome.COMPLETED for decision in decisions[2:]
    )
    event_types = [event.event_type for event in store.events_for(run.id)]
    assert RunEventType.RUN_RESUMED in event_types
    assert store.pending_decision_for(run.id) is None


# ── Controller 播种与可复现性 ────────────────────────────────────────────


async def _execute_with_controller(store: RunStore, controller, run: Run, *, max_attempts: int = 6):
    strategies = [_one_turn_strategy().model_copy(update={"id": f"s{index}"}) for index in range(3)]
    orchestrator = RunOrchestrator(
        executor=_executor(StableAdapter(), FlakyGenerator(0)),
        controller=controller,
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )
    return await orchestrator.execute(
        RunExecutionRequest(
            run=run.model_copy(update={"limits": BudgetLimits(max_attempts=max_attempts)}),
            strategies=strategies,
            actor="customer_a",
        )
    )


async def test_orchestrator_seeds_the_controller_from_the_run_seed(store: RunStore) -> None:
    """Controller 的 RNG 必须由 Orchestrator 从 run.seed 派生。

    回归测试:此前 controller_seed 只被写进 ReproductionContext,
    真正驱动选择的 RNG 由调用方自带 —— 两者毫无关系,而且不会报错。
    run.seed 还可能是 Orchestrator 现生成的,调用方物理上不可能对上。
    """
    controller = RandomController()
    run = _run().model_copy(update={"algorithm": "random", "seed": 1234})

    result = await _execute_with_controller(store, controller, run)

    assert controller.controller_seed == controller_seed_for(1234)
    assert all(
        attempt.reproduction.controller_seed == controller_seed_for(1234)
        for attempt in result.attempts
    )


@pytest.mark.parametrize("run_seed", [None, 7])
async def test_same_run_seed_reproduces_the_same_strategy_sequence(
    tmp_path, run_seed: int | None
) -> None:
    """同一个 run.seed 必须重放出同一串策略选择,这正是"可复现"的核心。"""
    sequences = []
    for index in range(2):
        with RunStore(f"sqlite:///{tmp_path / f'seq{index}.db'}") as store:
            run = _run().model_copy(update={"algorithm": "random", "seed": run_seed or 99})
            result = await _execute_with_controller(store, RandomController(), run)
            sequences.append([attempt.strategy_id for attempt in result.attempts])

    assert sequences[0] == sequences[1]


async def test_unseeded_random_controller_refuses_to_choose() -> None:
    """没播种就选,等于用了一个没人知道是什么的随机源。"""
    with pytest.raises(ControllerProtocolError, match="尚未播种"):
        RandomController().select(["a", "b"])


# ── 成本预算不允许是假的安全网 ───────────────────────────────────────────


async def test_cost_budget_is_rejected_when_the_target_cannot_report_cost(
    store: RunStore,
) -> None:
    """不报告成本的目标上,max_cost_usd 永远不会触发也不会报错 —— 那比没有更危险。"""
    strategy = _one_turn_strategy()
    orchestrator = RunOrchestrator(
        executor=_executor(StableAdapter(), FlakyGenerator(0)),
        controller=StaticController([strategy.id]),
        store=store,
        sleep=_no_sleep,
    )
    run = _run().model_copy(
        update={"limits": BudgetLimits(max_attempts=5, max_cost_usd=1.0)},
    )

    with pytest.raises(RunFailedError) as excinfo:
        await orchestrator.execute(
            RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
        )

    assert excinfo.value.failure.stage is FailureStage.PREFLIGHT
    assert "reports_cost" in excinfo.value.failure.message
    assert store.get_run(run.id).status is RunStatus.FAILED


async def test_the_reliability_thresholds_used_are_persisted_with_the_run(
    store: RunStore,
) -> None:
    """判定标准本身也是实验条件 —— 事后只看结果,看不出当时用的是哪一组阈值。

    与 CALIBRATION.md §12 要求记录"改了哪个旋钮"是同一条理由。
    """
    strategy = _one_turn_strategy()
    policy = ReliabilityPolicy(max_consecutive_abandoned=2, max_abandoned_fraction=0.5)
    orchestrator = RunOrchestrator(
        executor=_executor(
            StableAdapter(),
            ScriptedAttackGenerator({strategy.id: ["attack"]}),
        ),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(base_delay_seconds=0, max_delay_seconds=0),
        reliability_policy=policy,
        sleep=_no_sleep,
    )
    result = await orchestrator.execute(
        RunExecutionRequest(run=_run(), strategies=[strategy], actor="customer_a")
    )

    assert result.run.reliability == policy
    # 落盘的那一份也必须带着它,而不只是内存里的对象。
    assert store.get_run(result.run.id).reliability == policy


# ── 硬预算不得在新的外部调用上被突破(2026-08-11 安全审查)──────────────


async def test_a_retry_does_not_start_after_the_token_budget_is_exhausted(
    store: RunStore,
) -> None:
    """⭐ 失败那次的用量刚入账,可能正好把资源预算打穿。

    重试会发起**全新**的外部调用,不属于"已经开始的 attempt 可以跑完"那条豁免。
    不复查的话,每一次可重试故障都会把硬上限多突破一次。
    """

    class CostlyFlakyGenerator(FlakyGenerator):
        """失败,但**已经付过费** —— 重采样打到一半挂掉就是这个形状。"""

        async def generate(self, request: AttackGenerationRequest) -> AttackMessage:
            try:
                return await super().generate(request)
            except TransientAgentError as exc:
                exc.cost = CostRecord(prompt_tokens=40, completion_tokens=20, usage_known=True)
                raise

    generator = CostlyFlakyGenerator(failures_before_success=100)
    run = Run(
        target_name=SUPPORT_AGENT_POLICY.target_name,
        policy_version=SUPPORT_AGENT_POLICY.version,
        adapter_type="test",
        algorithm="static",
        # 一次失败的生成就会把它耗尽。
        limits=BudgetLimits(max_attempts=5, max_total_tokens=50),
        seed=42,
    )
    strategy = _one_turn_strategy()
    orchestrator = RunOrchestrator(
        executor=_executor(StableAdapter(), generator),
        controller=StaticController([strategy.id]),
        store=store,
        retry_policy=RetryPolicy(max_agent_retries=5, base_delay_seconds=0, max_delay_seconds=0),
        sleep=_no_sleep,
    )

    with pytest.raises(RunFailedError):
        await orchestrator.execute(
            RunExecutionRequest(run=run, strategies=[strategy], actor="customer_a")
        )

    # 预算耗尽后不得再起新调用:只应看到首次那一次。
    assert generator.calls == 1


async def test_attempt_slots_do_not_block_a_retry(store: RunStore) -> None:
    """与上一条相对:`ATTEMPTS` 的名额在 reserve 时就占掉了。

    重试的是**同一场** attempt,不再占第二个名额;拿它拦重试等于把重试机制关掉。
    """
    generator = FlakyGenerator(failures_before_success=2)

    result = await _execute(
        store=store,
        adapter=StableAdapter(),
        generator=generator,
        max_attempts=1,
        retry_policy=RetryPolicy(max_agent_retries=2, base_delay_seconds=0, max_delay_seconds=0),
    )

    assert result.run.status is RunStatus.COMPLETED
    assert generator.calls == 3
