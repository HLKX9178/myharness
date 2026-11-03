"""MCPClient：封装单个 MCP server 的工具发现与调用。"""

import re
from typing import Any


# 模型工具名只允许 [a-zA-Z0-9_-]
_DISALLOWED_CHARS = re.compile(r"[^a-zA-Z0-9_-]")


def normalize_mcp_name(name: str) -> str:
    """把非法字符换成下划线，保证工具名符合 [a-zA-Z0-9_-]；规范化后为空则报错。"""
    normalized = _DISALLOWED_CHARS.sub("_", name)
    if not normalized or not normalized.strip("_"):
        raise ValueError(f"MCP name cannot normalize to empty: {name!r}")
    return normalized


class MCPClient:
    """MCP server 的客户端：保存 tools/list 结果，提供 tools/call 入口。"""

    def __init__(self, name: str):
        """name: server 名，用于日志与错误信息。"""
        self.name = name
        self.tools: list[dict[str, Any]] = []
        self._handlers: dict[str, callable] = {}

    def register(
        self,
        tool_defs: list[dict[str, Any]],
        handlers: dict[str, callable],
    ) -> None:
        """登记该 server 的工具定义与实现。"""
        names = [tool.get("name") for tool in tool_defs]

        # 检查：所有工具必须有非空名称
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError(
                f"MCP server {self.name!r}: Every tool needs a non-empty name"
            )

        # 检查：工具名不能重复
        if len(set(names)) != len(names):
            raise ValueError(
                f"MCP server {self.name!r}: Duplicate tool names found"
            )

        # 检查：所有工具都有对应的 handler
        missing = [name for name in names if name not in handlers]
        if missing:
            raise ValueError(
                f"MCP server {self.name!r}: Missing handlers for: {', '.join(missing)}"
            )

        self.tools = list(tool_defs)
        self._handlers = dict(handlers)

    def call_tool(self, tool_name: str, args: dict[str, Any]) -> str:
        """调用工具（tools/call），永远返回字符串。"""
        handler = self._handlers.get(tool_name)
        if not handler:
            return f"MCP error: unknown tool '{tool_name}' on server {self.name!r}"

        try:
            result = handler(**args)
            return str(result)
        except Exception as exc:
            # 契约 4：错误是数据，不是异常
            return f"MCP error: {type(exc).__name__}: {exc}"
