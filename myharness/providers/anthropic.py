"""Anthropic Claude Provider 实现。"""

import os
from typing import Any, Callable

from anthropic import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    Anthropic,
    Timeout,
)

from myharness.providers.base import (
    BaseProvider,
    ProviderError,
    build_http_timeout,
    extract_error_detail,
    hint_for_status,
    is_retryable_status,
    parse_retry_after,
    resolve_request_timeout,
)


@BaseProvider.register("anthropic")
class AnthropicProvider(BaseProvider):
    """Anthropic Claude 模型提供商。"""

    def __init__(
        self,
        model: str = "claude-3-5-sonnet-20241022",
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
    ):
        """base_url 做成参数而不是替换 client，否则会悄悄丢掉超时与重试设置。"""
        self.model = model
        self.request_timeout = resolve_request_timeout(timeout)
        self.client = Anthropic(
            api_key=api_key or os.getenv("ANTHROPIC_API_KEY"),
            base_url=base_url,
            # 超时由本层显式设定，不用 SDK 默认的 600s（见 base.py 的说明）
            timeout=build_http_timeout(self.request_timeout, Timeout),
            # 重试归属本层（契约见 base.py 第 3 条）
            max_retries=0,
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system: str,
        max_tokens: int,
        on_text: Callable[[str], None] | None = None,
    ) -> Any:
        """调用 Messages API；on_text 为 None 时不流式。"""
        if on_text is None:
            return self._with_retry(
                lambda: self.client.messages.create(
                    model=self.model,
                    system=system,
                    max_tokens=max_tokens,
                    messages=messages,
                    tools=tools,
                )
            )

        return self._with_retry(
            lambda: self._stream(on_text, messages, tools, system, max_tokens)
        )

    def _stream(
        self,
        on_text: Callable[[str], None],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system: str,
        max_tokens: int,
    ) -> Any:
        """流式取一次响应：转发文本，返回与非流式同型的 Message。"""
        emitted = False
        try:
            with self.client.messages.stream(
                model=self.model,
                system=system,
                max_tokens=max_tokens,
                messages=messages,
                tools=tools,
            ) as stream:
                for text in stream.text_stream:
                    if not text:
                        continue
                    emitted = True
                    on_text(text)
                return stream.get_final_message()
        except Exception as exc:
            if emitted:
                raise ProviderError(
                    f"流式输出中断：{type(exc).__name__}: {exc}",
                    retryable=False,
                    hint="本轮已放弃（不完整的回复不会进历史），重新提问即可。",
                ) from exc
            raise

    def get_model_name(self) -> str:
        """返回当前模型名称。"""
        return self.model

    def _classify_error(self, exc: BaseException) -> ProviderError:
        """翻译 SDK 异常。APITimeoutError 是 APIConnectionError 的子类，必须先判超时。"""
        if isinstance(exc, APITimeoutError):
            return ProviderError(
                "请求超时",
                retryable=True,
                hint="服务端未在超时时间内响应。已按退避重试；持续超时可检查网络或调小 MAX_TOKENS。",
            )

        if isinstance(exc, APIConnectionError):
            return ProviderError(
                f"无法连接模型端点 {self.client.base_url}",
                retryable=True,
                hint="检查 .env 的 ANTHROPIC_BASE_URL 与网络连通性（代理/防火墙）。",
            )

        if isinstance(exc, APIStatusError):
            code, detail = extract_error_detail(exc.body)
            label = f"HTTP {exc.status_code}"
            if code:
                label += f" {code}"
            return ProviderError(
                f"{label}: {detail}" if detail else label,
                retryable=is_retryable_status(exc.status_code),
                status_code=exc.status_code,
                code=code,
                hint=hint_for_status(exc.status_code),
                retry_after=parse_retry_after(exc),
            )

        # 认不出来的一律不可重试：可能是编程错误，不该被当成网络抖动掩盖
        return ProviderError(f"{type(exc).__name__}: {exc}", retryable=False)
