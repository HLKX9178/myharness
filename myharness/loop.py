"""Agent Loop：编排一轮对话，直到模型不再调用工具。横切逻辑一律在 hook 里。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from myharness.config import (
    MAX_CONTEXT_TOKENS,
    MAX_TOKENS,
    MAX_TURNS,
    TURN_TOKEN_BUDGET,
    build_system_prompt,
    get_workdir,
    provider,
)
from myharness.context import ContextManager, estimate_messages_tokens
from myharness.dispatch import execute_tool
from myharness.guards import failure_guard, progress_guard, reset_turn_state
from myharness.hooks import trigger_hooks
from myharness.providers.base import ProviderError, cached_prompt_tokens
from myharness.tools import assemble_tool_pool
from myharness.ui import Color

# 终止原因。前三个是「正常或可控地停下」，后三个是「没干完」——
# 调用方（CLI / 调度器 / 多 Agent worker）据此判断要不要重试或上报失败。
LoopReason = Literal[
    "completed",
    "max_turns",
    "budget",
    "tool_failures",
    "no_progress",
    "provider_error",
]


@dataclass(frozen=True)
class LoopOutcome:
    """一轮对话的结束方式：completed / budget / tool_failures / no_progress / provider_error / max_turns。"""

    reason: LoopReason
    turns: int
    total_tokens: int
    detail: str = ""

    @property
    def completed(self) -> bool:
        return self.reason == "completed"


# 主判据是 token 估算：一条大 tool_result 就能顶满预算。max_messages 只是很松的兜底。
context_manager = ContextManager(
    max_messages=200,
    max_tokens=MAX_CONTEXT_TOKENS,
)


def _block_to_dict(block: Any) -> dict:
    """把 provider 返回的 content block 归一成可序列化的 dict。"""
    if isinstance(block, dict):
        return block

    dump = getattr(block, "model_dump", None)
    if callable(dump):
        return dump()

    data = dict(vars(block)) if hasattr(block, "__dict__") else {}
    if "type" not in data and hasattr(block, "type"):
        # type 可能是类属性，不会出现在 vars() 里
        data["type"] = block.type
    return data


def _notify_stream(on_text, event: str) -> None:
    """把消息边界通知给流式回调（可选方法 begin_message / end_message）。"""
    if on_text is None:
        return
    handler = getattr(on_text, event, None)
    if callable(handler):
        handler()


def _report_provider_error(error: ProviderError) -> None:
    """打印失败原因与修复建议。"""
    attempts = f"（已尝试 {error.attempts} 次）" if error.attempts > 1 else ""
    print(f"{Color.RED}  [error] 模型调用失败{attempts}: {error.message}{Color.RESET}")
    if error.hint:
        print(f"{Color.RED}  [error] {error.hint}{Color.RESET}")
    print(f"{Color.GRAY}  本轮已结束，历史保留，修正后可重新提问。{Color.RESET}")


def _answer_pending_tool_uses(
    messages: list,
    content: list[dict],
    reason: str,
) -> None:
    """给未执行的 tool_use 补上配对的 tool_result，避免历史不合法。"""
    pending = [block for block in content if block.get("type") == "tool_use"]
    if not pending:
        return

    results = []
    for block in pending:
        tool_use_id = block.get("id")
        if not tool_use_id:
            # 没有 id 就配不上，补了也是非法消息；至少让原因可见
            print(
                f"{Color.RED}  [warn] tool_use 缺少 id，无法补配 tool_result{Color.RESET}"
            )
            continue
        results.append({
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": reason,
            "is_error": True,
        })

    if results:
        messages.append({"role": "user", "content": results})


def _repair_orphan_tool_uses(messages: list) -> int:
    """补齐历史里悬空的 tool_use，返回修复条数。"""
    repaired = 0
    index = 0

    while index < len(messages):
        message = messages[index]
        if message.get("role") != "assistant":
            index += 1
            continue

        content = message.get("content")
        if not isinstance(content, list):
            index += 1
            continue

        use_ids = [
            block.get("id")
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]
        if not use_ids:
            index += 1
            continue

        following = messages[index + 1] if index + 1 < len(messages) else None
        is_result_message = (
            following is not None
            and following.get("role") == "user"
            and isinstance(following.get("content"), list)
            and any(
                isinstance(block, dict) and block.get("type") == "tool_result"
                for block in following["content"]
            )
        )

        answered = set()
        if is_result_message:
            answered = {
                block.get("tool_use_id")
                for block in following["content"]
                if isinstance(block, dict) and block.get("type") == "tool_result"
            }

        missing = [use_id for use_id in use_ids if use_id and use_id not in answered]
        if not missing:
            index += 2  # 配对完整，连同结果消息一起跳过
            continue

        filler = [
            {
                "type": "tool_result",
                "tool_use_id": use_id,
                "content": "Error: 该工具调用未执行（历史中断，结果缺失）。",
                "is_error": True,
            }
            for use_id in missing
        ]

        if is_result_message:
            following["content"].extend(filler)
        else:
            messages.insert(index + 1, {"role": "user", "content": filler})

        repaired += len(missing)
        index += 2

    return repaired


def agent_loop(
    messages: list,
    workspace: Path | None = None,
    on_text: Callable[[str], None] | None = None,
    *,
    on_usage: Callable[[Any], None] | None = None,
    max_turns: int | None = None,
) -> LoopOutcome:
    """驱动一轮完整对话，返回 LoopOutcome。"""
    # 对话轮次边界：清空有状态 hook 的跨轮数据
    reset_turn_state()

    # 历史可能来自旧版本落盘的脏会话（见 _repair_orphan_tool_uses）。
    # 必须在第一次请求之前修，否则这一轮从第一步就 400。
    repaired = _repair_orphan_tool_uses(messages)
    if repaired:
        print(
            f"{Color.YELLOW}  [warn] 历史中有 {repaired} 个 tool_use 缺少结果，"
            f"已补齐为「未执行」{Color.RESET}"
        )

    # 未传入时使用全局 WORKDIR
    if workspace is None:
        workspace = get_workdir()

    total_tokens = 0
    turns = 0  # 已发起的模型请求次数（含失败的那次）

    # system prompt 必须跨请求逐字节相同，否则前缀缓存从它这里就断了；
    # workspace 要显式传入，TeamAgent 的 worker 各有自己的目录。
    system_prompt = build_system_prompt(workspace=workspace)

    limit = MAX_TURNS if max_turns is None else min(MAX_TURNS, max_turns)
    for _ in range(limit):
        turns += 1
        # 压缩上下文（如果需要）。按 token 估算而不是条数：一条大 tool_result
        # 就能把预算吃满，按条数看却只有「1 条消息」。
        if context_manager.should_compress(messages):
            before_count, before_tokens = len(messages), context_manager.estimate(messages)
            messages[:] = context_manager.compress(messages)
            after_tokens = context_manager.estimate(messages)
            print(
                f"{Color.YELLOW}  [context] 压缩历史: {before_count} -> {len(messages)} 条, "
                f"~{before_tokens} -> ~{after_tokens} tokens{Color.RESET}"
            )

        # 每轮重新组装工具池：M4 接入 MCP 后，新工具下一轮即可见
        tools, handlers = assemble_tool_pool(workspace)

        # 一条新的 assistant 消息开始：让 on_text 的实现方重打前缀、收尾换行。
        _notify_stream(on_text, "begin_message")

        try:
            response = provider.chat(
                messages=messages,
                tools=tools,
                system=system_prompt,
                max_tokens=MAX_TOKENS,
                on_text=on_text,
            )
        except ProviderError as error:
            # 只捕获 ProviderError：其它异常是代码缺陷，应当暴露。
            # 先收尾再报错 —— 流式中断时屏幕上可能还有半行绿字。
            _notify_stream(on_text, "end_message")
            _report_provider_error(error)
            return LoopOutcome(
                "provider_error", turns, total_tokens, detail=error.message
            )

        _notify_stream(on_text, "end_message")

        # 将 ContentBlock 转成字典（支持序列化）
        content_dict = [_block_to_dict(block) for block in response.content]
        messages.append({"role": "assistant", "content": content_dict})

        used = response.usage.input_tokens + response.usage.output_tokens
        total_tokens += used
        if on_usage is not None:
            on_usage(response.usage)
        # total 是本轮累计（每轮重发历史，涨得快），ctx 是这次请求的输入大小。
        # cache 是前缀是否稳定的唯一证据：它长期为 0 说明 [tools][system][messages]
        # 某一段在变，用 run_prefix_audit.py 定位。
        cached = cached_prompt_tokens(response.usage)
        hit = f"{cached * 100 // response.usage.input_tokens}%" if response.usage.input_tokens else "-"
        print(
            f"{Color.GRAY}  [tokens] turn {turns}/{limit}: +{used:,} "
            f"(total: {total_tokens:,}, ctx: {response.usage.input_tokens:,}, "
            f"cache: {cached:,} / {hit}){Color.RESET}"
        )

        if total_tokens > TURN_TOKEN_BUDGET:
            print(
                f"{Color.RED}  [warn] 达到 token 预算上限 ({TURN_TOKEN_BUDGET})，"
                f"本轮未完成{Color.RESET}"
            )
            print(
                f"{Color.GRAY}  本轮累计 {total_tokens} tokens —— 每次请求都会重发整段历史，"
                f"所以这个值按次累加；当前上下文约 "
                f"{estimate_messages_tokens(messages)} tokens。{Color.RESET}"
            )
            print(
                f"{Color.GRAY}  调大 .env 的 TURN_TOKEN_BUDGET，或把任务拆成多轮提问。"
                f"{Color.RESET}"
            )
            # 这一轮的 assistant 消息已经写进 messages，里面可能带着
            # tool_use。直接 return 会留下没有 tool_result 的悬空调用，
            # 历史不合法且会被持久化到下一轮 —— 必须先补齐再退出。
            _answer_pending_tool_uses(
                messages,
                content_dict,
                "Error: 本轮 token 预算已耗尽，该工具调用被取消，未执行。",
            )
            return LoopOutcome(
                "budget",
                turns,
                total_tokens,
                detail=f"累计 {total_tokens} tokens 超过预算 {TURN_TOKEN_BUDGET}",
            )

        tool_calls = [b for b in response.content if b.type == "tool_use"]
        if not tool_calls:
            # Stop hook：返回非 None 可强制续跑（对应教程 s04 的 Stop 语义）
            force = trigger_hooks("Stop", messages)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            return LoopOutcome("completed", turns, total_tokens)

        # 唯一的工具执行入口：PreToolUse -> handler -> PostToolUse
        # 重复调用拦截与权限判定都在 PreToolUse 上，此处不感知
        results = []
        for block in tool_calls:
            output = execute_tool(block, handlers, workspace)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })

        messages.append({"role": "user", "content": results})

        # 连续失败 / 无进展的**策略**在 guards.py；这里只执行 loop 层面的动作。
        # 先查失败：一个持续报错的工具两个条件都会满足，先报「连续失败」
        # 比「无进展」更贴近模型能理解的原因。
        if failure_guard.should_abort:
            print(
                f"{Color.RED}  [error] 连续 {failure_guard.limit} 次工具调用失败，"
                f"本轮未完成{Color.RESET}"
            )
            print(
                f"{Color.GRAY}  连续失败多半是参数或路径不对；修正后可重新提问。"
                f"{Color.RESET}"
            )
            return LoopOutcome(
                "tool_failures",
                turns,
                total_tokens,
                detail=f"连续 {failure_guard.limit} 次工具调用返回 Error",
            )

        if progress_guard.should_abort:
            print(f"{Color.RED}  [error] 无进展：{progress_guard.detail}，本轮未完成"
                  f"{Color.RESET}")
            print(
                f"{Color.GRAY}  重复同样的调用不会得到新信息：换一种方法，"
                f"或直接说明卡在哪里。{Color.RESET}"
            )
            return LoopOutcome(
                "no_progress", turns, total_tokens, detail=progress_guard.detail
            )

        for feedback in (failure_guard.take_feedback(), progress_guard.take_feedback()):
            if not feedback:
                continue
            messages.append({"role": "user", "content": feedback})
            # 这条提示是给**模型**的，但用户也得知道发生过什么：否则他只看到
            # 同一轮被重复了三次、然后突然中止。只打第一行，完整内容留给模型。
            headline = feedback.splitlines()[0]
            if headline.startswith("[harness] "):
                headline = headline[len("[harness] "):]
            print(f"{Color.YELLOW}  [guard] {headline}{Color.RESET}")

    print(
        f"{Color.RED}  [warn] 达到最大轮次上限 ({limit})，本轮未完成{Color.RESET}"
    )
    print(
        f"{Color.GRAY}  该上限是兜底：正常任务应当先被「无进展」「连续失败」或 token "
        f"预算拦住。若确实需要更多轮，调大 .env 的 MAX_TURNS，或把任务拆成几步。"
        f"{Color.RESET}"
    )
    return LoopOutcome("max_turns", turns, total_tokens, detail=f"用满 {limit} 轮")
