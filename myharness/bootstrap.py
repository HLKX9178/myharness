"""内置 hook 的唯一装配点；注册顺序即执行顺序。"""

from myharness.guards import failure_guard, progress_guard, repeat_call_guard
from myharness.hooks import HOOKS, register_hook
from myharness.memory import MemoryStore
from myharness.observability import (
    large_output_hook,
    log_hook,
    result_hook,
    session_summary_hook,
)
from myharness.security import permission_hook


def install_default_hooks(memory_store: MemoryStore | None = None, provider=None) -> None:
    """注册全部内置 hook（幂等，clear_hooks 后可重新装配）。"""
    # 记忆注入用户消息而不是 system prompt：前者每轮本来就是新的，不会作废前缀缓存。
    if memory_store is not None and memory_store.recall_hook not in HOOKS["UserPromptSubmit"]:
        register_hook("UserPromptSubmit", memory_store.recall_hook)

    if permission_hook not in HOOKS["PreToolUse"]:
        register_hook("PreToolUse", permission_hook)
        register_hook("PreToolUse", repeat_call_guard)
        register_hook("PreToolUse", log_hook)

        register_hook("PostToolUse", result_hook)
        register_hook("PostToolUse", failure_guard)
        # progress 必须排在 failure 之后：两者都会看每一条结果，
        # 顺序不影响判定，但排在一起便于阅读「先失败、再进展」
        register_hook("PostToolUse", progress_guard)
        register_hook("PostToolUse", large_output_hook)

        register_hook("Stop", session_summary_hook)

    # 独立于上面的检查：记忆提取必须排在 session_summary_hook 之后
    if memory_store is not None and provider is not None:
        extract_hook = memory_store.extraction_hook(provider)
        if extract_hook not in HOOKS["Stop"]:
            register_hook("Stop", extract_hook)
