"""上下文压缩：把单次请求的输入规模控制在预算内。"""

import json
import re
from typing import Any

# CJK 字符按 1 字符 ≈ 1 token 估算（略偏保守：宁可早一点压缩，
# 也不要让请求真的超窗）；其余字符按 3.5 字符 ≈ 1 token。
_ASCII_CHARS_PER_TOKEN = 3.5
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def estimate_tokens(text: str) -> int:
    """估算文本 token 数（CJK 按字、ASCII 按 3.5 字符）。"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return cjk + int(other / _ASCII_CHARS_PER_TOKEN) + 1


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """估算单条消息的 token 数（含 role/type 等结构开销）。"""
    return estimate_tokens(json.dumps(message, ensure_ascii=False))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """估算整段历史的 token 数。"""
    return sum(estimate_message_tokens(message) for message in messages)


def _is_user_text(message: dict[str, Any]) -> bool:
    """是否是「用户提出请求」的那条消息（不是 tool_result 回填）。"""
    return message.get("role") == "user" and isinstance(message.get("content"), str)


class ContextManager:
    """上下文管理：按条数与 token 估算压缩历史。"""

    def __init__(
        self,
        max_messages: int = 200,
        max_tokens: int | None = None,
        trigger_ratio: float = 0.8,
        target_ratio: float = 0.5,
        max_result_chars: int = 20_000,
    ):
        """max_messages 只当兜底，主判据是 token 估算。"""
        self.max_messages = max_messages
        self.max_tokens = max_tokens
        self.trigger_ratio = trigger_ratio
        self.target_ratio = target_ratio
        self.max_result_chars = max_result_chars

    # ---------- 对外接口 ----------

    def estimate(self, messages: list[dict[str, Any]]) -> int:
        """估算当前历史的 token 数。"""
        return estimate_messages_tokens(messages)

    def should_compress(self, messages: list[dict[str, Any]]) -> bool:
        """是否需要压缩：条数或 token 任一超线。"""
        if self._count_cut(messages) is not None:
            return True
        if self.max_tokens:
            return self.estimate(messages) > self.max_tokens * self.trigger_ratio
        return False

    def compress(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """压缩历史，返回新列表，不修改传入对象。"""
        if not messages or not self.should_compress(messages):
            return messages

        compressed = list(messages)

        if self.max_tokens:
            compressed = self._trim_to_tokens(compressed)

        if len(compressed) > self.max_messages:
            compressed = self._trim_to_count(compressed)

        if self.max_tokens and self.estimate(compressed) > self.max_tokens * self.trigger_ratio:
            compressed = self._truncate_results(compressed)

        return compressed

    # ---------- 内部实现 ----------

    def _trim_to_tokens(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """丢掉最早的整轮对话，直到估算值落进 target。"""
        counts = [estimate_message_tokens(message) for message in messages]
        target = int(self.max_tokens * self.target_ratio)

        # 后缀和：suffix[i] 表示 messages[i:] 的估算 token 数
        suffix = [0] * (len(messages) + 1)
        for index in range(len(messages) - 1, -1, -1):
            suffix[index] = suffix[index + 1] + counts[index]

        if suffix[0] <= target:
            return messages

        candidates = [i for i, message in enumerate(messages) if _is_user_text(message)]

        # 优先选「最早的、仍能装进预算」的那一轮用户请求：既能丢掉旧内容，
        # 又不会把当前这轮的任务描述切掉。
        start = candidates[-1] if candidates else 0
        for index in candidates:
            if suffix[index] <= target:
                start = index
                break

        if not candidates:
            # 没有可用的轮次边界（历史以 tool_result 开头）：只能逐条丢，
            # 最后靠 _truncate_results 兜底。
            while start < len(messages) - 1 and suffix[start] > target:
                start += 1

        return messages[start:]

    def _trim_to_count(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按条数保留最近的消息，切点必须落在用户请求上。"""
        cut = self._count_cut(messages)
        return messages if cut is None else messages[cut:]

    def _count_cut(self, messages: list[dict[str, Any]]) -> int | None:
        """按条数找切点：必须落在用户请求上，且切完不超限。"""
        if len(messages) <= self.max_messages:
            return None

        cut = len(messages) - self.max_messages
        for index in range(cut, len(messages)):
            if _is_user_text(messages[index]):
                return index
        return None

    def _truncate_results(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """截断超大的 tool_result —— 单条结果就吃满预算时的最后手段。"""
        budget = int(self.max_tokens * self.trigger_ratio)
        trimmed = list(messages)

        for index, message in enumerate(trimmed):
            content = message.get("content")
            if not isinstance(content, list):
                continue

            blocks = []
            changed = False
            for block in content:
                text = block.get("content") if isinstance(block, dict) else None
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and isinstance(text, str)
                    and len(text) > self.max_result_chars
                ):
                    # 复制一份再改：这条消息同时躺在调用方的历史里（会被存盘）
                    new_block = dict(block)
                    new_block["content"] = (
                        text[: self.max_result_chars]
                        + f"\n...[已截断，原 {len(text)} 字符，只保留前 "
                        f"{self.max_result_chars} 字符]"
                    )
                    blocks.append(new_block)
                    changed = True
                else:
                    blocks.append(block)

            if changed:
                new_message = dict(message)
                new_message["content"] = blocks
                trimmed[index] = new_message
                if self.estimate(trimmed) <= budget:
                    break

        return trimmed
