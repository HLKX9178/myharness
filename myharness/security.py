"""安全策略：工作区边界检查 + 危险命令拦截。"""

import re
import shlex
from pathlib import Path
from typing import Any

from myharness.audit import get_audit_logger


# 命令检查按「切段 → 分词 → 看命令名与参数形态」做，不做子串匹配：
# 子串会误伤 printf "format"、black --format、echo hi > /dev/null。
# 覆盖面是启发式的，真正的边界是 workspace 路径检查。

# 复合命令分隔符：一段命令的起点在这些符号之后
_SEGMENT_SPLITTERS = ("&&", "||", "$(", ";", "|", "&", "`", "\n")

# 包装命令：跳过后才是指令本体。
# 不跳过的话 `sudo rm -rf /` 的命令名是 "sudo"，危险命令会全部漏检。
_WRAPPERS = frozenset({
    "sudo", "doas", "command", "nohup", "nice", "time", "env", "xargs",
})

# 子 shell：`sh -c "<cmd>"` 里的那条命令要重新检查一遍。
# 只递归一层层剥开，不解析 shell 语法 —— 深度上限防止构造出的嵌套把栈打穿。
_SHELL_COMMANDS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "ash", "cmd", "powershell", "pwsh",
})
_MAX_NESTING_DEPTH = 3

# 包装命令里**带一个值**的选项：`sudo -u root <cmd>` 中的 root 不是命令名。
# 只列出常见的提权/编排选项 —— 复刻完整的 getopt 表意义不大且会随版本过期，
# 目标是把「参数被误当成命令名」这个最常见的漏检堵上。
_WRAPPER_OPTIONS_WITH_VALUE = frozenset({
    "-u", "--user", "-g", "--group", "-p", "--prompt", "-h", "--host",
    "-C", "--close-from", "-D", "--chdir", "-R", "--chroot",
    "-T", "--command-timeout", "-t", "--type", "-r", "--role",
})

# 危险命令名（**整个 token 精确匹配**，不是子串）
_DANGEROUS_COMMANDS = frozenset({
    "format",   # Windows 磁盘格式化
    "fdisk",    # 分区表
    "parted",
    "wipefs",
    "shred",    # 覆写设备/文件
})

# 按前缀匹配的命令名：mkfs / mkfs.ext4 / mkfs.xfs ...
_DANGEROUS_COMMAND_PREFIXES = ("mkfs",)

# Windows 可执行后缀：`format.com` 与 `format` 是同一件事
_EXEC_SUFFIXES = (".exe", ".com", ".bat", ".cmd")

# 允许读写的伪设备：由内核提供，重定向过去无害。
# 白名单而不是黑名单 —— 设备名是无穷的，只有这几个是安全的。
_SAFE_DEVICE_NAMES = frozenset({
    "null", "zero", "full", "random", "urandom",
    "stdin", "stdout", "stderr", "tty",
})

# rm 的根/家目录目标：递归 + 强制删除命中这些才算危险。
# 判据是「目标是根」而不是「命令里出现 /」—— 否则 `rm -rf ./build` 会被误伤。
_ROOTISH_TARGETS = frozenset({
    "/", "/*", "/.", "/..", "//", "~", "~/", "~/*", "$HOME", "${HOME}",
})

# fork bomb：字面形态，没有正当用法，所以可以直接子串匹配
_FORK_BOMB = re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:")

# 输出重定向的目标（`>` / `>>` 后面跟的路径）
_REDIRECT = re.compile(r"\d?>>?\s*([^\s;&|<>`]+)")

# 权限位是「所有人可写可执行」的字面量：777 / 0777 / 1777 ...
_MODE_ALL_WRITE = re.compile(r"[0-7]*777\Z")

# 符号权限里的全权限授予（a+rwx / ugo+rwx / +rwx）。
# 注意不含 `+x` —— 那是给脚本加执行位，日常且必需。
_SYMBOLIC_ALL_WRITE = re.compile(r"(?:[ugoa]*\+rwx|a=rwx)\Z")


def _strip_wrapping(token: str) -> str:
    """剥掉命令外层的引号、括号与命令替换包装。"""
    value = token.strip().strip("'\"")
    if value.startswith("$("):
        value = value[2:]
    return value.rstrip(")")


def _command_name(token: str) -> str:
    """提取命令名：去外壳、取 basename、去扩展名、转小写。"""
    name = _strip_wrapping(token).replace("\\", "/")
    if " " in name:
        name = name.split()[0]
    name = name.rsplit("/", 1)[-1].lower()
    for suffix in _EXEC_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _tokenize(segment: str) -> list[str]:
    """把命令切成 token（引号内的空格不切）。"""
    try:
        return shlex.split(segment, posix=False)
    except ValueError:
        return segment.split()


