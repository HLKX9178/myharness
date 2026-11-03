"""Hook 注册表：UserPromptSubmit / PreToolUse / PostToolUse / Stop 四个扩展点。
本模块不依赖项目内其它模块。
"""

import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

HookCallback = Callable[..., Any]


@dataclass(frozen=True)
class Block:
    """UserPromptSubmit hook 的拒绝结果。reason 展示给用户，不发给模型。"""

    reason: str

HOOKS: dict[str, list[HookCallback]] = {
    "UserPromptSubmit": [],
    "PreToolUse": [],
    "PostToolUse": [],
    "Stop": [],
}


def register_hook(event: str, callback: HookCallback) -> None:
    """在某个事件上注册 hook；注册顺序即执行顺序。"""
    if event not in HOOKS:
        raise ValueError(f"Unknown hook event: {event!r}")
    HOOKS[event].append(callback)


def trigger_hooks(event: str, *args: Any, workspace: Path | None = None) -> Any:
    """依次触发 hook，返回第一个非 None 值（短路）。"""
    for callback in HOOKS[event]:
        result = _invoke_hook(callback, args, workspace)
        if result is not None:
            return result
    return None


def trigger_all_hooks(event: str, *args: Any, workspace: Path | None = None) -> None:
    """触发全部 hook，忽略返回值。"""
    for callback in HOOKS[event]:
        _invoke_hook(callback, args, workspace)


def submit_user_prompt(query: str) -> str | Block:
    """触发 UserPromptSubmit，返回最终用户消息或 Block。"""
    injected: list[str] = []
    for callback in HOOKS["UserPromptSubmit"]:
        result = callback(query)
        if isinstance(result, Block):
            return result
        if isinstance(result, str) and result.strip():
            injected.append(result.strip())
        elif result is not None and not isinstance(result, str):
            raise TypeError(
                f"UserPromptSubmit hook {getattr(callback, '__name__', callback)!r} "
                f"返回了 {type(result).__name__}，只允许 None / str / Block"
            )

    if not injected:
        return query
    context = "\n\n".join(injected)
    return f"<context>\n{context}\n</context>\n\n{query}"


def _invoke_hook(callback: HookCallback, args: tuple, workspace: Path | None) -> Any:
    """按签名决定是否传入 workspace。"""
    sig = inspect.signature(callback)
    if "workspace" in sig.parameters:
        return callback(*args, workspace=workspace)
    else:
        return callback(*args)


def registered_hooks(event: str) -> list[HookCallback]:
    """返回某事件已注册的 hook 列表（只读快照，供测试断言）。"""
    return list(HOOKS[event])


def clear_hooks() -> None:
    """清空全部 hook。仅供测试使用。"""
    for event in HOOKS:
        HOOKS[event].clear()
