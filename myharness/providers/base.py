"""Provider 基类：统一的调用接口与错误契约。重试归本层，SDK 自带重试必须关闭。"""

import json
import os
import time
from abc import ABC, abstractmethod
from typing import Any, Callable

from myharness.ui import Color

# 全局注册表：provider名 → Provider类
PROVIDER_REGISTRY: dict[str, type["BaseProvider"]] = {}

# ---- 重试策略默认值 ----

# 首次之外的额外尝试次数，即最多发起 max_retries + 1 次请求。
DEFAULT_MAX_RETRIES = 2
# 指数退避基准（秒）：第 n 次重试等待 retry_base_delay * 2^(n-1)。
DEFAULT_RETRY_BASE_DELAY = 0.5
# 单次退避上限（秒），避免服务端给出夸张的 retry-after 把 CLI 挂住。
MAX_RETRY_DELAY = 8.0
# 5xx 之外仍值得重试的状态码：请求超时 / 冲突 / 过早 / 限流。
RETRYABLE_STATUS = frozenset({408, 409, 425, 429})

# ---- 请求超时（单次 HTTP 请求）----
# SDK 默认 600s，乘以 max_retries+1 就是「一次卡死」的代价（30 分钟）。
# 显式设成 120s，最坏压到 6 分钟；连接超时单独收紧到 10s。
DEFAULT_REQUEST_TIMEOUT = 120.0
DEFAULT_CONNECT_TIMEOUT = 10.0


def resolve_request_timeout(override: float | None = None) -> float:
    """决定单次请求超时；环境变量可覆盖。"""
    if override is not None:
        value = float(override)
    else:
        raw = os.getenv("REQUEST_TIMEOUT_SECONDS")
        if raw is None or not raw.strip():
            return DEFAULT_REQUEST_TIMEOUT
        try:
            value = float(raw.strip())
        except ValueError:
            raise ValueError(
                f"REQUEST_TIMEOUT_SECONDS must be a number, got {raw!r}. "
                f"Fix REQUEST_TIMEOUT_SECONDS in .env "
                f"(for example REQUEST_TIMEOUT_SECONDS={DEFAULT_REQUEST_TIMEOUT:g})."
            ) from None

    if value <= 0:
        raise ValueError(
            f"REQUEST_TIMEOUT_SECONDS must be > 0, got {value}. Fix it in .env."
        )
    return value


def build_http_timeout(request_timeout: float, timeout_cls: Callable[..., Any]) -> Any:
    """构造 SDK 超时对象：连接收紧，读写用 request_timeout。"""
    connect = min(DEFAULT_CONNECT_TIMEOUT, request_timeout)
    return timeout_cls(
        connect=connect,
        read=request_timeout,
        write=request_timeout,
        pool=connect,
    )


class ProviderError(Exception):
    """规范化后的模型调用错误。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        code: str | None = None,
        hint: str | None = None,
        retry_after: float | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        self.code = code
        self.hint = hint
        self.retry_after = retry_after
        self.attempts = attempts


def is_retryable_status(status_code: int) -> bool:
    """该 HTTP 状态码是否值得重试。"""
    return status_code >= 500 or status_code in RETRYABLE_STATUS


def hint_for_status(status_code: int | None) -> str | None:
    """按状态码给出可执行的修复建议。"""
    if status_code == 401:
        return "API Key 被拒绝（401）。检查 .env 中的密钥是否有效、是否已过期。"
    if status_code == 403:
        return (
            "账号无权调用该模型（403）。常见原因是模型未开通/未购买或额度用尽："
            "请到控制台开通该模型，或把 .env 的 MODEL_ID 换成有权限的模型。"
            "403 属于永久性拒绝，重试无用。"
        )
    if status_code == 404:
        return "模型或端点不存在（404）。检查 .env 的 MODEL_ID 与 base_url 是否拼写正确。"
    if status_code == 429:
        return "触发服务端限流（429）。已按退避重试；仍失败请降低调用频率或提升配额。"
    if status_code is not None and status_code >= 500:
        return "服务端错误。已按退避重试；持续失败请稍后再试。"
    return None


def extract_error_detail(body: Any) -> tuple[str | None, str]:
    """从错误响应体取出 (业务错误码, 描述)。"""
    node = body
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        node = body["error"]

    if isinstance(node, dict):
        raw_code = node.get("code") or node.get("type")
        code = str(raw_code) if raw_code else None
        message = node.get("message")
        if message:
            return code, str(message)
        return code, json.dumps(node, ensure_ascii=False)[:200]

    if node is None:
        return None, ""
    return None, str(node)[:200]


def parse_retry_after(exc: BaseException) -> float | None:
    """读取响应头 retry-after 中的秒数；缺失或非数字时返回 None。"""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def cached_prompt_tokens(usage: Any) -> int:
    """取命中前缀缓存的输入 token 数；取不到返回 0。"""
    for attribute in ("cache_read_input_tokens", "prompt_cache_hit_tokens", "cached_tokens"):
        value = getattr(usage, attribute, None)
        if isinstance(value, int):
            return value

    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        value = getattr(details, "cached_tokens", None)
        if isinstance(value, int):
            return value
        if isinstance(details, dict):
            value = details.get("cached_tokens")
            if isinstance(value, int):
                return value
    return 0


class BaseProvider(ABC):
    """所有模型提供商的抽象基类。"""

    # 重试参数做成类属性，子类与测试可以整体改写
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY

    @classmethod
    def register(cls, name: str):
        """类装饰器：把 provider 注册到全局表。"""
        def wrapper(provider_class):
            PROVIDER_REGISTRY[name] = provider_class
            return provider_class
        return wrapper

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system: str,
        max_tokens: int,
        on_text: Callable[[str], None] | None = None,
    ) -> Any:
        """发起一次对话请求。
        on_text 为 None 时不流式；传入时边收边调，但返回值必须与不传时完全一致。
        一旦通过 on_text 输出过内容就不能再重试（会把同样的字打第二遍）。
        """
        pass

    @abstractmethod
    def get_model_name(self) -> str:
        """返回当前使用的模型名称。"""
        pass

    # ---- 错误归一与重试（子类只需实现 _classify_error）----

    @abstractmethod
    def _classify_error(self, exc: BaseException) -> ProviderError:
        """把 SDK 异常翻译成 ProviderError。"""

    def _with_retry(self, operation: Callable[[], Any]) -> Any:
        """执行调用；可重试错误按退避重试，其余立即转成 ProviderError。"""
        attempt = 0
        while True:
            attempt += 1
            try:
                return operation()
            except Exception as exc:
                error = (
                    exc if isinstance(exc, ProviderError) else self._classify_error(exc)
                )

                if not error.retryable or attempt > self.max_retries:
                    error.attempts = attempt
                    # 保留原始异常链，日志里仍能看到 SDK 的完整信息
                    raise error from exc

                delay = self._retry_delay(error, attempt)
                print(
                    f"{Color.YELLOW}  [provider] {error.message[:100]} —— "
                    f"{delay:.1f}s 后重试（{attempt}/{self.max_retries}）{Color.RESET}"
                )
                time.sleep(delay)

    def _retry_delay(self, error: ProviderError, attempt: int) -> float:
        """退避时长：优先听服务端的 retry-after，否则 2 的幂退避。"""
        if error.retry_after is not None:
            return min(error.retry_after, MAX_RETRY_DELAY)
        return min(self.retry_base_delay * (2 ** (attempt - 1)), MAX_RETRY_DELAY)
