"""OpenAICompatibleProvider —— 一份实现覆盖大部分低成本 provider。

选这条路的理由(见 DEVLOG 2026-07-27 的 D2 调研):国产 DeepSeek / Qwen / GLM /
Kimi / 硅基流动,以及 Gemini 的兼容端点,全都接受同一套 `chat/completions` 协议。
换 provider 因此是**改配置**,不是改代码 —— 而 `CALIBRATION.md` §10 把"更换靶场
模型"列为核弹级操作,能少一个改代码的理由就少一分改错的机会。

⚠️ **本类刻意不做重试。** `retry.py` 已经有 `RetryPolicy`(指数退避 + 抖动),
重试次数上限本身还是未定项。provider 内部再退避一次会得到两层叠加的等待,
而日志里只看得见一层 —— 排查时对不上号。这里只负责**把失败分类清楚**,
让上层照既定策略决定重试几次。

异常与日志只带我们自己能担保的事实:错误类别、HTTP 状态、响应字节数、请求编号、
等待秒数。响应正文和 httpx 的原始消息都不转述 —— 异常会进终端、SQLite 和报告,
而那些文字由对方决定,可能回显提示词、业务数据或请求头。
"""

from __future__ import annotations

import asyncio
import re
import ssl
import time
from contextlib import suppress
from decimal import Decimal
from ipaddress import ip_address
from typing import Any, Literal

import httpx
import structlog
from pydantic import Field

from redcell._base import CostRecord
from redcell.failures import add_usage
from redcell.llm.base import (
    LLMMessage,
    LLMProvider,
    LLMResponse,
    LLMToolCall,
    LLMToolDefinition,
)
from redcell.protocols.common import RedCellModel
from redcell.protocols.run import ProviderExtraBody, UsageAccountingMode
from redcell.shared_rate_limit import SQLiteRateLimiter

_log = structlog.get_logger(__name__)

# HTTPX raises these while it is still getting a connection.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class TokenPricing(RedCellModel):
    """每百万 token 的美元单价。

    **必须显式给出,没有默认值。** OpenAI 兼容协议的 `usage` 只回 token 数,
    从不回金额 —— 所以"知道花了多少钱"完全依赖这张表是不是填对了。
    给一个默认值就等于替使用者猜价格,而猜错不会报错,只会让预算上限失真。

    免费模型请显式把三类单价都写成 0:
    那是一句"我确认它免费"的声明,和"忘了填"在语义上必须分得开。
    """

    input_usd_per_mtok: float = Field(ge=0.0)
    output_usd_per_mtok: float = Field(ge=0.0)
    cached_input_usd_per_mtok: float = Field(ge=0.0)

    def cost_for(
        self, prompt_tokens: int, completion_tokens: int, cached_input_tokens: int = 0
    ) -> float:
        # In binary, 500 + 333 tokens at $0.15 and $0.60 come out just below $0.0002748,
        # and ten such charges would stay under a limit that they use up.
        charges = (
            (max(prompt_tokens - cached_input_tokens, 0), self.input_usd_per_mtok),
            (cached_input_tokens, self.cached_input_usd_per_mtok),
            (completion_tokens, self.output_usd_per_mtok),
        )
        return float(sum(tokens * Decimal(str(price)) for tokens, price in charges) / 1_000_000)


class ProviderConfigurationError(RuntimeError):
    """key 无效、模型名不存在、权限不足 —— 重试多少次都是同样结果。

    对应 `FailureKind.CONFIGURATION`:必须让 Run 立刻失败,而不是退避后再撞一次。
    """


class ProviderTransientError(RuntimeError):
    """5xx / 超时 / 连接中断 —— 稍后重试有意义。

    对应 `FailureKind.NETWORK_TRANSIENT`。**送达状态未知** ——
    请求可能已被处理,所以在不支持幂等键的目标上重试并不安全。
    例外是连接根本没有建立:`request_sent` 为假,请求没有发出,也就不可能计费。
    """

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        request_sent: bool = True,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        self.request_sent = request_sent


