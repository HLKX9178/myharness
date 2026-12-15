"""评测框架 (M7 - 治理)。"""

import json
import time
import math
from tempfile import mkdtemp
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Literal

from myharness.loop import agent_loop
from myharness.config import MODEL, PROVIDER_TYPE


@dataclass
class EvalTask:
    """单个评测任务。"""

    task_id: str
    description: str
    user_input: str
    success_criteria: Callable[[list[dict]], bool]
    category: str = "general"
    max_turns: int = 10
    expected_cost_range: tuple[int, int] | None = None  # (min_tokens, max_tokens)
    prepare: Callable[[Path], None] | None = None
    verify: Callable[[Path], bool] | None = None


@dataclass
class EvalResult:
    """单次评测结果。"""

    task_id: str
    success: bool
    duration_seconds: float
    total_tokens: int
    num_turns: int
    final_messages: list[dict]
    error: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass
class EvalReport:
    """完整评测报告。"""

    timestamp: str
    total_tasks: int
    passed: int
    failed: int
    pass_rate: float
    avg_duration: float
    avg_tokens: int
    p50_duration: float
    p95_duration: float
    total_cost_usd: float | None
    results: list[EvalResult]
    baseline_delta: dict[str, float] | None = None
    measurement_version: int = 2


class EvalRunner:
    """评测执行器。"""

    def __init__(self, workspace: Path | None = None, *, prices: dict | None = None):
        # 价格表按 provider/model 隔离，单位为每百万 token 的美元单价。
        self.model = f"{PROVIDER_TYPE}/{MODEL}"
        self.rates = (prices or {}).get(self.model, {})
        if not isinstance(self.rates, dict) or any(
            type(rate) not in (float, int) or not math.isfinite(rate) or rate < 0
            for rate in self.rates.values()
        ):
            raise ValueError(f"Invalid rates for {self.model}: supply nonnegative USD per million tokens")
        self.workspace = workspace or Path.cwd() / ".eval"
        self.workspace.mkdir(parents=True, exist_ok=True)

    def run_task(self, task: EvalTask) -> EvalResult:
        """执行单个评测任务。"""
        print(f"\n[EVAL] Running: {task.task_id} - {task.description}")

        # 准备消息
        messages = [{"role": "user", "content": task.user_input}]

        usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        estimated = False
        requests = 0

        def record(u):
            nonlocal estimated, requests
            requests += 1
            estimated |= getattr(u, "is_estimated", False) is True
            # OpenAI prompt_tokens 已含缓存命中。Anthropic 的命中和创建另计。
            hit = getattr(u, "cached_tokens", 0) or 0
            usage["input"] += u.input_tokens - hit
            usage["output"] += u.output_tokens
            usage["cache_read"] += hit + (getattr(u, "cache_read_input_tokens", 0) or 0)
            usage["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0

        started = time.perf_counter()
        error = None
        reason = "exception"
        success = False
        work = Path(mkdtemp(dir=self.workspace, prefix="task-"))
        try:
            if task.prepare:
                task.prepare(work)
            outcome = agent_loop(messages, workspace=work, max_turns=task.max_turns, on_usage=record)
            reason = outcome.reason
            if not outcome.completed:
                error = f"{reason}: {outcome.detail}"
            elif not task.success_criteria(messages):
                error = "Expected answer or tool evidence missing"
            elif task.verify is not None and not task.verify(work):
                error = "Output file missing or incorrect"
            else:
                success = True
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"

        duration = time.perf_counter() - started
        total_tokens = sum(usage.values())
        num_turns = requests
        complete = requests > 0 and reason not in ("provider_error", "exception")
        cost = None
        if complete and not estimated and all(k in self.rates for k, v in usage.items() if v):
            cost = sum(self.rates.get(k, 0) * v for k, v in usage.items()) / 1_000_000

        result = EvalResult(
            task_id=task.task_id,
            success=success,
            duration_seconds=round(duration, 2),
            total_tokens=total_tokens,
            num_turns=num_turns,
            final_messages=messages,
            error=error,
            metadata={"model": self.model, "workspace": work.name, "stop": reason,
                      "tokens": usage, "usage_estimated": estimated, "usage_complete": complete,
                      "rates_per_million": self.rates, "estimated_cost_usd": cost},
        )

        status = "✓ PASS" if success else "✗ FAIL"
        print(f"[EVAL] {status} - {duration:.2f}s, {total_tokens} tokens, {num_turns} turns")

        return result

    def run_suite(self, tasks: list[EvalTask], baseline_path: Path | None = None) -> EvalReport:
        """运行整个评测套件。"""
        print(f"\n{'='*70}")
        print(f"Running Evaluation Suite: {len(tasks)} tasks")
        print(f"{'='*70}")

        results = []
        for task in tasks:
            result = self.run_task(task)
            results.append(result)

        # 生成报告
        report = self._generate_report(results)

        # 如果有基线，计算增量
        if baseline_path and baseline_path.exists():
            baseline = self._load_baseline(baseline_path)
            if report.measurement_version == baseline.measurement_version:
                report.baseline_delta = self._calculate_delta(report, baseline)
            else:
                print("[EVAL] Skipped incompatible baseline. Save a new report before comparing.")

        return report

    def save_report(self, report: EvalReport, output_path: Path) -> None:
        """保存评测报告。"""
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # 保存 JSON 格式
        report_dict = asdict(report)
        output_path.write_text(json.dumps(report_dict, indent=2, ensure_ascii=False), encoding="utf-8")

        print(f"\n[EVAL] Report saved to: {output_path}")

        # 打印摘要
        self._print_summary(report)

    def _generate_report(self, results: list[EvalResult]) -> EvalReport:
        """生成评测报告。"""
        import statistics
        from datetime import datetime

        passed = sum(1 for r in results if r.success)
        failed = len(results) - passed

        durations = [r.duration_seconds for r in results]
        tokens = [r.total_tokens for r in results]

        costs = [(r.metadata or {}).get("estimated_cost_usd") for r in results]
        total_cost = sum(costs) if costs and None not in costs else None

        return EvalReport(
            timestamp=datetime.now().isoformat(),
            total_tasks=len(results),
            passed=passed,
            failed=failed,
            pass_rate=round(passed / len(results) * 100, 2) if results else 0,
            avg_duration=round(statistics.mean(durations), 2) if durations else 0,
            avg_tokens=int(statistics.mean(tokens)) if tokens else 0,
            p50_duration=round(statistics.median(durations), 2) if durations else 0,
            p95_duration=sorted(durations)[math.ceil(0.95 * len(durations)) - 1] if durations else 0,
            total_cost_usd=total_cost,
            results=results,
        )

    def _load_baseline(self, path: Path) -> EvalReport:
        """加载基线报告。"""
        data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("measurement_version", 1)
        # 简化：只加载需要对比的字段
        return EvalReport(**{k: v for k, v in data.items() if k != "results"}, results=[])

    def _calculate_delta(self, current: EvalReport, baseline: EvalReport) -> dict[str, float]:
        """计算相对基线的增量。"""
        delta = {
            "pass_rate_delta": round(current.pass_rate - baseline.pass_rate, 2),
            "avg_duration_delta": round(current.avg_duration - baseline.avg_duration, 2),
            "avg_tokens_delta": current.avg_tokens - baseline.avg_tokens,
        }
        if current.total_cost_usd is not None and baseline.total_cost_usd is not None:
            delta["cost_delta_usd"] = current.total_cost_usd - baseline.total_cost_usd
        return delta

    def _print_summary(self, report: EvalReport) -> None:
        """打印报告摘要。"""
        print(f"\n{'='*70}")
        print("Evaluation Summary")
        print(f"{'='*70}")
        print(f"Total Tasks:     {report.total_tasks}")
        print(f"Passed:          {report.passed} ({report.pass_rate}%)")
        print(f"Failed:          {report.failed}")
        print(f"Avg Duration:    {report.avg_duration}s")
        print(f"Avg Tokens:      {report.avg_tokens}")
        print(f"P50 Duration:    {report.p50_duration}s")
        print(f"P95 Duration:    {report.p95_duration}s")
        cost = report.total_cost_usd
        print("Estimated USD:   " + (f"{cost:.8f}" if cost is not None else "N/A"))

        if report.baseline_delta:
            print(f"\nΔ vs Baseline:")
            for key, value in report.baseline_delta.items():
                sign = "+" if value > 0 else ""
                print(f"  {key}: {sign}{value}")

        print(f"{'='*70}\n")
