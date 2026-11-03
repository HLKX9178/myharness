"""工具调度：唯一的工具执行入口。"""

from pathlib import Path
from typing import Any, Callable

from myharness.hooks import trigger_all_hooks, trigger_hooks


def execute_tool(
    block: Any,
    handlers: dict[str, Callable],
    workspace: Path | None = None,
) -> str:
    """执行单个 tool_use block，永远返回字符串。"""
    # 参数没解析出来的调用：provider 已经判定它不可执行（坏 JSON / 被 max_tokens
    # 截断），这里没有可判权限的动作，也绝不能让 `handler(**{})` 撞出一个
    # TypeError 冒充执行结果。但结果仍要流经 PostToolUse —— 守卫必须看得见
    # 「模型连续交出坏参数」，否则它会一路重试到 MAX_TURNS（200 轮）才停。
    parse_error = getattr(block, "parse_error", None)
    if parse_error:
        output = f"Error: {parse_error}"
        trigger_all_hooks("PostToolUse", block, output, workspace=workspace)
        return output

    blocked = trigger_hooks("PreToolUse", block, workspace=workspace)
    if blocked is not None:
        return str(blocked)

    handler = handlers.get(block.name)
    if not handler:
        # 未知工具同样是一条「执行结果」，必须流经 PostToolUse：
        # 直接 return 会让审计/告警收不到这次事件，而「模型调用了一个
        # 不存在的工具」恰恰是最该被看见的一类异常。
        output = f"Error: Unknown tool: {block.name}"
        trigger_all_hooks("PostToolUse", block, output, workspace=workspace)
        return output

    try:
        # 尝试传入 workspace 参数
        import inspect
        sig = inspect.signature(handler)
        if "workspace" in sig.parameters:
            output = str(handler(**(block.input or {}), workspace=workspace))
        else:
            output = str(handler(**(block.input or {})))
    except Exception as exc:
        # 工具报错只变成一条结果，绝不让程序崩掉（见 AGENTS.md 契约 4）
        output = f"Error: {type(exc).__name__}: {exc}"

    trigger_all_hooks("PostToolUse", block, output, workspace=workspace)
    return output
