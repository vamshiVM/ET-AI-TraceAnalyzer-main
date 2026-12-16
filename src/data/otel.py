"""Decodes OTLP protobuf trace payloads into TraceRecords; used by the Tempo source, whose API returns protobuf.

Not in production yet: only the Langfuse source is deployed, so this module runs only
if a Tempo source is configured.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from src.data.data_models import TraceEvent, TraceEvidence, TraceRecord


class OtlpDecodeError(ValueError):
    pass


def decode_otlp_protobuf(body: bytes, source_instance_id: str) -> list[TraceRecord]:
    """Map an OTLP ``TracesData`` payload to canonical records.

    ``ExportTraceServiceRequest`` and Tempo's protobuf trace response share the
    same ``resource_spans`` wire field, so the official OTLP generated type can
    decode both without a provider-specific schema.
    """

    try:
        from google.protobuf.message import DecodeError
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
        from opentelemetry.proto.trace.v1.trace_pb2 import Span, Status
    except ImportError as error:
        raise RuntimeError("Tempo support requires: pip install opentelemetry-proto protobuf") from error

    request = ExportTraceServiceRequest()
    try:
        request.ParseFromString(body)
    except DecodeError as error:
        raise OtlpDecodeError("invalid OTLP protobuf trace payload") from error

    records: list[TraceRecord] = []
    try:
        for resource_spans in request.resource_spans:
            resource = _attributes(resource_spans.resource.attributes)
            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    records.append(
                        _map_span(
                            span,
                            resource,
                            scope_spans.scope.name,
                            scope_spans.scope.version,
                            source_instance_id,
                            Span,
                            Status,
                        )
                    )
    except (TypeError, ValueError) as error:
        raise OtlpDecodeError(f"invalid OTLP span: {error}") from error
    return records


def _map_span(
    span,
    resource: dict[str, Any],
    scope_name: str,
    scope_version: str,
    source_instance_id: str,
    span_type,
    status_type,
) -> TraceRecord:
    trace_id = span.trace_id.hex()
    span_id = span.span_id.hex()
    if not trace_id or not span_id:
        raise ValueError("trace_id and span_id are required")
    attributes = _attributes(span.attributes)
    if scope_name:
        attributes.setdefault("otel.scope.name", scope_name)
    if scope_version:
        attributes.setdefault("otel.scope.version", scope_version)
    events = [
        TraceEvent(
            name=event.name,
            timestamp=_timestamp(event.time_unix_nano) if event.time_unix_nano else None,
            attributes=_attributes(event.attributes),
        )
        for event in span.events
    ]
    exception = next(
        (
            event
            for event in reversed(events)
            if event.name == "exception"
            or any(key.startswith("exception.") for key in event.attributes)
        ),
        None,
    )
    exception_attributes = exception.attributes if exception else {}
    status_code = status_type.StatusCode.Name(span.status.code)
    is_error = status_code == "STATUS_CODE_ERROR" or exception is not None
    parent_span_id = span.parent_span_id.hex() or None
    input_value = _first(
        attributes,
        "langfuse.observation.input",
        "gen_ai.input.messages",
        "gen_ai.prompt",
        "input",
    )
    output_value = _first(
        attributes,
        "langfuse.observation.output",
        "gen_ai.output.messages",
        "gen_ai.completion",
        "output",
    )
    return TraceRecord(
        source_instance_id=source_instance_id,
        record_id=f"{trace_id}:{span_id}",
        trace_id=trace_id,
        span_id=span_id,
        parent_record_id=f"{trace_id}:{parent_span_id}" if parent_span_id else None,
        operation_type=str(
            _first(
                attributes,
                "langfuse.observation.type",
                "observation.type",
                "gen_ai.operation.name",
            )
            or "SPAN"
        ).upper(),
        name=span.name or None,
        start_time=_timestamp(span.start_time_unix_nano),
        end_time=_timestamp(span.end_time_unix_nano) if span.end_time_unix_nano else None,
        kind=span_type.SpanKind.Name(span.kind),
        status_code=status_code,
        status_message=(
            span.status.message
            or _text(exception_attributes.get("exception.message"))
            or _text(attributes.get("error.type"))
        ),
        severity="ERROR" if is_error else "DEFAULT",
        is_root_observation=parent_span_id is None,
        version=_text(attributes.get("version") or resource.get("service.version")),
        environment=_text(
            attributes.get("deployment.environment.name")
            or attributes.get("deployment.environment")
            or resource.get("deployment.environment.name")
            or resource.get("deployment.environment")
        ),
        trace_name=_text(
            attributes.get("trace.name") or attributes.get("langfuse.trace.name")
        ),
        tags=_tags(attributes.get("trace.tags") or attributes.get("langfuse.trace.tags")),
        release=_text(attributes.get("release") or resource.get("service.version")),
        attributes=attributes,
        resource_attributes=resource,
        events=events,
        evidence=TraceEvidence(
            input=_jsonish(input_value),
            output=_jsonish(output_value),
            metadata={**attributes, "resourceAttributes": resource},
            exception_type=_text(exception_attributes.get("exception.type")),
            exception_message=_text(exception_attributes.get("exception.message")),
            exception_stacktrace=_text(exception_attributes.get("exception.stacktrace")),
        ),
    )


def _attributes(values) -> dict[str, Any]:
    return {item.key: _any_value(item.value) for item in values}


def _any_value(value) -> Any:
    selected = value.WhichOneof("value")
    if selected == "array_value":
        return [_any_value(item) for item in value.array_value.values]
    if selected == "kvlist_value":
        return _attributes(value.kvlist_value.values)
    if selected == "bytes_value":
        return value.bytes_value.hex()
    return getattr(value, selected) if selected else None


def _timestamp(nanoseconds: int) -> datetime:
    if not nanoseconds:
        raise ValueError("start_time_unix_nano is required")
    return datetime.fromtimestamp(nanoseconds / 1_000_000_000, tz=timezone.utc)


def _first(values: dict[str, Any], *keys: str) -> Any:
    return next((values[key] for key in keys if values.get(key) is not None), None)


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _jsonish(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _tags(value: Any) -> list[str]:
    value = _jsonish(value)
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]
