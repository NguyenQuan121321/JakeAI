"""Concurrent Orchestrator Runs Performance Scenario."""

from __future__ import annotations

import asyncio
import logging
import time

from app.core.context import TenantContext
from app.orchestrator.engine import Orchestrator
from app.orchestrator.models import RunRequest, ToolExecutionContext
from app.performance.contracts import LatencyMetrics, ScenarioResult
from app.performance.profiler import (
    PerformanceProfiler,
    calculate_throughput,
    compute_distribution,
)

logger = logging.getLogger(__name__)


async def run_concurrent_agent_scenario(
    concurrency: int = 5,
    total_runs: int = 15,
) -> ScenarioResult:
    """Execute concurrent Canonical Orchestrator run benchmark."""
    orchestrator = Orchestrator()
    semaphore = asyncio.Semaphore(concurrency)

    run_latencies: list[float] = []
    errors = 0
    success = 0
    total_steps_executed = 0

    with PerformanceProfiler() as profiler:

        async def _worker(idx: int) -> None:
            nonlocal errors, success, total_steps_executed
            tenant_id = f"tenant-perf-agent-{idx % 3}"
            exec_ctx = ToolExecutionContext(
                tenant_context=TenantContext(
                    tenant_id=tenant_id,
                    user_id=f"user-{idx}",
                    permissions=["chat:write", "agent:execute"],
                ),
                correlation_id=f"perf-{idx}",
            )
            req = RunRequest(
                prompt=f"Summarize batch #{idx} status",
                max_steps=2,
                source="agent",
                enable_rag=False,
                enable_tools=True,
                stream_tokens=False,
            )

            async with semaphore:
                t0 = time.perf_counter()
                try:
                    completed = False
                    async for event in orchestrator.run_stream(req, exec_ctx):
                        if (
                            event.event == "tool_call"
                            and event.data.get("status") == "completed"
                        ):
                            total_steps_executed += 1
                        elif event.event == "done":
                            completed = True
                    run_latencies.append((time.perf_counter() - t0) * 1000.0)
                    if completed:
                        success += 1
                    else:
                        errors += 1
                except Exception as exc:
                    logger.debug("Agent run worker error: %s", exc)
                    errors += 1

        await asyncio.gather(*[_worker(i) for i in range(total_runs)])

    dur = profiler.duration_seconds
    run_dist = compute_distribution(run_latencies)
    throughput = calculate_throughput(total_runs, dur, concurrency)
    res_metrics = profiler.get_resource_metrics()
    err_rate = round((errors / total_runs * 100.0), 2) if total_runs > 0 else 0.0

    return ScenarioResult(
        scenario_name="concurrent_agent_runs",
        concurrency=concurrency,
        total_requests=total_runs,
        success_count=success,
        error_count=errors,
        error_rate_pct=err_rate,
        latency=LatencyMetrics(overall_ms=run_dist, agent_ms=run_dist),
        throughput=throughput,
        resources=res_metrics,
        custom_metrics={
            "total_steps_executed": total_steps_executed,
            "avg_steps_per_run": round(total_steps_executed / max(1, success), 1),
        },
    )
