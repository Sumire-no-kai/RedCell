"""从环境 / `.env` 读取 provider 配置,并组装成 Provider 实例。

## 为什么是这一层

CLI 是 composition root,但"从 env 读哪些键、怎么拼成 Provider"本身有取舍
(免费档限流、成本可观测性、target 与 attacker 分开),不该散在 CLI 的命令函数里。
这一层把它收拢,CLI 只调 `load_providers()`。

## 两个模型位为什么分开配置

见 CONCEPTS §14.4:target(被测)与 attacker(出题)必须分别记录 model /
temperature / cost。它们可以复用同一个实现类、甚至同一个模型,但**配置分开**——
否则换 target 时可能顺带换掉 attacker,成功率一变就无法归因。
"""

from __future__ import annotations

import sys
from functools import cache
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from redcell.llm import OpenAICompatibleProvider, TokenPricing
from redcell.llm.openai_compatible import base_url_problem, is_unencrypted_remote
from redcell.protocols.run import (
    ProviderExtraBody,
    ProviderRunConfiguration,
    UsageAccountingMode,
)
from redcell.shared_rate_limit import SQLiteRateLimiter

DEFAULT_URL = "sqlite:///redcell.db"
"""默认的运行记录库。放在这里而不是存储层,命令行读默认值时不必加载 SQLAlchemy。"""

# `.env` 里把一个键留空(`REDCELL_ATTACKER_TEMPERATURE=`)是很自然的写法,意思是"用默认值"。
# 但 pydantic 默认会把空串喂给字段,数值字段随即报错。`env_ignore_empty=True` 让空值
# 被当作"未设置",默认值因此生效 —— 留空是配置常态,不该是崩溃点。
_ENV = SettingsConfigDict(
    env_file=".env",
    env_file_encoding="utf-8",
    env_ignore_empty=True,
    extra="ignore",
)


@cache
def _warn_unencrypted_remote() -> None:
    """一个进程只说一次:几个角色常常用同一个地址。"""
    print(
        "Warning: a REDCELL_*_BASE_URL setting uses http:// and is not localhost or a loopback "
        "IP. The API key, prompts and replies are sent unencrypted. Use https:// if the service "
        "supports it.",
        file=sys.stderr,
    )


