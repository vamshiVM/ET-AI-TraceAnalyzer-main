"""Timing and count metrics for pipeline stages.

StageRecorder times each stage, logs it, and hands it to observability.py for OTLP
export (a no-op unless observability is on); the recorded stages end up in the run
artifact. latency_summary
turns a list of durations into percentiles, and ModelCallMetrics counts agent
calls and their latency.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import logging
from math import ceil
from threading import Lock
import time
from typing import Any

class StageRecorder:
    """Collect and log consistently shaped stage metrics."""

    def __init__(
        self,
        scope: str,
        logger: logging.Logger | None = None,
        context: dict[str, Any] | None = None,
        *,
        root_span: bool = False,
    ) -> None:
        self.scope = scope
        self.logger = logger
        self.context = context or {}
        self.stages: dict[str, dict[str, Any]] = {}
        self._root = None
        if root_span:
            from src.data.observability import start_root_span

            self._root = start_root_span(f"triage.{scope}", self.context)

    @property
    def trace_id(self) -> str | None:
        return self._root.trace_id if self._root else None

    def finish(self, name: str, started: float, **values: Any) -> dict[str, Any]:
        elapsed_s = max(0.0, time.perf_counter() - started)
        metric = {"elapsed_s": elapsed_s, "status": "completed", **values}
        output_count = metric.get("output_count")
        if isinstance(output_count, (int, float)) and not isinstance(
            output_count, bool
        ):
            metric["throughput_per_s"] = (
                output_count / elapsed_s if elapsed_s else 0.0
            )
            metric["throughput_per_min"] = metric["throughput_per_s"] * 60
        self.stages[name] = metric
        from src.data.observability import record_stage

        record_stage(self.scope, name, metric)
        if self.logger:
            self.logger.info(
                "pipeline_stage_completed",
                extra={
                    "metric_scope": self.scope,
                    "stage": name,
                    **self.context,
                    **metric,
                },
            )
        if (name == "total" or metric.get("status") == "failed") and self._root:
            from src.data.observability import finish_root_span

            finish_root_span(self._root, status=str(metric.get("status", "completed")))
            self._root = None
        return metric

    @contextmanager
    def observe(self, name: str, **values: Any) -> Iterator[dict[str, Any]]:
        """Measure a stage, including failed attempts, without hiding exceptions."""

        from src.data.observability import stage_span

        started = time.perf_counter()
        with stage_span(self.scope, name):
            try:
                yield values
            except Exception as error:
                values["status"] = "failed"
                values["error_type"] = type(error).__name__
                raise
            finally:
                self.finish(name, started, **values)


def latency_summary(
    durations_s: Sequence[float],
    *,
    wall_elapsed_s: float | None = None,
) -> dict[str, float | int]:
    """Summarize durations with nearest-rank percentiles."""

    values = sorted(max(0.0, value) for value in durations_s)
    if not values:
        return {
            "count": 0,
            "total_s": 0.0,
            "average_s": 0.0,
            "min_s": 0.0,
            "p50_s": 0.0,
            "p95_s": 0.0,
            "max_s": 0.0,
            "throughput_per_s": 0.0,
            "throughput_per_min": 0.0,
        }

    def percentile(percent: int) -> float:
        return values[max(0, ceil(percent / 100 * len(values)) - 1)]

    total_s = sum(values)
    elapsed_s = max(0.0, wall_elapsed_s) if wall_elapsed_s is not None else total_s
    throughput_per_s = len(values) / elapsed_s if elapsed_s else 0.0
    return {
        "count": len(values),
        "total_s": total_s,
        "average_s": total_s / len(values),
        "min_s": values[0],
        "p50_s": percentile(50),
        "p95_s": percentile(95),
        "max_s": values[-1],
        "throughput_per_s": throughput_per_s,
        "throughput_per_min": throughput_per_s * 60,
    }


class ModelCallMetrics:
    """Collect top-level agent invocation latency without entering graph state."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._durations: list[float] = []
        self._durations_by_role: dict[str, list[float]] = {}
        self._errors = 0
    def record(self, role: str, duration_s: float, *, failed: bool) -> None:
        with self._lock:
            duration = max(0.0, duration_s)
            self._durations.append(duration)
            self._durations_by_role.setdefault(role, []).append(duration)
            self._errors += int(failed)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            durations = list(self._durations)
            by_role = {
                role: latency_summary(values)
                for role, values in sorted(self._durations_by_role.items())
            }
            return {
                "completed_call_count": len(durations),
                "failed_call_count": self._errors,
                "latency": latency_summary(durations),
                "latency_by_role": by_role,
            }
