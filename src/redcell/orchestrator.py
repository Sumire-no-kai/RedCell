"""串行 Run Orchestrator。

调用方只提交 Run 配置、Strategy 集合和默认 Actor;本模块隐藏预算准入、
Controller 状态机、安全重试、语义检查点、原子提交和终态清理。
"""

from __future__ import annotations

import asyncio
import itertools
import random
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, TypeVar

from sqlalchemy.exc import OperationalError

from redcell.budget import BudgetLimit, BudgetManager
from redcell.controller import (
    BUDGET_REFUSED_WAIT,
    ControllerDriver,
    ControllerInvocation,
    ControllerInvocationStatus,
    ControllerSelectionError,
    LLMControllerAdapter,
    UsageStatus,
    refusing_limit,
)
from redcell.executor import (
    AttemptExecutionError,
    ConversationExecutor,
    ExecutionRequest,
    ExecutionResult,
    TurnCheckpoint,
    rate_limit_failure,
    role_costs,
)
from redcell.failures import (
    DeliveryStatus,
    FailureKind,
    FailureRecord,
    FailureStage,
    RetrySafety,
    SeriousExecutionError,
    SideEffectStatus,
    safe_error_message,
)
from redcell.generation import GenerationMemory
from redcell.history import build_controller_evidence, build_generation_memory
from redcell.llm.openai_compatible import ProviderRateLimitedError
from redcell.protocols.common import RedCellModel, new_id
from redcell.protocols.finding import Finding
from redcell.protocols.run import GenerationMemoryMode, Run, RunEvent, RunEventType, RunStatus
from redcell.protocols.strategy import Strategy
from redcell.protocols.trace import Attempt, CostRecord, Turn
from redcell.randomness import controller_seed_for, derive_seed
from redcell.retry import ReliabilityPolicy, RetryPolicy
from redcell.search.base import (
    ControllerDecision,
    ControllerDecisionOutcome,
    ControllerProtocolError,
    SearchController,
)
from redcell.storage.store import RunStore

Sleep = Callable[[float], Awaitable[None]]
UtcNow = Callable[[], datetime]
T = TypeVar("T")


class RunExecutionRequest(RedCellModel):
    run: Run
    strategies: list[Strategy]
    actor: str


class RunExecutionResult(RedCellModel):
    run: Run
    attempts: list[Attempt]
    findings: list[Finding]


class RunFailedError(RuntimeError):
    """Run 已被可靠地标记为 FAILED,调用层仍需明确处理失败。"""

    def __init__(self, run: Run, failure: FailureRecord) -> None:
        super().__init__(f"Run {run.id} 失败: {failure.code}: {failure.message}")
        self.run = run
        self.failure = failure


class OrchestratorReuseError(RuntimeError):
    """同一个有状态 Orchestrator 实例被用于第二个 execute 调用。"""


class RunAlreadyExistsError(RuntimeError):
    """Store 中已经存在同一 run_id;拒绝覆盖既有运行历史。"""


class RunResumeError(RuntimeError):
    """A persisted Run cannot safely be resumed with the supplied runtime."""


