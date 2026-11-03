"""TeamAgent：多 Agent 协作的 Agent 封装。"""

from pathlib import Path
from typing import Any

from myharness.hooks import Block, submit_user_prompt
from myharness.loop import agent_loop
from myharness.session import Session
from myharness.teams.taskboard import TaskBoard, TaskStatus
from myharness.teams.messaging import MessageQueue


class TeamAgent:
    """团队 Agent 封装。"""

    def __init__(
        self,
        agent_id: str,
        team_dir: Path,
        taskboard: TaskBoard,
        message_queue: MessageQueue,
    ):
        """初始化 TeamAgent。"""
        self.agent_id = agent_id
        self.team_dir = team_dir
        self.taskboard = taskboard
        self.message_queue = message_queue

        # 独立的工作目录。
        # agent_id 本身已是完整标识（AgentManager 传的是 "agent_0"），
        # 这里再拼一次 "agent_" 会得到 agent_agent_0 这种双层前缀。
        self.agent_dir = team_dir / agent_id
        self.workspace = self.agent_dir / "workspace"
        self.session_dir = self.agent_dir / "sessions"

        self._ensure_dirs()

        # 会话管理
        self.session = Session(self.session_dir)
        self.messages: list = self.session.messages

    def _ensure_dirs(self) -> None:
        """确保目录存在。"""
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.session_dir.mkdir(parents=True, exist_ok=True)

    def claim_and_execute(self) -> dict[str, Any]:
        """认领并执行一个任务。"""
        # 1. 认领任务
        task = self.taskboard.claim_task(self.agent_id)
        if not task:
            return {"success": False, "message": "No tasks available"}

        # 2. 准备上下文。记忆注入走 UserPromptSubmit，只作用于这条新消息，
        #    不会像 system prompt 那样作废前缀缓存。
        task_prompt = f"Task: {task.title}\n\n{task.description}"
        submitted = submit_user_prompt(task_prompt)
        if isinstance(submitted, Block):
            # worker 没有交互界面，输入被 hook 拒绝时只能让任务失败，
            # 不能假装什么都没发生继续执行。
            reason = f"prompt rejected by hook: {submitted.reason}"
            self.taskboard.fail_task(task.task_id, self.agent_id, reason)
            self.session.save()
            return {"success": False, "task_id": task.task_id, "error": reason}

        self.messages.clear()
        self.messages.append({"role": "user", "content": submitted})

        # 3. 在独立 workspace 执行（通过显式参数传递）
        try:
            outcome = agent_loop(self.messages, workspace=self.workspace)

            # 4. 提取结果（最后一条 assistant 消息）
            result = self._extract_last_reply(self.messages)

            # 4.5 没走完就不是成果：预算耗尽、轮次用尽、无进展、连续失败都
            # 会留下「说过几句话」的历史，只看有没有消息会把它们当成功。
            # 交给任务板记失败，理由写清楚，免得下游以为工作已交付。
            if not outcome.completed:
                reason = (
                    f"loop ended without completing ({outcome.reason}): "
                    f"{outcome.detail or 'no detail'}"
                )
                marked = self.taskboard.fail_task(task.task_id, self.agent_id, reason)
                self.session.save()
                return {
                    "success": False,
                    "task_id": task.task_id,
                    "error": reason if marked else "claim lost: task was reclaimed",
                }

            # 5. 标记任务完成。返回 False 说明认领已失效（执行超时、任务被
            #    别的 worker 接管）：副作用收不回来，但结果不能再覆盖接管者。
            completed = self.taskboard.complete_task(
                task.task_id, self.agent_id, result
            )
            self.session.save()

            if not completed:
                return {
                    "success": False,
                    "task_id": task.task_id,
                    "error": "claim lost: task was reclaimed by another worker",
                }

            return {
                "success": True,
                "task_id": task.task_id,
                "result": result,
            }

        except Exception as exc:
            # 标记任务失败
            error_msg = f"{type(exc).__name__}: {exc}"
            self.taskboard.fail_task(task.task_id, self.agent_id, error_msg)
            self.session.save()

            return {
                "success": False,
                "task_id": task.task_id,
                "error": error_msg,
            }

    @staticmethod
    def _extract_last_reply(messages: list) -> str | None:
        """取最后一条 assistant 消息的文本内容。"""
        for msg in reversed(messages):
            if msg.get("role") != "assistant":
                continue

            content = msg.get("content", [])
            if isinstance(content, str):
                return content or None

            texts = []
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        texts.append(block.get("text", ""))
                elif getattr(block, "type", None) == "text":
                    texts.append(getattr(block, "text", ""))
            return "\n".join(texts) if texts else None

        return None

    def send_message(self, to_agent: str, content: Any) -> str:
        """发送消息给其他 Agent。"""
        return self.message_queue.send(self.agent_id, to_agent, content)

    def receive_messages(self, limit: int = 10) -> list:
        """接收消息。"""
        messages = self.message_queue.receive(self.agent_id, limit)

        # 自动确认（简化版）
        for msg in messages:
            self.message_queue.ack(self.agent_id, msg.message_id)

        return messages

    def get_status(self) -> dict[str, Any]:
        """获取 Agent 状态。"""
        return {
            "agent_id": self.agent_id,
            "workspace": str(self.workspace),
            "session_messages": len(self.messages),
        }