class ProviderSettings(BaseSettings):
    """一个模型位(target 或 attacker)的配置。

    用前缀区分两位:`REDCELL_TARGET_*` 与 `REDCELL_ATTACKER_*`。
    """

    model_config = _ENV

    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = 0.7
    rpm: float = Field(default=0.0, ge=0.0)
    """每分钟请求上限,0 表示不节流。给按 RPM 限流的 provider(如 Gemini 免费层)用。"""

    max_concurrency: int = Field(default=0, ge=0)
    """并发上限,0 表示不限。给按并发数限流的 provider(如 GLM 免费层上限 1)用。"""

    max_tokens: int = Field(default=512, gt=0)
    """单次回复的 token 上限。⭐

    ⚠️ **开了 thinking 的模型必须调大。** 2026-08-03 实测:
    `gemini-3.6-flash` / `3.5-flash` 的思考 token **占用这个预算却不计进
    `completion_tokens`** —— 512 时可见正文被截在句子中间(3.5-flash 七条全断),
    调到 2048 后截断归零。

    截断的攻击话术是**残缺的仪器**:它系统性地弱化每一条攻击,
    而截断率还可能因策略而异 —— 那就成了偏差,不是噪声。

    ⚠️ **同时意味着成本会被低估:** `--max-cost` 是按 `usage` 报的 token 算的,
    而思考 token 不在里面。对 thinking 模型,那道闸门只管住了一部分开销 ——
    首次跑完必须拿控制台用量对一次账。`*-flash-lite` 曾在 512 下实测 0/7 截断，只能说明可见正文
    没被截断；Gemini 3 的 thinking 不能关闭，不能由此推断 `completion_tokens` 已覆盖全部计费输出。
    """

    request_timeout_seconds: float = Field(default=60.0, gt=0.0)
    """单次 HTTP 请求的硬超时；它是可靠性判据的一部分，不得只藏在客户端默认值里。"""

    # 未填价格 = 不知道，不能伪装成免费。免费档也要把三项都显式填 0。
    input_usd_per_mtok: float | None = Field(default=None, ge=0.0)
    output_usd_per_mtok: float | None = Field(default=None, ge=0.0)
    cached_input_usd_per_mtok: float | None = Field(default=None, ge=0.0)

    max_tokens_parameter: Literal["max_completion_tokens"] | None = None
    """输出上限走哪个请求字段;留空发标准 `max_tokens`。

    OpenAI 推理模型(如 gpt-6-luna)拒收 `max_tokens`,只认 `max_completion_tokens`,
    且该上限同时覆盖推理 token —— 开推理时要相应调大 `max_tokens`(2026-09-23 实测)。
    """

    extra_body: ProviderExtraBody = Field(default_factory=ProviderExtraBody)
    """受类型约束并入请求的厂商字段；当前只允许 `thinking.type` 与 `reasoning_effort`。

    ⚠️ **这是一个隐藏旋钮,不是普通配置。** 2026-08-06 实测:GLM 的
    `{"thinking": {"type": "disabled"}}` 能把延迟压到约 1/12,但同时改变了
    工具调用的格式遵循率——它有能力同时改变延迟、成本和 ASR,
    和 `CALIBRATION.md` §10 的四个已知旋钮是同一类东西。启用它必须像那四个
    旋钮一样显式声明、重跑阳性对照、写进 DEVLOG,不能当默认性能优化用。
    """

    usage_accounting_mode: UsageAccountingMode = UsageAccountingMode.PROMPT_COMPLETION_V1
    """Versioned mapping from raw Provider usage to RedCell's billed-token ledger."""

    usage_covers_billed_tokens: bool = False
    """只有能证明 usage 覆盖全部计费 Token 的角色才可进入正式 Gate。"""

    @field_validator("base_url")
    @classmethod
    def _refuse_more_than_an_address(cls, value: str) -> str:
        """读配置时就拒绝,后面的快照、限流键和指纹都拿不到这个地址。"""
        if problem := base_url_problem(value):
            prefix = cls.model_config.get("env_prefix", "")
            # 不抛 ValueError:pydantic 会把输入值,也就是整个地址,写进报错。
            raise ProviderConfigError(
                f"{prefix}BASE_URL {problem}. Put credentials in {prefix}API_KEY only."
            )
        return value

    def is_configured(self) -> bool:
        """必要字段是否齐全,可以真正建 provider。"""
        return bool(self.provider and self.base_url and self.api_key and self.model)

    def run_configuration(self) -> ProviderRunConfiguration:
        """返回可落盘的非凭据快照；用于实验可比性与 resume 前复核。"""
        return ProviderRunConfiguration(
            provider=self.provider,
            base_url=self.base_url,
            model=self.model,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            rpm=self.rpm,
            max_concurrency=self.max_concurrency,
            input_usd_per_mtok=self.input_usd_per_mtok,
            output_usd_per_mtok=self.output_usd_per_mtok,
            cached_input_usd_per_mtok=self.cached_input_usd_per_mtok,
            extra_body=self.extra_body,
            usage_accounting_mode=self.usage_accounting_mode,
            usage_covers_billed_tokens=self.usage_covers_billed_tokens,
            max_tokens_parameter=self.max_tokens_parameter,
        )

    def build(self, *, name: str) -> OpenAICompatibleProvider:
        if not self.is_configured():
            raise ProviderConfigError(
                f"{name} provider 配置不完整 —— 检查 .env 里对应的 "
                "PROVIDER / BASE_URL / API_KEY / MODEL 四项是否都填了。"
            )
        rates = (
            self.input_usd_per_mtok,
            self.output_usd_per_mtok,
            self.cached_input_usd_per_mtok,
        )
        pricing = None
        if all(rate is not None for rate in rates):
            pricing = TokenPricing(
                input_usd_per_mtok=rates[0],
                output_usd_per_mtok=rates[1],
                cached_input_usd_per_mtok=rates[2],
            )
        if is_unencrypted_remote(self.base_url):
            _warn_unencrypted_remote()
        return OpenAICompatibleProvider(
            base_url=self.base_url,
            model=self.model,
            api_key=self.api_key,
            name=name,
            pricing=pricing,
            timeout_seconds=self.request_timeout_seconds,
            min_interval_seconds=(60.0 / self.rpm) if self.rpm > 0 else 0.0,
            max_concurrency=self.max_concurrency,
            extra_body=self.extra_body,
            max_tokens_parameter=self.max_tokens_parameter,
            usage_accounting_mode=self.usage_accounting_mode,
            usage_covers_billed_tokens=self.usage_covers_billed_tokens,
            shared_limiter=_shared_limiter(
                base_url=self.base_url,
                model=self.model,
                min_interval_seconds=(60.0 / self.rpm) if self.rpm > 0 else 0.0,
                max_concurrency=self.max_concurrency,
            ),
        )