def _split_segments(command: str) -> list[str]:
    """按 shell 的复合命令分隔符把命令行切成若干段。"""
    parts = [command]
    for separator in _SEGMENT_SPLITTERS:
        expanded: list[str] = []
        for part in parts:
            expanded.extend(part.split(separator))
        parts = expanded
    return parts


def _is_assignment(token: str) -> bool:
    """`FOO=bar` 形态：env/nohup 自己的参数，不是命令名。"""
    return re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token) is not None


def _strip_wrappers(argv: list[str]) -> list[str]:
    """跳过 sudo/nohup/env 等包装命令，露出真正的指令。"""
    index = 0
    while index < len(argv):
        if _command_name(argv[index]) not in _WRAPPERS:
            break
        index += 1
        while index < len(argv):
            token = argv[index]
            if token in _WRAPPER_OPTIONS_WITH_VALUE:
                index += 2  # 选项 + 它的值
                continue
            # 其余参数：`-i` 这类选项、`FOO=bar` 赋值、`timeout 30` 的秒数
            if token.startswith("-") or _is_assignment(token) or token.isdigit():
                index += 1
                continue
            break
    return argv[index:]


def _nested_payload(argv: list[str]) -> str | None:
    """取出 sh -c / eval 里的那条命令。"""
    name = _command_name(argv[0])
    if name in _SHELL_COMMANDS:
        for index, token in enumerate(argv[1:], start=1):
            if token.lower() in ("-c", "/c", "-command", "/command"):
                rest = argv[index + 1:]
                return _strip_wrapping(" ".join(rest)) if rest else None
        return None
    if name == "eval":
        rest = argv[1:]
        return _strip_wrapping(" ".join(rest)) if rest else None
    return None


def _has_flag(flags: list[str], short: str, long: str) -> bool:
    """短选项（`-R`、`-rf` 这类簇）或长选项（`--recursive`）是否存在。"""
    for token in flags:
        if token.startswith("--"):
            if token[2:].split("=", 1)[0] == long:
                return True
        elif short in token[1:].lower():
            return True
    return False


def _is_block_device(path: str) -> bool:
    """路径是否指向 /dev 下的**真实**设备（而非 null/zero 这类伪设备）。"""
    normalized = _strip_wrapping(path).replace("\\", "/")
    if not normalized.startswith("/dev/"):
        return False
    return normalized.rsplit("/", 1)[-1] not in _SAFE_DEVICE_NAMES


def _check_rm(argv: list[str]) -> str | None:
    """rm：只有「递归 + 强制 + 目标是根/家目录」三项同时成立才拦。"""
    flags = [t for t in argv[1:] if t.startswith("-") and t != "-"]
    if not (_has_flag(flags, "r", "recursive") and _has_flag(flags, "f", "force")):
        return None
    for target in argv[1:]:
        if target.startswith("-"):
            continue
        if _strip_wrapping(target) in _ROOTISH_TARGETS:
            return f"rm -rf 作用于根目录或家目录 ({target})"
    return None


def _check_dd(argv: list[str]) -> str | None:
    """dd：读写目标是真实设备时拦截（dd if=/dev/zero of=/dev/sda）。"""
    for argument in argv[1:]:
        for key in ("if=", "of="):
            if argument.startswith(key) and _is_block_device(argument[len(key):]):
                return f"dd 直接读写块设备 ({argument})"
    return None


def _check_chmod(argv: list[str]) -> str | None:
    """chmod：授予所有人可写可执行时拦截。"""
    for argument in argv[1:]:
        if argument.startswith("-"):
            continue
        mode = _strip_wrapping(argument)
        if _MODE_ALL_WRITE.match(mode) or _SYMBOLIC_ALL_WRITE.match(mode):
            return f"chmod 授予全部权限 ({argument})"
    return None


def _check_redirect(command: str) -> str | None:
    """输出重定向到真实设备时拦截；`> /dev/null` 必须放行。"""
    for match in _REDIRECT.finditer(command):
        if _is_block_device(match.group(1)):
            return f"重定向写入块设备 ({match.group(1)})"
    return None