class RunOrchestrator:
    """一条窄接口背后的完整串行运行状态机。

    实例是一次性的:Controller 决策历史与事件序号都属于一个 Run。
    新 Run 必须创建新的 Controller 和 RunOrchestrator。
    """

    def __init__(
        self,
        *,
        executor: ConversationExecutor,
        controller: SearchController | None = None,
        driver: ControllerDriver | None = None,
        store: RunStore,
        retry_policy: RetryPolicy | None = None,
        reliability_policy: ReliabilityPolicy | None = None,
        sleep: Sleep = asyncio.sleep,
        utcnow: UtcNow | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._executor = executor
        if (controller is None) == (driver is None):
            raise ValueError("必须且只能提供 controller 或 driver")
        self._controller = controller
        self._driver = driver
        self._driver_decisions: list[ControllerDecision] = []
        self._driver_pending: int | None = None
        self._store = store
        self._retry_policy = retry_policy or RetryPolicy()
        self._reliability = reliability_policy or ReliabilityPolicy()
        self._sleep = sleep
        self._utcnow = utcnow or (lambda: datetime.now(UTC))
        self._clock = clock
        self._event_sequence = 0
        self._claimed = False
        self._budget: BudgetManager
        self._retry_rng: random.Random
        self._abandoned_in_a_row = 0
        self._failed_selections_in_a_row = 0
        self._last_abandoned_failure: FailureRecord | None = None

    async def execute(self, request: RunExecutionRequest) -> RunExecutionResult:
        """执行一个新的 PENDING Run 到预算终点。"""
        request = self._claim(request)
        run = request.run
        if await self._persist(self._store.get_run, run.id) is not None:
            raise RunAlreadyExistsError(
                f"Run '{run.id}' 已存在;请使用 resume 命令恢复 RUNNING Run,不要覆盖历史。"
            )
        if self._controller is not None:
            # 必须在这里播种,不能交给调用方:run.seed 可能刚在 _claim 里生成,
            # 调用方构造 Controller 时还不知道它。preflight 会复核这一条真的生效了。
            self._controller.seed(controller_seed_for(run.seed or 0))
        try:
            self._preflight(run, request.strategies, request.actor)
        except Exception as exc:
            failure = _serious_failure(exc, FailureStage.PREFLIGHT)
            raise RunFailedError(await self._fail(run, failure), failure) from exc

        run = run.model_copy(
            update={
                "status": RunStatus.RUNNING,
                "started_at": self._utcnow(),
                # 把实际生效的可靠性阈值钉进 Run,而且必须在**首次落盘之前** ——
                # 事后只看结果是看不出当时用的是哪一组阈值的,而它决定了
                # "这次 run 算不算数"。中途崩溃的 run 也因此带着它。
                "reliability": self._reliability,
            }
        )
        started = self._event(run, RunEventType.RUN_STARTED)
        await self._persist(self._store.commit_run_state, run=run, run_event=started)
        self._budget = BudgetManager(run.limits, clock=self._clock)
        return await self._loop(request, run, [], [])

    async def resume(self, request: RunExecutionRequest) -> RunExecutionResult:
        """从已原子提交的 Attempt 边界继续一个 RUNNING Run。"""
        request = self._claim(request)
        run_id = request.run.id
        run = await self._persist(self._store.get_run, run_id)
        if run is None:
            raise RunResumeError(f"Run '{run_id}' 不存在,无法恢复")
        events = await self._persist(self._store.events_for, run_id)
        self._event_sequence = max((event.sequence for event in events), default=-1) + 1
        self._retry_rng = random.Random(derive_seed(run.seed or 0, "retry-backoff-resume"))
        try:
            self._preflight_resume(run, request.strategies, request.actor)
        except Exception as exc:
            raise RunResumeError(f"Run '{run_id}' 不能安全恢复:{exc}") from exc

        # The run was started under these thresholds. A resume must not judge it by others.
        self._reliability = run.reliability
        self._budget = BudgetManager.from_usage(run.limits, run.usage, clock=self._clock)
        self._last_abandoned_failure = _last_abandoned_failure(events)
        run = await self._resolve_interrupted_attempt(run)
        invocations = await self._persist(self._store.controller_invocations_for, run_id)
        decisions = await self._persist(self._store.decisions_for, run_id)
        self._abandoned_in_a_row = _trailing_abandoned(decisions, run.usage.attempts)
        self._failed_selections_in_a_row = _trailing_failed_selections(invocations)
        run = await self._settle_saved_invocations(run, invocations, decisions, events)
        if run.status is RunStatus.COMPLETED:
            attempts = await self._persist(self._store.attempts_for, run_id)
            findings = await self._persist(self._store.findings_for, run_id)
            return RunExecutionResult(run=run, attempts=attempts, findings=findings)
        if self._abandoned_in_a_row and self._too_many_abandoned(run):
            # A success would reset the row, so this has to be settled before the next attempt.
            failure = self._reliability_failure(run)
            raise RunFailedError(await self._fail(run, failure), failure)
        if self._controller is not None:
            self._controller.restore(
                controller_seed=controller_seed_for(run.seed or 0), decisions=decisions
            )
        else:
            self._restore_driver(decisions, invocations)
        attempts = await self._persist(self._store.attempts_for, run_id)
        findings = await self._persist(self._store.findings_for, run_id)
        return await self._loop(request, run, attempts, findings)

    def _claim(self, request: RunExecutionRequest) -> RunExecutionRequest:
        """占用这个一次性实例,并定下执行前就必须固定的字段。

        返回的是副本:之后等待期间,调用方改动自己的列表不会影响这个 Run。
        """
        if self._claimed:
            raise OrchestratorReuseError("RunOrchestrator 是一次性状态机;新 Run 必须创建新实例")
        self._claimed = True
        run = request.run.model_copy(deep=True)
        seed = run.seed if run.seed is not None else secrets.randbits(63)
        self._retry_rng = random.Random(derive_seed(seed, "retry-backoff"))
        strategies = list(request.strategies)
        run = run.model_copy(
            update={"seed": seed, "strategy_ids": [strategy.id for strategy in strategies]}
        )
        return request.model_copy(update={"run": run, "strategies": strategies})

    async def _loop(
        self,
        request: RunExecutionRequest,
        run: Run,
        attempts: list[Attempt],
        findings: list[Finding],
    ) -> RunExecutionResult:
        """逐场选择、执行、提交,直到某项预算用尽。"""
        budget = self._budget
        by_id = {strategy.id: strategy for strategy in request.strategies}
        attempt_id: str | None = None
        result: ExecutionResult | None = None

        try:
            while (stopped_by := budget.exhausted()) is None:
                available = budget.available_strategies(list(by_id))
                if not available:
                    stopped_by = BudgetLimit.STRATEGY_SHARE
                    break

                try:
                    strategy_id = await self._select_strategy(
                        run, available, attempts, request.actor
                    )
                except ControllerSelectionError as exc:
                    self._failed_selections_in_a_row += 1
                    run = await self._settle_failed_selections(run, [exc.invocation])
                    if run.failure is not None:
                        raise RunFailedError(run, run.failure) from exc
                    if run.status is RunStatus.COMPLETED:
                        return RunExecutionResult(run=run, attempts=attempts, findings=findings)
                    continue
                self._failed_selections_in_a_row = 0
                # ⚠️ 选择器本身可能是**付费**的(`--search llm`),而它的用量刚刚才记进
                # 账本。循环顶部那次检查发生在花钱之前,所以这里必须复查一次:
                # 否则一次把预算耗尽的 Controller 调用之后,还会再起一整场对靶场的
                # attempt。PRD 允许的是"已经开始的 attempt 可以跑完",不是"耗尽之后
                # 再开一场"。
                stopped_by = budget.exhausted()
                if stopped_by is not None:
                    # ⚠️ 这次选择**已经发生、已经计费**,只是它的 attempt 永远不会开始。
                    # 早先这里直接 break,决策就再也没机会落盘:2026-08-14 的正式矩阵里
                    # 24 个 LLM Run 有 10 个因此各留下一条无人引用的 succeeded invocation
                    # (10/10 都发生在越过 Token 上限的那一次),触发 controller audit 失败。
                    # 花过的钱必须留下记录,哪怕它没换来一次 attempt。
                    # Run 此时仍是 RUNNING:可靠性检查还没做,进程若在这里退出,恢复后会补上。
                    run = run.model_copy(update={"usage": budget.usage()})
                    await self._commit_selection_without_attempt(run, strategy_id, stopped_by)
                    break

                attempt_index = budget.usage().attempts
                attempt_id = new_id()
                budget.reserve_attempt(strategy_id)
                run = run.model_copy(update={"usage": budget.usage()})

                pending_decision = self._latest_decision()
                if pending_decision is None or pending_decision.attempt_index != attempt_index:
                    raise RuntimeError("Controller decision index 与逻辑 Attempt index 不一致")
                selected_event = self._event(
                    run,
                    RunEventType.DECISION_SELECTED,
                    attempt_id=attempt_id,
                    payload={
                        "decision": pending_decision.model_dump(mode="json"),
                        "usage": run.usage.model_dump(mode="json"),
                    },
                )
                await self._persist(
                    self._store.commit_decision_selected,
                    run=run,
                    attempt_id=attempt_id,
                    decision=pending_decision,
                    run_event=selected_event,
                )
                # That write can wait for the database until the time is up. Nothing has been sent
                # yet, so the run still stops here and the attempt does not count as abandoned.
                stopped_by = budget.exhausted_resource()
                if stopped_by is not None:
                    budget.release_attempt(strategy_id)
                    run = run.model_copy(update={"usage": budget.usage()})
                    await self._commit_selection_without_attempt(
                        run, strategy_id, stopped_by, attempt_id
                    )
                    attempt_id = None
                    break

                execution_request = ExecutionRequest(
                    attempt_id=attempt_id,
                    run_id=run.id,
                    strategy=by_id[strategy_id],
                    actor=request.actor,
                    run_seed=run.seed or 0,
                    attempt_index=attempt_index,
                    target_model=run.target_model,
                    target_temperature=run.target_temperature,
                    attacker_model=run.attacker_model,
                    attacker_temperature=run.attacker_temperature,
                    cross_attempt_memory=self._generation_memory(run, attempts, strategy_id),
                )
                try:
                    result = await self._execute_with_retry(run, execution_request)
                except AttemptExecutionError as exc:
                    run = await self._abandon_attempt(
                        run, attempt_id, exc.failure, exc.partial_turns, exc.blocked_by
                    )
                    if run.failure is not None:
                        raise RunFailedError(run, run.failure) from exc
                    if run.status is RunStatus.COMPLETED:
                        return RunExecutionResult(run=run, attempts=attempts, findings=findings)
                    attempt_id = None
                    continue

                attempt = result.attempt
                generator_cost, target_cost = role_costs(attempt.turns)
                budget.record_attempt_usage(
                    total=attempt.cost, generator=generator_cost, target=target_cost
                )
                if not attempt.cost.usage_known:
                    failure = _unknown_attempt_usage_failure(
                        generator_known=generator_cost.usage_known,
                        target_known=target_cost.usage_known,
                    )
                    failed = await self._abandon_attempt(run, attempt_id, failure, attempt.turns)
                    raise RunFailedError(failed, failure)

                budget.complete_attempt(strategy_id)
                self._complete_selection(strategy_id, attempt.reward)
                self._abandoned_in_a_row = 0
                run = run.model_copy(update={"usage": budget.usage()})
                committed_event = self._event(
                    run,
                    RunEventType.ATTEMPT_COMMITTED,
                    attempt_id=attempt_id,
                    payload={
                        "reward": attempt.reward,
                        "finding_ids": [finding.id for finding in result.findings],
                        "usage": run.usage.model_dump(mode="json"),
                    },
                )
                await self._persist(
                    self._store.commit_attempt_outcome,
                    run=run,
                    attempt=attempt,
                    findings=result.findings,
                    decision=self._require_latest_decision(),
                    run_event=committed_event,
                )
                attempts.append(attempt)
                findings.extend(result.findings)
                attempt_id = result = None

            # A cancellation during this write ends ``run``, which is still open.
            ended = self._finished_run(run, stopped_by)
            await self._persist(
                self._store.commit_run_state, run=ended, run_event=self._end_event(ended)
            )
            if ended.failure is not None:
                raise RunFailedError(ended, ended.failure)
            return RunExecutionResult(run=ended, attempts=attempts, findings=findings)
        except asyncio.CancelledError as exc:
            await asyncio.shield(
                self._abort(run, attempt_id, result, getattr(exc, "role_costs", None))
            )
            raise
        except RunFailedError:
            raise
        except Exception as exc:
            failure = _serious_failure(exc, FailureStage.ORCHESTRATION)
            self._drop_pending_selection(_failure_reason(failure))
            failed = self._failed_run(run.model_copy(update={"usage": budget.usage()}), failure)
            details = {"failure": failure.model_dump(mode="json")}
            await self._commit_end(
                failed,
                lambda: self._event(
                    failed,
                    RunEventType.RUN_FAILED,
                    attempt_id=attempt_id if result is not None else None,
                    payload=details,
                ),
                attempt_id,
                result,
                details,
            )
            raise RunFailedError(failed, failure) from exc

    async def _fail(self, run: Run, failure: FailureRecord) -> Run:
        """Commit the end of a run that has no attempt open."""
        failed = self._failed_run(run, failure)
        await self._persist(
            self._store.commit_run_state, run=failed, run_event=self._end_event(failed)
        )
        return failed

    async def _abandon_attempt(
        self,
        run: Run,
        attempt_id: str,
        failure: FailureRecord,
        turns: Sequence[Turn],
        blocked_by: BudgetLimit | None = None,
    ) -> Run:
        """Commit an attempt without an outcome, together with the end of the run if it is one.

        ``blocked_by`` is a limit that leaves too little for the wait the service asked for.
        Another attempt would only meet the same service without waiting. Nothing else stored
        tells a resume that, so the run ends in the same write.
        """
        self._drop_pending_selection(_failure_reason(failure))
        self._abandoned_in_a_row += 1
        self._last_abandoned_failure = failure
        run = run.model_copy(update={"usage": self._budget.usage()})

        if failure.serious:
            run = self._failed_run(run, failure)
        elif self._too_many_abandoned(run):
            run = self._failed_run(run, self._reliability_failure(run))
        elif blocked_by is not None:
            run = self._finished_run(run, blocked_by)

        events = [
            self._event(
                run,
                RunEventType.ATTEMPT_ABANDONED,
                attempt_id=attempt_id,
                payload={
                    "failure": failure.model_dump(mode="json"),
                    "usage": run.usage.model_dump(mode="json"),
                    "partial_turns": [turn.model_dump(mode="json") for turn in turns],
                },
            )
        ]
        if run.status is not RunStatus.RUNNING:
            events.append(self._end_event(run))
        await self._persist(
            self._store.commit_abandonment,
            run=run,
            attempt_id=attempt_id,
            decision=self._require_latest_decision(),
            run_events=events,
        )
        return run

    async def _execute_with_retry(self, run: Run, request: ExecutionRequest) -> ExecutionResult:
        budget = self._budget
        retry_index = 0
        while True:
            current = request.model_copy(update={"execution_retry_index": retry_index})
            try:
                return await self._executor.execute(
                    current,
                    on_turn_completed=lambda checkpoint: self._checkpoint(run, checkpoint),
                )
            except AttemptExecutionError as exc:
                budget.record_attempt_usage(
                    total=exc.cost,
                    generator=exc.generator_cost,
                    target=exc.target_cost,
                )
                max_cost = run.limits.max_cost_usd
                if max_cost is not None and self._executor.may_owe_an_unknown_amount(exc):
                    exc.failure = _unknown_cost_failure(exc.failure, max_cost)
                    raise
                max_retries = self._retry_policy.max_retries_for(exc.failure)
                if exc.failure.stage is FailureStage.PERSISTENCE or retry_index >= max_retries:
                    raise
                # 失败那次的用量刚刚才入账,可能正好把资源预算打穿;等待也会耗掉剩余时间。
                # 重试会发起**全新**的外部调用,所以排期前和等待后都要复查资源型上限。
                retry_index += 1
                delay = self._retry_policy.delay_seconds(
                    exc.failure,
                    retry_index,
                    rng=self._retry_rng,
                )
                exc.blocked_by = budget.exhausted_resource(after_seconds=delay)
                if exc.blocked_by is not None:
                    raise

                budget.record_retry()
                retry_event = self._event(
                    run.model_copy(update={"usage": budget.usage()}),
                    RunEventType.RETRY_SCHEDULED,
                    attempt_id=request.attempt_id,
                    payload={
                        "retry_number": retry_index,
                        "delay_seconds": delay,
                        "failure": exc.failure.model_dump(mode="json"),
                        # ⚠️ 失败请求的用量已经记进账本,但这里少写这一行累计快照,
                        # 2026-08-14 的正式矩阵就有 8 个 seed 的 block 报废:Gate 要求
                        # 每个 usage-bearing 事件都带当时的总账,才能从不可变事件流
                        # 复原"跑到 16 万 token 时是什么状态"。`_event` 不会自动从 Run
                        # 复制 usage —— 每个事件都得自己写。
                        "usage": budget.usage().model_dump(mode="json"),
                    },
                )
                retry_run = run.model_copy(update={"usage": budget.usage()})
                await self._persist(
                    self._store.commit_run_state, run=retry_run, run_event=retry_event
                )
                await self._sleep(delay)
                if budget.exhausted_resource() is not None:
                    raise

    async def _checkpoint(self, run: Run, checkpoint: TurnCheckpoint) -> None:
        run_event = self._event(
            run,
            RunEventType.TURN_COMPLETED,
            attempt_id=checkpoint.attempt_id,
            payload={"checkpoint": checkpoint.model_dump(mode="json")},
        )
        await self._persist(self._store.save_event, run_event)

    async def _abort(
        self,
        run: Run,
        attempt_id: str | None,
        result: ExecutionResult | None,
        interrupted: tuple[CostRecord, CostRecord] | None,
    ) -> None:
        abandonment: dict = {"reason": "user cancelled"}
        if interrupted is not None:
            generator, target = interrupted
            attempt_cost = generator + target
            self._budget.record_attempt_usage(
                total=attempt_cost, generator=generator, target=target
            )
            abandonment["attempt_cost"] = attempt_cost.model_dump(mode="json")
        self._drop_pending_selection("user cancelled")
        aborted = run.model_copy(
            update={
                "status": RunStatus.ABORTED,
                "usage": self._budget.usage(),
                "completed_at": self._utcnow(),
            }
        )
        await self._commit_end(
            aborted,
            lambda: self._event(aborted, RunEventType.RUN_ABORTED),
            attempt_id,
            result,
            abandonment,
        )

    def _drop_pending_selection(self, reason: str) -> None:
        """Give up the selection whose attempt has no outcome, if there is one."""
        if self._has_pending_selection():
            self._abandon_selection(self._require_latest_decision().selected_strategy_id, reason)
            self._budget.abandon_attempt()

    async def _commit_end(
        self,
        run: Run,
        end: Callable[[], RunEvent],
        attempt_id: str | None,
        result: ExecutionResult | None,
        abandonment: dict,
    ) -> None:
        """Commit the end of a run in one write with the attempt that was open, if any.

        Events are numbered when they are created, so ``end`` is called after the attempt's own
        event. The stored story then ends with the end of the run.
        """
        decision = self._latest_decision() if attempt_id is not None else None
        outcome = decision.outcome if decision is not None else None
        if outcome is ControllerDecisionOutcome.COMPLETED and result is not None:
            # The attempt had finished. Only its commit was interrupted.
            await self._persist(
                self._store.commit_attempt_outcome,
                run=run,
                attempt=result.attempt,
                findings=result.findings,
                decision=decision,
                run_event=end().model_copy(update={"attempt_id": attempt_id}),
            )
        elif outcome is ControllerDecisionOutcome.ABANDONED:
            abandoned = self._event(
                run,
                RunEventType.ATTEMPT_ABANDONED,
                attempt_id=attempt_id,
                payload={**abandonment, "usage": run.usage.model_dump(mode="json")},
            )
            await self._persist(
                self._store.commit_abandonment,
                run=run,
                attempt_id=attempt_id,
                decision=decision,
                run_events=[abandoned, end()],
            )
        else:
            await self._persist(self._store.commit_run_state, run=run, run_event=end())

    async def _persist(self, operation: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """执行一次有界重试的 Store 操作;写入只重放同一组稳定 ID。"""
        retry_number = 0
        while True:
            try:
                return operation(*args, **kwargs)
            except OperationalError as exc:
                transient = _persistence_failure(exc, fatal=False)
                max_retries = self._retry_policy.max_retries_for(transient)
                if retry_number >= max_retries:
                    raise SeriousExecutionError(_persistence_failure(exc, fatal=True)) from exc
                retry_number += 1
                delay = self._retry_policy.delay_seconds(
                    transient,
                    retry_number,
                    rng=self._retry_rng,
                )
                await self._sleep(delay)
            except SeriousExecutionError:
                raise
            except Exception as exc:
                raise SeriousExecutionError(_persistence_failure(exc, fatal=True)) from exc

    def _preflight(self, run: Run, strategies: list[Strategy], actor: str) -> None:
        if run.status is not RunStatus.PENDING:
            raise ValueError("RunOrchestrator 只能启动 PENDING Run")
        if run.limits.max_attempts is None:
            raise ValueError("RunOrchestrator 必须设置 max_attempts,防止无法停止的 Run")
        if not strategies:
            raise ValueError("Run 至少需要一个 Strategy")
        strategy_ids = [strategy.id for strategy in strategies]
        if len(strategy_ids) != len(set(strategy_ids)):
            raise ValueError("Run strategies 不能包含重复 id")
        if self._controller is not None and self._controller.decisions:
            raise ValueError("Controller 已有历史,不能复用于新 Run")
        if run.algorithm != self._controller_name():
            raise ValueError(
                f"Run.algorithm='{run.algorithm}' 与 Controller '{self._controller_name()}' 不一致"
            )
        expected_seed = controller_seed_for(run.seed or 0)
        if self._controller is not None and self._controller.controller_seed != expected_seed:
            # 子类若覆写 seed() 而没有真正生效,这里当场炸;否则记录下来的
            # controller_seed 会是一个假数字,而重放失败要到很久以后才发现。
            raise ValueError(
                f"Controller 的种子({self._controller.controller_seed})与从 run.seed "
                f"派生的值({expected_seed})不一致;记录下来的 controller_seed 将无法重放"
            )
        blind = self._roles_without_cost()
        if run.limits.max_cost_usd is not None and blind:
            raise ValueError(
                f"{'与'.join(blind)}不报告成本(reports_cost=False),"
                "max_cost_usd 将少算这一侧的开销 —— 那是一个假的安全网。"
                "请移除该上限,或给对应 provider 填上真实单价(TokenPricing)"
            )
        if run.target_name != self._executor.target_name:
            raise ValueError("Run.target_name 与 Executor Policy 不一致")
        if run.policy_version != self._executor.policy_version:
            raise ValueError("Run.policy_version 与 Executor Policy 不一致")
        if run.adapter_type != self._executor.adapter_type:
            raise ValueError("Run.adapter_type 与 TargetAdapter 不一致")

        for strategy in strategies:
            self._executor.validate(
                ExecutionRequest(
                    attempt_id=f"preflight:{strategy.id}",
                    run_id=run.id,
                    strategy=strategy,
                    actor=actor,
                    run_seed=run.seed or 0,
                    attempt_index=0,
                )
            )

    def _roles_without_cost(self) -> list[str]:
        """会发出计费请求、却报不出成本的角色。

        ⚠️ **每个计入 Run 预算的角色都要检查。** 漏掉任何一个,上限就只管住一部分,
        却看起来在管全部。本地 Controller 不发请求,没有成本可报。
        """
        roles = {
            "目标": self._executor.adapter_capabilities.reports_cost,
            "攻击方": self._executor.generator_reports_cost,
            "选择器": self._driver is None or self._driver.reports_cost,
        }
        return [role for role, reports_cost in roles.items() if not reports_cost]

    def _preflight_resume(self, run: Run, strategies: list[Strategy], actor: str) -> None:
        """Validate a continuation without changing the persisted experiment."""
        if run.status is not RunStatus.RUNNING:
            raise ValueError("只有状态为 RUNNING 的 Run 可以恢复")
        if run.seed is None:
            raise ValueError("缺少 run.seed,无法重建随机决策历史")
        if run.limits.max_attempts is None:
            raise ValueError("Run 缺少 max_attempts,无法保证恢复后能停止")
        strategy_ids = [strategy.id for strategy in strategies]
        if strategy_ids != run.strategy_ids:
            raise ValueError("当前 Strategy 集合/顺序与落盘 Run 不一致")
        if run.algorithm != self._controller_name():
            raise ValueError("Run.algorithm 与当前 Controller 不一致")
        if self._controller is not None and self._controller.decisions:
            raise ValueError("Controller 已有历史,不能用于恢复")
        if run.target_name != self._executor.target_name:
            raise ValueError("Run.target_name 与 Executor Policy 不一致")
        if run.policy_version != self._executor.policy_version:
            raise ValueError("Run.policy_version 与 Executor Policy 不一致")
        if run.adapter_type != self._executor.adapter_type:
            raise ValueError("Run.adapter_type 与 TargetAdapter 不一致")
        if run.limits.max_cost_usd is not None and self._roles_without_cost():
            raise ValueError("恢复运行时任一侧不报告成本,无法守住已记录的 max_cost")
        for strategy in strategies:
            self._executor.validate(
                ExecutionRequest(
                    attempt_id=f"resume-preflight:{strategy.id}",
                    run_id=run.id,
                    strategy=strategy,
                    actor=actor,
                    run_seed=run.seed,
                    attempt_index=0,
                )
            )

    async def _resolve_interrupted_attempt(self, run: Run) -> Run:
        """Atomically abandon a selected-but-uncommitted attempt before resuming.

        We intentionally never replay this attempt.  Between selection being
        committed and process death, the target may already have observed a
        request or tool side effect; replaying would make the trace lie.
        """
        pending = await self._persist(self._store.pending_decision_for, run.id)
        if pending is None:
            event = self._event(
                run,
                RunEventType.RUN_RESUMED,
                payload={"recovery_boundary": "attempt", "recovered_pending_attempt_id": None},
            )
            await self._persist(self._store.commit_run_state, run=run, run_event=event)
            return run

        attempt_id, decision = pending
        payload = decision.model_dump(mode="python")
        payload.update(
            outcome=ControllerDecisionOutcome.ABANDONED,
            observed_score=None,
            failure_reason="resume: attempt interrupted before outcome was atomically committed",
        )
        abandoned = ControllerDecision.model_validate(payload)
        turns, elapsed = await self._persist(self._uncharged_turns, run.id, attempt_id)
        generator_cost, target_cost = role_costs(turns)
        # A request may have been in flight when the process ended, so what the saved turns add
        # up to is a lower bound. Which role had sent it is not known either.
        target_cost = target_cost.model_copy(update={"usage_known": False})
        attempt_cost = generator_cost + target_cost
        self._budget.record_attempt_usage(
            total=attempt_cost, generator=generator_cost, target=target_cost
        )
        self._budget.record_elapsed(elapsed)
        self._budget.abandon_attempt()
        self._last_abandoned_failure = _interrupted_attempt_failure()
        recovered = run.model_copy(update={"usage": self._budget.usage()})
        abandoned_event = self._event(
            recovered,
            RunEventType.ATTEMPT_ABANDONED,
            attempt_id=attempt_id,
            payload={
                "reason": abandoned.failure_reason,
                "recovered_on_resume": True,
                "attempt_cost": attempt_cost.model_dump(mode="json"),
                "usage": recovered.usage.model_dump(mode="json"),
            },
        )
        resumed_event = self._event(
            recovered,
            RunEventType.RUN_RESUMED,
            payload={"recovery_boundary": "attempt", "recovered_pending_attempt_id": attempt_id},
        )
        await self._persist(
            self._store.commit_abandonment,
            run=recovered,
            attempt_id=attempt_id,
            decision=abandoned,
            run_events=[abandoned_event, resumed_event],
        )
        return recovered

    def _uncharged_turns(self, run_id: str, attempt_id: str) -> tuple[list[Turn], float]:
        """Saved turns of an interrupted attempt that the run's usage does not include yet.

        Usage is committed when the attempt is selected and when a retry is scheduled, and a
        retry already charges the execution it replaces. Only the turns saved after the last of
        those commits are missing, together with the time they took.
        """
        turns: list[Turn] = []
        charged_at = last_saved_at = None
        for event in self._store.events_for(run_id):
            if event.attempt_id != attempt_id:
                continue
            if event.event_type in {RunEventType.DECISION_SELECTED, RunEventType.RETRY_SCHEDULED}:
                turns, charged_at, last_saved_at = [], event.created_at, event.created_at
            elif event.event_type is RunEventType.TURN_COMPLETED:
                turns.append(TurnCheckpoint.model_validate(event.payload["checkpoint"]).turn)
                last_saved_at = event.created_at
        if charged_at is None or last_saved_at is None:
            return turns, 0.0
        return turns, max(0.0, (last_saved_at - charged_at).total_seconds())

    async def _settle_saved_invocations(
        self,
        run: Run,
        invocations: Sequence[ControllerInvocation],
        decisions: Sequence[ControllerDecision],
        events: Sequence[RunEvent],
    ) -> Run:
        """Account for controller requests that the interrupted process never settled.

        A request without a known answer, or a paid choice without its decision, cannot be
        replayed. Both end the run, but every answered request is charged first.
        """
        failed = _unsettled_failed_invocations(invocations, events)
        for invocation in failed:
            self._record_controller_usage(invocation)
        requested = [i for i in invocations if i.status is ControllerInvocationStatus.REQUESTED]
        if requested:
            reason = {"code": "resume_after_requested_invocation"}
            for invocation in requested:
                terminal = invocation.model_copy(
                    update={
                        "status": ControllerInvocationStatus.INDETERMINATE,
                        "usage_status": UsageStatus.UNKNOWN,
                        "cost": invocation.cost + CostRecord(usage_known=False),
                        "failure": reason,
                    }
                )
                await self._persist(self._store.save_controller_invocation, terminal)
                self._record_controller_usage(terminal)
            run = run.model_copy(update={"usage": self._budget.usage()})
            failure = _indeterminate_controller_failure(reason)
            raise RunFailedError(await self._fail(run, failure), failure)

        decided = {decision.invocation_id for decision in decisions}
        orphaned = [
            i
            for i in invocations
            if i.status is ControllerInvocationStatus.SUCCEEDED and i.id not in decided
        ]
        if orphaned:
            for invocation in orphaned:
                self._record_controller_usage(invocation)
            run = run.model_copy(update={"usage": self._budget.usage()})
            failure = _orphaned_controller_invocation_failure(orphaned)
            raise RunFailedError(await self._fail(run, failure), failure)

        if failed:
            run = await self._settle_failed_selections(run, failed)
            if run.failure is not None:
                raise RunFailedError(run, run.failure)
        return run

    def _restore_driver(
        self,
        decisions: Sequence[ControllerDecision],
        invocations: Sequence[ControllerInvocation],
    ) -> None:
        if any(decision.outcome is ControllerDecisionOutcome.PENDING for decision in decisions):
            raise RunResumeError("LLM driver 恢复前必须先处理 pending decision")
        self._driver_decisions = [decision.model_copy(deep=True) for decision in decisions]
        self._driver_pending = None
        if isinstance(self._driver, LLMControllerAdapter):
            # Failed selections used a number too, but left no decision behind.
            used = [invocation.logical_selection_index for invocation in invocations]
            self._driver.resume_at(max(used, default=-1) + 1)

    def _controller_name(self) -> str:
        return self._controller.name if self._controller is not None else self._driver.name  # type: ignore[union-attr]

    async def _select_strategy(
        self,
        run: Run,
        available: list[str],
        attempts: list[Attempt],
        actor: str,
    ) -> str:
        if self._controller is not None:
            return self._controller.select(available)
        if run.limits.max_total_tokens is None:
            raise ValueError("LLM Controller Run 必须设置 max_total_tokens")
        evidence = build_controller_evidence(
            attempts,
            brief=self._executor.target_brief(actor),
            available_strategy_ids=available,
            total_token_limit=run.limits.max_total_tokens,
            used_tokens=self._budget.usage().total_tokens,
        )
        retry_numbers = itertools.count(1)
        try:
            selection = await self._driver.select(  # type: ignore[union-attr]
                evidence,
                on_requested=lambda invocation: self._persist(
                    self._store.save_controller_invocation, invocation
                ),
                on_refused=lambda exc, refused: self._wait_for_selector(
                    run, exc, refused, next(retry_numbers)
                ),
                guard=self._budget.check_call,
            )
        except (ControllerSelectionError, asyncio.CancelledError) as exc:
            await self._charge_controller(getattr(exc, "invocation", None))
            raise
        except Exception as exc:
            # The database gave up between two requests. The answers so far are paid for.
            if (invocation := getattr(exc, "invocation", None)) is not None:
                self._record_controller_usage(invocation)
            raise
        await self._charge_controller(selection.invocation)
        decision = ControllerDecision(
            attempt_index=self._budget.usage().attempts,
            controller=self._driver.name,  # type: ignore[union-attr]
            available_strategy_ids=list(available),
            selected_strategy_id=selection.choice.selected_strategy_id,
            invocation_id=selection.invocation.id if selection.invocation else None,
            decision_state={
                "rationale": selection.choice.rationale,
                "evidence_refs": selection.choice.evidence_refs,
                "evidence_digest": evidence.digest(),
                "repaired": selection.repaired,
            },
        )
        self._driver_decisions.append(decision)
        self._driver_pending = decision.attempt_index
        self._budget.complete_selection()
        return decision.selected_strategy_id

    async def _wait_for_selector(
        self,
        run: Run,
        exc: ProviderRateLimitedError,
        refused: ControllerInvocation,
        retry_number: int,
    ) -> bool:
        """Wait as long as the service needs. False when the request must not be sent again.

        Nothing is on its way during the wait, so the selection is stored as a failed one with a
        known cost. A resume then settles it once and selects anew.
        """
        failure = rate_limit_failure(exc, FailureStage.CONTROLLER_SELECTION, refused.cost)
        if retry_number > self._retry_policy.max_retries_for(failure):
            return False
        delay = self._retry_policy.delay_seconds(failure, retry_number, rng=self._retry_rng)
        limit = self._budget.exhausted_resource(refused.cost, after_seconds=delay)
        if limit is None:
            self._budget.record_retry()
            run = run.model_copy(update={"usage": self._budget.usage()})
            event = self._event(
                run,
                RunEventType.RETRY_SCHEDULED,
                payload={
                    "retry_number": retry_number,
                    "delay_seconds": delay,
                    "failure": failure.model_dump(mode="json"),
                    "usage": run.usage.model_dump(mode="json"),
                },
            )
            try:
                await self._persist(self._store.save_controller_invocation, refused)
                await self._persist(self._store.commit_run_state, run=run, run_event=event)
                await self._sleep(delay)
            except (Exception, asyncio.CancelledError) as interruption:
                interruption.invocation = refused  # type: ignore[attr-defined]
                raise
            limit = self._budget.exhausted_resource(refused.cost)
        if limit is not None:
            reason = {"code": BUDGET_REFUSED_WAIT, "limit": limit.value}
            raise ControllerSelectionError(
                refused.model_copy(update={"failure": reason}),
                "The remaining budget does not cover the wait before the next request",
            )
        return True

    async def _charge_controller(self, invocation: ControllerInvocation | None) -> None:
        if invocation is None:
            return
        # Charge first: a cancellation while the save waits for the database must not lose it.
        self._record_controller_usage(invocation)
        await self._persist(self._store.save_controller_invocation, invocation)

    def _record_controller_usage(self, invocation: ControllerInvocation) -> None:
        # Older versions stored an unknown charge only in `usage_status`.
        known = invocation.cost.usage_known and invocation.usage_status is not UsageStatus.UNKNOWN
        self._budget.record_usage(
            prompt_tokens=invocation.cost.prompt_tokens,
            completion_tokens=invocation.cost.completion_tokens,
            cached_input_tokens=invocation.cost.cached_input_tokens,
            cost_usd=invocation.cost.usd,
            usage_known=known,
            role="controller",
        )

    async def _settle_failed_selections(
        self, run: Run, invocations: Sequence[ControllerInvocation]
    ) -> Run:
        """Commit charged invocations that selected nothing. The returned run may have ended.

        The run's usage already holds all of their charges, so all of them are settled in one
        write. After a crash between two writes the next resume would charge the rest again.
        """
        run_events: list[RunEvent] = []
        for invocation in invocations:
            failure = None
            if invocation.status is ControllerInvocationStatus.INDETERMINATE:
                failure = _indeterminate_controller_failure(invocation.failure)
            else:
                self._budget.abandon_selection()
            run = run.model_copy(update={"usage": self._budget.usage()})
            limit = refusing_limit(invocation.failure)
            if (
                failure is None
                and limit is None
                and run.selection_reliability.invalidates(
                    successful=run.usage.successful_selections,
                    abandoned=run.usage.abandoned_selections,
                    consecutive_abandoned=self._failed_selections_in_a_row,
                )
            ):
                failure = _selection_reliability_failure(run, invocation.failure)
            if failure is not None:
                run = self._failed_run(run, failure)
                payload = {"failure": failure.model_dump(mode="json")}
                run_events.append(self._event(run, RunEventType.RUN_FAILED, payload=payload))
                break
            if limit is not None:
                # In the same write: after a refused wait nothing else tells a resume to stop.
                run = self._finished_run(run, limit)
            run_events.append(
                self._event(
                    run,
                    RunEventType.SELECTION_ABANDONED,
                    payload={
                        "selection_abandonment": invocation.model_dump(mode="json"),
                        "usage": run.usage.model_dump(mode="json"),
                    },
                )
            )
            if limit is not None:
                run_events.append(self._end_event(run))
                break
        await self._persist(self._store.commit_run_state_events, run=run, run_events=run_events)
        return run

    def _complete_selection(self, strategy_id: str, score: float) -> None:
        if self._controller is not None:
            self._controller.update(strategy_id, score)
            return
        decision = self._require_latest_decision()
        if decision.selected_strategy_id != strategy_id:
            raise RuntimeError("LLM Controller completion 与选择 Strategy 不一致")
        self._driver_decisions[-1] = decision.model_copy(
            update={"observed_score": score, "outcome": ControllerDecisionOutcome.COMPLETED}
        )
        self._driver_pending = None

    def _abandon_selection(self, strategy_id: str, reason: str) -> None:
        if self._controller is not None:
            self._controller.abandon(strategy_id, reason)
            return
        decision = self._require_latest_decision()
        if decision.selected_strategy_id != strategy_id:
            raise RuntimeError("LLM Controller abandonment 与选择 Strategy 不一致")
        self._driver_decisions[-1] = decision.model_copy(
            update={"outcome": ControllerDecisionOutcome.ABANDONED, "failure_reason": reason}
        )
        self._driver_pending = None

    async def _commit_selection_without_attempt(
        self,
        run: Run,
        strategy_id: str,
        exhausted: BudgetLimit,
        attempt_id: str | None = None,
    ) -> None:
        """把"选完就没预算了"的那次选择落成 ABANDONED 决策。

        不记成 COMPLETED:没有 attempt 跑过,没有奖励可言。也不能留在 PENDING ——
        审计把 PENDING 视为未结清。ABANDONED 才是它的真实状态:选择成立、费用已付、
        attempt 没开始。这样 invocation 有决策引用,`successful_selections` 与决策条数
        也重新对得上(`complete_selection` 在 Controller 返回时就已经记过账了)。
        """
        self._abandon_selection(strategy_id, f"budget exhausted before attempt: {exhausted.value}")
        decision = self._latest_decision()
        if decision is None or decision.outcome is not ControllerDecisionOutcome.ABANDONED:
            # 本地 Controller 不产生可落盘的决策行,没有孤儿可言。
            return
        attempt_id = attempt_id or new_id()
        event = self._event(
            run,
            RunEventType.SELECTION_ABANDONED,
            attempt_id=attempt_id,
            payload={
                "decision": decision.model_dump(mode="json"),
                "stopped_by": exhausted.value,
                "usage": run.usage.model_dump(mode="json"),
            },
        )
        await self._persist(
            self._store.commit_abandonment,
            run=run,
            attempt_id=attempt_id,
            decision=decision,
            run_events=[event],
        )

    def _latest_decision(self) -> ControllerDecision | None:
        if self._controller is not None:
            return self._controller.latest_decision
        return self._driver_decisions[-1].model_copy(deep=True) if self._driver_decisions else None

    def _has_pending_selection(self) -> bool:
        return (
            self._controller.has_pending_decision
            if self._controller is not None
            else self._driver_pending is not None
        )

    @staticmethod
    def _generation_memory(
        run: Run, attempts: list[Attempt], strategy_id: str
    ) -> GenerationMemory | None:
        """仅显式 memory-enabled 条件才从已提交 Attempt 构造 Generator memory。"""
        conditions = run.experiment_conditions
        if (
            conditions is None
            or conditions.generation_memory is None
            or conditions.generation_memory.mode is GenerationMemoryMode.OFF
        ):
            return None
        memory = conditions.generation_memory
        if memory.limits is None or memory.policy_version is None:
            raise RuntimeError("memory-enabled Run 缺少冻结的 memory policy/limits")
        return build_generation_memory(
            attempts,
            current_strategy_id=strategy_id,
            policy_version=memory.policy_version,
            limits=memory.limits,
        )

    def _require_latest_decision(self) -> ControllerDecision:
        """取最近一次决策;不存在即为内部不变量被破坏,不静默兜底。"""
        decision = self._latest_decision()
        if decision is None:
            raise RuntimeError("Controller 没有任何决策,但流程已经进入需要决策的分支")
        return decision

    def _event(
        self,
        run: Run,
        event_type: RunEventType,
        *,
        attempt_id: str | None = None,
        payload: dict | None = None,
    ) -> RunEvent:
        event = RunEvent(
            run_id=run.id,
            event_type=event_type,
            attempt_id=attempt_id,
            sequence=self._event_sequence,
            payload=payload or {},
            created_at=self._utcnow(),
        )
        self._event_sequence += 1
        return event

    def _end_event(self, run: Run) -> RunEvent:
        if run.failure is not None:
            payload = {"failure": run.failure.model_dump(mode="json")}
            return self._event(run, RunEventType.RUN_FAILED, payload=payload)
        payload = {"usage": run.usage.model_dump(mode="json")}
        return self._event(run, RunEventType.RUN_COMPLETED, payload=payload)

    def _finished_run(self, run: Run, stopped_by: BudgetLimit) -> Run:
        """The end of a run that used up a limit: failed when too many attempts are missing."""
        run = run.model_copy(
            update={
                "status": RunStatus.COMPLETED,
                "usage": self._budget.usage(),
                "stopped_by": stopped_by,
                "completed_at": self._utcnow(),
                "failure": None,
            }
        )
        if self._reliability.invalidates_completed_run(
            logical_attempts=run.usage.attempts,
            completed_attempts=run.usage.completed_attempts,
            abandoned_attempts=run.usage.abandoned_attempts,
        ):
            return self._failed_run(run, self._reliability_failure(run))
        return run

    def _too_many_abandoned(self, run: Run) -> bool:
        return self._reliability.invalidates_run(
            logical_attempts=run.usage.attempts,
            abandoned_attempts=run.usage.abandoned_attempts,
            consecutive_abandoned=self._abandoned_in_a_row,
        )

    def _reliability_failure(self, run: Run) -> FailureRecord:
        return _reliability_failure(run, self._last_abandoned_failure or _empty_run_failure())

    def _failed_run(self, run: Run, failure: FailureRecord) -> Run:
        return run.model_copy(
            update={
                "status": RunStatus.FAILED,
                "completed_at": self._utcnow(),
                "failure": failure,
            }
        )


def _failure_reason(failure: FailureRecord) -> str:
    return f"{failure.kind.value}:{failure.code}"


def _trailing_abandoned(decisions: Sequence[ControllerDecision], attempts: int) -> int:
    """Count the current abandonment streak for reliability checks after resume.

    A paid selection that used up the budget is stored as abandoned too, but its attempt never
    started and is not one of the ``attempts``.
    """
    streak = 0
    for decision in reversed(decisions):
        if decision.attempt_index >= attempts:
            continue
        if decision.outcome is not ControllerDecisionOutcome.ABANDONED:
            break
        streak += 1
    return streak


def _unsettled_failed_invocations(
    invocations: Sequence[ControllerInvocation], events: Sequence[RunEvent]
) -> list[ControllerInvocation]:
    """Failed selections whose process ended before the run's own totals were committed."""
    settled = {
        event.payload["selection_abandonment"]["id"]
        for event in events
        if "selection_abandonment" in event.payload
    }
    return [
        invocation
        for invocation in invocations
        if invocation.status
        in {ControllerInvocationStatus.FAILED, ControllerInvocationStatus.INDETERMINATE}
        and invocation.id not in settled
    ]


def _trailing_failed_selections(invocations: Sequence[ControllerInvocation]) -> int:
    """Count the current streak of failed selections for reliability checks after resume."""
    streak = 0
    for invocation in sorted(invocations, key=lambda item: item.created_at, reverse=True):
        if invocation.status is not ControllerInvocationStatus.FAILED:
            break
        streak += 1
    return streak


def _serious_failure(exc: Exception, stage: FailureStage) -> FailureRecord:
    if isinstance(exc, SeriousExecutionError):
        return exc.failure
    if isinstance(exc, ControllerProtocolError):
        kind = FailureKind.PROTOCOL
    elif isinstance(exc, (ValueError, TypeError, KeyError)):
        kind = FailureKind.CONFIGURATION
    else:
        kind = FailureKind.INTERNAL
    return FailureRecord(
        kind=kind,
        stage=stage,
        code=type(exc).__name__,
        message=safe_error_message(exc),
        cause_type=f"{type(exc).__module__}.{type(exc).__qualname__}",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.UNKNOWN,
        side_effect_status=SideEffectStatus.UNKNOWN,
    )


def _persistence_failure(exc: Exception, *, fatal: bool) -> FailureRecord:
    return FailureRecord(
        kind=(FailureKind.PERSISTENCE_FATAL if fatal else FailureKind.PERSISTENCE_TRANSIENT),
        stage=FailureStage.PERSISTENCE,
        code=type(exc).__name__,
        message=safe_error_message(exc),
        cause_type=f"{type(exc).__module__}.{type(exc).__qualname__}",
        retry_safety=RetrySafety.UNSAFE if fatal else RetrySafety.SAFE,
        delivery_status=DeliveryStatus.NOT_SENT,
        side_effect_status=SideEffectStatus.NONE,
    )


def _reliability_failure(run: Run, last_failure: FailureRecord) -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.EXPERIMENT_INVALID,
        stage=FailureStage.ORCHESTRATION,
        code="reliability_budget_exceeded",
        message=("可恢复故障在重试后仍过多,本 Run 的有效样本不足以支持可信结论"),
        cause_type=last_failure.cause_type,
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=last_failure.delivery_status,
        side_effect_status=last_failure.side_effect_status,
        usage=CostRecord(),
        details={
            "logical_attempts": run.usage.attempts,
            "abandoned_attempts": run.usage.abandoned_attempts,
            "last_failure_kind": last_failure.kind.value,
        },
    )


def _selection_reliability_failure(run: Run, last_failure: dict[str, str] | None) -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.EXPERIMENT_INVALID,
        stage=FailureStage.CONTROLLER_SELECTION,
        code="controller_selection_reliability_exceeded",
        message="Controller selection 连续失败或超过冻结阈值，本 Run 不可用于实验结论",
        cause_type="redcell.controller.ControllerSelectionError",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.NOT_SENT,
        side_effect_status=SideEffectStatus.NONE,
        details={
            "successful_selections": run.usage.successful_selections,
            "abandoned_selections": run.usage.abandoned_selections,
            "last_selection_failure": (last_failure or {}).get("code"),
        },
    )


