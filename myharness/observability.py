"""可观测性 hook：工具日志、大输出告警、会话小结。"""

from typing import Any

from myharness.ui import Color

# 超过这个长度就告警（字符数）
LARGE_OUTPUT_THRESHOLD = 100_000


def log_hook(block: Any) -> None:
    """PreToolUse：记录每一次工具调用。"""
    values = list((block.input or {}).values())[:2]
    preview = str(values)[:60]
    print(f"{Color.YELLOW}  [tool] {block.name}({preview}){Color.RESET}")
    return None


def result_hook(block: Any, output: str) -> None:
    """PostToolUse：展示工具结果的前 200 个字符。"""
    print(f"{Color.GRAY}  [result] {str(output)[:200]}{Color.RESET}")
    return None

# todo: 目前告警只是打印出来，没有进一步处理后续进行进一步优化
def large_output_hook(block: Any, output: str) -> None:
    """PostToolUse：输出过大时告警。"""
    if len(str(output)) > LARGE_OUTPUT_THRESHOLD:
        print(
            f"{Color.YELLOW}  [hook] Large output from {block.name}: "
            f"{len(str(output))} chars{Color.RESET}"
        )
    return None


def session_summary_hook(messages: list) -> None:
    """Stop：本轮循环即将结束时输出小结。"""
    tool_count = sum(
        1
        for message in messages
        for block in (
            message.get("content")
            if isinstance(message.get("content"), list)
            else []
        )
        if isinstance(block, dict) and block.get("type") == "tool_result"
    )
    print(f"{Color.GRAY}  [hook] Stop: session used {tool_count} tool calls{Color.RESET}")
    return None