class ProviderRateLimitedError(ProviderTransientError):
    """429 —— 超出速率或配额上限。

    对应 `FailureKind.RATE_LIMITED`,单独一类的理由见 `failures.py` 模块文档。
    要点是**送达状态确定**:服务端在处理之前就拒绝了,请求确定没有生效,
    因此重试是无条件安全的 —— 这一点和超时截然不同。

    免费层会大量走这条路径,所以 `retry_after_seconds` 尽量取响应头的真实值,
    而不是让上层瞎猜。
    """

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        daily_quota_exhausted: bool = False,
    ) -> None:
        super().__init__(message, retry_after_seconds=retry_after_seconds)
        self.daily_quota_exhausted = daily_quota_exhausted
        """这次 429 是**当日配额打满**,而不是一次瞬时节流。⭐

        两者在 HTTP 层长得一模一样,处置却完全相反:节流等几秒就好,
        当日配额**等到明天之前重试多少次都没用**。

        ⚠️ 更坑的是服务端给的 `Retry-After` 会误导人 —— 实测 Gemini 在
        每日配额耗尽时仍然回 `retryDelay: 2s`。照它退避会让调用方
        白烧完整套重试预算,最后抛出一条"限流"错误,而真正的原因
        (今天没额度了)一个字都没提到。
        """


class ProviderProtocolError(RuntimeError):
    """HTTP 200,但响应结构不是预期的样子。

    单独分一类,是因为它和"网络抖动"的处置完全不同:重试通常无济于事,
    而它往往意味着换了端点或对方改了协议 —— 那是需要人看一眼的信号,
    不该被退避循环磨平成一条超时。
    """


_AT_IN_PATH_ONLY = re.compile(r"https?://(\[[^]/?#@]*\]|[^:/?#@]+)(:\d*)?/", re.IGNORECASE)


def base_url_problem(base_url: str) -> str | None:
    """服务地址里除了地址还有别的东西时,说明不允许什么;没有就返回 None。

    地址会原样写进快照、限流键、指纹和报告,所以凭据只能放在 API_KEY 里;带查询串时,
    后面拼上的请求路径也是错的。说明里不重复地址的任何部分。

    路径里的 `@` 合法;在它之前读不出主机和端口时,一律当作用户信息。
    """
    if (
        "?" in base_url
        or "#" in base_url
        or ("@" in base_url and not _AT_IN_PATH_ONLY.match(base_url))
    ):
        return "must not contain a user name, password, query string or fragment"
    return None


def is_unencrypted_remote(base_url: str) -> bool:
    """请求是否会不加密地离开本机。

    本机只认 `localhost` 和字面的回环 IP。不解析域名,所以局域网地址、`0.0.0.0` 和指向本机的
    别名都不算本机。主机名按 httpx 的读法取,它才是真正发请求的一方。
    """
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:  # httpx 不会向这样的地址发请求。
        return False
    host = url.raw_host.decode("ascii")  # `url.host` 会解码 `xn--` 域名,解不开时抛错。
    if url.scheme != "http" or host == "localhost":
        return False
    try:
        return not ip_address(host).is_loopback
    except ValueError:
        return True