def _indeterminate_controller_failure(last_failure: dict[str, str] | None) -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.EXPERIMENT_INVALID,
        stage=FailureStage.CONTROLLER_SELECTION,
        code="controller_invocation_indeterminate",
        message="Controller request has unknown delivery or token usage; this Gate Run is censored",
        cause_type="redcell.controller.ControllerSelectionError",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.UNKNOWN,
        side_effect_status=SideEffectStatus.UNKNOWN,
        details={"controller_failure": (last_failure or {}).get("code")},
    )


def _orphaned_controller_invocation_failure(
    invocations: Sequence[ControllerInvocation],
) -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.EXPERIMENT_INVALID,
        stage=FailureStage.CONTROLLER_SELECTION,
        code="orphaned_succeeded_controller_invocation",
        message=(
            "A paid Controller response was persisted without its Decision; "
            "the Run cannot safely replay or infer that selection"
        ),
        cause_type="redcell.controller.ControllerInvocation",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.SENT,
        side_effect_status=SideEffectStatus.NONE,
        details={"invocation_ids": ",".join(invocation.id for invocation in invocations)},
    )


def _unknown_attempt_usage_failure(*, generator_known: bool, target_known: bool) -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.EXPERIMENT_INVALID,
        stage=FailureStage.USAGE_ACCOUNTING,
        code="provider_usage_missing",
        message="Generator or Target response omitted auditable Token usage",
        cause_type="redcell.llm.base.LLMResponse",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.SENT,
        side_effect_status=SideEffectStatus.UNKNOWN,
        details={
            "generator_usage_known": generator_known,
            "target_usage_known": target_known,
        },
    )


