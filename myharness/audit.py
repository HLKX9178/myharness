"""审计日志：记录每次权限决策，JSON Lines 格式。"""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal


class AuditLogger:

    def __init__(self, log_file: Path):
        """log_file: JSON Lines 日志路径。"""
        self.log_file = log_file
        self.log_file.parent.mkdir(parents=True, exist_ok=True)

    def log_decision(
        self,
        action: str,
        target: str,
        decision: Literal["allowed", "denied"],
        reason: str,
        user: str = "system",
    ) -> None:
        """记录一次策略决策。"""
        record = {
            "timestamp": datetime.now().isoformat(),
            "action": action,
            "target": target,
            "decision": decision,
            "reason": reason,
            "user": user,
        }

        # 追加到日志文件（JSON Lines 格式）
        with self.log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def query_history(self, action: str | None = None, limit: int = 100) -> list[dict]:
        """按 action 过滤，从新到旧返回最近 limit 条。"""
        if not self.log_file.exists():
            return []

        records = []
        with self.log_file.open("r", encoding="utf-8") as f:
            for line in f:
                record = json.loads(line.strip())
                if action is None or record["action"] == action:
                    records.append(record)

        # 返回最新的 limit 条
        return records[-limit:][::-1]


# 全局审计日志实例（在 config.py 中初始化）
_logger: AuditLogger | None = None


def init_audit_logger(log_file: Path) -> None:
    """初始化全局审计日志。"""
    global _logger
    _logger = AuditLogger(log_file)


def get_audit_logger() -> AuditLogger:
    """获取全局审计日志实例。"""
    if _logger is None:
        raise RuntimeError("Audit logger not initialized. Call init_audit_logger() first.")
    return _logger
