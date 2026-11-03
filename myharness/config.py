"""配置加载与共享运行时依赖。"""

import os
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

from myharness.providers import PROVIDER_REGISTRY
from myharness.security import init_policy
from myharness.audit import init_audit_logger
from myharness.bootstrap import install_default_hooks
from myharness.memory import MemoryStore
from myharness.skills import BUILTIN_SKILL_DIR, SkillLibrary

# 仓库根目录：<repo>/myharness/config.py -> <repo>/myharness -> <repo>
REPO_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(REPO_ROOT / ".env", override=True)
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)


class ConfigError(ValueError):
    """配置缺失或非法：启动期直接报错，不静默回退。"""


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """读取整型环境变量；未设置用默认值，非法值报错。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ConfigError(
            f"{name} 必须是整数，当前值是 {raw!r}。"
            f"请在 .env 中修正（例如 {name}={default}）。"
        ) from None
    if value < minimum:
        raise ConfigError(
            f"{name} 必须 >= {minimum}，当前值是 {value}。请在 .env 中修正。"
        )
    return value


def repair_mojibake_path(raw: str) -> Path | None:
    """还原「UTF-8 被按 GBK 解过」的路径；还原不出真实目录则返回 None。"""
    for encoding in ("gbk", "cp936", "latin-1"):
        try:
            restored = raw.encode(encoding).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        candidate = Path(restored).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    return None


def _env_dir(name: str, default: Path) -> Path:
    """读取目录型环境变量；未设置用默认值，非法值报错。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    path = Path(raw.strip()).expanduser().resolve()
    if not path.is_dir():
        repaired = repair_mojibake_path(raw.strip())
        if repaired is None:
            raise ConfigError(
                f"{name} 必须是一个已存在的目录，当前值是 {path}。"
                f"请先创建该目录，或在 .env 中修正 {name}。"
            )
        path = repaired
    return path