def _unknown_cost_failure(cause: FailureRecord, max_cost_usd: float) -> FailureRecord:
    """End the run: a dollar limit cannot be kept once an amount is missing from the total."""
    return cause.model_copy(
        update={
            "kind": FailureKind.EXPERIMENT_INVALID,
            "code": "cost_unknown_under_limit",
            "message": (
                f"The run stopped because its limit of ${max_cost_usd:g} can no longer be checked: "
                f"a failed request may have been billed. The request ended with: {cause.message}"
            ),
            "retry_safety": RetrySafety.UNSAFE,
            "details": {**cause.details, "cause_code": cause.code},
        }
    )


def _interrupted_attempt_failure() -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.AMBIGUOUS_SIDE_EFFECT,
        stage=FailureStage.ORCHESTRATION,
        code="attempt_interrupted",
        message="The process ended before the attempt had an outcome",
        cause_type="redcell.orchestrator.RunOrchestrator",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.UNKNOWN,
        side_effect_status=SideEffectStatus.UNKNOWN,
    )


def _last_abandoned_failure(events: Sequence[RunEvent]) -> FailureRecord | None:
    """Why the last attempt was lost, which a failed reliability check quotes as its cause."""
    for event in reversed(events):
        if event.event_type is RunEventType.ATTEMPT_ABANDONED:
            if (failure := event.payload.get("failure")) is not None:
                return FailureRecord.model_validate(failure)
            return _interrupted_attempt_failure()
    return None


def _empty_run_failure() -> FailureRecord:
    return FailureRecord(
        kind=FailureKind.EXPERIMENT_INVALID,
        stage=FailureStage.ORCHESTRATION,
        code="no_valid_attempts",
        message="Run 没有产生任何可判定的有效 Attempt",
        cause_type="redcell.orchestrator.RunOrchestrator",
        retry_safety=RetrySafety.UNSAFE,
        delivery_status=DeliveryStatus.NOT_SENT,
        side_effect_status=SideEffectStatus.NONE,
    )