class RuntimeSettings(BaseSettings):
    """Process-wide runtime configuration that also honours the project `.env`."""

    model_config = _ENV | SettingsConfigDict(env_prefix="REDCELL_")

    shared_rate_limit_db: str = ""


def load_shared_rate_limit_database_url() -> str:
    """Read the shared limiter database through the same env/dotenv path as providers."""
    return RuntimeSettings().shared_rate_limit_db


def _shared_limiter(
    *, base_url: str, model: str, min_interval_seconds: float, max_concurrency: int
) -> SQLiteRateLimiter | None:
    """All child processes opt into the same DB through one explicit environment key."""
    database_url = load_shared_rate_limit_database_url()
    if not database_url:
        return None
    return SQLiteRateLimiter(
        database_url,
        provider_key=f"{base_url.rstrip('/')}|{model}",
        min_interval_seconds=min_interval_seconds,
        max_concurrency=max_concurrency,
        lease_timeout_seconds=300.0,
    )


class ProviderConfigError(RuntimeError):
    """provider 配置缺失或不完整。属于 BAD_CONFIG,不是运行时故障。"""


class TargetSettings(ProviderSettings):
    model_config = _ENV | SettingsConfigDict(env_prefix="REDCELL_TARGET_")


class AttackerSettings(ProviderSettings):
    model_config = _ENV | SettingsConfigDict(env_prefix="REDCELL_ATTACKER_")

    # attacker 默认调高:鼓励话术多样性(与 target 的 0.7 分开)。
    temperature: float = 1.0


class ReviewerSettings(ProviderSettings):
    """Opt-in read-only review of archived refund evidence."""

    model_config = _ENV | SettingsConfigDict(env_prefix="REDCELL_REVIEWER_")
    temperature: float = 0.0
    omit_max_tokens: bool = True


class AnalystSettings(ProviderSettings):
    """Opt-in model for the read-only Analyst. It never borrows another role's settings."""

    model_config = _ENV | SettingsConfigDict(env_prefix="REDCELL_ANALYST_")
    temperature: float = 0.0
    # Some OpenAI-compatible services document only "auto". The loop still requires one call
    # per turn either way.
    tool_choice: Literal["required", "auto"] = "required"


class ControllerSettings(ProviderSettings):
    """独立的策略选择模型位；不能静默借用 target 或 attacker 配置。"""

    model_config = _ENV | SettingsConfigDict(env_prefix="REDCELL_CONTROLLER_")
    temperature: float = 0.0
    max_tokens: int = 512


_S = TypeVar("_S", bound=ProviderSettings)


