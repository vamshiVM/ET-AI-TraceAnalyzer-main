from datetime import datetime, timedelta, timezone
import logging
import pytest

from src.data.metrics import latency_summary
from src.data.tracing import run_tracing_pipeline
from src.data.trace_sources import TraceQuery
from src.main import _ContextFormatter


def test_latency_summary_uses_wall_time_for_concurrent_throughput():
    summary = latency_summary([1.0, 2.0, 3.0, 4.0], wall_elapsed_s=2.0)

    assert summary == {
        "count": 4,
        "total_s": 10.0,
        "average_s": 2.5,
        "min_s": 1.0,
        "p50_s": 2.0,
        "p95_s": 4.0,
        "max_s": 4.0,
        "throughput_per_s": 2.0,
        "throughput_per_min": 120.0,
    }


def test_tracing_pipeline_records_every_stage_and_api_attempt():
    class Source:
        provider = "fixture"
        instance_id = "fixture-one"

        def discover_failures(self, _query):
            return []

        def load_traces(self, _trace_ids, *, max_workers=4):
            return {}, []

        def hydrate_evidence(self, _records):
            return {}, []

        def trace_reference(self, trace_id):
            raise AssertionError(trace_id)

        def stats(self):
            return {
                "provider": self.provider,
                "source_instance_id": self.instance_id,
                "request_attempt_count": 1,
                "successful_attempt_count": 1,
                "page_count": 1,
                "request_latency": {"count": 1},
                "request_gate_wait_latency": {"count": 1},
                "retry_wait_latency": {"count": 0},
            }

    started = datetime(2026, 8, 24, tzinfo=timezone.utc)

    tracing_run = run_tracing_pipeline(
        Source(),
        TraceQuery(started, started + timedelta(minutes=1)),
    )

    assert set(tracing_run.stats.stages) == {
        "discover_failures",
        "group_errors_by_trace",
        "load_structural_traces",
        "cluster_incidents",
        "deduplicate_patterns",
        "group_similar_patterns",
        "build_episodes",
        "attribute_root_causes",
        "hydrate_representative_evidence",
        "total",
    }
    assert all(
        stage["elapsed_s"] >= 0 for stage in tracing_run.stats.stages.values()
    )
    assert tracing_run.stats.source["request_attempt_count"] == 1
    assert tracing_run.stats.source["successful_attempt_count"] == 1
    assert tracing_run.stats.source["page_count"] == 1
    assert tracing_run.stats.source["request_latency"]["count"] == 1
    assert tracing_run.stats.source["request_gate_wait_latency"]["count"] == 1
    assert tracing_run.stats.source["retry_wait_latency"]["count"] == 0
    assert tracing_run.stats.elapsed_s == pytest.approx(
        tracing_run.stats.stages["total"]["elapsed_s"]
    )


def test_application_logs_render_structured_metric_context():
    record = logging.LogRecord(
        "src.data.tracing",
        logging.INFO,
        __file__,
        1,
        "pipeline_stage_completed",
        (),
        None,
    )
    record.stage = "fetch_full_traces"
    record.elapsed_s = 1.25

    rendered = _ContextFormatter("%(message)s").format(record)

    assert rendered.startswith("pipeline_stage_completed ")
    assert '"elapsed_s": 1.25' in rendered
    assert '"stage": "fetch_full_traces"' in rendered