def _require_env(name: str, hint: str) -> str:
    """读取必填环境变量；缺失时说明该填什么、填在哪。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        raise ConfigError(
            f"{name} 未设置 —— {hint}\n"
            f"修复：在仓库根目录（即 README.md 所在目录）创建 .env 并填入该项：\n"
            f"    cp .env.example .env        # Windows: copy .env.example .env\n"
            f"若 .env 已存在，说明里面缺少或注释掉了这一行。"
        )
    return raw.strip()


# Agent 的工作目录。默认为仓库根；设置环境变量 WORKDIR 可指向别处，
# 用于让 Agent 在另一个项目里工作 —— 此时该目录同时成为权限边界。
WORKDIR = _env_dir("WORKDIR", REPO_ROOT)

# 会话数据目录
SESSION_DIR = REPO_ROOT / ".myharness" / "sessions"
SESSION_DIR.mkdir(parents=True, exist_ok=True)

# 审计日志文件
AUDIT_LOG = REPO_ROOT / ".myharness" / "audit.jsonl"

# 长期记忆目录（跨会话共享）
MEMORY_DIR = REPO_ROOT / ".myharness" / "memory"

# 定时任务：状态文件（任务登记表）与每次运行的会话留档目录
SCHEDULE_STATE = REPO_ROOT / ".myharness" / "schedules.json"
SCHEDULE_DIR = REPO_ROOT / ".myharness" / "scheduled"

# 初始化安全策略和审计日志
init_policy(WORKDIR)
init_audit_logger(AUDIT_LOG)


def get_workdir() -> Path:
    """当前工作目录（运行时读取，不要缓存成模块级变量）。"""
    return WORKDIR


@contextmanager
def use_workdir(path: Path | str):
    """临时切换工作目录，作用域结束无条件恢复。"""
    global WORKDIR
    target = Path(path).resolve()
    if not target.is_dir():
        raise ValueError(f"workspace must be an existing directory, got {target}")

    previous = WORKDIR
    WORKDIR = target
    init_policy(target)
    try:
        yield target
    finally:
        WORKDIR = previous
        init_policy(previous)

memory_store = MemoryStore(MEMORY_DIR)

# Provider 配置（必须在 install_default_hooks 之前，因为提取 hook 需要 provider）
PROVIDER_TYPE = (os.getenv("PROVIDER") or "anthropic").strip()
MODEL = _require_env(
    "MODEL_ID",
    "它是模型的名字，例如 claude-sonnet-4-6 / qwen-plus / glm-4-flash。",
)

# 单次回复的输出上限。设太小会在模型写大文件时截断工具参数，
# 表现为 "missing required positional arguments" 这类难懂的错误。
DEFAULT_MAX_TOKENS = 8000
MAX_TOKENS = _env_int("MAX_TOKENS", DEFAULT_MAX_TOKENS)

# 单次请求的输入上限：历史估算超过它的 80% 就压缩。用 32k 窗口的模型要调小，
# 否则请求会先被上游以 context length exceeded 拒绝。
MAX_CONTEXT_TOKENS = _env_int("MAX_CONTEXT_TOKENS", 100_000)

# 一轮提问的累计消耗上限（成本护栏）。每次请求都会重发整段历史，
# 所以它涨得比上下文本身快得多；用来兜住失控循环，不是日常限制。
TURN_TOKEN_BUDGET = _env_int("TURN_TOKEN_BUDGET", 1_000_000)

# 一次提问内最多发起多少次模型请求。真正的刹车在 guards.py（无进展 / 连续失败），
# 这里只是兜底，所以可以设得很大。
MAX_TURNS = _env_int("MAX_TURNS", 200)

# 从注册表获取 Provider 类并实例化
ProviderClass = PROVIDER_REGISTRY.get(PROVIDER_TYPE)
if not ProviderClass:
    available = ", ".join(PROVIDER_REGISTRY.keys())
    raise ConfigError(
        f"未知的 PROVIDER: '{PROVIDER_TYPE}'。可选值：{available}。"
        f"请在 .env 中修正 PROVIDER。"
    )

# 凭据在启动时检查：让它变成一句「缺哪个变量、去哪填」，而不是请求时的 traceback。
_REQUIRED_CREDENTIAL = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}
_credential = _REQUIRED_CREDENTIAL.get(PROVIDER_TYPE)
if _credential:
    _require_env(
        _credential,
        f"PROVIDER={PROVIDER_TYPE} 用它作为 API 凭据（第三方兼容端点见 .env.example 注释）。",
    )

# 根据 Provider 类型选择对应的配置
if PROVIDER_TYPE == "openai":
    provider = ProviderClass(
        model=MODEL,
        api_key=os.getenv("OPENAI_API_KEY"),
        base_url=os.getenv("OPENAI_BASE_URL"),  # 支持千问等兼容端点
    )
elif PROVIDER_TYPE == "anthropic":
    provider = ProviderClass(
        model=MODEL,
        api_key=os.getenv("ANTHROPIC_API_KEY"),
        # 自定义 base_url（如智谱 GLM）走构造参数。
        # 以前这里是构造完再替换 provider.client，那条支路会丢掉
        # 构造时设置的超时与 max_retries —— 换端点就等于换了一套故障表现。
        base_url=os.getenv("ANTHROPIC_BASE_URL"),
    )
else:
    provider = ProviderClass(model=MODEL)

# 装配内置 hook（权限、审计、日志、记忆检索、Stop、自动提取记忆）。
# 必须在 provider 之后，因为 extract_memories_hook 需要调用模型。
install_default_hooks(memory_store, provider)

# 技能目录启动时扫描一次，之后只读；system prompt 只含目录，不含技能全文
skill_library = SkillLibrary([BUILTIN_SKILL_DIR])

# system prompt 必须逐字节稳定，否则前缀缓存整段作废（对话越长代价越大）。
# 所以记忆召回不放这里，改由 UserPromptSubmit 注入到当前用户消息。
def build_system_prompt(workspace: Path | None = None) -> str:
    """构建 system prompt。不含任何逐请求变化的内容，保证前缀缓存稳定。"""
    target = Path(workspace) if workspace is not None else WORKDIR
    base = f"You are a coding agent at {target}. Use tools to solve tasks.Your current operating environment is Windows 11 + PowerShell"
    return "\n\n".join(filter(None, [base, skill_library.catalog()]))