class SecurityPolicy:
    """安全策略：工作区边界 + 命令检查。"""

    def __init__(self, workspace: Path):
        """workspace: 允许访问的根目录。"""
        self.workspace = workspace.resolve()

    def check_path(self, path: str | Path) -> tuple[bool, str]:
        """路径是否在工作区内，返回 (是否允许, 原因)。"""
        try:
            target = Path(path).resolve()

            # 检查是否在 workspace 内
            if self.workspace in target.parents or target == self.workspace:
                return True, "路径在工作区内"

            return False, f"路径 {target} 在工作区 {self.workspace} 之外"

        except Exception as e:
            return False, f"路径解析失败: {e}"

    def check_command(self, command: str) -> tuple[bool, str]:
        """命令是否危险，返回 (是否允许, 原因)。"""
        return self._check_command(command, depth=0)

    def _check_command(self, command: str, depth: int) -> tuple[bool, str]:
        """check_command 的递归主体；depth 是已剥开的子 shell 层数。"""
        text = command.strip()
        if not text:
            return True, "命令通过安全检查"

        if _FORK_BOMB.search(text):
            return False, "命令包含危险操作: fork bomb"

        reason = _check_redirect(text)
        if reason:
            return False, f"命令包含危险操作: {reason}"

        for segment in _split_segments(text):
            argv = _strip_wrappers(_tokenize(segment))
            if not argv:
                continue

            name = _command_name(argv[0])
            if not name:
                continue

            if name in _DANGEROUS_COMMANDS or name.startswith(
                _DANGEROUS_COMMAND_PREFIXES
            ):
                return False, f"命令包含危险操作: {name}"

            if name == "rm":
                reason = _check_rm(argv)
            elif name == "dd":
                reason = _check_dd(argv)
            elif name == "chmod":
                reason = _check_chmod(argv)
            else:
                reason = None

            if reason:
                return False, f"命令包含危险操作: {reason}"

            # 子 shell 里的命令要当成一条新命令重新检查
            payload = _nested_payload(argv)
            if payload and depth < _MAX_NESTING_DEPTH:
                allowed, nested_reason = self._check_command(payload, depth + 1)
                if not allowed:
                    return False, nested_reason

        return True, "命令通过安全检查"


# 全局策略实例（在 config.py 中初始化）
_policy: SecurityPolicy | None = None


def init_policy(workspace: Path) -> None:
    """初始化全局安全策略。"""
    global _policy
    _policy = SecurityPolicy(workspace)


def get_policy() -> SecurityPolicy:
    """获取全局安全策略实例。"""
    if _policy is None:
        raise RuntimeError("Security policy not initialized. Call init_policy() first.")
    return _policy


# ---- Hook：权限判定与审计 ----

# 需要路径边界检查的工具
_PATH_TOOLS = {"read_file", "write_file", "edit_file"}

# 需要命令黑名单检查的工具
_COMMAND_TOOLS = {"bash"}


def permission_hook(block: Any, workspace: Path | None = None) -> str | None:
    """PreToolUse：权限判定的唯一入口，并写审计日志。"""
    # 使用显式传入的 workspace，否则回退到全局 policy
    if workspace is not None:
        policy = SecurityPolicy(workspace)
    else:
        policy = get_policy()

    name = block.name
    args = block.input or {}

    if name in _COMMAND_TOOLS:
        target = str(args.get("command", ""))
        allowed, reason = policy.check_command(target)
    elif name in _PATH_TOOLS:
        raw = str(args.get("path", ""))
        # 相对路径必须相对 workspace 解析，否则会跟着进程 CWD 漂移
        target = str(policy.workspace / raw)
        allowed, reason = policy.check_path(policy.workspace / raw)
    else:
        # 没有对应策略的工具默认放行：glob_files、技能/记忆工具，
        # 以及所有 mcp__* 外部工具。
        #
        # MCP 工具目前**没有**任何宿主侧限制。早期 MCPRegistry 为每个 MCP
        # 工具算过 allow / confirm / deny，但那份结果没有任何调用方读取，
        # dispatch 也从不检查 —— 属于「看起来有权限控制」的死代码，已删除。
        # 要收紧外部工具，就在这个分支里按 block.name 判定，别绕回注册表。
        return None

    get_audit_logger().log_decision(
        action=name,
        target=target,
        decision="allowed" if allowed else "denied",
        reason=reason,
    )

    if allowed:
        return None
    # 拒绝也走 "Error: " 前缀（契约 1：出错返回 "Error: ..."）。
    # 这不只是文案统一 —— ConsecutiveFailureGuard 靠这个前缀判定失败，
    # 用别的措辞会让「模型反复越界」完全不触发告警与中止。
    return f"Error: Permission denied: {reason}"
