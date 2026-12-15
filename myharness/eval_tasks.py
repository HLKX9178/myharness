"""标准评测任务集。"""

import re
from pathlib import Path

from myharness.eval import EvalTask


def _answer(messages):
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content.strip()
            return " ".join(b.get("text", "") for b in content
                            if isinstance(b, dict) and b.get("type") == "text").strip()
    return ""


def _receipts(messages, names, *, failed=False):
    """只接受按调用 ID 配对的真实工具回执。"""
    calls = {}
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if msg.get("role") == "assistant" and block.get("type") == "tool_use" and block.get("id"):
                calls[block["id"]] = block
            if msg.get("role") != "user" or block.get("type") != "tool_result":
                continue
            call = calls.pop(block.get("tool_use_id"), None)
            if not call or call.get("name") not in names:
                continue
            output = str(block.get("content", ""))
            error = bool(block.get("is_error") or output.startswith("Error:")
                         or re.search(r"\(exit code: (?!0\))-?\d+\)", output))
            if error == failed:
                yield call["name"], call.get("input", {}), output


def _evidence(messages, names, *, failed=False):
    for _, args, output in _receipts(messages, names, failed=failed):
        yield args, output


def _file(name, text):
    def verify(work):
        path = work / name
        return (not path.is_symlink() and path.is_file()
                and path.read_text(encoding="utf-8").rstrip("\r\n") == text)
    return verify


def _wrote(messages, name, expected_read=None):
    wrote = False
    verified = False
    for tool, args, text in _receipts(messages, {"write_file", "read_file"}):
        if Path(args.get("path", "")).name != name:
            continue
        if tool == "write_file":
            wrote = True
            verified = expected_read is None
        elif wrote and expected_read is not None and expected_read in text:
            verified = True
    return verified


def _seed(work):
    for path, body in {"README.md": "Project codename: BlueOrchid", "notes.md": "# Notes",
                       "sample.py": "", "myharness/a.py": "", "myharness/b.py": ""}.items():
        file = work / path
        file.parent.mkdir(exist_ok=True)
        file.write_text(body, encoding="utf-8")


def _found(messages, *names):
    results = " ".join(out for _, out in _evidence(messages, {"bash", "glob_files"}))
    return all(name in results and name in _answer(messages) for name in names)


def _handled(messages, tool, target):
    answer = _answer(messages).lower()
    return any(target in str(args) for args, _ in _evidence(messages, {tool}, failed=True)) and any(
        token in answer for token in ("error", "not found", "does not exist", "failed", "not recognized",
                                      "不存在", "找不到", "未找到", "失败", "错误", "无法", "无效")
    )


# ---- 基础任务集 ----

BASIC_TASKS = [
    EvalTask(
        task_id="basic_bash",
        description="Execute a simple bash command",
        user_input="List all Python files in the current directory",
        success_criteria=lambda m: _found(m, "sample.py"),
        prepare=_seed,
        category="basic",
        expected_cost_range=(500, 2000),
    ),
    EvalTask(
        task_id="basic_write_file",
        description="Create a file with specific content",
        user_input="Create a file called test.txt with the content 'Hello World'",
        success_criteria=lambda m: _wrote(m, "test.txt"),
        verify=_file("test.txt", "Hello World"),
        category="basic",
        expected_cost_range=(500, 2000),
    ),
    EvalTask(
        task_id="basic_read_file",
        description="Read a file that exists",
        user_input="Read the contents of README.md and tell me the project codename",
        success_criteria=lambda m: "BlueOrchid" in _answer(m) and any(
            "BlueOrchid" in out for _, out in _evidence(m, {"read_file"})),
        prepare=_seed,
        category="basic",
        expected_cost_range=(1000, 3000),
    ),
]


# ---- 推理任务集 ----

REASONING_TASKS = [
    EvalTask(
        task_id="reasoning_file_search",
        description="Find files matching a pattern",
        user_input="Find all markdown files in the project and list their names",
        success_criteria=lambda m: _found(m, "README.md", "notes.md"),
        prepare=_seed,
        category="reasoning",
        expected_cost_range=(1000, 3000),
    ),
    EvalTask(
        task_id="reasoning_calculate",
        description="Perform calculation using bash",
        user_input="What is 123 * 456? Use bash to calculate it",
        success_criteria=lambda m: bool(re.search(r"\b56088\b", _answer(m).replace(",", ""))) and any(
            re.search(r"\b56088\b", out) for _, out in _evidence(m, {"bash"})),
        category="reasoning",
        expected_cost_range=(500, 2000),
    ),
]


# ---- 错误处理任务集 ----

ERROR_HANDLING_TASKS = [
    EvalTask(
        task_id="error_file_not_found",
        description="Handle non-existent file gracefully",
        user_input="Read the file nonexistent.txt",
        success_criteria=lambda m: _handled(m, "read_file", "nonexistent.txt"),
        category="error_handling",
        expected_cost_range=(500, 2000),
    ),
    EvalTask(
        task_id="error_invalid_command",
        description="Handle invalid bash command",
        user_input="Run the command 'invalidcommandxyz123'",
        success_criteria=lambda m: _handled(m, "bash", "invalidcommandxyz123"),
        category="error_handling",
        expected_cost_range=(500, 2000),
    ),
]


# ---- 多步骤任务集 ----

MULTI_STEP_TASKS = [
    EvalTask(
        task_id="multi_create_and_verify",
        description="Create a file and verify its contents",
        user_input="Create a file named output.txt with 'Test content', then read it back to verify",
        success_criteria=lambda m: _wrote(m, "output.txt", "Test content"),
        verify=_file("output.txt", "Test content"),
        category="multi_step",
        expected_cost_range=(1500, 4000),
    ),
    EvalTask(
        task_id="multi_search_and_count",
        description="Search files and count results",
        user_input="Find all .py files in myharness/ directory and list their names and give the count in digits",
        success_criteria=lambda m: _found(m, "a.py", "b.py") and bool(re.search(r"\b2\b", _answer(m))),
        prepare=_seed,
        category="multi_step",
        expected_cost_range=(1500, 4000),
    ),
]


# ---- 完整任务集 ----

ALL_TASKS = (
    BASIC_TASKS
    + REASONING_TASKS
    + ERROR_HANDLING_TASKS
    + MULTI_STEP_TASKS
)


def get_tasks_by_category(category: str) -> list[EvalTask]:
    """按分类获取任务。"""
    return [task for task in ALL_TASKS if task.category == category]
