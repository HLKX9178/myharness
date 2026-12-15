from types import SimpleNamespace

import pytest

from myharness import eval as ev
from myharness.eval_tasks import BASIC_TASKS
from myharness.loop import LoopOutcome


def stub(*, write=True, estimated=False, reason="completed"):
    def run(messages, workspace, max_turns, on_usage):
        assert max_turns == 10
        if write:
            (workspace / "test.txt").write_text("Hello World", encoding="utf-8")
        messages.extend([
            {"role": "assistant", "content": [{"type": "tool_use", "name": "write_file",
                                               "input": {"path":"test.txt"}, "id": "x"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "success"}]},
            {"role": "assistant", "content": "Done"}
        ])
        on_usage(SimpleNamespace(input_tokens=90, output_tokens=10, cached_tokens=30, is_estimated=estimated))
        on_usage(SimpleNamespace(input_tokens=10, output_tokens=20))
        return LoopOutcome(reason, 2, 130)
    return run


def test_metrics_and_fresh_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "agent_loop", stub())
    rates = {f"{ev.PROVIDER_TYPE}/{ev.MODEL}": {"input": 1, "output": 2, "cache_read": 0.5}}
    runner = ev.EvalRunner(tmp_path, prices=rates)
    task = BASIC_TASKS[1]
    result = runner.run_task(task)
    report = runner._generate_report([result])
    assert result.success and result.total_tokens == 130
    assert report.p95_duration == result.duration_seconds
    assert report.total_cost_usd == pytest.approx(145/1_000_000)
    monkeypatch.setattr(ev, "agent_loop", stub(write=False))
    assert not runner.run_task(task).success
    monkeypatch.setattr(ev, "agent_loop", stub(reason="budget"))
    assert not runner.run_task(task).success
    monkeypatch.setattr(ev, "agent_loop", stub(estimated=True))
    assert runner._generate_report([runner.run_task(task)]).total_cost_usd is None


def test_missing_rates_and_false_tool_success(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "agent_loop", stub())
    runner = ev.EvalRunner(tmp_path)
    result = runner.run_task(BASIC_TASKS[1])
    assert runner._generate_report([result]).total_cost_usd is None
    result.final_messages[-2]["content"][0]["content"] = "Error: blocked"
    assert not BASIC_TASKS[1].success_criteria(result.final_messages)


def test_write_and_read_can_share_a_result_batch():
    from myharness.eval_tasks import MULTI_STEP_TASKS
    calls = [{"type": "tool_use", "name": tool, "id": tool, "input": {"path": "output.txt"}}
             for tool in ("write_file", "read_file")]
    results = [{"type": "tool_result", "tool_use_id": tool, "content": "Test content"}
               for tool in ("write_file", "read_file")]
    messages = [{"role": "assistant", "content": calls}, {"role": "user", "content": results}]
    assert MULTI_STEP_TASKS[0].success_criteria(messages)
    results.reverse()
    assert not MULTI_STEP_TASKS[0].success_criteria(messages)


def test_legacy_report_is_not_compared_to_new_metrics(tmp_path):
    import json
    from dataclasses import asdict
    runner = ev.EvalRunner(tmp_path)
    data = asdict(runner._generate_report([]))
    data.pop("measurement_version")
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert runner.run_suite([], baseline_path=path).baseline_delta is None
