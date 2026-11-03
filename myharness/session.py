"""会话持久化：JSON 存档，支持恢复与列表。"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any


def _preview(messages: list[dict[str, Any]], limit: int = 60) -> str:
    """取首条用户消息前 60 字，用于辨认会话。"""
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        else:
            text = ""
        text = " ".join(text.split())
        if text:
            return text[:limit]
    return ""


class Session:
    """会话管理：持久化对话历史。"""

    def __init__(self, session_dir: Path, session_id: str | None = None):
        """session_dir: 存档目录；session_id 为空时新建会话。"""
        self.session_dir = session_dir
        self.session_id = session_id or self._generate_session_id()
        self.session_file = self.session_dir / f"{self.session_id}.json"
        self.messages: list[dict[str, Any]] = []
        self.metadata: dict[str, Any] = {
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
        }

    def _generate_session_id(self) -> str:
        """生成新的会话 ID（格式：session_YYYYMMDD_HHMMSS）。"""
        return f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    def add_message(self, role: str, content: Any) -> None:
        """追加一条消息并刷新时间戳。"""
        self.messages.append({"role": role, "content": content})
        self.metadata["updated_at"] = datetime.now().isoformat()

    def save(self) -> None:
        """保存会话到磁盘。"""
        # 序列化消息：将 Anthropic 对象转换为字典
        serializable_messages = []
        for msg in self.messages:
            serialized_msg = {"role": msg["role"], "content": []}

            # 处理 content（可能是字符串或对象列表）
            if isinstance(msg["content"], str):
                serialized_msg["content"] = msg["content"]
            elif isinstance(msg["content"], list):
                for item in msg["content"]:
                    # Anthropic SDK 对象需要转换
                    if hasattr(item, "model_dump"):
                        serialized_msg["content"].append(item.model_dump())
                    elif isinstance(item, dict):
                        serialized_msg["content"].append(item)
                    else:
                        # 其他类型尝试转字典
                        serialized_msg["content"].append(str(item))
            else:
                serialized_msg["content"] = msg["content"]

            serializable_messages.append(serialized_msg)

        data = {
            "session_id": self.session_id,
            "metadata": self.metadata,
            "messages": serializable_messages,
        }

        with self.session_file.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, session_dir: Path, session_id: str) -> "Session":
        """从磁盘加载会话；文件不存在时抛 FileNotFoundError。"""
        session_file = session_dir / f"{session_id}.json"
        if not session_file.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")

        with session_file.open("r", encoding="utf-8") as f:
            data = json.load(f)

        session = cls(session_dir, session_id)
        session.messages = data["messages"]
        session.metadata = data["metadata"]
        return session

    @classmethod
    def list_sessions(cls, session_dir: Path) -> list[dict[str, Any]]:
        """列出目录下的会话摘要，按更新时间倒序。"""
        sessions = []
        for file in session_dir.glob("session_*.json"):
            try:
                with file.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                messages = data.get("messages") or []
                sessions.append({
                    "id": data["session_id"],
                    "created_at": data["metadata"]["created_at"],
                    "updated_at": data["metadata"]["updated_at"],
                    "message_count": len(messages),
                    "preview": _preview(messages),
                })
            except Exception:
                continue  # 跳过损坏的会话文件

        # 按更新时间倒序排列
        sessions.sort(key=lambda s: s["updated_at"], reverse=True)
        return sessions