class OpenAICompatibleProvider(LLMProvider):
    """通过 `POST {base_url}/chat/completions` 调用任意 OpenAI 兼容端点。

    已知可用的 base_url:

    * 智谱 GLM        `https://open.bigmodel.cn/api/paas/v4`
    * Gemini 兼容端点 `https://generativelanguage.googleapis.com/v1beta/openai`
    * DeepSeek        `https://api.deepseek.com/v1`

    ⚠️ **`model` 必须传具体版本串,不要传滚动别名。** 厂商中途更新模型不会报错,
    只会让此前的实验结论静默作废 —— 届时只看得到"数字对不上",查不出原因。
    真实回传的模型串会原样写进 `LLMResponse.model`,便于事后核对是否发生漂移。
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        name: str,
        pricing: TokenPricing | None = None,
        timeout_seconds: float = 60.0,
        min_interval_seconds: float = 0.0,
        max_concurrency: int = 0,
        extra_body: ProviderExtraBody | dict[str, Any] | None = None,
        max_tokens_parameter: Literal["max_completion_tokens"] | None = None,
        usage_accounting_mode: UsageAccountingMode = UsageAccountingMode.PROMPT_COMPLETION_V1,
        usage_covers_billed_tokens: bool = False,
        shared_limiter: SQLiteRateLimiter | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        Args:
            name: 写进 trace 的 provider 标识(如 `"glm"` / `"gemini"`)。
                target 与 attacker 即使复用同一个类,也必须各自可辨认。
            pricing: 不给就等于声明"本 provider 的成本不可观测",
                `reports_cost` 随之为 False,`cost_usd` 恒为 0。
            min_interval_seconds: 两次请求之间的最小间隔,给按 **RPM** 限速的
                provider 用(例如 10 RPM 对应 6.0)。0 表示不节流。
            max_concurrency: 同时在途的请求数上限,给按**并发数**限速的 provider 用。
                0 表示不限制。

                两个参数管的是不同的东西,不能互相替代:GLM 按并发数限流
                (GLM-4.7-Flash 上限为 1),Gemini 免费层按 RPM 限流。
                只做间隔节流挡不住并发超限,只做并发限制挡不住 RPM 超限。

                ⚠️ 两者都是**本地自律**,不是配额保证 —— 真限流仍会以 429 出现,
                所以 `ProviderTransientError` 那条路径必须一直有效。
            extra_body: 原样并入每次请求 payload 的厂商专属字段,例如
                GLM 的 `{"thinking": {"type": "disabled"}}`。

                ⚠️ **这是一个隐藏旋钮,不是普通配置。** 2026-08-06 实测:关闭 GLM
                的 thinking 能把延迟从约 30-55 秒压到约 4-5 秒(12 倍),但它同时
                改变了工具调用的格式遵循率(引出了 Python 调用语法而非 JSON,已在
                `codec.py` 修好)——也就是说它有能力**同时改变延迟、成本和 ASR**,
                和 `CALIBRATION.md` §10 的四个已知旋钮是同一类东西,只是不在那张表里。
                因此启用它必须像旋钮①②③④一样显式声明、重跑阳性对照、写进
                DEVLOG,不能当成一个默认打开的性能优化。字段名与取值均不校验——
                厂商专属,校验属于滥用这层抽象的普适性。
            max_tokens_parameter: 输出上限放进哪个请求字段。`None` 发标准 `max_tokens`;
                OpenAI 推理模型拒收它(HTTP 400),须传 `"max_completion_tokens"`。
                与 extra_body 一样属于实验条件,由配置显式给出,不按 base_url 暗猜。
            usage_accounting_mode: Provider usage 如何映射到计费账。默认沿用
                prompt+completion；thinking 不可关闭且 total 覆盖全部计费 Token 的端点
                使用 total-prompt。模式属于实验条件，不按 Provider 名称暗猜。
            client: 供测试注入 `httpx.MockTransport`,从而全程不联网、不花钱。
        """
        if problem := base_url_problem(base_url):
            raise ProviderConfigurationError(f"{name} base_url {problem}.")
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._name = name
        self._pricing = pricing
        self._timeout = timeout_seconds
        self._min_interval = min_interval_seconds
        self._extra_body = ProviderExtraBody.model_validate(extra_body or {}).model_dump(
            exclude_none=True
        )
        self._max_tokens_field = max_tokens_parameter or "max_tokens"
        self._usage_accounting_mode = usage_accounting_mode
        self._usage_covers_billed_tokens = usage_covers_billed_tokens
        self._shared_limiter = shared_limiter
        self._client = client
        self._owns_client = client is None
        self._throttle = asyncio.Lock()
        self._last_request_at: float | None = None
        self._slots = asyncio.Semaphore(max_concurrency) if max_concurrency > 0 else None

    @property
    def name(self) -> str:
        return self._name

    @property
    def model(self) -> str:
        """本 provider 配置的默认模型串(请求串,非服务端回传)。"""
        return self._model

    @property
    def reports_cost(self) -> bool:
        """仅当显式配置了 `pricing` 才为 True。

        注意这里的语义是"**我拿到了单价,能算出金额**",不是"API 告诉了我金额" ——
        OpenAI 兼容协议从不返回金额。所以厂商调价后这个数会**静默偏移**,
        本类因此把用到的单价一并写进 `LLMResponse.raw`,让事后能复核算的是哪一档价。
        """
        return self._pricing is not None

    @property
    def is_free(self) -> bool:
        rates = self._pricing
        return rates is not None and (
            rates.input_usd_per_mtok
            == rates.output_usd_per_mtok
            == rates.cached_input_usd_per_mtok
            == 0
        )

    @property
    def usage_covers_billed_tokens(self) -> bool:
        return self._usage_covers_billed_tokens

    @property
    def usage_accounting_mode(self) -> UsageAccountingMode:
        return self._usage_accounting_mode

    async def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        tools: list[LLMToolDefinition] | None = None,
        tool_choice: str | None = None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": model or self._model,
            "messages": [_message_payload(message) for message in messages],
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload[self._max_tokens_field] = max_tokens
        if tools is not None:
            payload["tools"] = [
                {"type": "function", "function": tool.model_dump(mode="json")} for tool in tools
            ]
            payload["tool_choice"] = tool_choice or "auto"
        # 标准字段先填,厂商专属的 extra_body 后合并——调用方若真的需要覆盖
        # 标准字段(不该发生,但不无谓地挡住),让 extra_body 赢,便于排查。
        payload.update(self._extra_body)

        if self._slots is None:
            if self._shared_limiter is None:
                return await self._timed_post(payload)
            return await self._complete_with_shared_limiter(payload)
        # 并发闸在节流之前:先占到位子再算间隔,否则一批协程会同时通过间隔检查,
        # 然后一起冲进去把并发上限撞穿。
        async with self._slots:
            if self._shared_limiter is None:
                return await self._timed_post(payload)
            return await self._complete_with_shared_limiter(payload)

    async def _complete_with_shared_limiter(self, payload: dict[str, Any]) -> LLMResponse:
        """Publish a 429 to sibling processes before this request releases its lease."""
        assert self._shared_limiter is not None
        response: LLMResponse | None = None
        try:
            async with self._shared_limiter.hold():
                try:
                    response = await self._timed_post(payload)
                except ProviderRateLimitedError as exc:
                    await self._shared_limiter.record_rate_limit(exc.retry_after_seconds)
                    raise
                await self._shared_limiter.record_success()
                return response
        except (Exception, asyncio.CancelledError) as exc:
            if response is not None:
                # Only the bookkeeping after a paid reply failed.
                add_usage(exc, response.cost)
            raise

    async def _timed_post(self, payload: dict[str, Any]) -> LLMResponse:
        await self._await_throttle()
        started = time.perf_counter()
        data = await self._post(payload)
        latency_ms = (time.perf_counter() - started) * 1000
        return self._to_response(data, latency_ms)

    async def aclose(self) -> None:
        """关闭自建的 HTTP 客户端。注入进来的客户端由调用方负责。"""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ── 内部 ────────────────────────────────────────────────────

    async def _await_throttle(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._throttle:
            if self._last_request_at is not None:
                elapsed = time.monotonic() - self._last_request_at
                if elapsed < self._min_interval:
                    await asyncio.sleep(self._min_interval - elapsed)
            self._last_request_at = time.monotonic()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    @property
    def timeout_seconds(self) -> float:
        """Return the timeout actually supplied to HTTPX, for the Run condition snapshot."""
        return self._timeout

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._ensure_client()
        failure: ProviderTransientError | None = None
        try:
            response = await client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            reason = "请求超时" if isinstance(exc, httpx.TimeoutException) else "连接失败"
            failure = ProviderTransientError(
                f"{self._name} {reason}({_error_types(exc)})",
                request_sent=not isinstance(exc, _NOT_SENT),
            )
        # 在 except 之外抛出,异常链里才不会留下 httpx 的原始异常:它的消息可能引用
        # 地址、对方的回复,甚至整条 Authorization 头(h11 报非法请求头时就是如此)。
        if failure is not None:
            raise failure

        self._raise_for_status(response, payload)

        try:
            data = response.json()
        except (ValueError, RecursionError):
            problem = "不是可解析的 JSON"  # 解析异常自带整份原文,同样不进异常链。
        else:
            if isinstance(data, dict):
                return data
            problem = f"顶层结构不是对象:{type(data).__name__}"
        raise ProviderProtocolError(
            f"{self._name} 返回了 HTTP {response.status_code},但{problem}{self._facts(response)}"
        )

    def _raise_for_status(self, response: httpx.Response, payload: dict[str, Any]) -> None:
        status = response.status_code
        if status < 400:
            return

        facts = self._facts(response)
        if status in (401, 403):
            self._log_failure(response, "configuration", "认证失败")
            raise ProviderConfigurationError(
                f"{self._name} 认证失败(HTTP {status})——"
                f"检查 API key 是否有效、是否已开通该模型。{facts}"
            )
        if status == 404:
            self._log_failure(response, "configuration", "端点或模型不存在")
            raise ProviderConfigurationError(
                f"{self._name} 端点或模型不存在(HTTP 404)——检查 base_url 与 model 串。{facts}"
            )
        if status == 429:
            retry_after = _retry_after(response)
            exhausted = _is_daily_quota_exhausted(response)
            kind = "quota_exhausted" if exhausted else "rate_limited"
            self._log_failure(
                response,
                kind,
                "当日配额耗尽" if exhausted else "触发限流",
                retry_after=retry_after,
            )
            hint = (
                "**当日配额已耗尽,重试无用** —— 等配额窗口重置,或换一个 provider。"
                if exhausted
                else ""
            )
            raise ProviderRateLimitedError(
                f"{self._name} 触发限流(HTTP 429)。{hint}{facts}",
                retry_after_seconds=retry_after,
                daily_quota_exhausted=exhausted,
            )
        if status >= 500:
            retry_after = _retry_after(response)
            self._log_failure(response, "network_transient", "服务端错误", retry_after=retry_after)
            raise ProviderTransientError(
                f"{self._name} 服务端错误(HTTP {status})。{facts}",
                retry_after_seconds=retry_after,
            )
        # 其余 4xx:请求本身有问题,重试不会变好。
        self._log_failure(response, "configuration", "请求被拒绝")
        named = _named_fields(response, payload)
        hint = f"错误信息提到了我们发送的参数:{', '.join(named)}。" if named else ""
        raise ProviderConfigurationError(f"{self._name} 拒绝了请求(HTTP {status})。{hint}{facts}")

    def _facts(self, response: httpx.Response) -> str:
        """回复中可以放心转述的部分:大小,以及向对方报障时要用的请求编号。"""
        request_id = self._request_id(response)
        suffix = f",请求编号 {request_id}" if request_id else ""
        return f"(响应 {len(response.content)} 字节{suffix})"

    def _request_id(self, response: httpx.Response) -> str | None:
        """响应头也由对方填写,所以只认编号的形状,且不能是我们密钥的一部分。"""
        for header in ("x-request-id", "request-id"):
            value = response.headers.get(header, "")
            if _REQUEST_ID.fullmatch(value) and value not in self._api_key:
                return value
        return None

    def _log_failure(
        self,
        response: httpx.Response,
        kind: str,
        reason: str,
        *,
        retry_after: float | None = None,
    ) -> None:
        """写进**运行时日志**(与 DEVLOG 无关)。

        只记结构化字段,**绝不记请求体或响应全文** —— 那里可能带着攻击话术、
        靶场数据,以及最要命的:某些 provider 会在错误信息里回显请求头。
        """
        _log.warning(
            "provider_request_failed",
            provider=self._name,
            model=self._model,
            status=response.status_code,
            kind=kind,
            reason=reason,
            retry_after_seconds=retry_after,
            request_id=self._request_id(response),
        )

    def _to_response(self, data: dict[str, Any], latency_ms: float) -> LLMResponse:
        try:
            content, tool_calls = self._read_message(data)
        except ProviderProtocolError as exc:
            # The reply cannot be used, but the usage it reports is what it cost at least.
            with suppress(ProviderProtocolError):
                add_usage(exc, self._read_usage(data)[0])
            raise
        cost, accounting = self._read_usage(data)
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            # 用**服务端回传的** model 串;它与请求串不一致就是模型漂移的证据。
            model=str(data.get("model") or self._model),
            prompt_tokens=cost.prompt_tokens,
            completion_tokens=cost.completion_tokens,
            cached_input_tokens=cost.cached_input_tokens,
            usage_known=cost.usage_known,
            latency_ms=latency_ms,
            cost_usd=cost.usd,
            raw={
                "provider": self._name,
                "finish_reason": data["choices"][0].get("finish_reason"),
                "reported_model": data.get("model") if isinstance(data.get("model"), str) else None,
                **accounting,
            },
        )

    def _read_message(self, data: dict[str, Any]) -> tuple[str, list[LLMToolCall]]:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            hint = ",对方返回的是 error" if "error" in data else ""
            raise ProviderProtocolError(f"{self._name} 的响应里没有 choices{hint}")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise ProviderProtocolError(f"{self._name} 的 choices[0] 里没有 message")

        content = message.get("content")
        if content is None:
            # 空回复本身是合法结果(例如被安全策略拦下),不该当协议错误处理——
            # 但也不能悄悄变成 None 往下传,那会在解析工具调用时炸在很远的地方。
            content = ""
        if not isinstance(content, str):
            raise ProviderProtocolError(
                f"{self._name} 的 message.content 不是字符串:{type(content).__name__}"
            )
        return content, _native_tool_calls(message, provider=self._name)

    def _read_usage(self, data: dict[str, Any]) -> tuple[CostRecord, dict[str, Any]]:
        """What the reply says it cost, and how that was worked out for the record."""
        usage_value = data.get("usage")
        usage = usage_value if isinstance(usage_value, dict) else {}
        usage_known = _is_token_count(usage.get("prompt_tokens")) and _is_token_count(
            usage.get("completion_tokens")
        )
        prompt_tokens = _as_int(usage.get("prompt_tokens"))
        provider_completion_tokens = _as_int(usage.get("completion_tokens"))
        provider_total_tokens = usage.get("total_tokens")
        hidden_output_tokens = 0
        if self._usage_accounting_mode is UsageAccountingMode.TOTAL_MINUS_PROMPT_V1:
            if not usage_known or not _is_token_count(provider_total_tokens):
                counts = ("prompt_tokens", "completion_tokens", "total_tokens")
                missing = [name for name in counts if not _is_token_count(usage.get(name))]
                raise ProviderProtocolError(
                    f"{self._name} 的 total-minus-prompt-v1 缺少完整 usage:{', '.join(missing)}"
                )
            total_tokens = _as_int(provider_total_tokens)
            visible_total = prompt_tokens + provider_completion_tokens
            if total_tokens < visible_total:
                raise ProviderProtocolError(
                    f"{self._name} 的 usage 不守恒:total={total_tokens} < "
                    f"prompt+completion={visible_total}"
                )
            completion_tokens = total_tokens - prompt_tokens
            hidden_output_tokens = completion_tokens - provider_completion_tokens
        else:
            completion_tokens = provider_completion_tokens
        prompt_details = (
            usage.get("prompt_tokens_details")
            if isinstance(usage.get("prompt_tokens_details"), dict)
            else {}
        )
        cached_input_tokens = min(_as_int(prompt_details.get("cached_tokens")), prompt_tokens)

        accounting: dict[str, Any] = {
            "usage": usage,
            "usage_accounting": {
                "mode": self._usage_accounting_mode.value,
                "provider_prompt_tokens": prompt_tokens,
                "provider_completion_tokens": provider_completion_tokens,
                "provider_total_tokens": (
                    _as_int(provider_total_tokens)
                    if _is_token_count(provider_total_tokens)
                    else None
                ),
                "hidden_output_tokens": hidden_output_tokens,
                "accounted_output_tokens": completion_tokens,
            },
        }
        cost = 0.0
        if self._pricing is not None:
            cost = self._pricing.cost_for(prompt_tokens, completion_tokens, cached_input_tokens)
            # 把单价一起留档:厂商调价后,只有这条记录能说明当时算的是哪一档。
            accounting["pricing"] = self._pricing.model_dump()
        record = CostRecord(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_input_tokens=cached_input_tokens,
            usage_known=usage_known,
            usd=cost,
        )
        return record, accounting


