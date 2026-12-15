"""多进程写回与任务重配回归。使用独立状态文件，不调用模型。"""
import json
import multiprocessing
from datetime import datetime, timedelta

import pytest

from myharness.runtime.scheduler import Scheduler, STATUS_OK


def _pending(path):
    scheduler = Scheduler(path, executor=lambda task: "ok")
    job = scheduler.schedule("A", "* * * * *", "original")
    pending = []
    scheduler._dispatch = pending.append
    scheduler.run_pending(datetime.now() + timedelta(minutes=2))
    assert pending[0].task_id == job
    return scheduler, pending[0]


def test_other_session_add_is_not_lost_on_completion(tmp_path):
    path = tmp_path / "jobs.json"
    daemon, run = _pending(path)
    second = Scheduler(path).schedule("B", "* * * * *", "added")
    daemon._record(run, STATUS_OK, result="done")
    assert set(json.loads(path.read_text())) == {run.task_id, second}
    assert Scheduler(path).get("A").last_result == "done"


@pytest.mark.parametrize("cancel", [True, False])
def test_late_record_cannot_restore_cancelled_or_overwrite_reconfigured(tmp_path, cancel):
    path = tmp_path / "jobs.json"
    daemon, run = _pending(path)
    cli = Scheduler(path)
    if cancel:
        cli.cancel("A")
    else:
        cli.schedule("A", "0 10 * * *", "new")
    daemon._record(run, STATUS_OK, result="old")
    task = Scheduler(path).get("A")
    if cancel:
        assert task is None
    else:
        assert task.prompt == "new" and task.last_result is None


def _register(path, name, gate):
    cli = Scheduler(path)
    gate.wait(timeout=20)
    cli.schedule(name, "* * * * *", "fixture")


def test_simultaneous_processes_keep_all_jobs(tmp_path):
    path = tmp_path / "jobs.json"
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(3)
    procs = [ctx.Process(target=_register, args=(path, name, gate)) for name in "ABC"]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
        assert proc.exitcode == 0
    assert {t.name for t in Scheduler(path).list_tasks()} == set("ABC")


def test_corrupt_file_not_replaced(tmp_path):
    path = tmp_path / "jobs.json"
    path.write_text("{")
    with pytest.raises(RuntimeError, match="invalid job state"):
        Scheduler(path).schedule("X", "* * * * *", "fixture")
    assert path.read_text() == "{"
