"""定时调度器（Cron）。"""

import json
import os
import threading
import uuid
from contextlib import contextmanager
from copy import copy
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from croniter import croniter

from myharness.runtime.background import get_manager

# 任务最近一次运行的状态。running 是「开始执行」时写入的；进程在这一步之后
# 被杀掉，状态就会停在 running —— 加载时把它改判为 interrupted。
STATUS_RUNNING = "running"
STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_INTERRUPTED = "interrupted"


@dataclass
class ScheduledTask:
    """一条定时任务。"""

    task_id: str
    name: str
    cron_expr: str
    prompt: str
    workspace: str | None = None
    enabled: bool = True
    created_at: str = ""
    last_run: str | None = None
    last_status: str | None = None
    last_error: str | None = None
    last_result: str | None = None
    last_session: str | None = None
    next_run: str | None = None
    run_id: str | None = None


def _log(message: str) -> None:
    """调度器日志。"""
    print(message, flush=True)


def _next_run_after(cron_expr: str, base: datetime) -> str:
    """计算 base 之后的下一次触发时间。"""
    try:
        return croniter(cron_expr, base).get_next(datetime).isoformat()
    except Exception as exc:
        raise ValueError(f"Invalid cron expression: {cron_expr}") from exc


@contextmanager
def _exclusive(path: Path):
    """锁定独立的固定文件，不能锁会被 os.replace 替换的 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        # 关闭描述符时释放锁。模型执行和网络请求不持有文件锁。
        yield


class Scheduler:
    """定时调度器。"""

    def __init__(
        self,
        state_file: Path,
        executor: Callable[[ScheduledTask], Any] | None = None,
    ):
        """初始化调度器。"""
        self.state_file = Path(state_file)
        self.executor = executor
        self.tasks: dict[str, ScheduledTask] = {}
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._running = False
        self._snapshot: bytes | None = None
        self._valid = False
        self.load_state()

    # ---------- 登记 / 查询 ----------

    def schedule(
        self,
        name: str,
        cron_expr: str,
        prompt: str,
        workspace: str | Path | None = None,
        enabled: bool = True,
    ) -> str:
        """添加或更新一条定时任务。"""
        name = (name or "").strip()
        if not name:
            raise ValueError("Task name must not be empty")

        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("Task prompt must not be empty")

        next_run = _next_run_after(cron_expr, datetime.now())
        workspace_str = str(Path(workspace).resolve()) if workspace else None

        with self._transaction():
            task = self._find(name)
            if task is None:
                task = ScheduledTask(
                    task_id=f"job_{uuid.uuid4().hex[:8]}",
                    name=name,
                    cron_expr=cron_expr,
                    prompt=prompt,
                    workspace=workspace_str,
                    enabled=enabled,
                    created_at=datetime.now().isoformat(),
                    next_run=next_run,
                )
                self.tasks[task.task_id] = task
            else:
                task.cron_expr = cron_expr
                task.prompt = prompt
                task.workspace = workspace_str
                task.enabled = enabled
                task.next_run = next_run
                # 重新登记等于重新开始，上一轮的错误不再代表当前配置
                task.last_error = None
                task.last_status = None
                task.run_id = None

            self._save_state()
            return task.task_id

    def cancel(self, ref: str) -> bool:
        """取消任务（接受 task_id 或 name）。"""
        with self._transaction():
            task = self.get(ref)
            if task is None:
                return False
            del self.tasks[task.task_id]
            self._save_state()
            return True

    def get(self, ref: str) -> ScheduledTask | None:
        """按 task_id 或 name 取任务，找不到返回 None。"""
        with self._lock:
            if ref in self.tasks:
                return self.tasks[ref]
            return self._find(ref)

    def list_tasks(self) -> list[ScheduledTask]:
        """列出所有调度任务（按下次触发时间排序，未启用的排在最后）。"""
        with self._lock:
            return sorted(
                self.tasks.values(),
                key=lambda t: (not t.enabled, t.next_run or "9999"),
            )

    def _find(self, name: str) -> ScheduledTask | None:
        """按名称查任务（调用方需持锁）。"""
        for task in self.tasks.values():
            if task.name == name:
                return task
        return None

    # ---------- 生命周期 ----------

    def start(self) -> None:
        """启动调度器（在独立线程中）。"""
        if self._running:
            return

        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停止调度器。"""
        if not self._running:
            return

        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._running = False

    def _run_loop(self) -> None:
        """调度循环（在独立线程中运行）。"""
        while not self._stop_event.is_set():
            try:
                self.run_pending()
            except Exception as exc:
                # 调度线程不能死：一次保存失败或一个坏任务不该让整个调度停摆
                _log(f"[scheduler] Tick failed: {type(exc).__name__}: {exc}")
            self._stop_event.wait(1.0)

    def run_pending(self, now: datetime | None = None) -> list[str]:
        """执行所有到期任务。"""
        now = now or datetime.now()

        due: list[ScheduledTask] = []
        broken = False
        with self._transaction():
            for task in self.tasks.values():
                if not task.enabled or not task.next_run:
                    continue
                raw_next_run = task.next_run
                try:
                    next_run = datetime.fromisoformat(raw_next_run)
                except ValueError:
                    # 状态文件被手改坏了：禁用而不是每轮刷错误
                    task.enabled = False
                    task.next_run = None
                    task.last_status = STATUS_ERROR
                    task.last_error = f"Invalid next_run: {raw_next_run!r}"
                    broken = True
                    continue
                if now >= next_run:
                    due.append(task)

            runnable = [copy(task) for task in due if self._advance(task, now)]

            if due or broken:
                self._save_state()

        for task in runnable:
            self._dispatch(task)

        return [task.task_id for task in runnable]

    def _advance(self, task: ScheduledTask, now: datetime) -> bool:
        """把任务推进到下一次触发（调用方需持锁）。"""
        task.run_id = uuid.uuid4().hex
        task.last_run = now.isoformat()
        task.last_status = STATUS_RUNNING
        try:
            task.next_run = _next_run_after(task.cron_expr, now)
        except ValueError as exc:
            task.enabled = False
            task.next_run = None
            task.last_status = STATUS_ERROR
            task.last_error = str(exc)
            _log(f"[scheduler] Job disabled, invalid cron: {task.name}")
            return False
        return True

    def _dispatch(self, task: ScheduledTask) -> None:
        """把任务交给后台线程池执行。"""
        executor = self.executor or _default_executor()
        try:
            manager = get_manager()
            manager.submit(
                self._run_and_record,
                executor,
                task,
                name=f"cron_{task.name}",
            )
        except Exception as exc:
            self._record(task, STATUS_ERROR, error=f"Failed to submit: {exc}")

    def _run_and_record(
        self,
        executor: Callable[[ScheduledTask], Any],
        task: ScheduledTask,
    ) -> None:
        """在后台线程里执行任务并记录结果。"""
        try:
            result = executor(task)
        except Exception as exc:
            self._record(task, STATUS_ERROR, error=f"{type(exc).__name__}: {exc}")
            return

        # 执行器可以返回 JobResult（带会话 ID 与输出），也可以直接返回字符串
        if isinstance(result, str):
            session_id, output = None, result
        else:
            session_id = getattr(result, "session_id", None)
            output = getattr(result, "output", None)

        preview = None if output is None else str(output)
        self._record(task, STATUS_OK, result=preview, session_id=session_id)

    def _record(
        self,
        task: ScheduledTask,
        status: str,
        *,
        error: str | None = None,
        result: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """写回一次运行的结果并落盘。"""
        with self._transaction():
            current = self.tasks.get(task.task_id)
            if current is None or current.run_id != task.run_id:
                return  # 已取消、改配或已进入更新的一次执行
            current.last_status = status
            current.last_error = error
            if result is not None:
                current.last_result = result[:500]
            if session_id:
                current.last_session = session_id
            name = current.name
            self._save_state()
        if status == STATUS_OK:
            _log(f"[scheduler] Job done: {name} (session={session_id or '-'})")
        else:
            _log(f"[scheduler] Job failed: {name}: {error}")

    # ---------- 持久化 ----------

    def _save_state(self) -> None:
        """原子地持久化调度状态（调用方需持锁）。"""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = {task_id: asdict(task) for task_id, task in self.tasks.items()}

        if self._snapshot and any(t.last_status == STATUS_INTERRUPTED for t in self.tasks.values()):
            previous = json.loads(self._snapshot)
            for key, row in data.items():
                if row["last_status"] == STATUS_INTERRUPTED and previous.get(key, {}).get("last_status") == STATUS_RUNNING:
                    data[key] = previous[key]
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)
        self._snapshot = self.state_file.read_bytes()
        self._valid = True

    @contextmanager
    def _transaction(self):
        with self._lock, _exclusive(self.state_file):
            self._refresh_from_disk()
            if not self._valid:
                raise RuntimeError(f"Cannot update {self.state_file}: invalid job state; restore valid JSON first")
            try:
                yield
            except Exception:
                self._valid = False
                raise

    def _refresh_from_disk(self, *, startup: bool = False) -> None:
        """写前合并最新版本，取消优先。比较内容，不依赖时间戳精度。"""
        with self._lock:
            try:
                raw = self.state_file.read_bytes()
            except FileNotFoundError:
                raw = None
            if self._valid and raw == self._snapshot and not startup:
                return
            try:
                disk = self._decode_state(raw)
            except (ValueError, TypeError, AttributeError) as exc:
                self._valid = False
                _log(f"[scheduler] Cannot read {self.state_file}: {exc}")
                return

            for key, task in disk.items():
                local = self.tasks.get(key)
                if (not startup and self._valid and local and
                        local.last_status == STATUS_RUNNING and local.run_id == task.run_id):
                    disk[key] = local
                elif startup and task.last_status == STATUS_RUNNING:
                    task.last_status = STATUS_INTERRUPTED
                    task.last_error = "Interrupted: previous process exited while running"
            self.tasks = disk
            self._snapshot = raw
            self._valid = True

    def load_state(self) -> None:
        with self._lock, _exclusive(self.state_file):
            self._refresh_from_disk(startup=True)
            if self.tasks:
                _log(f"[scheduler] Loaded {len(self.tasks)} scheduled tasks")

    def _decode_state(self, raw: bytes | None) -> dict[str, ScheduledTask]:
        data = json.loads(raw) if raw is not None else {}
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object keyed by task id")
        known = {field.name for field in fields(ScheduledTask)}
        loaded: dict[str, ScheduledTask] = {}
        skipped = 0

        for task_id, task_data in data.items():
            if not isinstance(task_data, dict) or "prompt" not in task_data:
                # 旧版本存的是 func_name（可调用对象），无法还原成提示词；
                # 明确报出来，而不是静默变成一条永远执行不了的任务
                skipped += 1
                continue
            clean = {k: v for k, v in task_data.items() if k in known}
            clean.setdefault("task_id", task_id)
            task = ScheduledTask(**clean)
            loaded[task.task_id] = task

        if skipped:
            _log(
                f"[scheduler] Skipped {skipped} task(s) without a prompt "
                f"(state format from an older version)"
            )
        return loaded


# ---- 全局单例 ----

_scheduler: Scheduler | None = None


def default_state_file() -> Path:
    """默认状态文件：``.myharness/schedules.json``。"""
    from myharness.config import SCHEDULE_STATE

    return SCHEDULE_STATE


def _default_executor() -> Callable[[ScheduledTask], Any]:
    """默认执行器：跑一轮 agent（延迟导入，避免循环依赖与凭据早绑）。"""
    from myharness.runtime.runner import execute_task

    return execute_task


def get_scheduler(state_file: Path | None = None) -> Scheduler:
    """获取全局调度器（首次调用时不传 state_file 也可用）。"""
    global _scheduler
    if _scheduler is None:
        _scheduler = Scheduler(state_file or default_state_file())
    return _scheduler


def reset_scheduler() -> None:
    """丢弃全局单例（测试与重新加载用）。"""
    global _scheduler
    _scheduler = None


def schedule_task(
    name: str,
    cron_expr: str,
    prompt: str,
    workspace: str | Path | None = None,
) -> str:
    """添加定时任务（便捷函数）。"""
    return get_scheduler().schedule(name, cron_expr, prompt, workspace=workspace)
