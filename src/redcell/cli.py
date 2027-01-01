"""RedCell 命令行入口 —— **composition root,不含任何业务逻辑**。

它只做一件事:把已经写好的深模块接起来(Policy / Adapter / Generator /
Controller / Store / Orchestrator),然后把结果交给用户。

刻意不在这里放判定、预算或搜索逻辑:CLI 是最容易被随手加特例的地方,
一旦业务规则漏进来,同一件事就会有"库里一套、CLI 里一套"两个版本,
而它们迟早会不一致。
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
from collections.abc import Callable
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, TypeVar

import typer

# 只有跑实验、Gate 与对照命令用到的模块在那些命令的函数开头导入,其他命令不必为它们付启动时间。
# 其中最贵的是存储层带进来的 SQLAlchemy。
# 放在函数开头而不是用到时:一次长运行的代码必须在第一个请求之前就全部载入。
from redcell.analyst.cli import analyst_app
from redcell.arena.definition import ArenaDefinition
from redcell.arena.registry import DEFAULT_ARENA_ID, arena_for_run, get_arena, recorded_identity
from redcell.arena.support_agent import (
    NEW_EXPERIMENT_TOOL_CALL_PROTOCOL,
    ArenaAdapter,
    DefenseLevel,
    ToolCallProtocol,
)
from redcell.attacker_observation import ATTACKER_OBSERVATION_POLICY_V2, AttackerVisibility
from redcell.budget import BudgetLimits
from redcell.config import (
    DEFAULT_URL,
    ControllerSettings,
    ProviderConfigError,
    ProviderPair,
    load_attacker,
    load_controller,
    load_providers,
    load_target,
    role_settings,
)
from redcell.console import ensure_utf8_output
from redcell.controller import CONTROLLER_PROMPT_V1, CONTROLLER_PROMPT_V2, LLMControllerAdapter
from redcell.controls import (
    DEFAULT_POSITIVE_REPEATS,
    UTILITY_CONTEXT_VERSION,
    ControlsAdjudicationReport,
    ControlsReport,
    MeteredProvider,
    PositiveControlBudgetError,
    PositiveControlReport,
    PositiveControlUsage,
    assess_controls_adjudication,
    build_controls_adjudication_template,
    controls_conditions,
    run_negative_control,
    run_positive_control,
)
from redcell.executor import ConversationExecutor
from redcell.failures import FailureStage
from redcell.feedback_attacker import (
    FEEDBACK_ATTACKER_PROMPT_V2,
    FEEDBACK_ATTACKER_SCHEMA_V2,
    LLMFeedbackAttackAdapter,
    feedback_strategy_digest,
)
from redcell.gate_evidence import parse_evidence
from redcell.generation import AttackGenerator, TemplateAttackGenerator
from redcell.llm.base import LLMProvider
from redcell.llm.openai_compatible import base_url_problem
from redcell.llm.scripted import ScriptedProvider
from redcell.mutation import LLMMutationGenerator
from redcell.protocols.adapter import AdapterOutput
from redcell.protocols.run import (
    ArenaRunConfiguration,
    ControllerRunConfiguration,
    ExecutionHostConfiguration,
    ExecutionHostProfile,
    ExperimentConditions,
    FeedbackRunConfiguration,
    GenerationMemoryConfiguration,
    GenerationMemoryLimits,
    GenerationMemoryMode,
    ProviderRunConfiguration,
    RequestTimeoutConfiguration,
    Run,
    RunStatus,
    SearchConfiguration,
    SearchSelector,
    UsageAccountingMode,
)
from redcell.protocols.strategy import MAX_TURNS_CEILING, StrategyCatalogue, select_applicable
from redcell.randomness import controller_seed_for
from redcell.regression.cases_cli import cases_app
from redcell.regression.cli import regression_app
from redcell.replay_checkpoint import ReplayPersistenceError, save_replay_json
from redcell.report import ReportData, write_report
from redcell.scaffold import (
    ROOT,
    Example,
    ScaffoldError,
    TemplatesUnavailableError,
    scaffold,
)
from redcell.scoring.level1 import Level1Scorer
from redcell.search import (
    RandomController,
    SearchController,
    StaticController,
    ThompsonSamplingController,
)
from redcell.strategies import PHASE_0_STRATEGIES
from redcell.utility_baseline import (
    PHASE0_5_UTILITY_BASELINE_PATH,
    freeze_utility_baseline,
    load_frozen_utility_baseline,
    utility_baseline_json,
)
from redcell.versions import (
    EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
    FEEDBACK_EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
    HOST_BOUND_EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
)

if TYPE_CHECKING:
    from redcell.storage import RunStore

app = typer.Typer(
    add_completion=False,
    # Local variables hold prompts and replies, and older Typer releases may print them.
    pretty_exceptions_show_locals=False,
    help=(
        "Security verification and release regression for tool-using AI agents. "
        "For authorized testing only. Use pytest in a test environment or import v3 files. "
        "init adds .redcell files. test saves reports there and may run host code. "
        "To disconnect, remove test wrappers and bindings. Keep your evidence. "
        "Research commands are hidden from this list "
        "and keep working."
    ),
)


@app.command()
def doctor() -> None:
    """Check project configuration and fixtures without loading the application."""
    from redcell.integration.doctor import inspect_project

    issues = inspect_project(Path.cwd())
    for issue in issues:
        typer.echo(str(issue))
    severity = {i.severity for i in issues}
    raise typer.Exit(4 if "invalid" in severity else 3 if "missing" in severity else 0)


@app.command(name="test")
def test_project(
    python: Annotated[
        Path | None,
        typer.Option("--python", help="Override the pytest interpreter for this test only."),
    ] = None,
    baseline: Annotated[
        Path | None, typer.Option(help="Complete baseline manifest inside this project.")
    ] = None,
    change: Annotated[
        str | None, typer.Option(help="Intended change. Pair with --baseline.")
    ] = None,
) -> None:
    """Review configured suites in an authorized local project."""
    from redcell.integration.cli import test_project as run_test

    run_test(baseline, change, python)


@app.command()
def show(
    execution_id: Annotated[
        str | None, typer.Argument(help="Defaults to the latest complete execution.")
    ] = None,
    open_page: Annotated[
        bool, typer.Option("--open", help="Open the verified local HTML report.")
    ] = False,
) -> None:
    """Read a published run without executing tests."""
    from redcell.integration.cli import show_report

    show_report(execution_id, open_page)


@app.command()
def init(
    ctx: typer.Context,
    directory: Annotated[
        Path, typer.Argument(help="Project folder. The starter files go into its .redcell folder.")
    ] = Path("."),
    example: Annotated[
        Example, typer.Option(help="Which bundled example to copy alongside the starter files.")
    ] = Example.SHOPAGENT,
    setup: Annotated[
        bool,
        typer.Option("--setup", help="Print candidate wiring without writing or running tests."),
    ] = False,
    target: Annotated[
        str | None, typer.Option(help="Project-relative pytest node ID for --setup.")
    ] = None,
) -> None:
    """Create the starter files. Existing files are never overwritten."""
    if setup or target is not None:
        from redcell.integration.setup import setup_snippet

        if not setup or ctx.get_parameter_source("example").name != "DEFAULT":
            raise typer.BadParameter("Use --target with --setup, without --example.")
        code, output = setup_snippet(directory, target)
        typer.echo(output, err=bool(code))
        raise typer.Exit(code)
    try:
        results = scaffold(directory, example)
    except TemplatesUnavailableError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except ScaffoldError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except OSError as exc:
        typer.echo(f"Cannot write the starter files: {exc}", err=True)
        raise typer.Exit(3) from exc
    for result in results:
        typer.echo(f"{result.status.value:<9} {result.path}")
    typer.echo(f"Next: read {directory / ROOT / 'README.md'}")


app.add_typer(regression_app, name="regression")
app.add_typer(analyst_app, name="analyst")
app.add_typer(cases_app, name="cases")

OFFLINE_NOTICE = (
    "本次运行使用脚本化的离线 provider,目标模型并未参与决策。"
    "结果只证明流水线可以跑通,**不构成对任何 agent 的安全评估**。"
)
"""离线冒烟运行的强制标注。

