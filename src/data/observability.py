"""Optional OpenTelemetry export of the pipeline's own spans and metrics.

Off unless configured. initialize_observability installs OTLP exporters once at
startup (they read the standard OTEL_* variables); shutdown_observability flushes
them at exit and never lets an exporter failure change the run's outcome.
"""

from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from typing import Any, Iterator

from src.config.settings import ObservabilitySettings

logger = logging.getLogger(__name__)

_tracer = None
_meter = None
_tracer_provider = None
_meter_provider = None
_duration = None
_outputs = None
_failures = None


def initialize_observability(config: ObservabilitySettings) -> None:
    """Install OTLP providers once; exporter constructors read standard env vars."""

    global _tracer, _meter, _tracer_provider, _meter_provider
    global _duration, _outputs, _failures
    if not config.otlp_enabled or _tracer is not None:
        return
    global_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    signal_endpoints = (
        os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
        os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"),
    )
    if not global_endpoint and not all(signal_endpoints):
        raise ValueError(
            "OTLP observability requires OTEL_EXPORTER_OTLP_ENDPOINT or both "
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT and "
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"
        )
    try:
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        protocol = os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf").lower()
        if protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
                OTLPMetricExporter,
            )
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,
            )
        elif protocol in {"http/protobuf", "http"}:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                OTLPMetricExporter,
            )
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
        else:
            raise ValueError(f"unsupported OTEL_EXPORTER_OTLP_PROTOCOL: {protocol}")
    except ImportError as error:
        raise RuntimeError(
            "OTLP observability requires: pip install opentelemetry-sdk opentelemetry-exporter-otlp"
        ) from error

    resource = Resource.create({"service.name": config.service_name})
    _tracer_provider = TracerProvider(resource=resource)
    _tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(_tracer_provider)
    _meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
    )
    metrics.set_meter_provider(_meter_provider)
    _tracer = trace.get_tracer("trace-triage")
    _meter = metrics.get_meter("trace-triage")
    _duration = _meter.create_histogram("triage.stage.duration", unit="s")
    _outputs = _meter.create_counter("triage.stage.outputs")
    _failures = _meter.create_counter("triage.stage.failures")


class RootSpan:
    def __init__(self, span, token) -> None:
        self.span = span
        self.token = token
        context = span.get_span_context()
        self.trace_id = f"{context.trace_id:032x}" if context.is_valid else None


def start_root_span(name: str, attributes: dict[str, Any] | None = None) -> RootSpan | None:
    if _tracer is None:
        return None
    from opentelemetry import context, trace

    span_attributes = {"triage.internal": True, **_safe_span_attributes(attributes or {})}
    span = _tracer.start_span(name, attributes=span_attributes)
    token = context.attach(trace.set_span_in_context(span))
    return RootSpan(span, token)


def finish_root_span(root: RootSpan | None, *, status: str = "completed") -> None:
    if root is None:
        return
    from opentelemetry import context
    from opentelemetry.trace import Status, StatusCode

    if status == "failed":
        root.span.set_status(Status(StatusCode.ERROR))
    root.span.set_attribute("triage.status", status)
    context.detach(root.token)
    root.span.end()


@contextmanager
def stage_span(scope: str, stage: str) -> Iterator[Any]:
    if _tracer is None:
        yield None
        return
    with _tracer.start_as_current_span(
        f"triage.{scope}.{stage}",
        attributes={
            "triage.internal": True,
            "triage.scope": scope,
            "triage.stage": stage,
        },
    ) as span:
        yield span


def record_stage(scope: str, stage: str, metric: dict[str, Any]) -> None:
    if _meter is None:
        return
    attributes = {
        "triage.scope": scope,
        "triage.stage": stage,
        "triage.status": str(metric.get("status", "completed")),
    }
    _duration.record(float(metric.get("elapsed_s", 0.0)), attributes)
    output_count = metric.get("output_count")
    if isinstance(output_count, (int, float)) and not isinstance(output_count, bool):
        _outputs.add(max(0, int(output_count)), attributes)
    if metric.get("status") == "failed":
        _failures.add(1, attributes)


def shutdown_observability(timeout_millis: int = 5000) -> None:
    """Best-effort bounded flush; exporter failure never changes run outcome."""

    global _tracer, _meter, _tracer_provider, _meter_provider
    for provider in (_tracer_provider, _meter_provider):
        if provider is None:
            continue
        try:
            force_flush = getattr(provider, "force_flush", None)
            if callable(force_flush):
                force_flush(timeout_millis=timeout_millis)
            try:
                provider.shutdown(timeout_millis=timeout_millis)
            except TypeError:
                provider.shutdown()
        except Exception:
            logger.warning("otel_shutdown_failed", exc_info=True)
    _tracer = _meter = _tracer_provider = _meter_provider = None


def _safe_span_attributes(values: dict[str, Any]) -> dict[str, Any]:
    safe = {}
    for key in (
        "batch_id",
        "project_key",
        "run_id",
        "lane_id",
        "provider",
        "source_instance_id",
        "signature_hash",
    ):
        value = values.get(key)
        if isinstance(value, (str, bool, int, float)):
            safe[f"triage.{key}"] = value
    return safe