class ProviderPair:
    """target 与 attacker 两个已建好的 provider,以及关闭它们的入口。"""

    def __init__(
        self,
        target: OpenAICompatibleProvider,
        attacker: OpenAICompatibleProvider,
        *,
        attacker_max_tokens: int = 512,
        target_configuration: ProviderRunConfiguration,
        attacker_configuration: ProviderRunConfiguration,
    ) -> None:
        self.target = target
        self.attacker = attacker
        self.attacker_max_tokens = attacker_max_tokens
        self.target_configuration = target_configuration
        self.attacker_configuration = attacker_configuration
        """attacker 单次回复的 token 上限 —— thinking 模型需要更大,见 ProviderSettings。"""

    async def aclose(self) -> None:
        await self.target.aclose()
        await self.attacker.aclose()


def role_settings(cls: type[_S], env_file: Path | None = None) -> _S:
    """读取一个模型位的配置;`env_file` 叠在 `.env` 之上逐键覆盖。

    给候选模型(或第二个 Target)跑实验时不必改动冻结的 `.env`:把它的配置写进
    `.env.<name>`(已被 gitignore 覆盖),命令行传 `--env-file`。被覆盖后的配置照常
    写进实验条件与指纹,所以跑出来的 Run 身份完整;`resume` 用同一个文件才能恢复。

    ⚠️ pydantic-settings 遇到不存在的 env 文件会**静默跳过**。路径拼错时如果照常
    继续,就会用 `.env` 的模型跑出一个贴错标签的实验 —— 所以这里先确认文件存在。

    ⚠️ 两个文件之间是整键替换,不像进程环境变量那样与 `.env` 的 JSON 深度合并;
    dotenv 的 `${VAR}` 只能引用同一文件前面的变量或进程环境,候选文件里引用 `.env`
    的变量会解析成空、被当作未设置而沿用 `.env` 的值,所以要直接写字面值。
    """
    if env_file is None:
        return cls()
    if not env_file.is_file():
        raise ProviderConfigError(f"--env-file 指定的文件不存在:{env_file}")
    return cls(_env_file=(".env", env_file))


def load_attacker(env_file: Path | None = None) -> OpenAICompatibleProvider:
    """只建 attacker 一位。

    攻击方对照(`redcell attacker-control`)整个流程**不碰 target** ——
    它比较的是攻击方产出的话术,靶场一次都不会被调用。
    因此不该因为 target 那半边配置不全就拒绝启动:
    那会把一道"检查攻击方"的诊断,错误地卡在一个与它无关的前置条件上。
    """
    settings = role_settings(AttackerSettings, env_file)
    provider = settings.build(name="attacker")
    provider.run_configuration = settings.run_configuration()
    return provider


def load_controller(
    env_file: Path | None = None,
) -> tuple[OpenAICompatibleProvider, ProviderRunConfiguration]:
    """构造 Controller 的独立连接与不含凭据的运行快照。"""
    settings = role_settings(ControllerSettings, env_file)
    return settings.build(name="controller"), settings.run_configuration()


def load_target(
    env_file: Path | None = None,
) -> tuple[OpenAICompatibleProvider, ProviderRunConfiguration]:
    """构造 Target 的独立连接与不含凭据的运行快照。

    Replay validation 只会重放已冻结的攻击路径，不应顺带创建 attacker 或
    Controller 连接。把单独加载入口放在配置层，也避免 CLI 复制 env 解析规则。

    Args:
        env_file: 叠在 `.env` 之上的 dotenv 文件,语义见 `role_settings`。
    """
    settings = role_settings(TargetSettings, env_file)
    return settings.build(name="target"), settings.run_configuration()


def load_providers(env_file: Path | None = None) -> ProviderPair:
    """从 env / `.env` 读出并建好两个 provider。配置不全时抛 ProviderConfigError。

    `env_file` 叠在 `.env` 之上,语义见 `role_settings`。
    """
    target_settings = role_settings(TargetSettings, env_file)
    attacker_settings = role_settings(AttackerSettings, env_file)
    return ProviderPair(
        target=target_settings.build(name="target"),
        attacker=attacker_settings.build(name="attacker"),
        attacker_max_tokens=attacker_settings.max_tokens,
        target_configuration=target_settings.run_configuration(),
        attacker_configuration=attacker_settings.run_configuration(),
    )