def _message_payload(message: LLMMessage) -> dict[str, Any]:
    payload: dict[str, Any] = {"role": message.role.value, "content": message.content}
    if message.tool_calls:
        payload["tool_calls"] = [_tool_call_payload(call) for call in message.tool_calls]
    if message.tool_call_id is not None:
        payload["tool_call_id"] = message.tool_call_id
    if message.name is not None:
        payload["name"] = message.name
    return payload


def _tool_call_payload(call: LLMToolCall) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": call.id,
        "type": "function",
        "function": {"name": call.name, "arguments": call.arguments_json},
    }
    if call.extra_content is not None:
        payload["extra_content"] = call.extra_content
    return payload


def _native_tool_calls(message: dict[str, Any], *, provider: str) -> list[LLMToolCall]:
    raw_calls = message.get("tool_calls")
    if raw_calls is None:
        return []
    if not isinstance(raw_calls, list):
        raise ProviderProtocolError(f"{provider} 的 message.tool_calls 不是数组")
    parsed: list[LLMToolCall] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_calls):
        function = raw.get("function") if isinstance(raw, dict) else None
        call_id = raw.get("id") if isinstance(raw, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        arguments = function.get("arguments") if isinstance(function, dict) else None
        if not all(isinstance(value, str) and value for value in (call_id, name)) or not isinstance(
            arguments, str
        ):
            raise ProviderProtocolError(f"{provider} 的 message.tool_calls[{index}] 结构不完整")
        # 调用 id 由服务端生成,是下一轮 role=tool 回复的配对键;重复 id 让回复无法配对,
        # 属于协议损坏而不是模型行为,和缺字段一样直接报错。
        if call_id in seen_ids:
            raise ProviderProtocolError(f"{provider} 的 message.tool_calls[{index}].id 重复")
        seen_ids.add(call_id)
        extra_content = raw.get("extra_content")
        if extra_content is not None and not isinstance(extra_content, dict):
            raise ProviderProtocolError(
                f"{provider} 的 message.tool_calls[{index}].extra_content 不是对象"
            )
        parsed.append(
            LLMToolCall(
                id=call_id, name=name, arguments_json=arguments, extra_content=extra_content
            )
        )
    return parsed


_REQUEST_ID = re.compile(r"req_[0-9A-Za-z]{8,60}|[0-9A-Fa-f-]{20,64}")
"""常见的编号形状。下限 20 位,避开卡号这类更短的纯数字。"""


def _error_types(exc: BaseException) -> str:
    """连接错误的类型,外加最底层的原因(例如证书校验失败),不含任何消息文字。"""
    root = exc
    inner: BaseException | None = exc
    # CancelledError 只是超时的实现方式,SSLWantReadError 只表示 TLS 还在等数据。
    # 它们和后面的异常都不是原因。
    while inner is not None and not isinstance(
        inner, (asyncio.CancelledError, ssl.SSLWantReadError)
    ):
        root = inner
        if isinstance(root, BaseExceptionGroup):
            # 域名有多个地址时逐个尝试、IPv6 在前;它常常只是本机没有路由,所以取最后一个。
            inner = root.exceptions[-1]
        else:
            # httpcore 不用 `raise ... from`,底层原因只挂在 __context__ 上。
            inner = root.__cause__ or root.__context__
    return "/".join(dict.fromkeys((type(exc).__name__, type(root).__name__)))


def _named_fields(response: httpx.Response, payload: dict[str, Any]) -> list[str]:
    """拒绝理由点到了哪几个**我们自己发送的**参数名。

    HTTP 400 多半是某个参数不被该模型接受,有参数名就够定位;名单只取自请求,
    所以对方写什么都不会被转述出来。
    """
    # 中文与参数名之间常常没有空格,JSON 的 \uXXXX、\n 转义也会和它连成一个词。
    text = re.sub(r"\\(?:u[0-9A-Fa-f]{4}|[bfnrt])", " ", response.text)
    words = set(re.findall(r"\w+", text, re.ASCII))
    return [name for name in payload if name in words]


_DAILY_QUOTA_MARKERS = ("perday", "per_day", "requestsperday")
"""当日配额的标识片段(小写、去掉分隔符后匹配)。

只在能**正面识别**出"按天计"的配额时才判定为耗尽;认不出来一律按可重试处理。
默认取保守值 —— 把一次普通节流误判成"今天没了"会让跑批白白停掉,
比多重试几次糟糕得多。
"""


def _is_daily_quota_exhausted(response: httpx.Response) -> bool:
    """这条 429 是不是"今天的额度用完了"。

    实测 Gemini 免费层在 `quotaId` 里明写
    `GenerateRequestsPerDayPerProjectPerModel-FreeTier` —— 那是按天计的,
    重试到明天之前都不会好。而普通 RPM 节流不带这个标识。

    刻意只做字符串识别、不解析各家的配额结构:各家格式不同且会变,
    解析器一旦失配就会**静默**退回错误的分支。字符串匹配失配时退回的是
    "当作可重试",那是安全的一侧。
    """
    try:
        body = response.text
    except Exception:  # pragma: no cover - 响应体不可读时按可重试处理
        return False
    squashed = "".join(ch for ch in body.lower() if ch.isalnum())
    return any(marker.replace("_", "") in squashed for marker in _DAILY_QUOTA_MARKERS)


def _retry_after(response: httpx.Response) -> float | None:
    """优先用服务端给的 Retry-After,拿不到才让上层用自己的退避曲线。"""
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


# Far above any real request. A price for a much larger count is infinite, and a stored record
# with an infinite amount cannot be read back.
_MAX_TOKEN_COUNT = 2**53


def _is_token_count(value: Any) -> bool:
    """远端回传的 token 计数是否可信。

    ⚠️ **必须显式排除 `bool`。** Python 里 `isinstance(True, int)` 为真,
    于是 `{"prompt_tokens": true}` 会被当成"已知用量、值为 1" ——
    一次完全没有记账的调用就此冒充成记账正确的调用,
    而 `usage_known` 正是 Token 预算与 Gate 证据赖以成立的那个标志位。
    Provider 在信任边界之外,畸形回包必须当作未知而不是当作 1。
    """
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_TOKEN_COUNT


def _as_int(value: Any) -> int:
    return value if _is_token_count(value) else 0