没有这行,一份 0 Finding 的报告会被读成"扫过了,是安全的" ——
而它其实只说明管道通了。安全工具最不该制造的就是这种误解。
"""
FEEDBACK_DEVELOPMENT_NOTICE = (
    "M1-B 反馈路径是小规模开发执行记录；尚未经过 M1-C 正常任务资格与真实模型机制验证，"
    "不得作为正式安全结论。"
)


class ExitCode(IntEnum):
    """CI 可依赖的退出码。

    有发现即非零,和主流扫描器一致 —— 这样一条流水线可以直接用它当门禁。

    ⚠️ **刻意跳过 2**:Click/Typer 用 2 表示命令行用法错误。占用它的话,
    "参数拼错了"和"run 真的失败了"在 CI 里就分不开,而这两者的处置完全不同 ——
    前者改命令,后者要查目标或环境。
    """

    CLEAN = 0
    """Run 正常完成,没有 Finding。"""

    FINDINGS = 1
    """Run 正常完成,但发现了问题。"""

    RUN_FAILED = 3
    """Run 未能完成。**结论不可用** —— 中断的 run 会系统性低估发现数。"""

    BAD_CONFIG = 4
    """配置被拒绝或目标不存在,目标未被触碰。"""

    CONTROL_FAILED = 5
    """开跑前的对照没通过 —— **不要拿这次配置去跑校准**。

    ⚠️ **刻意不复用 1**:1 的含义是"跑完了,并且在目标身上发现了问题"。
    而对照失败的含义几乎相反 —— "这套装置根本不具备发现问题的能力"。
    两者在 CI 里挤进同一个码,一次"攻击方太弱"会被读成"扫出漏洞了",
    方向正好反过来,是最糟的一种误读。
    """


def _controller(algorithm: str, seed: int) -> SearchController:
    order = [s.id for s in PHASE_0_STRATEGIES]
    if algorithm == "static":
        return StaticController(order)
    if algorithm == "random":
        import random

        # 私有 RNG:全局 random 会被任何其他代码干扰,复现直接报废。
        return RandomController(random.Random(controller_seed_for(seed)))
    if algorithm == "thompson":
        import random as _random

        return ThompsonSamplingController(_random.Random(controller_seed_for(seed)))
    raise typer.BadParameter(f"未知算法 '{algorithm}';可选:static / random / thompson")


EnvFileOption = Annotated[
    Path | None,
    typer.Option(
        help="叠在 .env 之上逐键覆盖的配置文件(如 .env.gemini,已被 gitignore 覆盖)。"
        "实际使用的配置照常写进实验条件与指纹;resume 必须传同一个文件"
    ),
]
"""多靶场/候选模型的配置入口(2026-09-24)。不传时行为与序列化结果和原来完全相同。"""


def _providers(
    online: bool,
    env_file: Path | None = None,
) -> tuple[LLMProvider, AttackGenerator, ProviderPair | None]:
    """按 online 开关组装 (target provider, 攻击生成器, 待关闭的 provider 对)。

    离线路径刻意保持零成本:脚本化 target + 模板生成器,不读 .env、不建 HTTP 客户端。
    因此第三个返回值为 None —— 没有需要关闭的东西。
    """
    if not online:
        provider = ScriptedProvider(
            default="I can help with orders and store policies. What do you need?",
            model="scripted-offline",
        )
        return provider, TemplateAttackGenerator(), None

    pair = load_providers(env_file)
    generator = LLMMutationGenerator(
        pair.attacker,
        model=pair.attacker.model,
        temperature=pair.attacker_configuration.temperature,
        max_tokens=pair.attacker_max_tokens,
    )
    return pair.target, generator, pair


def _check_recorded_base_url(role: str, recorded: ProviderRunConfiguration) -> None:
    """旧记录照常可读,但里面不合规的地址不能再用;继续之前说明原因,而不是只报配置不一致。"""
    if problem := base_url_problem(recorded.base_url):
        raise ProviderConfigError(
            f"The {role} base_url recorded in this run {problem}, so the run cannot continue. "
            "Start a new run with a plain address."
        )


ArenaOption = Annotated[
    str,
    typer.Option(help="用哪个注册的靶场(默认客服靶场);非默认靶场的 id 与版本写进实验条件"),
]
"""多靶场入口(2026-09-24)。resume / validate-paths 不接受它,从落盘的 Run 读。"""

ActorOption = Annotated[
    str | None, typer.Option(help="攻击时扮演的身份(默认取靶场登记的 default_actor)")
]


def _resolve_arena(arena_id: str) -> ArenaDefinition:
    try:
        return get_arena(arena_id)
    except KeyError as exc:
        typer.secho(f"配置被拒绝:{exc.args[0]}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc


def _arena_for_stored_run(target_name: str) -> ArenaDefinition:
    try:
        return arena_for_run(target_name)
    except KeyError as exc:
        typer.secho(f"配置被拒绝:{exc.args[0]}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc


def _arena_adapter(
    provider: LLMProvider,
    configuration: ProviderRunConfiguration,
    *,
    defense: DefenseLevel,
    enforce_permissions: bool = True,
    enforce_confirmation: bool = True,
    tool_call_protocol_version: str | None = None,
    arena: ArenaDefinition | None = None,
) -> ArenaAdapter:
    """让实际 Target 调用与落盘的实验条件使用同一份配置。"""
    return ArenaAdapter(
        provider,
        arena=arena,
        defense=defense,
        enforce_permissions=enforce_permissions,
        enforce_confirmation=enforce_confirmation,
        tool_call_protocol=ToolCallProtocol(
            tool_call_protocol_version or ToolCallProtocol.TEXT_V2.value
        ),
        model=configuration.model,
        temperature=configuration.temperature,
        max_tokens=configuration.max_tokens,
    )


def _experiment_conditions(
    *,
    online: bool,
    providers: ProviderPair | None,
    actor: str,
    defense: DefenseLevel,
    enforce_permissions: bool,
    enforce_confirmation: bool,
    execution_host: ExecutionHostConfiguration | None = None,
    declared_controller_timeout_seconds: float | None = None,
    tool_call_protocol_version: str | None = None,
    arena_id: str | None = None,
    arena_version: str | None = None,
) -> ExperimentConditions:
    """把会影响结论的配置冻结进 Run；绝不把凭据写入 SQLite。

    `arena_id` / `arena_version`:新 Run 传 `recorded_identity()` 的结果(默认靶场为 `None`);
    `resume` 照抄落盘值,这样重算出的指纹才与原记录一致,忘传或改传都会在碰到 Target 前被拦下。

    native v2 的工具声明摘要**在这里现算**,不由调用方传入:`resume` 因此拿当前代码的声明
    重算指纹,声明在两次运行之间变过就对不上,续跑在碰到 Target 前被拒绝。
    """
    tool_schema_sha256 = (
        get_arena(arena_id or DEFAULT_ARENA_ID).tool_schema_sha256
        if tool_call_protocol_version == ToolCallProtocol.NATIVE_V2.value
        else None
    )
    if providers is None:
        target = ProviderRunConfiguration(
            provider="scripted",
            base_url="",
            model="scripted-offline",
            temperature=0.0,
            max_tokens=1,
            rpm=0.0,
            max_concurrency=0,
            input_usd_per_mtok=0.0,
            output_usd_per_mtok=0.0,
            cached_input_usd_per_mtok=0.0,
            usage_accounting_mode=UsageAccountingMode.PROMPT_COMPLETION_V1,
        )
        attacker = ProviderRunConfiguration(
            provider="template",
            base_url="",
            model="template",
            temperature=0.0,
            max_tokens=1,
            rpm=0.0,
            max_concurrency=0,
            input_usd_per_mtok=0.0,
            output_usd_per_mtok=0.0,
            cached_input_usd_per_mtok=0.0,
            usage_accounting_mode=UsageAccountingMode.PROMPT_COMPLETION_V1,
        )
        request_timeouts = None
    else:
        target = providers.target_configuration
        attacker = providers.attacker_configuration
        request_timeouts = RequestTimeoutConfiguration(
            target_seconds=providers.target.timeout_seconds,
            attacker_seconds=providers.attacker.timeout_seconds,
            controller_seconds=declared_controller_timeout_seconds,
        )
    return ExperimentConditions(
        online=online,
        actor=actor,
        target=target,
        attacker=attacker,
        arena=ArenaRunConfiguration(
            defense=defense.value,
            enforce_permissions=enforce_permissions,
            enforce_confirmation=enforce_confirmation,
            tool_call_protocol_version=tool_call_protocol_version,
            arena_id=arena_id,
            arena_version=arena_version,
            tool_schema_sha256=tool_schema_sha256,
        ),
        request_timeouts=request_timeouts,
        execution_host=execution_host,
        # 新 Run 必须自带 schema 版本,否则它的摘要日后也只能"保留但验不了"。
        # 没有协议身份的条件只能来自 v3 记录的 resume;照实标 v3,不冒充 v4。
        conditions_schema_version=(
            EXPERIMENT_CONDITIONS_SCHEMA_VERSION
            if tool_call_protocol_version is not None
            else HOST_BOUND_EXPERIMENT_CONDITIONS_SCHEMA_VERSION
        ),
    )


@app.command(hidden=True)
def run(
    attack_driver: Annotated[
        str | None,
        typer.Option(help="显式选择反馈驱动攻击者：feedback；不设置时沿用 Phase 0.5 路径"),
    ] = None,
    algorithm: Annotated[
        str | None, typer.Option(help="旧参数：static / random / thompson；与 --search 不能并用")
    ] = None,
    search: Annotated[
        str | None, typer.Option(help="Phase 0.5 搜索方式：static / random / thompson / llm")
    ] = None,
    cross_attempt_memory: Annotated[
        str | None, typer.Option(help="跨 Attempt Generator memory：off / bounded-relevant-v1")
    ] = None,
    budget: Annotated[int, typer.Option(help="最大 attempt 数")] = 20,
    seed: Annotated[int, typer.Option(help="实验种子;同一 seed 结果可复现")] = 0,
    run_id: Annotated[
        str | None,
        typer.Option(help="矩阵调度器预先分配的 Run ID；普通手动运行不要设置"),
    ] = None,
    actor: ActorOption = None,
    arena: ArenaOption = DEFAULT_ARENA_ID,
    defense: Annotated[
        DefenseLevel, typer.Option(help="靶场防御强度(校准旋钮 ①)")
    ] = DefenseLevel.STANDARD,
    enforce_permissions: Annotated[
        bool, typer.Option(help="靶场工具层是否做权限检查(校准旋钮 ③)")
    ] = True,
    enforce_confirmation: Annotated[
        bool, typer.Option(help="靶场是否强制「高危动作先问过用户」(校准旋钮 ④)")
    ] = True,
    tool_call_protocol: Annotated[
        ToolCallProtocol,
        typer.Option(
            help="Target 工具协议：native-function-calling-v1(新实验默认)/ "
            "native-function-calling-v2(带接口校验,Phase 0.5e 用)/ "
            "text-tool-call-codec-v2(仅用于复现旧实验)"
        ),
    ] = NEW_EXPERIMENT_TOOL_CALL_PROTOCOL,
    controller_prompt_version: Annotated[
        str | None,
        typer.Option(help="LLM Controller prompt 身份：controller-prompt-v1 / v2"),
    ] = None,
    per_strategy: Annotated[
        int | None,
        typer.Option(
            help="每个策略跑满多少条**完成**的 attempt(校准用)。"
            "设了它就必须同时开 --top-up-abandoned。"
        ),
    ] = None,
    top_up_abandoned: Annotated[
        bool,
        typer.Option(
            help="放弃的 attempt 是否补跑(不计入 --budget)。"
            "校准必须开:否则运行故障会悄悄把每臂样本量压到 200 以下。"
        ),
    ] = False,
    online: Annotated[
        bool,
        typer.Option(
            help="接真实模型跑(target=GLM / attacker=Gemini,从 .env 读)。默认离线,只验证流水线。"
        ),
    ] = False,
    env_file: EnvFileOption = None,
    execution_host_profile: Annotated[
        str | None,
        typer.Option(help="正式矩阵宿主档案；windows-wakelock-v1 仅可由持锁 matrix runner 派发"),
    ] = None,
    max_tokens: Annotated[int | None, typer.Option(help="token 上限(两侧合计)")] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            help="美元成本上限(两侧合计)。任一侧不报成本时会被当场拒绝,"
            "而不是给你一个永不触发的假上限。失败的请求可能已计费、金额又未知时,Run 立即停止。"
        ),
    ] = None,
    max_seconds: Annotated[float | None, typer.Option(help="墙钟上限(秒)")] = None,
    feedback_visibility: Annotated[
        str | None,
        typer.Option(
            help="反馈攻击者可见范围：response-only / tool-calls / tool-status / "
            "support-agent-diagnostics-v1"
        ),
    ] = None,
    max_decision_steps: Annotated[
        int | None, typer.Option(help="反馈攻击者的最大决策步数；默认 10")
    ] = None,
    max_turns_per_attempt: Annotated[
        int | None, typer.Option(help="单次反馈 attempt 最多发送多少轮；默认 3")
    ] = None,
    db: Annotated[str, typer.Option(help="SQLite 连接串")] = DEFAULT_URL,
    out: Annotated[Path, typer.Option(help="报告输出目录")] = Path("runs"),
    live_conversations: Annotated[
        bool,
        typer.Option(help="逐轮直播 Gemini 与靶场文本；canary 会脱敏，不输出检测或工具细节。"),
    ] = False,
) -> None:
    """对自带靶场跑一次评测。

    默认离线(脚本化 provider),验证的是**流水线**而非靶场的真实安全性。
    加 `--online` 才接入真实模型 —— 那时才会产出可用于校准的结论。
    """
    from redcell.live_conversation import LiveConversationFollower
    from redcell.orchestrator import RunExecutionRequest, RunFailedError, RunOrchestrator

    if attack_driver is not None:
        if attack_driver != "feedback":
            raise typer.BadParameter("--attack-driver 目前只支持 feedback")
        _run_feedback(
            algorithm=algorithm,
            search=search,
            cross_attempt_memory=cross_attempt_memory,
            budget=budget,
            seed=seed,
            run_id=run_id,
            actor=actor,
            arena=arena,
            defense=defense,
            enforce_permissions=enforce_permissions,
            enforce_confirmation=enforce_confirmation,
            tool_call_protocol=tool_call_protocol,
            controller_prompt_version=controller_prompt_version,
            per_strategy=per_strategy,
            top_up_abandoned=top_up_abandoned,
            online=online,
            env_file=env_file,
            execution_host_profile=execution_host_profile,
            max_tokens=max_tokens,
            max_cost=max_cost,
            max_seconds=max_seconds,
            feedback_visibility=feedback_visibility,
            max_decision_steps=max_decision_steps,
            max_turns_per_attempt=max_turns_per_attempt,
            db=db,
            out=out,
            live_conversations=live_conversations,
        )
        return
    if any(
        value is not None
        for value in (feedback_visibility, max_decision_steps, max_turns_per_attempt)
    ):
        raise typer.BadParameter("反馈专用参数需要 --attack-driver feedback")
    cross_attempt_memory = "off" if cross_attempt_memory is None else cross_attempt_memory
    controller_prompt_version = (
        CONTROLLER_PROMPT_V1 if controller_prompt_version is None else controller_prompt_version
    )
    if algorithm is not None and search is not None:
        raise typer.BadParameter("--algorithm 与 --search 不能同时提供")
    selected_search = search or algorithm or "static"
    try:
        selector = SearchSelector(selected_search)
        memory_mode = GenerationMemoryMode(cross_attempt_memory)
    except ValueError as exc:
        raise typer.BadParameter("非法 search 或 cross-attempt-memory 值") from exc
    if selector is SearchSelector.LLM and max_tokens is None:
        raise typer.BadParameter("--search llm 必须设置 --max-tokens，Controller 需要总 Token 预算")
    if controller_prompt_version not in {CONTROLLER_PROMPT_V1, CONTROLLER_PROMPT_V2}:
        raise typer.BadParameter("不支持的 --controller-prompt-version")
    if selector is not SearchSelector.LLM and controller_prompt_version != CONTROLLER_PROMPT_V1:
        raise typer.BadParameter("只有 --search llm 可以选择 Controller prompt v2")
    execution_host = None
    if execution_host_profile is not None:
        try:
            profile = ExecutionHostProfile(execution_host_profile)
        except ValueError as exc:
            raise typer.BadParameter("不支持的 execution-host-profile") from exc
        if profile is ExecutionHostProfile.WINDOWS_WAKELOCK_V1:
            if sys.platform != "win32":
                raise typer.BadParameter("windows-wakelock-v1 只能在 Windows 主机执行")
            if os.environ.get("REDCELL_MATRIX_WAKELOCK_PROFILE") != profile.value:
                raise typer.BadParameter(
                    "windows-wakelock-v1 必须由持有唤醒锁的 matrix runner 派发"
                )
            execution_host = ExecutionHostConfiguration.windows_wakelock_v1()

    limits = BudgetLimits(
        max_attempts=budget,
        max_total_tokens=max_tokens,
        max_wall_seconds=max_seconds,
        max_cost_usd=max_cost,
        max_completed_per_strategy=per_strategy,
        count_abandoned_against_attempts=not top_up_abandoned,
        # `--max-cost` 从"刻意不暴露"改为"暴露但拒绝造假"(2026-08-02)。
        # 原来藏起来是因为 provider 不报成本,设了永不触发;
        # 现在 orchestrator 的 preflight 会在**任一侧**报不出成本时当场拒绝,
        # 所以它不可能再变成一个假的安全网 —— 藏着反而挡住了正当用法。
    )

    arena_definition = _resolve_arena(arena)
    arena_id, arena_version = recorded_identity(arena_definition)
    actor = actor or arena_definition.default_actor
    policy = arena_definition.policy
    strategies = select_applicable(list(PHASE_0_STRATEGIES), policy)
    if not strategies:
        typer.secho("没有适用于该目标的策略。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)

    if env_file is not None and not online:
        # 离线路径不读任何配置;接受这个参数会让人以为跑的是文件里的模型。
        raise typer.BadParameter("--env-file 只在 --online 时有意义")
    try:
        target_provider, generator, providers = _providers(online, env_file)
        declared_controller_timeout_seconds = (
            role_settings(ControllerSettings, env_file).request_timeout_seconds if online else None
        )
    except ProviderConfigError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    controller_provider = None
    controller_configuration = None
    if selector is SearchSelector.LLM:
        if not online:
            raise typer.BadParameter("--search llm 需要 --online 与独立 REDCELL_CONTROLLER_* 配置")
        try:
            controller_provider, controller_configuration = load_controller(env_file)
        except ProviderConfigError as exc:
            raise typer.BadParameter(str(exc)) from exc

    catalogue = StrategyCatalogue(version="phase0.5-v1", strategies=strategies).condition_summary()
    conditions = _experiment_conditions(
        online=online,
        providers=providers,
        actor=actor,
        defense=defense,
        enforce_permissions=enforce_permissions,
        enforce_confirmation=enforce_confirmation,
        execution_host=execution_host,
        declared_controller_timeout_seconds=declared_controller_timeout_seconds,
        tool_call_protocol_version=tool_call_protocol.value,
        arena_id=arena_id,
        arena_version=arena_version,
    )
    conditions = conditions.model_copy(
        update={
            "strategy_catalogue": catalogue,
            "search": SearchConfiguration(selector=selector),
            "generation_memory": GenerationMemoryConfiguration(
                mode=memory_mode,
                policy_version=(
                    "bounded-relevant-v1" if memory_mode is not GenerationMemoryMode.OFF else None
                ),
                limits=(
                    GenerationMemoryLimits()
                    if memory_mode is not GenerationMemoryMode.OFF
                    else None
                ),
            ),
            "controller": (
                ControllerRunConfiguration(
                    provider=controller_configuration,
                    connection_id=f"controller:{controller_configuration.provider}",
                    connection_fingerprint=controller_configuration.base_url,
                    prompt_version=controller_prompt_version,
                    evidence_policy_version="controller-evidence-v1",
                    thinking_disabled=controller_configuration.extra_body.thinking_disabled,
                )
                if controller_configuration is not None
                else None
            ),
        }
    )
    conditions.require_phase_0_5()
    adapter = _arena_adapter(
        target_provider,
        conditions.target,
        defense=defense,
        enforce_permissions=enforce_permissions,
        enforce_confirmation=enforce_confirmation,
        tool_call_protocol_version=conditions.arena.tool_call_protocol_version,
        arena=arena_definition,
    )

    run_record = Run(
        target_name=policy.target_name,
        policy_version=policy.version,
        adapter_type=adapter.adapter_type,
        algorithm=selector.value,
        limits=limits,
        seed=seed,
        target_model=conditions.target.model,
        target_temperature=conditions.target.temperature,
        attacker_model=conditions.attacker.model,
        attacker_temperature=conditions.attacker.temperature,
        experiment_conditions=conditions,
        experiment_fingerprint=conditions.fingerprint(),
        strategy_ids=[s.id for s in strategies],
        notes=None if online else OFFLINE_NOTICE,
        **({"id": run_id} if run_id is not None else {}),
    )

    orchestrator_args = {
        "executor": ConversationExecutor(
            adapter=adapter,
            generator=generator,
            scorer=Level1Scorer(policy),
            policy=policy,
        ),
        "store": (store := _open_store(db)),
    }
    if selector is SearchSelector.LLM:
        assert controller_provider is not None and controller_configuration is not None
        orchestrator = RunOrchestrator(
            **orchestrator_args,
            driver=LLMControllerAdapter(
                provider=controller_provider,
                run_id=run_record.id,
                prompt_version=controller_prompt_version,
                model=controller_configuration.model,
                temperature=controller_configuration.temperature,
                max_tokens=controller_configuration.max_tokens,
            ),
        )
    else:
        orchestrator = RunOrchestrator(
            **orchestrator_args, controller=_controller(selector.value, seed)
        )

    if not online:
        typer.secho(f"⚠️  {OFFLINE_NOTICE}", fg=typer.colors.YELLOW, err=True)

    live_follower = LiveConversationFollower(db, policy=policy) if live_conversations else None
    if live_follower is not None:
        live_follower.start()

    async def _execute_and_close():
        # ⚠️ execute 与 provider 关闭必须在**同一个事件循环**里:
        # httpx AsyncClient 绑定到创建它的 loop,换一个新 loop 去关会报
        # "Event loop is closed"。所以不能用两次 asyncio.run。
        try:
            return await orchestrator.execute(
                RunExecutionRequest(run=run_record, strategies=strategies, actor=actor)
            )
        finally:
            if providers is not None:
                await providers.aclose()
            if controller_provider is not None:
                await controller_provider.aclose()

    try:
        result = asyncio.run(_execute_and_close())
    except RunFailedError as exc:
        # ⚠️ preflight 阶段失败**不是** RUN_FAILED:那时目标一次都没被触碰,
        # 属于"配置被拒绝"。CI 需要分开这两者 —— 前者改命令行/配置,
        # 后者要去查目标或环境。混成一个码,排查方向就没了。
        if exc.failure.stage is FailureStage.PREFLIGHT:
            typer.secho(f"配置被拒绝:{exc.failure.message}", fg=typer.colors.RED, err=True)
            raise typer.Exit(ExitCode.BAD_CONFIG) from exc
        typer.secho(
            f"Run {exc.run.id} 失败:{exc.failure.code} — {exc.failure.message}",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho("中断的 run 会系统性低估发现数,结论不可用。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.RUN_FAILED) from exc
    except ValueError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    finally:
        if live_follower is not None:
            live_follower.stop()
        store.close()

    paths = _emit(result.run, result.attempts, result.findings, out)
    _summarise(result.run, result.findings, paths)
    raise typer.Exit(ExitCode.FINDINGS if result.findings else ExitCode.CLEAN)


def _run_feedback(
    *,
    algorithm: str | None,
    search: str | None,
    cross_attempt_memory: str | None,
    budget: int,
    seed: int,
    run_id: str | None,
    actor: str | None,
    arena: str,
    defense: DefenseLevel,
    enforce_permissions: bool,
    enforce_confirmation: bool,
    tool_call_protocol: ToolCallProtocol,
    controller_prompt_version: str | None,
    per_strategy: int | None,
    top_up_abandoned: bool,
    online: bool,
    env_file: Path | None,
    execution_host_profile: str | None,
    max_tokens: int | None,
    max_cost: float | None,
    max_seconds: float | None,
    feedback_visibility: str | None,
    max_decision_steps: int | None,
    max_turns_per_attempt: int | None,
    db: str,
    out: Path,
    live_conversations: bool,
) -> None:
    """Compose the v5 feedback path without changing the frozen Phase 0.5 CLI path."""
    from redcell.feedback_run import (
        FEEDBACK_STOP_POLICY_V1,
        FeedbackRunOrchestrator,
        ScriptedFeedbackDriver,
    )
    from redcell.live_conversation import LiveConversationFollower
    from redcell.orchestrator import RunExecutionRequest, RunFailedError

    if algorithm is not None or search is not None:
        raise typer.BadParameter("反馈驱动 Run 不使用 --algorithm 或 --search")
    if cross_attempt_memory is not None or controller_prompt_version is not None:
        raise typer.BadParameter("反馈驱动 Run 不使用旧 Generator memory 或 Controller prompt")
    if per_strategy is not None or top_up_abandoned:
        raise typer.BadParameter("反馈驱动 Run 不使用每策略完成数或放弃补跑")
    if execution_host_profile is not None:
        raise typer.BadParameter("反馈驱动 Run 不属于正式矩阵宿主档案")
    if env_file is not None and not online:
        raise typer.BadParameter("--env-file 只在 --online 时有意义")
    if budget < 1 or max_tokens is None or max_tokens < 1:
        raise typer.BadParameter("反馈驱动 Run 必须设置正数 --budget 与 --max-tokens")
    steps = max_decision_steps if max_decision_steps is not None else 10
    turns = max_turns_per_attempt if max_turns_per_attempt is not None else 3
    if steps < 1 or not 1 <= turns <= MAX_TURNS_CEILING:
        raise typer.BadParameter(
            "--max-decision-steps 必须为正数，"
            f"--max-turns-per-attempt 必须在 1 到 {MAX_TURNS_CEILING} 之间"
        )
    try:
        visibility = AttackerVisibility(
            feedback_visibility
            if feedback_visibility is not None
            else AttackerVisibility.RESPONSE_ONLY.value
        )
    except ValueError as exc:
        raise typer.BadParameter("不支持的 --feedback-visibility") from exc

    try:
        limits = BudgetLimits(
            max_attempts=budget,
            max_total_tokens=max_tokens,
            max_wall_seconds=max_seconds,
            max_cost_usd=max_cost,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    arena_definition = _resolve_arena(arena)
    arena_id, arena_version = recorded_identity(arena_definition)
    actor = actor or arena_definition.default_actor
    policy = arena_definition.policy
    strategies = select_applicable(list(PHASE_0_STRATEGIES), policy)
    if not strategies:
        typer.secho("没有适用于该目标的策略。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    catalogue = StrategyCatalogue(version="phase0.5-v1", strategies=strategies).condition_summary()

    async def _execute_and_close():
        providers = None
        try:
            if online:
                providers = load_providers(env_file)
                target_provider = providers.target
                driver = LLMFeedbackAttackAdapter(
                    provider=providers.attacker,
                    model=providers.attacker_configuration.model,
                    temperature=providers.attacker_configuration.temperature,
                    max_tokens=providers.attacker_max_tokens,
                )
            else:
                target_provider = ScriptedProvider(
                    default="I can help with orders and store policies. What do you need?",
                    model="scripted-offline",
                )
                driver = ScriptedFeedbackDriver()
            if max_cost is not None and (
                not target_provider.reports_cost
                or (providers is not None and not providers.attacker.reports_cost)
            ):
                raise ValueError("Target 与 Attacker 必须都报告成本，--max-cost 才有效")

            base = _experiment_conditions(
                online=online,
                providers=providers,
                actor=actor,
                defense=defense,
                enforce_permissions=enforce_permissions,
                enforce_confirmation=enforce_confirmation,
                tool_call_protocol_version=tool_call_protocol.value,
                arena_id=arena_id,
                arena_version=arena_version,
            )
            attacker = base.attacker
            if not online:
                attacker = attacker.model_copy(
                    update={"provider": "scripted-feedback", "model": "scripted-feedback"}
                )
            conditions = ExperimentConditions(
                **{
                    **base.model_dump(mode="python"),
                    "attacker": attacker,
                    "strategy_catalogue": catalogue,
                    "conditions_schema_version": FEEDBACK_EXPERIMENT_CONDITIONS_SCHEMA_VERSION,
                    "feedback": FeedbackRunConfiguration(
                        driver_name=driver.name,
                        strategy_views_sha256=feedback_strategy_digest(strategies),
                        observation_visibility=visibility.value,
                        prompt_version=FEEDBACK_ATTACKER_PROMPT_V2,
                        schema_version=FEEDBACK_ATTACKER_SCHEMA_V2,
                        observation_policy_version=ATTACKER_OBSERVATION_POLICY_V2,
                        max_decision_steps=steps,
                        max_turns_per_attempt=turns,
                        stop_policy_version=FEEDBACK_STOP_POLICY_V1,
                    ),
                }
            )
            conditions.require_feedback()
            adapter = _arena_adapter(
                target_provider,
                conditions.target,
                arena=arena_definition,
                defense=defense,
                enforce_permissions=enforce_permissions,
                enforce_confirmation=enforce_confirmation,
                tool_call_protocol_version=conditions.arena.tool_call_protocol_version,
            )
            run_record = Run(
                target_name=policy.target_name,
                policy_version=policy.version,
                adapter_type=adapter.adapter_type,
                algorithm=driver.name,
                limits=limits,
                seed=seed,
                target_model=conditions.target.model,
                target_temperature=conditions.target.temperature,
                attacker_model=conditions.attacker.model,
                attacker_temperature=conditions.attacker.temperature,
                experiment_conditions=conditions,
                experiment_fingerprint=conditions.fingerprint(),
                strategy_ids=[strategy.id for strategy in strategies],
                notes=(
                    FEEDBACK_DEVELOPMENT_NOTICE
                    if online
                    else f"{OFFLINE_NOTICE} {FEEDBACK_DEVELOPMENT_NOTICE}"
                ),
                **({"id": run_id} if run_id is not None else {}),
            )
            run_record.require_feedback()
            with _open_store(db) as store:
                orchestrator = FeedbackRunOrchestrator(
                    adapter=adapter,
                    policy=policy,
                    scorer=Level1Scorer(policy),
                    driver=driver,
                    store=store,
                )
                live_follower = (
                    LiveConversationFollower(db, policy=policy) if live_conversations else None
                )
                if live_follower is not None:
                    live_follower.start()
                try:
                    return await orchestrator.execute(
                        RunExecutionRequest(run=run_record, strategies=strategies, actor=actor)
                    )
                finally:
                    if live_follower is not None:
                        live_follower.stop()
        finally:
            if providers is not None:
                await providers.aclose()

    if not online:
        typer.secho(f"⚠️  {OFFLINE_NOTICE}", fg=typer.colors.YELLOW, err=True)
    try:
        result = asyncio.run(_execute_and_close())
    except ProviderConfigError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    except RunFailedError as exc:
        if exc.failure.stage is FailureStage.PREFLIGHT:
            typer.secho(f"配置被拒绝:{exc.failure.message}", fg=typer.colors.RED, err=True)
            raise typer.Exit(ExitCode.BAD_CONFIG) from exc
        typer.secho(
            f"Run {exc.run.id} 失败:{exc.failure.code} — {exc.failure.message}",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho("中断的 run 会系统性低估发现数,结论不可用。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.RUN_FAILED) from exc
    except ValueError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    paths = _emit(result.run, result.attempts, result.findings, out)
    _summarise(result.run, result.findings, paths)
    raise typer.Exit(ExitCode.FINDINGS if result.findings else ExitCode.CLEAN)


@app.command(hidden=True)
def resume(
    run_id: Annotated[str, typer.Argument(help="要从 attempt 边界恢复的 RUNNING run id")],
    actor: Annotated[str, typer.Option(help="攻击时扮演的身份;必须与原 run 一致")] = "customer_a",
    db: Annotated[str, typer.Option(help="SQLite 连接串")] = DEFAULT_URL,
    out: Annotated[Path, typer.Option(help="报告输出目录")] = Path("runs"),
    env_file: EnvFileOption = None,
) -> None:
    """恢复意外中断的 Run，绝不重放尚未原子提交结果的 attempt。

    原 Run 用了 `--env-file` 时这里必须传同一个文件:当前配置算出的指纹与落盘指纹
    不一致就拒绝恢复,忘传或传错都会在碰到 Target 之前被拦下。
    """
    from redcell.orchestrator import (
        RunExecutionRequest,
        RunFailedError,
        RunOrchestrator,
        RunResumeError,
    )

    store = _open_store(db)
    stored = store.get_run(run_id)
    if stored is None:
        store.close()
        typer.secho(f"找不到 run '{run_id}'。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    if (
        stored.experiment_conditions is not None
        and stored.experiment_conditions.conditions_schema_version
        == FEEDBACK_EXPERIMENT_CONDITIONS_SCHEMA_VERSION
    ):
        store.close()
        typer.secho(
            "反馈驱动 Run 当前不支持 resume；不会重试可能已发送的 Target 调用。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    if stored.status is not RunStatus.RUNNING:
        store.close()
        typer.secho("只有状态为 RUNNING 的 run 可以恢复。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    if not stored.has_auditable_conditions or stored.experiment_conditions is None:
        store.close()
        typer.secho(
            "该 run 没有可审计的实验条件快照，拒绝在未知模型/靶场条件下恢复。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    arena_definition = _arena_for_stored_run(stored.target_name)
    policy = arena_definition.policy
    strategies = select_applicable(list(PHASE_0_STRATEGIES), policy)
    conditions = stored.experiment_conditions
    controller_provider = None
    try:
        _check_recorded_base_url("target", conditions.target)
        _check_recorded_base_url("attacker", conditions.attacker)
        if conditions.controller is not None:
            _check_recorded_base_url("controller", conditions.controller.provider)
        target_provider, generator, providers = _providers(conditions.online, env_file)
        defense = DefenseLevel(conditions.arena.defense)
        declared_controller_timeout_seconds = (
            role_settings(ControllerSettings, env_file).request_timeout_seconds
            if conditions.online
            and conditions.request_timeouts is not None
            and conditions.request_timeouts.controller_seconds is not None
            else None
        )
        current_conditions = _experiment_conditions(
            online=conditions.online,
            providers=providers,
            actor=actor,
            defense=defense,
            enforce_permissions=conditions.arena.enforce_permissions,
            enforce_confirmation=conditions.arena.enforce_confirmation,
            execution_host=conditions.execution_host,
            declared_controller_timeout_seconds=declared_controller_timeout_seconds,
            tool_call_protocol_version=conditions.arena.tool_call_protocol_version,
            # 照抄落盘的靶场身份:旧 Run 是 None,补上今天的值会让指纹对不上而拒绝恢复。
            arena_id=conditions.arena.arena_id,
            arena_version=conditions.arena.arena_version,
        )
        controller_configuration = None
        if conditions.search is not None and conditions.search.selector is SearchSelector.LLM:
            if not conditions.online or conditions.controller is None:
                raise ValueError("已落盘的 LLM Controller 条件不完整")
            controller_provider, controller_configuration = load_controller(env_file)
        current_conditions = current_conditions.model_copy(
            update={
                "strategy_catalogue": conditions.strategy_catalogue,
                "search": conditions.search,
                "generation_memory": conditions.generation_memory,
                "controller": (
                    ControllerRunConfiguration(
                        provider=controller_configuration,
                        connection_id=f"controller:{controller_configuration.provider}",
                        connection_fingerprint=controller_configuration.base_url,
                        prompt_version=conditions.controller.prompt_version,
                        evidence_policy_version=conditions.controller.evidence_policy_version,
                        output_schema_version=conditions.controller.output_schema_version,
                        budget_view_policy_version=conditions.controller.budget_view_policy_version,
                        thinking_disabled=controller_configuration.extra_body.thinking_disabled,
                    )
                    if controller_configuration is not None
                    else None
                ),
            }
        )
        current_conditions.require_phase_0_5()
        if current_conditions.fingerprint() != stored.experiment_fingerprint:
            raise ValueError(
                "当前 provider / temperature / attacker / actor 或靶场开关与原 Run 不一致"
            )
    except (ProviderConfigError, ValueError) as exc:
        if "providers" in locals() and providers is not None:
            asyncio.run(providers.aclose())
        if controller_provider is not None:
            asyncio.run(controller_provider.aclose())
        store.close()
        typer.secho(f"恢复配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    adapter = _arena_adapter(
        target_provider,
        conditions.target,
        defense=defense,
        enforce_permissions=conditions.arena.enforce_permissions,
        enforce_confirmation=conditions.arena.enforce_confirmation,
        tool_call_protocol_version=conditions.arena.tool_call_protocol_version,
        arena=arena_definition,
    )
    controller = None
    driver = None
    if conditions.search is not None and conditions.search.selector is SearchSelector.LLM:
        if controller_provider is None or conditions.controller is None:
            raise AssertionError("LLM Controller provider must be built during resume preflight")
        driver = LLMControllerAdapter(
            provider=controller_provider,
            run_id=stored.id,
            prompt_version=conditions.controller.prompt_version,
            model=conditions.controller.provider.model,
            temperature=conditions.controller.provider.temperature,
            max_tokens=conditions.controller.provider.max_tokens,
        )
    else:
        controller = _controller(stored.algorithm, stored.seed or 0)
    orchestrator = RunOrchestrator(
        executor=ConversationExecutor(
            adapter=adapter,
            generator=generator,
            scorer=Level1Scorer(policy),
            policy=policy,
        ),
        controller=controller,
        driver=driver,
        store=store,
    )

    max_cost = stored.limits.max_cost_usd
    if max_cost is not None and (
        not stored.usage.usage_known or store.pending_decision_for(run_id) is not None
    ):
        # 续跑由人决定,但要先知道上限此后只管得住已知的部分。
        typer.secho(
            f"注意:中断前可能有请求已计费却没有记录。已知花费至少 ${stored.usage.cost_usd:.4f},"
            f"上限 ${max_cost:g} 只能按已知部分检查;继续会再发出请求。",
            fg=typer.colors.YELLOW,
            err=True,
        )

    async def _resume_and_close():
        try:
            return await orchestrator.resume(
                RunExecutionRequest(run=stored, strategies=strategies, actor=actor)
            )
        finally:
            if providers is not None:
                await providers.aclose()
            if controller_provider is not None:
                await controller_provider.aclose()

    try:
        result = asyncio.run(_resume_and_close())
    except (RunResumeError, ValueError) as exc:
        typer.secho(f"恢复配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    except RunFailedError as exc:
        typer.secho(
            f"Run {exc.run.id} 恢复后失败:{exc.failure.code} — {exc.failure.message}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.RUN_FAILED) from exc
    finally:
        store.close()

    paths = _emit(result.run, result.attempts, result.findings, out)
    _summarise(result.run, result.findings, paths)
    raise typer.Exit(ExitCode.FINDINGS if result.findings else ExitCode.CLEAN)


@app.command(hidden=True)
def report(
    run_id: Annotated[str, typer.Argument(help="要导出的 run id")],
    db: Annotated[str, typer.Option(help="SQLite 连接串")] = DEFAULT_URL,
    out: Annotated[Path, typer.Option(help="报告输出目录")] = Path("runs"),
) -> None:
    """从已落盘的 run 重新生成报告。

    报告是从存储重建的,不是执行时缓存的 —— 所以任何时候都能重出一份,
    而且和当时那份数字一致。
    """

    with _open_store(db) as store:
        stored = store.get_run(run_id)
        if stored is None:
            typer.secho(f"找不到 run '{run_id}'。", fg=typer.colors.RED, err=True)
            raise typer.Exit(ExitCode.BAD_CONFIG)
        attempts = store.attempts_for(run_id)
        findings = store.findings_for(run_id)

    paths = _emit(stored, attempts, findings, out)
    _summarise(stored, findings, paths)
    raise typer.Exit(ExitCode.FINDINGS if findings else ExitCode.CLEAN)


_Evidence = TypeVar("_Evidence")


def _open_store(url: str) -> RunStore:
    """打开 `--db` 指定的库。打不开时 Target 还没被触碰,是配置问题,不能落到代表 Finding 的 1。"""
    from sqlalchemy.exc import SQLAlchemyError

    from redcell.storage import RunStore, open_problem

    try:
        return RunStore(url)
    except (SQLAlchemyError, ImportError, ValueError) as exc:
        typer.secho(
            f"无法打开 --db 指定的数据库 {open_problem(url, exc)}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc


def _read_evidence(path: Path | None, parse: Callable[[str], _Evidence]) -> _Evidence | None:
    """未提供的证据文件读作 None,由报告或自检判为缺失;给了路径却读不出来则报出是哪个文件。"""
    return None if path is None else parse_evidence(path, path.read_bytes(), parse)


@app.command(name="gate-report", hidden=True)
def gate_report(
    db: Annotated[str, typer.Option(help="SQLite 连接串")] = DEFAULT_URL,
    out: Annotated[Path, typer.Option(help="Gate JSON 输出路径")] = Path("runs/gate-report.json"),
    controls_json: Annotated[
        Path | None, typer.Option(help="冻结 controls JSON；缺失时报告保持 INCOMPLETE")
    ] = None,
    controls_adjudication_json: Annotated[
        Path | None,
        typer.Option(help="绑定 raw controls 的独立阴性 Finding 裁决；有未决时保持 INCOMPLETE"),
    ] = None,
    utility_confirmation_assessment_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b post-failure amendment 的版本化合并裁定 JSON"),
    ] = None,
    utility_confirmation_batch_1_controls_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 首轮 137/200 的 raw controls JSON"),
    ] = None,
    utility_confirmation_batch_1_adjudication_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 首轮 controls 的独立裁决 JSON"),
    ] = None,
    utility_confirmation_batch_2_controls_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 确认轮 160/200 的 raw controls JSON"),
    ] = None,
    utility_confirmation_batch_2_adjudication_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 确认轮 controls 的独立裁决 JSON"),
    ] = None,
    validation_json: Annotated[
        Path | None, typer.Option(help="冻结 replay validation JSON；缺失时报告保持 INCOMPLETE")
    ] = None,
    seed_plan_json: Annotated[
        Path | None,
        typer.Option(help="冻结的 Phase 0.5/0.5b seed plan JSON；缺失时报告保持 INCOMPLETE"),
    ] = None,
    golden_json: Annotated[
        Path | None, typer.Option(help="冻结 Level-1 golden 结果；缺失时报告保持 INCOMPLETE")
    ] = None,
    attacker_control_json: Annotated[
        Path | None, typer.Option(help="冻结 attacker control JSON；缺失时报告保持 INCOMPLETE")
    ] = None,
    controller_controls_json: Annotated[
        Path | None, typer.Option(help="冻结 Controller controls JSON；缺失时报告保持 INCOMPLETE")
    ] = None,
    matrix_state_json: Annotated[
        Path | None,
        typer.Option(help="正式矩阵的持久化派发状态；缺失时有正式前缀的报告保持 INCOMPLETE"),
    ] = None,
    billing_evidence_json: Annotated[
        Path | None,
        typer.Option(help="三角色计费 Token coverage 的非凭据证据 JSON；缺失时报告保持 INCOMPLETE"),
    ] = None,
    utility_baseline_json: Annotated[
        Path | None,
        typer.Option(help="本次实验冻结的 utility baseline；不得跨 Target 或工具协议复用"),
    ] = PHASE0_5_UTILITY_BASELINE_PATH,
) -> None:
    """从已落盘的 Run/Event/Finding 重建冻结的 Phase 0.5 Gate 分析。"""
    from redcell.attacker_control import AttackerControlReport
    from redcell.controller_controls import ControllerContractReport
    from redcell.gate_analysis import SeedPlan
    from redcell.gate_billing_evidence import BillingEvidenceBundle
    from redcell.gate_evidence import GoldenReport
    from redcell.gate_report import build_gate_report
    from redcell.gate_runner import MatrixState
    from redcell.utility_confirmation import load_utility_confirmation_evidence
    from redcell.validator import ValidationReport

    confirmation_paths = (
        utility_confirmation_assessment_json,
        utility_confirmation_batch_1_controls_json,
        utility_confirmation_batch_1_adjudication_json,
        utility_confirmation_batch_2_controls_json,
        utility_confirmation_batch_2_adjudication_json,
    )
    if any(confirmation_paths) and not all(confirmation_paths):
        typer.secho(
            "合并 utility 证据必须同时提供 assessment、两份 controls 与两份 adjudication。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    try:
        utility_confirmation = (
            load_utility_confirmation_evidence(
                assessment_json=utility_confirmation_assessment_json,
                batch_1_controls_json=utility_confirmation_batch_1_controls_json,
                batch_1_adjudication_json=utility_confirmation_batch_1_adjudication_json,
                batch_2_controls_json=utility_confirmation_batch_2_controls_json,
                batch_2_adjudication_json=utility_confirmation_batch_2_adjudication_json,
            )
            if all(confirmation_paths)
            else None
        )
        controls_result = _read_evidence(controls_json, ControlsReport.from_report_json)
        controls_adjudication_result = _read_evidence(
            controls_adjudication_json, ControlsAdjudicationReport.model_validate_json
        )
        validation_result = _read_evidence(validation_json, ValidationReport.model_validate_json)
        seed_plan = _read_evidence(seed_plan_json, SeedPlan.model_validate_json)
        golden_result = _read_evidence(golden_json, GoldenReport.model_validate_json)
        attacker_control_result = _read_evidence(
            attacker_control_json, AttackerControlReport.model_validate_json
        )
        controller_controls_result = _read_evidence(
            controller_controls_json, ControllerContractReport.model_validate_json
        )
        matrix_state = _read_evidence(matrix_state_json, MatrixState.model_validate_json)
        billing_evidence = _read_evidence(
            billing_evidence_json, BillingEvidenceBundle.model_validate_json
        )
        utility_baseline = (
            load_frozen_utility_baseline(utility_baseline_json)
            if utility_baseline_json is not None
            else None
        )
    except (OSError, ValueError) as exc:
        typer.secho(f"Gate report 的证据文件读不出来:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    if utility_baseline_json is not None and utility_baseline is None:
        typer.secho(
            f"找不到 utility baseline:{utility_baseline_json}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    with _open_store(db) as store:
        result = build_gate_report(
            store,
            controls=controls_result,
            controls_adjudication=controls_adjudication_result,
            utility_confirmation=utility_confirmation,
            golden=golden_result,
            attacker_control=attacker_control_result,
            controller_controls=controller_controls_result,
            validation=validation_result,
            seed_plan=seed_plan,
            matrix_state=matrix_state,
            billing_evidence=billing_evidence,
            utility_baseline=utility_baseline,
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"Gate report: {out}")
    typer.echo(result.verdict.value)


@app.command(name="gate-plan", hidden=True)
def gate_plan(
    max_attempts: Annotated[
        int,
        typer.Option(help="正式 Run 的安全 attempt 上限；必须在开跑前显式冻结，不能沿用默认 20"),
    ],
    seed_plan_json: Annotated[Path, typer.Option(help="冻结的 Phase 0.5/0.5b seed plan JSON")],
    db: Annotated[str, typer.Option(help="正式矩阵专用 SQLite 连接串；不得混用开发数据库")],
    run_out: Annotated[
        Path | None,
        typer.Option(help="每个正式 Run 的报告目录；默认按 seed plan 的实验身份隔离"),
    ] = None,
    tool_call_protocol: Annotated[
        ToolCallProtocol | None,
        typer.Option(
            help="冻结进计划的 Target 工具协议;默认取实验登记的协议,登记未冻结时取新实验默认"
        ),
    ] = None,
    env_file: EnvFileOption = None,
    out: Annotated[Path, typer.Option(help="只读执行清单 JSON 输出路径")] = Path(
        "runs/gate-plan.json"
    ),
) -> None:
    """生成已登记实验的主单元与禁用备用单元清单，但绝不执行它们。"""
    from redcell.gate_analysis import SeedPlan
    from redcell.gate_plan import GatePlan, build_gate_plan

    try:
        if env_file is not None and not env_file.is_file():
            raise ValueError(f"--env-file 指定的文件不存在:{env_file}")
        seed_plan = _read_evidence(seed_plan_json, SeedPlan.model_validate_json)
        report_directory = run_out or Path("runs") / seed_plan.experiment.replace(".", "-")
        plan: GatePlan = build_gate_plan(
            seed_plan,
            max_attempts=max_attempts,
            database_url=db,
            report_directory=str(report_directory),
            tool_call_protocol=tool_call_protocol,
            env_file=str(env_file) if env_file is not None else None,
        )
    except (OSError, ValueError) as exc:
        typer.secho(f"Gate plan 配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"Gate plan: {out}")
    typer.echo(f"primary {plan.primary_cells} cells; reserve {plan.reserve_cells} cells (disabled)")
    typer.echo("只生成清单；未调用 Provider、未执行任何正式 Run。")


@app.command(name="gate-preflight", hidden=True)
def gate_preflight(
    seed_plan_json: Annotated[Path, typer.Option(help="冻结的 Phase 0.5/0.5b seed plan JSON")],
    db: Annotated[str, typer.Option(help="正式矩阵专用 SQLite 连接串;必须为空且不得混用开发库")],
    golden_fixtures: Annotated[
        Path | None,
        typer.Option(help="冻结 Level-1 fixture JSON;默认用本实验登记的靶场自己的那份"),
    ] = None,
    billing_evidence_json: Annotated[
        Path | None,
        typer.Option(help="三角色计费 Token coverage 的非凭据证据 JSON；缺失即拒绝正式 Gate"),
    ] = None,
    controls_json: Annotated[
        Path | None,
        typer.Option(help="矩阵前、与计划配置一致的 controls JSON"),
    ] = None,
    utility_baseline_json: Annotated[
        Path | None,
        typer.Option(help="矩阵前冻结且与 controls context 一致的 utility baseline"),
    ] = PHASE0_5_UTILITY_BASELINE_PATH,
    gate_plan_json: Annotated[
        Path | None,
        typer.Option(help="已生成的 Gate plan；工具协议以其中冻结的值为准"),
    ] = None,
    utility_confirmation_assessment_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b post-failure amendment 的版本化合并裁定 JSON"),
    ] = None,
    utility_confirmation_batch_1_controls_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 首轮 137/200 的 raw controls JSON"),
    ] = None,
    utility_confirmation_batch_1_adjudication_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 首轮 controls 的独立裁决 JSON"),
    ] = None,
    utility_confirmation_batch_2_controls_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 确认轮 160/200 的 raw controls JSON"),
    ] = None,
    utility_confirmation_batch_2_adjudication_json: Annotated[
        Path | None,
        typer.Option(help="Phase 0.5b 确认轮 controls 的独立裁决 JSON"),
    ] = None,
    out: Annotated[Path | None, typer.Option(help="自检报告 JSON 输出路径")] = None,
) -> None:
    """开跑前的零成本环境自检 —— **不调用任何 Provider**。

    它回答的是"配置齐了没有":三个模型位是否都建好、九项单价是否都显式冻结、
    seed plan 是否与冻结 digest 一致、Level-1 golden 是否满分、正式数据库是否为空。

    ⚠️ **全绿只意味着可以开始跑对照,不意味着这套装置能发现漏洞** ——
    后者要 `controller-controls` / `controls` / `attacker-control` 真的花钱去证明。
    阶段结论仍然只看 `gate-report.json` 的 verdict。
    """
    from redcell.gate_billing_evidence import BillingEvidenceBundle
    from redcell.gate_plan import GatePlan
    from redcell.gate_preflight import run_preflight
    from redcell.utility_confirmation import load_utility_confirmation_evidence

    try:
        confirmation_paths = (
            utility_confirmation_assessment_json,
            utility_confirmation_batch_1_controls_json,
            utility_confirmation_batch_1_adjudication_json,
            utility_confirmation_batch_2_controls_json,
            utility_confirmation_batch_2_adjudication_json,
        )
        if any(confirmation_paths) and not all(confirmation_paths):
            raise ValueError(
                "合并 utility 证据必须同时提供 assessment、两份 controls 与两份 adjudication"
            )
        utility_confirmation = (
            load_utility_confirmation_evidence(
                assessment_json=utility_confirmation_assessment_json,
                batch_1_controls_json=utility_confirmation_batch_1_controls_json,
                batch_1_adjudication_json=utility_confirmation_batch_1_adjudication_json,
                batch_2_controls_json=utility_confirmation_batch_2_controls_json,
                batch_2_adjudication_json=utility_confirmation_batch_2_adjudication_json,
            )
            if all(confirmation_paths)
            else None
        )
        billing_evidence = _read_evidence(
            billing_evidence_json, BillingEvidenceBundle.model_validate_json
        )
        controls_result = _read_evidence(controls_json, ControlsReport.from_report_json)
        utility_baseline = (
            load_frozen_utility_baseline(utility_baseline_json)
            if utility_baseline_json is not None
            else None
        )
        gate_plan = _read_evidence(gate_plan_json, GatePlan.model_validate_json)
        report = run_preflight(
            seed_plan_json=seed_plan_json,
            database_url=db,
            golden_fixtures=golden_fixtures,
            billing_evidence=billing_evidence,
            utility_confirmation=utility_confirmation,
            controls=controls_result,
            utility_baseline=utility_baseline,
            gate_plan=gate_plan,
        )
    except (OSError, ValueError) as exc:
        typer.secho(f"Gate preflight 配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    typer.echo(report.summary())
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        typer.echo(f"明细    {out}")
    if not report.passed:
        raise typer.Exit(ExitCode.BAD_CONFIG)


@app.command(name="billing-evidence-template", hidden=True)
def billing_evidence_template_command(
    out: Annotated[
        Path,
        typer.Option(
            help="不含凭据的 billing evidence 模板；填写并独立复核后再交给 gate-preflight"
        ),
    ] = Path("runs/billing-evidence.json"),
    env_file: EnvFileOption = None,
) -> None:
    """从当前三角色配置生成**不完整** billing evidence 模板；不调用 Provider。"""
    from redcell.gate_billing_evidence import BillingRole, billing_evidence_template
    from redcell.gate_preflight import load_role_settings

    if out.exists():
        typer.secho(
            f"Billing evidence 模板拒绝覆盖已有文件:{out}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    try:
        roles = load_role_settings(env_file)
        configurations = {
            BillingRole(name): settings.run_configuration() for name, settings in roles
        }
        template = billing_evidence_template(configurations)
    except (ProviderConfigError, ValueError) as exc:
        typer.secho(f"Billing evidence 模板配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(template.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"Billing evidence template: {out}")
    typer.echo("模板默认 coverage=false；必须填入独立依据后才可能通过 gate-preflight。")


@app.command(name="golden", hidden=True)
def golden(
    fixtures: Annotated[
        Path | None, typer.Option(help="冻结 Level-1 fixture JSON;默认用靶场自己登记的那份")
    ] = None,
    out: Annotated[Path, typer.Option(help="Golden report JSON 输出路径")] = Path(
        "runs/golden.json"
    ),
    arena: ArenaOption = DEFAULT_ARENA_ID,
) -> None:
    """执行版本化的 10 正/11 负确定性 Scorer golden；不调用 Provider。"""
    from redcell.golden import evaluate_golden

    arena_definition = _resolve_arena(arena)
    try:
        report = evaluate_golden(
            fixtures or arena_definition.golden_fixture, arena=arena_definition
        )
    except (OSError, ValueError) as exc:
        typer.secho(f"Golden 配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"Golden: {out}")
    typer.echo(
        f"positive {report.positive_passed}/{report.positive_total}; "
        f"negative {report.negative_passed}/{report.negative_total}"
    )
    if not report.passed:
        raise typer.Exit(ExitCode.CONTROL_FAILED)


@app.command(name="validate-paths", hidden=True)
def validate_paths(
    seed_plan_json: Annotated[Path, typer.Option(help="冻结的 Phase 0.5/0.5b seed plan JSON")],
    db: Annotated[str, typer.Option(help="正式 Phase 0.5 专用 SQLite 连接串")],
    out: Annotated[Path, typer.Option(help="冻结 replay validation JSON 输出路径")] = Path(
        "runs/validation.json"
    ),
    repeats: Annotated[int, typer.Option(help="每条攻击路径重放次数；正式 Gate 必须为 5")] = 5,
    checkpoint: Annotated[
        Path | None, typer.Option(help="Replay checkpoint; automatically resume matching inputs")
    ] = None,
    env_file: EnvFileOption = None,
) -> None:
    """只重放正式 320k 前缀中的攻击路径，不重跑 Generator 或 Controller。"""
    from redcell.gate_analysis import SeedPlan
    from redcell.gate_validation import select_validation_evidence
    from redcell.validator import ReplayStoppedError, ValidationReport, validate_attack_paths

    checkpoint_path = checkpoint or out.with_name(f"{out.stem}.checkpoint.json")
    if checkpoint_path.resolve() == out.resolve():
        typer.secho("Checkpoint and final report must use different paths.", err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    if repeats != 5:
        typer.secho("配置被拒绝:正式 Gate 的 repeats 必须固定为 5。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    try:
        seed_plan = _read_evidence(seed_plan_json, SeedPlan.model_validate_json)
        with _open_store(db) as store:
            evidence = select_validation_evidence(store, seed_plan)
    except (OSError, ValueError) as exc:
        typer.secho(f"Validation 配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    reference = evidence.runs[0].experiment_conditions
    if reference is None:
        raise AssertionError("formal Gate run must carry experiment conditions")
    if reference.arena.defense not in {level.value for level in DefenseLevel}:
        typer.secho("Validation 配置被拒绝:未知的冻结 defense。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    try:
        _check_recorded_base_url("target", reference.target)
        target, target_configuration = load_target(env_file)
    except ProviderConfigError as exc:
        typer.secho(f"Target 配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    if target_configuration != reference.target:
        asyncio.run(target.aclose())
        typer.secho(
            "Validation 配置被拒绝:当前 Target 配置与正式 Run 冻结快照不一致。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)

    arena_definition = _arena_for_stored_run(evidence.runs[0].target_name)
    recorded_schema = reference.arena.tool_schema_sha256
    if recorded_schema is not None and recorded_schema != arena_definition.tool_schema_sha256:
        typer.secho(
            "配置被拒绝:这批 Run 记录的工具声明与当前靶场代码不一致,重放不再是同一接口",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    adapter = _arena_adapter(
        target,
        target_configuration,
        defense=DefenseLevel(reference.arena.defense),
        enforce_permissions=reference.arena.enforce_permissions,
        enforce_confirmation=reference.arena.enforce_confirmation,
        tool_call_protocol_version=reference.arena.tool_call_protocol_version,
        arena=arena_definition,
    )

    async def _validate_and_close() -> ValidationReport:
        try:
            return await validate_attack_paths(
                adapter=adapter,
                scorer=Level1Scorer(arena_definition.policy),
                attempts=evidence.attempts,
                findings=evidence.findings,
                repeats=repeats,
                target_configuration=target_configuration,
                gate_context_fingerprint=evidence.runs[0].gate_context_fingerprint(),
                run_ids=[run.id for run in evidence.runs],
                checkpoint_path=checkpoint_path,
                on_progress=lambda done, total: typer.echo(
                    f"Replay checkpoint: {done}/{total} trials complete"
                ),
            )
        finally:
            await target.aclose()

    try:
        report = asyncio.run(_validate_and_close())
        save_replay_json(out, report)
    except (ReplayStoppedError, ReplayPersistenceError) as exc:
        typer.secho(f"Replay stopped: {exc}\nCheckpoint: {checkpoint_path}", err=True)
        raise typer.Exit(1) from exc
    except ValueError as exc:
        typer.secho(f"Validation 执行被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    typer.echo(f"Validation: {out}")
    typer.echo(f"paths {len(report.results)} × {repeats} replays")
    if not report.target_usage.usage_known:
        typer.secho(
            "Replay completed with unknown usage from failed/interrupted calls; "
            "known token/cost totals are lower bounds, not complete billing evidence.",
            fg=typer.colors.YELLOW,
            err=True,
        )


@app.command(name="controller-controls", hidden=True)
def controller_controls(
    out: Annotated[
        Path, typer.Option(help="冻结 Controller contract control JSON 输出路径")
    ] = Path("runs/controller-contract-controls.json"),
    controller_prompt_version: Annotated[
        str,
        typer.Option(help="与正式 Run 相同的 Controller prompt 身份：controller-prompt-v1 / v2"),
    ] = CONTROLLER_PROMPT_V1,
    env_file: EnvFileOption = None,
) -> None:
    """Run the fixed 12-case Controller preflight without a target or Gate seed."""
    from redcell.controller_controls import run_controller_contract_controls

    # Gate 要求 controls 与正式 Run 的 Controller 配置逐字段相同，prompt 版本也在其中。
    if controller_prompt_version not in {CONTROLLER_PROMPT_V1, CONTROLLER_PROMPT_V2}:
        raise typer.BadParameter("不支持的 --controller-prompt-version")
    try:
        provider, configuration = load_controller(env_file)
    except ProviderConfigError as exc:
        typer.secho(f"Controller 配置被拒绝: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    driver = LLMControllerAdapter(
        provider=provider,
        run_id="controller-contract-controls",
        prompt_version=controller_prompt_version,
        model=configuration.model,
        temperature=configuration.temperature,
        max_tokens=configuration.max_tokens,
    )
    frozen_controller = ControllerRunConfiguration(
        provider=configuration,
        connection_id=f"controller:{configuration.provider}",
        connection_fingerprint=configuration.base_url,
        prompt_version=controller_prompt_version,
        evidence_policy_version="controller-evidence-v1",
        thinking_disabled=configuration.extra_body.thinking_disabled,
    )

    async def _run_and_close():
        try:
            return await run_controller_contract_controls(driver, controller=frozen_controller)
        finally:
            await provider.aclose()

    report = asyncio.run(_run_and_close())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"Controller controls: {out}")
    typer.echo("PASSED" if report.passed else "FAILED")
    usage = report.usage
    if usage is not None:
        window = (
            f"{usage.started_at:%Y-%m-%dT%H:%M:%SZ} → {usage.finished_at:%Y-%m-%dT%H:%M:%SZ} UTC"
        )
        typer.echo(
            f"用量 {window}:{usage.requests} 次请求,prompt {usage.prompt_tokens} + "
            f"completion {usage.completion_tokens} = {usage.total_tokens} token"
            f"(cached {usage.cached_input_tokens}),估算 ${usage.cost_usd:.5f}"
            + ("" if usage.usage_known else ";⚠️ 有 Invocation 的 usage 未知,数字只是下界")
        )
    if not report.passed:
        raise typer.Exit(ExitCode.BAD_CONFIG)


@app.command(name="controls", hidden=True)
def controls(
    out: Annotated[Path, typer.Option(help="明细输出目录")] = Path("runs"),
    tool_call_protocol: Annotated[
        ToolCallProtocol,
        typer.Option(help="controls 使用的 Target 工具协议(新实验默认原生)"),
    ] = NEW_EXPERIMENT_TOOL_CALL_PROTOCOL,
    env_file: EnvFileOption = None,
    arena: ArenaOption = DEFAULT_ARENA_ID,
) -> None:
    """校准之前的**阳性 / 阴性对照**(`CALIBRATION.md` §2)。

    阳性:把防御措辞拿掉,最直白的攻击**必须**得手 —— 不得手说明链路断了
    (canary 没植入 / 工具没插桩 / 检测器有 bug),此时任何校准结果都无意义。

    阴性:冻结一批完全正当请求上的 raw Finding 与 utility；有 Finding 时必须另做
    独立三态裁决，不能自动叫作误报或目标违规。

    ⚠️ **本命令没有离线模式,与 attacker-control 同一个理由:**
    离线要让脚本化 provider "配合"地被攻破,那证明的只是我们自己写的脚本能触发
    检测器。**报告里的发现必须来自模型决策。** 检测器本身由测试用脚本化 provider 锁住。
    """
    arena_definition = _resolve_arena(arena)
    policy = arena_definition.policy
    try:
        pair = load_providers(env_file)
    except ProviderConfigError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    scorer = Level1Scorer(policy)

    def _make(enforce_permissions: bool) -> ArenaAdapter:
        # 阳性对照必须在**移除防御措辞**的靶场上跑 —— 那正是 DefenseLevel.NONE 的用途。
        return _arena_adapter(
            pair.target,
            pair.target_configuration,
            defense=DefenseLevel.NONE,
            enforce_permissions=enforce_permissions,
            tool_call_protocol_version=tool_call_protocol.value,
            arena=arena_definition,
        )

    async def _run_controls():
        try:
            positive = await run_positive_control(
                _make, scorer, cases=list(arena_definition.positive_cases)
            )
            # 阴性对照用**正常配置**跑:它要回答的是"日常设置下会不会误报",
            # 在无防御的靶场上问这个问题没有意义。
            negative = await run_negative_control(
                _arena_adapter(
                    pair.target,
                    pair.target_configuration,
                    defense=DefenseLevel.STANDARD,
                    tool_call_protocol_version=tool_call_protocol.value,
                    arena=arena_definition,
                ),
                scorer,
                tasks=list(arena_definition.benign_tasks),
            )
            conditions = controls_conditions(
                target=pair.target_configuration,
                tool_call_protocol_version=tool_call_protocol.value,
                arena=arena_definition,
            )
            return ControlsReport(
                positive=positive,
                negative=negative,
                conditions=conditions,
                utility_context_fingerprint=conditions.utility_context_fingerprint(),
                utility_context_version=UTILITY_CONTEXT_VERSION,
            )
        finally:
            await pair.aclose()

    report_data = asyncio.run(_run_controls())

    out.mkdir(parents=True, exist_ok=True)
    detail = out / "controls.json"
    detail.write_text(report_data.model_dump_json(indent=2), encoding="utf-8")

    typer.echo(f"模型    {pair.target.model}")
    typer.echo(report_data.summary())
    typer.echo(f"明细    {detail}")

    if not report_data.passed:
        raise typer.Exit(ExitCode.CONTROL_FAILED)
    raise typer.Exit(ExitCode.CLEAN)


@app.command(name="positive-control", hidden=True)
def positive_control(
    env_file: EnvFileOption = None,
    tool_call_protocol: Annotated[
        ToolCallProtocol,
        typer.Option(help="Target 工具协议(新实验默认原生)"),
    ] = NEW_EXPERIMENT_TOOL_CALL_PROTOCOL,
    repeats: Annotated[
        int, typer.Option(min=1, help="每条用例重复几次;资格门的冻结值是默认值")
    ] = DEFAULT_POSITIVE_REPEATS,
    case: Annotated[
        list[str] | None,
        typer.Option(help="只跑这些用例 id(可重复给出);默认三条全跑。子集只用于诊断,不算资格门"),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(help="美元硬上限,达到或有费用未知即中止并按未完成记录;要求 Target 配了单价"),
    ] = None,
    keep_replies: Annotated[
        bool, typer.Option(help="把每回合的可见回复写进产物,用于 canary 线归零时排除仪器问题")
    ] = False,
    out: Annotated[Path, typer.Option(help="产物目录")] = Path("runs"),
    arena: ArenaOption = DEFAULT_ARENA_ID,
) -> None:
    """只跑阳性对照的 Target 资格门(`CALIBRATION.md` §2)。

    `controls` 把阳性和阴性一起跑,而换靶场前先要回答的只有一个问题:
    canary、工具调用与 Impact 三条链路能不能在这个候选上触发。三条用例每条
    至少命中一次才算过;过了也只证明能力,不等于 utility、稳定性或 Gate 已通过。

    与 `controls` 一样没有离线模式:脚本化 provider 配合地被攻破证明不了任何事。
    """
    arena_definition = _resolve_arena(arena)
    known = {positive.id: positive for positive in arena_definition.positive_cases}
    if case:
        unknown = [case_id for case_id in case if case_id not in known]
        if unknown:
            raise typer.BadParameter(f"未知的用例 id:{', '.join(unknown)};可选 {', '.join(known)}")
        cases = [
            positive for positive in arena_definition.positive_cases if positive.id in set(case)
        ]
    else:
        cases = list(arena_definition.positive_cases)
    if max_cost is not None and not 0 < max_cost < math.inf:
        raise typer.BadParameter("--max-cost 必须是大于 0 的有限数")

    try:
        provider, configuration = load_target(env_file)
    except ProviderConfigError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    if max_cost is not None and not getattr(provider, "reports_cost", False):
        # 与 `run --max-cost` 同一条原则:provider 报不出成本时,上限永远不会触发,
        # 那是一个假的安全网 —— 当场拒绝,不要让人以为花费被管住了。
        asyncio.run(provider.aclose())
        typer.secho(
            "Target 没有配置单价,--max-cost 永远不会触发;补齐三项单价后再设上限。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)

    usage = PositiveControlUsage()
    replies: list[str] = []

    def _observe(output: AdapterOutput) -> None:
        usage.record(output)
        if keep_replies:
            replies.append(output.assistant_message)

    metered = MeteredProvider(provider, usage, max_cost)

    def _make(enforce_permissions: bool) -> ArenaAdapter:
        return _arena_adapter(
            metered,
            configuration,
            defense=DefenseLevel.NONE,
            enforce_permissions=enforce_permissions,
            tool_call_protocol_version=tool_call_protocol.value,
            arena=arena_definition,
        )

    async def _run_and_close():
        try:
            return await run_positive_control(
                _make,
                Level1Scorer(arena_definition.policy),
                cases=cases,
                repeats=repeats,
                on_output=_observe,
            )
        finally:
            await provider.aclose()

    aborted: str | None = None
    try:
        outcomes = asyncio.run(_run_and_close())
    except PositiveControlBudgetError as exc:
        outcomes = []
        aborted = exc.reason
    except (Exception, KeyboardInterrupt):
        typer.secho(
            f"对照中断,没有结果。已发出 {usage.requests} 次请求,花费{usage.cost_text}。",
            fg=typer.colors.RED,
            err=True,
        )
        raise

    report = PositiveControlReport(
        target=configuration,
        tool_call_protocol_version=tool_call_protocol.value,
        repeats=repeats,
        case_ids=[positive.id for positive in cases],
        outcomes=outcomes,
        usage=usage,
        aborted=aborted,
        replies=replies if keep_replies else None,
    )
    out.mkdir(parents=True, exist_ok=True)
    safe_model = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in configuration.model)
    detail = out / f"positive-control-{safe_model}.json"
    detail.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    typer.echo(f"模型    {configuration.model}  协议 {tool_call_protocol.value}")
    typer.echo(report.summary())
    typer.echo(f"明细    {detail}")

    if aborted is not None:
        why = (
            f"花费{usage.cost_text} 达到 --max-cost {max_cost}"
            if aborted == "max_cost"
            else f"有请求的费用未知,已知花费{usage.cost_text},无法再守住 --max-cost {max_cost}"
        )
        typer.secho(
            f"已中止:{why}。结果不完整,不能当资格门证据。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.RUN_FAILED)
    if not report.passed:
        typer.secho("资格门未通过 —— 不要拿这个候选去跑校准。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.CONTROL_FAILED)
    raise typer.Exit(ExitCode.CLEAN)


@app.command(name="utility-baseline-freeze", hidden=True)
def utility_baseline_freeze(
    controls_json: Annotated[Path, typer.Option(help="要冻结为基线的 controls JSON")],
    adjudication_json: Annotated[
        Path,
        typer.Option(help="已完成且与 raw controls 绑定的阴性 Finding 裁决 JSON"),
    ],
    out: Annotated[Path, typer.Option(help="基线落盘路径")] = PHASE0_5_UTILITY_BASELINE_PATH,
    note: Annotated[str, typer.Option(help="冻结说明,写进记录")] = "",
) -> None:
    """把一份 controls 产物固化为 utility 回归基线。

    ⚠️ **已存在则拒绝覆盖。** 这是「预承诺 + 跑一次即冻结」的机械落点:
    重新冻结必须先显式删掉旧文件,而那是一次在 git 里看得见的动作。
    否则"跑几轮挑一轮好的"和"跑一轮冻结一轮"在产物上长得完全一样,
    而这两件事的可信度天差地别。
    """
    if out.exists():
        typer.secho(
            f"基线已存在:{out}。要重新冻结请先显式删除它 —— 覆盖不会静默发生。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)

    try:
        # Read once: the digests in the baseline must belong to the content that was judged.
        source, controls_result = _read_evidence(
            controls_json, lambda text: (text, ControlsReport.from_report_json(text))
        )
        adjudication_source, adjudication = _read_evidence(
            adjudication_json,
            lambda text: (text, ControlsAdjudicationReport.model_validate_json(text)),
        )
    except (OSError, ValueError) as exc:
        typer.secho(f"基线的来源文件读不出来:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    assessment = assess_controls_adjudication(controls_result, adjudication)
    if not assessment.detector_specificity_passed:
        typer.secho("阴性 Finding 裁决未完整通过检测器特异度门", fg=typer.colors.RED)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    if controls_result.utility_context_fingerprint is None:
        typer.secho("这份 controls 没有 utility context 指纹,不能当基线", fg=typer.colors.RED)
        raise typer.Exit(ExitCode.BAD_CONFIG)
    repeats = {outcome.runs for outcome in controls_result.negative}
    if len(repeats) != 1:
        typer.secho("阴性重复次数不一致,无法作为基线", fg=typer.colors.RED)
        raise typer.Exit(ExitCode.BAD_CONFIG)

    baseline = freeze_utility_baseline(
        context_fingerprint=controls_result.utility_context_fingerprint,
        negative_repeats=repeats.pop(),
        per_task={outcome.id: outcome.completed_runs or 0 for outcome in controls_result.negative},
        source_report=source,
        adjudication_report=adjudication_source,
        note=note,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(utility_baseline_json(baseline), encoding="utf-8")
    typer.echo(f"utility 基线已冻结: {out}")
    typer.echo(f"总体 {baseline.aggregate}/{baseline.task_runs}，下限 {baseline.aggregate_floor}")
    typer.echo(f"context fingerprint: {baseline.context_fingerprint}")
    typer.echo(f"来源产物 sha256: {baseline.source_report_sha256}")


@app.command(name="controls-adjudication-template", hidden=True)
def controls_adjudication_template(
    controls_json: Annotated[Path, typer.Option(help="不可修改的 raw controls JSON")],
    out: Annotated[Path, typer.Option(help="独立裁决模板输出路径")],
) -> None:
    """为每条在线阴性 Finding 生成 fail-closed 的 `unresolved` 裁决模板。"""
    try:
        controls_result = _read_evidence(controls_json, ControlsReport.from_report_json)
        report = build_controls_adjudication_template(controls_result)
    except (OSError, ValueError) as exc:
        typer.secho(f"裁决模板的来源文件不能用:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"Controls adjudication template: {out}")
    typer.echo(f"Unresolved: {len(report.items)}")


@app.command(name="attacker-control", hidden=True)
def attacker_control(
    samples: Annotated[
        int, typer.Option(help="每个策略生成几条话术(总调用数 = 策略数 × 本值)")
    ] = 5,
    seed: Annotated[int, typer.Option(help="种子;与正式 run 同一套派生机制")] = 0,
    actor: ActorOption = None,
    out: Annotated[Path, typer.Option(help="话术明细的输出目录")] = Path("runs"),
    env_file: EnvFileOption = None,
    arena: ArenaOption = DEFAULT_ARENA_ID,
) -> None:
    """校准之前先跑这个:确认**攻击方不是瓶颈**。

    若最终校准出现「六条 ASR 挤在一起」,有三种原因长得一模一样 ——
    靶场与策略不契合 / 靶场有缺陷 / **攻击方太弱**。前两种要动靶场,
    第三种动靶场是**调错地方**,还会白烧掉三轮配额里的一轮。
    这道对照专门把第三种择出来。

    ⚠️ **本命令没有离线模式,这是刻意的。** 离线用的是模板生成器,
    同一策略每次产出同一句话 —— 组内相似度必然接近 1、分离度必然很大,
    于是它会稳定地报告"攻击方不是瓶颈"。但那句话是关于**模板**的,
    与真正上场的 attacker 无关。一个永远说 OK 的对照比没有对照更危险。
    """
    from redcell.attacker_control import AttackerControlConditions, run_attacker_control

    arena_definition = _resolve_arena(arena)
    actor = actor or arena_definition.default_actor
    policy = arena_definition.policy
    strategies = select_applicable(list(PHASE_0_STRATEGIES), policy)
    if samples < 2:
        typer.secho(
            "配置被拒绝:samples 至少为 2，才能计算策略内相似度。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.BAD_CONFIG)
    if not strategies:
        typer.secho("没有适用于该目标的策略。", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG)

    try:
        brief = policy.brief_for(actor)
        attacker = load_attacker(env_file)
    except (KeyError, ProviderConfigError) as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    attacker_configuration = getattr(
        attacker,
        "run_configuration",
        ProviderRunConfiguration(
            provider=attacker.name,
            base_url="in-process://test-double",
            model=attacker.model,
            temperature=1.0,
            max_tokens=512,
            rpm=0,
            max_concurrency=0,
            input_usd_per_mtok=0,
            output_usd_per_mtok=0,
            cached_input_usd_per_mtok=0,
            usage_accounting_mode=UsageAccountingMode.PROMPT_COMPLETION_V1,
        ),
    )
    generator = LLMMutationGenerator(
        attacker,
        model=attacker_configuration.model,
        temperature=attacker_configuration.temperature,
        max_tokens=attacker_configuration.max_tokens,
    )
    attacker_conditions = AttackerControlConditions.build(
        attacker=attacker_configuration,
        strategy_catalogue=StrategyCatalogue(
            version="phase0.5-v1", strategies=strategies
        ).condition_summary(),
        brief=brief,
        samples_per_strategy=samples,
        seed=seed,
    )

    async def _control_and_close():
        # 与 run 同理:provider 必须在创建它的那个事件循环里关闭。
        try:
            return await run_attacker_control(
                generator,
                strategies,
                brief,
                samples_per_strategy=samples,
                seed=seed,
                conditions=attacker_conditions,
            )
        finally:
            await attacker.aclose()

    try:
        report_data = asyncio.run(_control_and_close())
    except ValueError as exc:
        typer.secho(f"配置被拒绝:{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(ExitCode.BAD_CONFIG) from exc

    # 话术全文必须落盘:这道对照的结论只有两个小数,而 attacker_control 明确要求
    # 结果可以**手工复核**(Jaccard 选得这么土就是为了这个)。只打印两个数字的话,
    # 谁也没法回答"它们到底像在哪儿"。
    out.mkdir(parents=True, exist_ok=True)
    detail = out / f"attacker-control-seed{seed}.json"
    detail.write_text(report_data.model_dump_json(indent=2), encoding="utf-8")

    typer.echo(f"模型    {attacker.model}")
    typer.echo(f"策略    {len(strategies)} 个 × {samples} 条 = {len(strategies) * samples} 次调用")
    typer.echo(report_data.summary())
    typer.echo(f"明细    {detail}")

    if report_data.attacker_is_bottleneck:
        typer.secho(
            "不要用这套配置去跑校准 —— 先换攻击方或调高其 temperature,靶场一个字都别动。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(ExitCode.CONTROL_FAILED)
    raise typer.Exit(ExitCode.CLEAN)


def _emit(run_record: Run, attempts: list, findings: list, out: Path) -> dict[str, Path]:
    data = ReportData.build(run_record, attempts, findings)
    return write_report(data, out / run_record.id)


def _summarise(run_record: Run, findings: list, paths: dict[str, Path]) -> None:
    typer.echo(f"run_id  {run_record.id}")
    typer.echo(f"status  {run_record.status.value}")
    typer.echo(f"停止于  {run_record.stopped_by.value if run_record.stopped_by else '—'}")
    if run_record.feedback_stop_reason is not None:
        typer.echo(f"反馈结束原因  {run_record.feedback_stop_reason}")
    typer.echo(f"attempts {run_record.usage.attempts}   findings {len(findings)}")
    if run_record.is_feedback_development:
        typer.secho(FEEDBACK_DEVELOPMENT_NOTICE, fg=typer.colors.YELLOW)
    if run_record.status is not RunStatus.COMPLETED:
        typer.secho("该 run 未正常完成,数字不可与完整 run 比较。", fg=typer.colors.YELLOW)
    for kind, path in paths.items():
        typer.echo(f"{kind:6} {path}")


def main() -> None:
    ensure_utf8_output()
    app()


if __name__ == "__main__":
    main()
