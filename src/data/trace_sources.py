"""Readers that pull failing spans from each supported telemetry backend.

Every adapter implements the TraceSource protocol: discover_failures finds error
records in a time window, load_traces fetches the traces around them, and
hydrate_evidence loads full inputs and outputs for the few records chosen as
evidence, all as provider-neutral TraceRecords. Supported backends: Langfuse,
Databricks, Snowflake, Tempo, Splunk and LangSmith. create_trace_source builds the
one a project's triage TOML points at. Traces tagged as the triage's own output
are skipped.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from threading import Lock, Semaphore
import time
from typing import Any, Protocol
from urllib.parse import quote

from src.config.settings import (
    DatabricksSourceConfig,
    LangfuseSourceConfig,
    LangSmithSourceConfig,
    SnowflakeSourceConfig,
    SplunkSourceConfig,
    TempoSourceConfig,
    TelemetrySource,
)
from src.data.data_models import (
    INTERNAL_TRACE_TAG,
    SourceFetchStats,
    TraceEvent,
    TraceEvidence,
    TraceLoadFailure,
    TraceRecord,
    TraceReference,
    map_observation_to_trace_record,
)
from src.data.metrics import latency_summary

logger = logging.getLogger(__name__)


class SourceDependencyError(RuntimeError):
    """The selected adapter's optional dependency is not installed."""


class SourceQueryError(RuntimeError):
    """A source query or mapping operation could not be completed safely."""


class TraceCollectionLimitError(SourceQueryError):
    """A trace exceeded the configured safe collection limit."""


@dataclass(frozen=True)
class TraceQuery:
    from_time: datetime
    to_time: datetime
    environment: str | None = None

    def __post_init__(self) -> None:
        if self.from_time.tzinfo is None or self.to_time.tzinfo is None:
            raise ValueError("trace window timestamps must include a timezone")
        if self.from_time >= self.to_time:
            raise ValueError("trace window start must be before its end")


class TraceSource(Protocol):
    provider: str
    instance_id: str
    safe_through: datetime | None

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]: ...

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]: ...

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]: ...

    def trace_reference(self, trace_id: str) -> TraceReference: ...

    def stats(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


class _FetchMetrics:
    def __init__(self) -> None:
        self._lock = Lock()
        self._durations: list[float] = []
        self._gate_waits: list[float] = []
        self._retry_waits: list[float] = []
        self._first_attempt_at: float | None = None
        self._last_attempt_at: float | None = None
        self._successful = 0
        self._failed = 0
        self._retries = 0
        self._pages = 0
        self._rows = 0

    def attempt(self, duration_s: float, gate_wait_s: float, successful: bool) -> None:
        completed = time.perf_counter()
        started = completed - duration_s
        with self._lock:
            self._durations.append(duration_s)
            self._gate_waits.append(gate_wait_s)
            self._first_attempt_at = (
                started
                if self._first_attempt_at is None
                else min(self._first_attempt_at, started)
            )
            self._last_attempt_at = (
                completed
                if self._last_attempt_at is None
                else max(self._last_attempt_at, completed)
            )
            self._successful += int(successful)
            self._failed += int(not successful)

    def retry(self, wait_s: float) -> None:
        with self._lock:
            self._retries += 1
            self._retry_waits.append(wait_s)

    def page(self, rows: int) -> None:
        with self._lock:
            self._pages += 1
            self._rows += rows

    def snapshot(self) -> SourceFetchStats:
        with self._lock:
            durations = list(self._durations)
            gate_waits = list(self._gate_waits)
            retry_waits = list(self._retry_waits)
            first = self._first_attempt_at
            last = self._last_attempt_at
            successful = self._successful
            failed = self._failed
            retries = self._retries
            pages = self._pages
            rows = self._rows
        window = last - first if first is not None and last is not None else 0.0
        return SourceFetchStats(
            request_attempt_count=len(durations),
            successful_attempt_count=successful,
            failed_attempt_count=failed,
            terminal_failure_count=max(0, failed - retries),
            retry_count=retries,
            retry_wait_s=sum(retry_waits),
            request_gate_wait_s=sum(gate_waits),
            request_window_s=window,
            page_count=pages,
            response_item_count=rows,
            request_latency=latency_summary(durations, wall_elapsed_s=window),
            request_gate_wait_latency=latency_summary(gate_waits),
            retry_wait_latency=latency_summary(retry_waits),
        )


class _TraceSourceDefaults:
    def trace_reference(self, trace_id: str) -> TraceReference:
        template = self.config.trace_url_template
        return TraceReference(
            provider=self.provider,
            source_instance_id=self.instance_id,
            trace_id=trace_id,
            url=template.format(trace_id=trace_id) if template else None,
        )

    def stats(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "source_instance_id": self.instance_id,
            **self._metrics.snapshot().model_dump(),
        }

    def close(self) -> None:
        pass


def _chunks(values: Sequence[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _safe_through(config) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=config.settling_seconds)


def _utc(value: datetime | None) -> datetime:
    if value is None:
        raise SourceQueryError("trace record is missing a start timestamp")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "asDict"):
        return value.asDict(recursive=True)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    try:
        return dict(value)
    except (TypeError, ValueError):
        return {}


def _event_list(value: Any) -> list[TraceEvent]:
    if not isinstance(value, (list, tuple)):
        return []
    events = []
    for raw in value:
        item = _mapping(raw)
        name = item.get("name")
        if not name:
            continue
        timestamp = item.get("timestamp") or item.get("time")
        if timestamp is None and item.get("time_unix_nano"):
            timestamp = datetime.fromtimestamp(
                int(item["time_unix_nano"]) / 1_000_000_000,
                tz=timezone.utc,
            )
        events.append(
            TraceEvent(
                name=str(name),
                timestamp=_utc(timestamp) if isinstance(timestamp, datetime) else None,
                attributes=_mapping(item.get("attributes")),
            )
        )
    return events


def _exception(events: Sequence[TraceEvent]) -> tuple[str | None, str | None, str | None]:
    for event in reversed(events):
        if event.name != "exception" and not any(
            key.startswith("exception.") for key in event.attributes
        ):
            continue
        return (
            _text(event.attributes.get("exception.type")),
            _text(event.attributes.get("exception.message")),
            _text(event.attributes.get("exception.stacktrace")),
        )
    return None, None, None


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _status_message(
    status: dict[str, Any], attributes: dict[str, Any], events: Sequence[TraceEvent]
) -> str | None:
    exception_type, exception_message, _ = _exception(events)
    return (
        _text(status.get("message"))
        or exception_message
        or _text(attributes.get("error.type"))
        or exception_type
        or _text(attributes.get("status.message"))
    )


def _operation_type(attributes: dict[str, Any], fallback: str = "SPAN") -> str:
    for key in (
        "langfuse.observation.type",
        "observation.type",
        "gen_ai.operation.name",
    ):
        value = _text(attributes.get(key))
        if value:
            return value.upper()
    return fallback.upper()


def _resource_attributes(value: Any) -> dict[str, Any]:
    resource = _mapping(value)
    nested = _mapping(resource.get("attributes"))
    return nested or resource


def _tags(attributes: dict[str, Any]) -> list[str]:
    raw = attributes.get("trace.tags") or attributes.get("langfuse.trace.tags") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [raw]
    return [str(value) for value in raw] if isinstance(raw, (list, tuple)) else []


def _is_internal(record: TraceRecord) -> bool:
    if INTERNAL_TRACE_TAG in (record.tags or []):
        return True
    marker = record.attributes.get("triage.internal")
    if marker is True or (isinstance(marker, str) and marker.lower() == "true"):
        return True
    thread_id = record.attributes.get("thread_id")
    return (
        isinstance(thread_id, str)
        and thread_id.startswith("triage-")
        and {"run_id", "lane_id", "signature_hash"} <= record.attributes.keys()
    )


def _failure(
    instance_id: str,
    operation: str,
    trace_id: str,
    error: Exception,
    *,
    record_id: str | None = None,
    transient: bool = False,
) -> TraceLoadFailure:
    return TraceLoadFailure(
        source_instance_id=instance_id,
        operation=operation,
        trace_id=trace_id,
        record_id=record_id,
        error_type=type(error).__name__,
        message=str(error)[:1000],
        transient=transient,
    )


class LangfuseTraceSource(_TraceSourceDefaults):
    provider = "langfuse"

    def __init__(
        self,
        config: LangfuseSourceConfig,
        *,
        request_gate: Semaphore | None = None,
    ) -> None:
        try:
            from httpx import TransportError
            from langfuse.api import LangfuseAPI
            from langfuse.api.core.api_error import ApiError
        except ImportError as error:
            raise SourceDependencyError(
                "Langfuse source support requires: pip install langfuse"
            ) from error
        self.config = config
        self.instance_id = config.instance_id
        self.safe_through = _safe_through(config)
        self._api_error = ApiError
        self._transport_error = TransportError
        self._api = LangfuseAPI(
            base_url=config.host,
            username=os.environ[config.public_key_env],
            password=os.environ[config.secret_key_env],
            timeout=config.timeout_seconds,
        )
        self._gate = request_gate
        self._metrics = _FetchMetrics()

    def _transient(self, error: Exception) -> bool:
        return self._query_timed_out(error) or isinstance(error, self._transport_error) or (
            isinstance(error, self._api_error)
            and (error.status_code == 429 or (error.status_code or 0) >= 500)
        )

    def _query_timed_out(self, error: Exception) -> bool:
        if not isinstance(error, self._api_error) or error.status_code != 422:
            return False
        body = getattr(error, "body", None)
        details = " ".join(map(str, body.values())) if isinstance(body, dict) else str(body)
        return "timed out" in details.casefold()

    def _request(self, request: Callable[[], Any], label: str) -> Any:
        for attempt in range(self.config.max_retries + 1):
            gate_started = time.perf_counter()
            try:
                with self._gate or nullcontext():
                    gate_wait = time.perf_counter() - gate_started if self._gate else 0.0
                    started = time.perf_counter()
                    try:
                        result = request()
                    except Exception:
                        self._metrics.attempt(
                            time.perf_counter() - started, gate_wait, False
                        )
                        raise
                    self._metrics.attempt(time.perf_counter() - started, gate_wait, True)
                    return result
            except (self._transport_error, self._api_error) as error:
                if (
                    self._query_timed_out(error)
                    or not self._transient(error)
                    or attempt == self.config.max_retries
                ):
                    raise
                wait_s = min(2**attempt, 8)
                logger.warning(
                    "telemetry_source_request_retry",
                    extra={
                        "provider": self.provider,
                        "source_instance_id": self.instance_id,
                        "operation": label,
                        "attempt": attempt + 1,
                        "wait_s": wait_s,
                    },
                )
                started = time.perf_counter()
                time.sleep(wait_s)
                self._metrics.retry(time.perf_counter() - started)

    def _fetch(
        self,
        *,
        fields: str,
        label: str,
        hardcap: int | None = None,
        **filters: Any,
    ) -> list[TraceRecord]:
        records: list[TraceRecord] = []
        seen: set[str] = set()
        cursor = None
        while True:
            page = self._request(
                lambda: self._api.observations.get_many(
                    fields=fields,
                    limit=self.config.page_size,
                    cursor=cursor,
                    **filters,
                ),
                f"{label}.page",
            )
            self._metrics.page(len(page.data))
            for position, observation in enumerate(page.data):
                if observation.id in seen:
                    continue
                seen.add(observation.id)
                if getattr(observation, "project_id", None) != self.config.project_id:
                    raise SourceQueryError(
                        "Langfuse returned an observation outside the configured project"
                    )
                records.append(
                    map_observation_to_trace_record(
                        observation,
                        source_instance_id=self.instance_id,
                    )
                )
                if hardcap is not None and len(records) >= hardcap:
                    if position < len(page.data) - 1 or page.meta.cursor:
                        raise TraceCollectionLimitError(
                            f"{label} exceeded the {hardcap}-record limit"
                        )
                    return records
            next_cursor = page.meta.cursor
            if not next_cursor:
                return records
            if next_cursor == cursor:
                raise SourceQueryError(f"Langfuse cursor did not advance for {label}")
            cursor = next_cursor

    def _hydrate_records(
        self, records: Sequence[TraceRecord], fields: str
    ) -> list[TraceRecord]:
        ordered = sorted(
            {record.record_id: record for record in records}.values(),
            key=lambda record: (record.start_time, record.record_id),
        )

        def fetch(batch: list[TraceRecord]) -> list[TraceRecord]:
            filters = [
                {
                    "type": "stringOptions",
                    "column": "id",
                    "operator": "any of",
                    "value": [record.record_id for record in batch],
                },
                {
                    "type": "datetime",
                    "column": "startTime",
                    "operator": ">=",
                    "value": batch[0].start_time.isoformat(),
                },
                {
                    "type": "datetime",
                    "column": "startTime",
                    "operator": "<",
                    "value": (batch[-1].start_time + timedelta(seconds=1)).isoformat(),
                },
            ]
            try:
                return self._fetch(
                    fields=fields,
                    label="record_hydration",
                    filter=json.dumps(filters),
                )
            except self._api_error as error:
                if not self._query_timed_out(error) or len(batch) == 1:
                    raise
                midpoint = len(batch) // 2
                self._metrics.retry(0.0)
                return fetch(batch[:midpoint]) + fetch(batch[midpoint:])

        hydrated: list[TraceRecord] = []
        for start in range(0, len(ordered), self.config.evidence_batch_size):
            hydrated.extend(fetch(ordered[start : start + self.config.evidence_batch_size]))
        return hydrated

    def _add_context(self, records: Sequence[TraceRecord]) -> list[TraceRecord]:
        if not records:
            return []
        hydrated = {
            record.record_id: record
            for record in self._hydrate_records(
                records, "core,basic,metadata,trace_context"
            )
        }
        missing = {record.record_id for record in records} - hydrated.keys()
        if missing:
            raise SourceQueryError(
                f"Langfuse context hydration omitted {len(missing)} record(s)"
            )
        for record in records:
            context = hydrated[record.record_id]
            record.attributes = context.attributes
            record.resource_attributes = context.resource_attributes
            record.tags = context.tags
            record.release = context.release
            record.environment = context.environment
            record.version = context.version
            record.trace_name = context.trace_name
            record.evidence = None
        return list(records)

    def _discover_interval(
        self,
        from_time: datetime,
        to_time: datetime,
        environment: str | None,
    ) -> list[TraceRecord]:
        filters: list[dict[str, Any]] = [
            {
                "type": "datetime",
                "column": "startTime",
                "operator": ">=",
                "value": from_time.isoformat(),
            },
            {
                "type": "datetime",
                "column": "startTime",
                "operator": "<",
                "value": to_time.isoformat(),
            },
            {
                "type": "string",
                "column": "level",
                "operator": "=",
                "value": "ERROR",
            },
            {
                "type": "arrayOptions",
                "column": "traceTags",
                "operator": "none of",
                "value": [INTERNAL_TRACE_TAG],
            },
        ]
        if environment:
            filters.append(
                {
                    "type": "string",
                    "column": "environment",
                    "operator": "=",
                    "value": environment,
                }
            )
        try:
            return self._fetch(
                fields="core,basic",
                label="discover_failures",
                hardcap=self.config.failure_hardcap,
                filter=json.dumps(filters),
            )
        except self._api_error as error:
            if not self._query_timed_out(error) or to_time - from_time <= timedelta(seconds=1):
                raise
            midpoint = from_time + ((to_time - from_time) / 2)
            self._metrics.retry(0.0)
            records = self._discover_interval(from_time, midpoint, environment)
            records.extend(self._discover_interval(midpoint, to_time, environment))
            if len({record.record_id for record in records}) > self.config.failure_hardcap:
                raise TraceCollectionLimitError(
                    f"failure discovery exceeded {self.config.failure_hardcap} records"
                )
            return records

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]:
        environment = query.environment or self.config.environment
        records = {
            record.record_id: record
            for record in self._discover_interval(
                query.from_time,
                query.to_time,
                environment,
            )
        }
        ordered = sorted(
            records.values(),
            key=lambda record: (record.start_time, record.record_id),
        )
        return [record for record in self._add_context(ordered) if not _is_internal(record)]

    def tool_calls(self, from_time: datetime, to_time: datetime) -> list[TraceRecord]:
        """Every TOOL observation in the window with its input, output and level, for
        src.replay and soft-error discovery."""

        filters: list[dict[str, Any]] = [
            {"type": "datetime", "column": "startTime", "operator": ">=", "value": from_time.isoformat()},
            {"type": "datetime", "column": "startTime", "operator": "<", "value": to_time.isoformat()},
            {"type": "stringOptions", "column": "type", "operator": "any of", "value": ["TOOL"]},
            {"type": "arrayOptions", "column": "traceTags", "operator": "none of", "value": [INTERNAL_TRACE_TAG]},
        ]
        if self.config.environment:
            filters.append(
                {"type": "string", "column": "environment", "operator": "=", "value": self.config.environment}
            )
        excluded = set(self.config.exclude_environments)
        records = self._fetch(
            fields="core,basic,io",
            label="tool_calls",
            hardcap=self.config.trace_hardcap,
            filter=json.dumps(filters),
        )
        return [record for record in records if record.environment not in excluded]

    def discover_soft_failures(
        self,
        query: TraceQuery,
        find: Callable[[list[TraceRecord]], list[tuple[TraceRecord, str]]],
    ) -> tuple[list[TraceRecord], Counter]:
        """Tool calls whose result reports their own failure while the span is not ERROR
        (`find`, src.data.soft_errors.find_soft_failures), as error records like
        discover_failures, plus every tool's call count in the window (the denominator
        for failure rates)."""

        calls = self.tool_calls(query.from_time, query.to_time)
        soft = []
        for record, message in find(calls):
            record.severity, record.status_message = "ERROR", message
            soft.append(record)
        records = [record for record in self._add_context(soft) if not _is_internal(record)]
        for record in records:
            record.attributes["triage.soft_error"] = True
        return records, Counter(record.name for record in calls)

    def tool_errors(self, name: str, from_time: datetime, to_time: datetime) -> list[TraceRecord]:
        """Failed calls of one tool in the window, oldest first, for src.tool_descriptions."""

        filters: list[dict[str, Any]] = [
            {"type": "datetime", "column": "startTime", "operator": ">=", "value": from_time.isoformat()},
            {"type": "datetime", "column": "startTime", "operator": "<", "value": to_time.isoformat()},
            {"type": "stringOptions", "column": "name", "operator": "any of", "value": [name]},
            {"type": "string", "column": "level", "operator": "=", "value": "ERROR"},
            {"type": "arrayOptions", "column": "traceTags", "operator": "none of", "value": [INTERNAL_TRACE_TAG]},
        ]
        if self.config.environment:
            filters.append(
                {"type": "string", "column": "environment", "operator": "=", "value": self.config.environment}
            )
        excluded = set(self.config.exclude_environments)
        records = self._fetch(
            fields="core,basic",
            label="tool_errors",
            hardcap=self.config.failure_hardcap,
            filter=json.dumps(filters),
        )
        return sorted(
            (record for record in records if record.environment not in excluded),
            key=lambda record: record.start_time,
        )

    def _load_trace(self, trace_id: str) -> list[TraceRecord]:
        records = self._fetch(
            # usage: token counts of model calls, for each episode's error cost.
            fields="core,basic,usage",
            label="load_trace",
            hardcap=self.config.trace_hardcap,
            trace_id=trace_id,
        )
        return sorted(records, key=lambda record: record.start_time)

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]:
        ids = sorted(set(trace_ids))
        traces: dict[str, list[TraceRecord]] = {}
        failures: list[TraceLoadFailure] = []
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(ids) or 1))) as pool:
            futures = {pool.submit(self._load_trace, trace_id): trace_id for trace_id in ids}
            for future in as_completed(futures):
                trace_id = futures[future]
                try:
                    traces[trace_id] = future.result()
                except Exception as error:
                    failures.append(
                        _failure(
                            self.instance_id,
                            "load_trace",
                            trace_id,
                            error,
                            transient=self._transient(error),
                        )
                    )
        return traces, failures

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]:
        if not records:
            return {}, []
        by_id = {record.record_id: record for record in records}
        hydrated: list[TraceRecord] = []
        batch_failures: list[TraceLoadFailure] = []
        # Per batch, so one failed request drops only its own records, not the whole window.
        size = self.config.evidence_batch_size
        for start in range(0, len(records), size):
            batch = records[start : start + size]
            try:
                hydrated.extend(self._hydrate_records(batch, "core,basic,io,metadata,trace_context"))
            except Exception as error:
                batch_failures.extend(
                    _failure(
                        self.instance_id,
                        "hydrate_evidence",
                        record.trace_id,
                        error,
                        record_id=record.record_id,
                        transient=self._transient(error),
                    )
                    for record in batch
                )
        evidence = {
            record.record_id: record.evidence or TraceEvidence()
            for record in hydrated
        }
        failures = [
            _failure(
                self.instance_id,
                "hydrate_evidence",
                by_id[record_id].trace_id,
                SourceQueryError("source record disappeared during evidence hydration"),
                record_id=record_id,
            )
            for record_id in by_id.keys() - evidence.keys() - {f.record_id for f in batch_failures}
        ]
        return evidence, batch_failures + failures

    def trace_reference(self, trace_id: str) -> TraceReference:
        template = self.config.trace_url_template or (
            f"{self.config.host}/project/{self.config.project_id}/traces/{{trace_id}}"
        )
        return TraceReference(
            provider=self.provider,
            source_instance_id=self.instance_id,
            trace_id=trace_id,
            url=template.format(trace_id=trace_id),
        )

    def close(self) -> None:
        close = getattr(self._api, "close", None)
        if callable(close):
            close()


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Databricks workspace before relying on it.
class DatabricksTraceSource(_TraceSourceDefaults):
    provider = "databricks_otel_v2"

    def __init__(
        self,
        config: DatabricksSourceConfig,
        *,
        request_gate: Semaphore | None = None,
    ) -> None:
        try:
            from databricks import sql
        except ImportError as error:
            raise SourceDependencyError(
                "Databricks source support requires: pip install databricks-sql-connector databricks-sdk"
            ) from error
        self.config = config
        self.instance_id = config.instance_id
        self.safe_through = _safe_through(config)
        self._sql = sql
        self._gate = request_gate
        self._metrics = _FetchMetrics()
        self._table = f"{config.catalog}.{config.schema_name}.{config.spans_table}"

    @staticmethod
    def _transient(error: Exception) -> bool:
        return isinstance(error, (TimeoutError, ConnectionError)) or type(error).__name__ in {
            "OperationalError",
            "RequestError",
        }

    def _connection(self):
        kwargs: dict[str, Any] = {
            "server_hostname": self.config.server_hostname,
            "http_path": self.config.http_path,
        }
        if self.config.auth_mode == "pat":
            kwargs["access_token"] = os.environ[self.config.access_token_env or ""]
        else:
            try:
                from databricks.sdk.core import Config, oauth_service_principal
            except ImportError as error:
                raise SourceDependencyError(
                    "Databricks OAuth requires the databricks-sdk package"
                ) from error
            sdk_config = Config(
                host=f"https://{self.config.server_hostname}",
                client_id=os.environ[self.config.client_id_env or ""],
                client_secret=os.environ[self.config.client_secret_env or ""],
            )

            def credentials_provider():
                return oauth_service_principal(sdk_config)

            kwargs["credentials_provider"] = credentials_provider
        return self._sql.connect(**kwargs)

    def _query(self, sql: str, parameters: Sequence[Any] = ()) -> list[dict[str, Any]]:
        for attempt in range(self.config.max_retries + 1):
            gate_started = time.perf_counter()
            try:
                with self._gate or nullcontext():
                    gate_wait = time.perf_counter() - gate_started if self._gate else 0.0
                    started = time.perf_counter()
                    try:
                        with self._connection() as connection:
                            with connection.cursor() as cursor:
                                cursor.execute(sql, list(parameters))
                                names = [item[0].lower() for item in cursor.description or []]
                                rows: list[dict[str, Any]] = []
                                while True:
                                    page = cursor.fetchmany(self.config.fetch_size)
                                    if not page:
                                        break
                                    self._metrics.page(len(page))
                                    rows.extend(dict(zip(names, row)) for row in page)
                    except Exception:
                        self._metrics.attempt(time.perf_counter() - started, gate_wait, False)
                        raise
                    self._metrics.attempt(time.perf_counter() - started, gate_wait, True)
                    return rows
            except Exception as error:
                if not self._transient(error) or attempt == self.config.max_retries:
                    raise
                wait_s = min(2**attempt, 8)
                started = time.perf_counter()
                time.sleep(wait_s)
                self._metrics.retry(time.perf_counter() - started)
        raise AssertionError("unreachable")

    def _map(self, row: dict[str, Any], *, context: bool = False) -> TraceRecord:
        attributes = _mapping(row.get("attributes")) if context else {}
        resource = _resource_attributes(row.get("resource")) if context else {}
        events = _event_list(row.get("events")) if context else []
        status = _mapping(row.get("status"))
        status_code = str(status.get("code") or "UNSET").upper()
        start = row.get("time")
        if row.get("start_time_unix_nano"):
            start = datetime.fromtimestamp(
                int(row["start_time_unix_nano"]) / 1_000_000_000,
                tz=timezone.utc,
            )
        end = None
        if row.get("end_time_unix_nano"):
            end = datetime.fromtimestamp(
                int(row["end_time_unix_nano"]) / 1_000_000_000,
                tz=timezone.utc,
            )
        record_id = str(row.get("record_id") or f"{row['trace_id']}:{row['span_id']}")
        return TraceRecord(
            source_instance_id=self.instance_id,
            record_id=record_id,
            trace_id=str(row["trace_id"]),
            span_id=_text(row.get("span_id")),
            parent_record_id=_text(row.get("parent_span_id")),
            operation_type=_operation_type(attributes),
            name=_text(row.get("name")),
            kind=_text(row.get("kind")),
            start_time=_utc(start),
            end_time=_utc(end) if end else None,
            status_code=status_code,
            status_message=_status_message(status, attributes, events),
            severity="ERROR" if status_code.endswith("ERROR") else "DEFAULT",
            is_root_observation=not bool(row.get("parent_span_id")),
            version=_text(resource.get("service.version")),
            environment=_text(
                resource.get("deployment.environment.name")
                or resource.get("deployment.environment")
            ),
            trace_name=_text(attributes.get("trace.name")),
            tags=_tags(attributes),
            release=_text(attributes.get("release") or resource.get("service.version")),
            attributes=attributes,
            resource_attributes=resource,
            events=events,
        )

    @property
    def _structural_columns(self) -> str:
        return (
            "record_id, time, trace_id, span_id, parent_span_id, name, kind, "
            "start_time_unix_nano, end_time_unix_nano, status"
        )

    def _context_rows(self, record_ids: Sequence[str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for batch in _chunks(sorted(set(record_ids)), self.config.batch_size):
            placeholders = ",".join("?" for _ in batch)
            rows.extend(
                self._query(
                    f"SELECT {self._structural_columns}, attributes, resource, events "
                    f"FROM {self._table} WHERE record_id IN ({placeholders})",
                    batch,
                )
            )
        return rows

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]:
        environment = query.environment or self.config.environment
        sql = (
            f"SELECT {self._structural_columns} FROM {self._table} "
            "WHERE time >= ? AND time < ? "
            "AND upper(status.code) IN ('ERROR', 'STATUS_CODE_ERROR') "
            "AND coalesce(try_cast(attributes:['triage.internal'] AS BOOLEAN), false) = false"
        )
        parameters: list[Any] = [query.from_time, query.to_time]
        if environment:
            sql += (
                " AND coalesce(resource.attributes:['deployment.environment.name']::string, "
                "resource.attributes:['deployment.environment']::string) = ?"
            )
            parameters.append(environment)
        sql += " LIMIT ?"
        parameters.append(self.config.failure_hardcap + 1)
        rows = self._query(sql, parameters)
        if len(rows) > self.config.failure_hardcap:
            raise TraceCollectionLimitError(
                f"failure discovery exceeded {self.config.failure_hardcap} records"
            )
        records = [self._map(row) for row in rows]
        context = {
            record.record_id: record
            for record in (self._map(row, context=True) for row in self._context_rows(
                [record.record_id for record in records]
            ))
        }
        if set(record.record_id for record in records) - context.keys():
            raise SourceQueryError("Databricks context hydration omitted error records")
        return [record for record in context.values() if not _is_internal(record)]

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]:
        ids = sorted(set(trace_ids))
        traces: dict[str, list[TraceRecord]] = {trace_id: [] for trace_id in ids}
        failures: list[TraceLoadFailure] = []

        def load(batch: list[str]) -> list[TraceRecord]:
            placeholders = ",".join("?" for _ in batch)
            rows = self._query(
                f"SELECT {self._structural_columns} FROM {self._table} "
                f"WHERE trace_id IN ({placeholders}) ORDER BY start_time_unix_nano",
                batch,
            )
            return [self._map(row) for row in rows]

        batches = list(_chunks(ids, self.config.batch_size))
        with ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, self.config.max_workers, len(batches) or 1))
        ) as pool:
            futures = {pool.submit(load, batch): batch for batch in batches}
            for future in as_completed(futures):
                batch = futures[future]
                try:
                    for record in future.result():
                        traces.setdefault(record.trace_id, []).append(record)
                except Exception as error:
                    failures.extend(
                        _failure(
                            self.instance_id,
                            "load_trace",
                            trace_id,
                            error,
                            transient=self._transient(error),
                        )
                        for trace_id in batch
                    )
        for trace_id in traces:
            traces[trace_id].sort(key=lambda record: record.start_time)
        return {key: value for key, value in traces.items() if value}, failures

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]:
        by_id = {record.record_id: record for record in records}
        try:
            hydrated = [self._map(row, context=True) for row in self._context_rows(list(by_id))]
        except Exception as error:
            return {}, [
                _failure(
                    self.instance_id,
                    "hydrate_evidence",
                    record.trace_id,
                    error,
                    record_id=record.record_id,
                    transient=self._transient(error),
                )
                for record in records
            ]
        evidence: dict[str, TraceEvidence] = {}
        for record in hydrated:
            exception_type, exception_message, stacktrace = _exception(record.events)
            evidence[record.record_id] = TraceEvidence(
                input=record.attributes.get("input")
                or record.attributes.get("langfuse.observation.input"),
                output=record.attributes.get("output")
                or record.attributes.get("langfuse.observation.output"),
                metadata={
                    **record.attributes,
                    "resourceAttributes": record.resource_attributes,
                },
                exception_type=exception_type,
                exception_message=exception_message,
                exception_stacktrace=stacktrace,
            )
        failures = [
            _failure(
                self.instance_id,
                "hydrate_evidence",
                by_id[record_id].trace_id,
                SourceQueryError("source record disappeared during evidence hydration"),
                record_id=record_id,
            )
            for record_id in by_id.keys() - evidence.keys()
        ]
        return evidence, failures

# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Snowflake account before relying on it.
class SnowflakeTraceSource(_TraceSourceDefaults):
    provider = "snowflake_event_table"

    def __init__(
        self,
        config: SnowflakeSourceConfig,
        *,
        request_gate: Semaphore | None = None,
    ) -> None:
        try:
            import snowflake.connector
        except ImportError as error:
            raise SourceDependencyError(
                "Snowflake source support requires: pip install snowflake-connector-python"
            ) from error
        self.config = config
        self.instance_id = config.instance_id
        self.safe_through = _safe_through(config)
        self._connector = snowflake.connector
        self._gate = request_gate
        self._metrics = _FetchMetrics()

    def _transient(self, error: Exception) -> bool:
        operational = getattr(
            getattr(self._connector, "errors", None),
            "OperationalError",
            (),
        )
        transient_types = (TimeoutError, ConnectionError)
        if isinstance(operational, type):
            transient_types += (operational,)
        return isinstance(error, transient_types)

    def _connection(self):
        return self._connector.connect(connection_name=self.config.connection_name)

    def _query(self, sql: str, parameters: Sequence[Any] = ()) -> list[dict[str, Any]]:
        for attempt in range(self.config.max_retries + 1):
            gate_started = time.perf_counter()
            try:
                with self._gate or nullcontext():
                    gate_wait = time.perf_counter() - gate_started if self._gate else 0.0
                    started = time.perf_counter()
                    try:
                        with self._connection() as connection:
                            with connection.cursor() as cursor:
                                cursor.execute(sql, tuple(parameters))
                                names = [item[0].lower() for item in cursor.description or []]
                                rows: list[dict[str, Any]] = []
                                while True:
                                    page = cursor.fetchmany(self.config.fetch_size)
                                    if not page:
                                        break
                                    self._metrics.page(len(page))
                                    rows.extend(dict(zip(names, row)) for row in page)
                    except Exception:
                        self._metrics.attempt(time.perf_counter() - started, gate_wait, False)
                        raise
                    self._metrics.attempt(time.perf_counter() - started, gate_wait, True)
                    return rows
            except Exception as error:
                if not self._transient(error) or attempt == self.config.max_retries:
                    raise
                wait_s = min(2**attempt, 8)
                started = time.perf_counter()
                time.sleep(wait_s)
                self._metrics.retry(time.perf_counter() - started)
        raise AssertionError("unreachable")

    @property
    def _span_columns(self) -> str:
        return (
            "concat(TRACE:\"trace_id\"::string, ':', TRACE:\"span_id\"::string) AS record_id, "
            "TRACE:\"trace_id\"::string AS trace_id, TRACE:\"span_id\"::string AS span_id, "
            "RECORD:\"parent_span_id\"::string AS parent_span_id, START_TIMESTAMP, TIMESTAMP, RECORD"
        )

    def _map_span(self, row: dict[str, Any], *, context: bool = False) -> TraceRecord:
        record = _mapping(row.get("record"))
        attributes = _mapping(row.get("record_attributes")) if context else {}
        resource = _mapping(row.get("resource_attributes")) if context else {}
        events = row.get("events") if isinstance(row.get("events"), list) else []
        status_code = str(record.get("status") or "STATUS_CODE_UNSET").upper()
        return TraceRecord(
            source_instance_id=self.instance_id,
            record_id=str(row["record_id"]),
            trace_id=str(row["trace_id"]),
            span_id=_text(row.get("span_id")),
            parent_record_id=_text(row.get("parent_span_id")),
            operation_type=_operation_type(attributes),
            name=_text(record.get("name")),
            kind=_text(record.get("kind")),
            start_time=_utc(row.get("start_timestamp")),
            end_time=_utc(row.get("timestamp")) if row.get("timestamp") else None,
            status_code=status_code,
            status_message=_status_message(record, attributes, events),
            severity="ERROR" if status_code.endswith("ERROR") else "DEFAULT",
            is_root_observation=not bool(row.get("parent_span_id")),
            version=_text(resource.get("service.version")),
            environment=_text(
                resource.get("deployment.environment.name")
                or resource.get("deployment.environment")
            ),
            trace_name=_text(attributes.get("trace.name")),
            tags=_tags(attributes),
            release=_text(attributes.get("release") or resource.get("service.version")),
            attributes=attributes,
            resource_attributes=resource,
            events=events,
        )

    def _context(self, records: Sequence[TraceRecord]) -> dict[str, TraceRecord]:
        if not records:
            return {}
        result: dict[str, TraceRecord] = {}
        for batch_start in range(0, len(records), self.config.batch_size):
            batch = records[batch_start : batch_start + self.config.batch_size]
            predicates = " OR ".join(
                "(TRACE:\"trace_id\"::string = %s AND TRACE:\"span_id\"::string = %s)"
                for _ in batch
            )
            parameters = [value for record in batch for value in (record.trace_id, record.span_id)]
            rows = self._query(
                "SELECT RECORD_TYPE, "
                f"{self._span_columns}, RECORD_ATTRIBUTES, RESOURCE_ATTRIBUTES, VALUE "
                f"FROM {self.config.event_table} WHERE ({predicates}) "
                "AND RECORD_TYPE IN ('SPAN', 'SPAN_EVENT') ORDER BY TIMESTAMP",
                parameters,
            )
            grouped: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                grouped.setdefault(str(row["record_id"]), []).append(row)
            for record_id, related in grouped.items():
                span = next(
                    (row for row in related if row.get("record_type") == "SPAN"),
                    None,
                )
                if span is None:
                    continue
                events = []
                for row in related:
                    if row.get("record_type") != "SPAN_EVENT":
                        continue
                    event_record = _mapping(row.get("record"))
                    events.append(
                        TraceEvent(
                            name=str(event_record.get("name") or "event"),
                            timestamp=_utc(row["timestamp"]) if row.get("timestamp") else None,
                            attributes=_mapping(row.get("record_attributes")),
                        )
                    )
                span["events"] = events
                result[record_id] = self._map_span(span, context=True)
        return result

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]:
        environment = query.environment or self.config.environment
        sql = (
            f"SELECT {self._span_columns} FROM {self.config.event_table} "
            "WHERE RECORD_TYPE = 'SPAN' AND START_TIMESTAMP >= %s AND START_TIMESTAMP < %s "
            "AND RECORD:\"status\"::string = 'STATUS_CODE_ERROR' "
            "AND coalesce(RECORD_ATTRIBUTES:\"triage.internal\"::boolean, false) = false"
        )
        parameters: list[Any] = [
            query.from_time.astimezone(timezone.utc).replace(tzinfo=None),
            query.to_time.astimezone(timezone.utc).replace(tzinfo=None),
        ]
        if environment:
            sql += (
                " AND coalesce(RESOURCE_ATTRIBUTES:\"deployment.environment.name\"::string, "
                "RESOURCE_ATTRIBUTES:\"deployment.environment\"::string) = %s"
            )
            parameters.append(environment)
        sql += " LIMIT %s"
        parameters.append(self.config.failure_hardcap + 1)
        rows = self._query(sql, parameters)
        if len(rows) > self.config.failure_hardcap:
            raise TraceCollectionLimitError(
                f"failure discovery exceeded {self.config.failure_hardcap} records"
            )
        records = [self._map_span(row) for row in rows]
        context = self._context(records)
        if set(record.record_id for record in records) - context.keys():
            raise SourceQueryError("Snowflake context hydration omitted error records")
        return [record for record in context.values() if not _is_internal(record)]

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]:
        ids = sorted(set(trace_ids))
        traces: dict[str, list[TraceRecord]] = {trace_id: [] for trace_id in ids}
        failures: list[TraceLoadFailure] = []

        def load(batch: list[str]) -> list[TraceRecord]:
            placeholders = ",".join("%s" for _ in batch)
            rows = self._query(
                f"SELECT {self._span_columns} FROM {self.config.event_table} "
                f"WHERE RECORD_TYPE = 'SPAN' AND TRACE:\"trace_id\"::string IN ({placeholders}) "
                "ORDER BY START_TIMESTAMP",
                batch,
            )
            return [self._map_span(row) for row in rows]

        batches = list(_chunks(ids, self.config.batch_size))
        with ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, self.config.max_workers, len(batches) or 1))
        ) as pool:
            futures = {pool.submit(load, batch): batch for batch in batches}
            for future in as_completed(futures):
                batch = futures[future]
                try:
                    for record in future.result():
                        traces.setdefault(record.trace_id, []).append(record)
                except Exception as error:
                    failures.extend(
                        _failure(
                            self.instance_id,
                            "load_trace",
                            trace_id,
                            error,
                            transient=self._transient(error),
                        )
                        for trace_id in batch
                    )
        return {key: value for key, value in traces.items() if value}, failures

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]:
        by_id = {record.record_id: record for record in records}
        try:
            hydrated = self._context(records)
        except Exception as error:
            return {}, [
                _failure(
                    self.instance_id,
                    "hydrate_evidence",
                    record.trace_id,
                    error,
                    record_id=record.record_id,
                    transient=self._transient(error),
                )
                for record in records
            ]
        evidence: dict[str, TraceEvidence] = {}
        for record_id, record in hydrated.items():
            exception_type, exception_message, stacktrace = _exception(record.events)
            evidence[record_id] = TraceEvidence(
                input=record.attributes.get("input"),
                output=record.attributes.get("output"),
                metadata={
                    **record.attributes,
                    "resourceAttributes": record.resource_attributes,
                },
                exception_type=exception_type,
                exception_message=exception_message,
                exception_stacktrace=stacktrace,
            )
        failures = [
            _failure(
                self.instance_id,
                "hydrate_evidence",
                by_id[record_id].trace_id,
                SourceQueryError("source record disappeared during evidence hydration"),
                record_id=record_id,
            )
            for record_id in by_id.keys() - evidence.keys()
        ]
        return evidence, failures

# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Tempo instance before relying on it.
class TempoTraceSource(_TraceSourceDefaults):
    provider = "tempo"

    def __init__(
        self,
        config: TempoSourceConfig,
        *,
        request_gate: Semaphore | None = None,
    ) -> None:
        import httpx

        headers = {"User-Agent": "trace-triage/1"}
        if config.tenant_id:
            headers["X-Scope-OrgID"] = config.tenant_id
        if config.bearer_token_env:
            headers["Authorization"] = f"Bearer {os.environ[config.bearer_token_env]}"
        auth = None
        if config.basic_username and config.basic_password_env:
            auth = httpx.BasicAuth(
                config.basic_username,
                os.environ[config.basic_password_env],
            )
        self.config = config
        self.instance_id = config.instance_id
        self.safe_through = _safe_through(config)
        self._httpx = httpx
        self._client = httpx.Client(
            base_url=config.endpoint,
            headers=headers,
            auth=auth,
            timeout=config.timeout_seconds,
            verify=config.verify_tls,
        )
        self._gate = request_gate
        self._metrics = _FetchMetrics()
        self._traces: dict[str, list[TraceRecord]] = {}
        self._evidence: dict[str, TraceEvidence] = {}

    @staticmethod
    def _same_trace_id(left: str, right: str) -> bool:
        return (left.lower().lstrip("0") or "0") == (
            right.lower().lstrip("0") or "0"
        )

    def _request(self, path: str, *, params: dict[str, Any], accept: str) -> Any:
        return _http_request(
            lambda: self._client.get(
                path,
                params=params,
                headers={"Accept": accept},
            ),
            label=f"Tempo GET {path}",
            transport_error=self._httpx.TransportError,
            gate=self._gate,
            metrics=self._metrics,
            max_retries=self.config.max_retries,
        )

    def _search_once(self, start: int, end: int, *, limit: int | None = None) -> list[str]:
        response = self._request(
            "/api/search",
            params={
                "q": self.config.error_query,
                "start": start,
                "end": end,
                "limit": limit or self.config.search_limit,
            },
            accept="application/json",
        )
        try:
            traces = response.json().get("traces", [])
            ids = [str(item["traceID"]) for item in traces]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise SourceQueryError("Tempo returned an invalid search response") from error
        self._metrics.page(len(ids))
        return ids

    def _search_interval(self, start: int, end: int) -> set[str]:
        ids = set(self._search_once(start, end))
        if len(ids) < self.config.search_limit:
            return ids
        if end - start <= 1:
            raise TraceCollectionLimitError(
                "Tempo search saturated its configured limit within one second"
            )
        midpoint = start + ((end - start) // 2)
        ids = self._search_interval(start, midpoint) | self._search_interval(
            midpoint, end
        )
        if len(ids) > self.config.failure_hardcap:
            raise TraceCollectionLimitError(
                f"failure discovery exceeded {self.config.failure_hardcap} traces"
            )
        return ids

    def _fetch_trace(self, trace_id: str) -> list[TraceRecord]:
        from src.data.otel import decode_otlp_protobuf

        response = self._request(
            f"/api/traces/{trace_id}",
            params={},
            accept="application/protobuf",
        )
        records = decode_otlp_protobuf(response.content, self.instance_id)
        if not records:
            raise SourceQueryError(f"Tempo returned an empty trace for {trace_id}")
        if len(records) > self.config.trace_hardcap:
            raise TraceCollectionLimitError(
                f"trace exceeded the {self.config.trace_hardcap}-record limit"
            )
        if any(not self._same_trace_id(record.trace_id, trace_id) for record in records):
            raise SourceQueryError("Tempo returned records from another trace")
        canonical_id = records[0].trace_id
        for record in records:
            self._evidence[record.record_id] = record.evidence or TraceEvidence()
            record.evidence = None
        records.sort(key=lambda item: (item.start_time, item.record_id))
        self._traces[trace_id] = records
        self._traces[canonical_id] = records
        return records

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]:
        start = math.floor(query.from_time.timestamp())
        end = math.ceil(query.to_time.timestamp())
        trace_ids = sorted(self._search_interval(start, max(start + 1, end)))
        if len(trace_ids) > self.config.failure_hardcap:
            raise TraceCollectionLimitError(
                f"failure discovery exceeded {self.config.failure_hardcap} traces"
            )
        traces, failures = self.load_traces(trace_ids)
        if failures:
            raise SourceQueryError(
                f"Tempo could not load {len(failures)} discovered error trace(s)"
            )
        environment = query.environment or self.config.environment
        return sorted(
            (
                record.model_copy(deep=True)
                for records in traces.values()
                for record in records
                if record.severity == "ERROR"
                and query.from_time <= record.start_time < query.to_time
                and (not environment or record.environment == environment)
                and not _is_internal(record)
            ),
            key=lambda item: (item.start_time, item.record_id),
        )

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]:
        requested = sorted(set(trace_ids))
        traces: dict[str, list[TraceRecord]] = {}
        failures: list[TraceLoadFailure] = []

        def load(trace_id: str) -> list[TraceRecord]:
            return self._traces.get(trace_id) or self._fetch_trace(trace_id)

        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(requested) or 1))) as pool:
            futures = {pool.submit(load, trace_id): trace_id for trace_id in requested}
            for future in as_completed(futures):
                trace_id = futures[future]
                try:
                    traces[trace_id] = [
                        record.model_copy(deep=True) for record in future.result()
                    ]
                except Exception as error:
                    failures.append(
                        _failure(
                            self.instance_id,
                            "load_trace",
                            trace_id,
                            error,
                            transient=isinstance(error, self._httpx.TransportError),
                        )
                    )
        return traces, failures

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]:
        evidence: dict[str, TraceEvidence] = {}
        failures: list[TraceLoadFailure] = []
        for record in records:
            try:
                if record.record_id not in self._evidence:
                    self._fetch_trace(record.trace_id)
                evidence[record.record_id] = self._evidence[record.record_id]
            except Exception as error:
                failures.append(
                    _failure(
                        self.instance_id,
                        "hydrate_evidence",
                        record.trace_id,
                        error,
                        record_id=record.record_id,
                        transient=isinstance(error, self._httpx.TransportError),
                    )
                )
        return evidence, failures

    def close(self) -> None:
        self._client.close()


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live Splunk instance before relying on it.
class SplunkTraceSource(_TraceSourceDefaults):
    """Read OpenTelemetry spans written by the official Splunk HEC exporter."""

    provider = "splunk_platform"
    _STRUCTURAL_PATHS = (
        ("_triage_trace_id", "trace_id"),
        ("_triage_span_id", "span_id"),
        ("_triage_parent_span_id", "parent_span_id"),
        ("_triage_name", "name"),
        ("_triage_kind", "kind"),
        ("_triage_start_time", "start_time"),
        ("_triage_end_time", "end_time"),
        ("_triage_status_code", "status.code"),
        ("_triage_status_message", "status.message"),
    )
    _CORE_ATTRIBUTE_FIELDS = (
        "langfuse.observation.type",
        "observation.type",
        "gen_ai.operation.name",
    )
    _CONTEXT_ATTRIBUTE_FIELDS = _CORE_ATTRIBUTE_FIELDS + (
        "trace.name",
        "trace.tags",
        "langfuse.trace.tags",
        "release",
        "triage.internal",
        "thread_id",
        "run_id",
        "lane_id",
        "signature_hash",
        "error.type",
        "status.message",
        "vcs.repository.url.full",
        "vcs.ref.head.revision",
        "vcs.ref.head.name",
        "vcs.ref.type",
    )
    _RESOURCE_FIELDS = (
        "service.name",
        "service.version",
        "deployment.environment.name",
        "deployment.environment",
        "vcs.repository.url.full",
        "vcs.ref.head.revision",
        "vcs.ref.head.name",
        "vcs.ref.type",
    )

    def __init__(
        self,
        config: SplunkSourceConfig,
        *,
        request_gate: Semaphore | None = None,
    ) -> None:
        import httpx

        self.config = config
        self.instance_id = config.instance_id
        self.safe_through = _safe_through(config)
        self._httpx = httpx
        self._client = httpx.Client(
            base_url=config.management_url,
            headers={
                "Authorization": f"Bearer {os.environ[config.token_env]}",
                "Accept": "application/json",
                "User-Agent": "trace-triage/1",
            },
            timeout=config.timeout_seconds,
            verify=config.verify_tls,
        )
        self._gate = request_gate
        self._metrics = _FetchMetrics()
        self._window: tuple[datetime, datetime] | None = None

    def _transient(self, error: Exception) -> bool:
        if isinstance(error, self._httpx.TransportError):
            return True
        return isinstance(error, self._httpx.HTTPStatusError) and (
            error.response.status_code == 429 or error.response.status_code >= 500
        )

    def _request(self, method: str, path: str, **kwargs: Any):
        return _http_request(
            lambda: self._client.request(method, path, **kwargs),
            label=f"Splunk {method} {path}",
            transport_error=self._httpx.TransportError,
            gate=self._gate,
            metrics=self._metrics,
            max_retries=self.config.max_retries,
        )

    def _delete_job(self, sid: str) -> None:
        try:
            self._request("DELETE", f"/services/search/jobs/{quote(sid, safe='')}")
        except Exception:
            logger.warning(
                "splunk_search_job_cleanup_failed",
                extra={"source_instance_id": self.instance_id, "sid": sid},
                exc_info=True,
            )

    def _search(
        self,
        search: str,
        *,
        earliest: datetime | None = None,
        latest: datetime | None = None,
        hardcap: int,
    ) -> list[dict[str, Any]]:
        form: dict[str, Any] = {
            "search": search,
            "exec_mode": "blocking",
            "output_mode": "json",
            "max_count": hardcap,
            "max_time": 0,
        }
        if earliest is not None:
            form["earliest_time"] = f"{earliest.timestamp():.6f}"
        if latest is not None:
            form["latest_time"] = f"{latest.timestamp():.6f}"
        response = self._request(
            "POST",
            "/services/search/jobs",
            data=form,
        )
        try:
            sid = response.json()["sid"]
            if not isinstance(sid, str) or not sid:
                raise TypeError
        except (KeyError, TypeError, ValueError) as error:
            raise SourceQueryError("Splunk returned an invalid search job response") from error

        rows: list[dict[str, Any]] = []
        try:
            offset = 0
            while True:
                count = min(self.config.page_size, hardcap - offset)
                if count <= 0:
                    return rows
                page_response = self._request(
                    "GET",
                    f"/services/search/v2/jobs/{quote(sid, safe='')}/results",
                    params={
                        "output_mode": "json",
                        "count": count,
                        "offset": offset,
                    },
                )
                try:
                    payload = page_response.json()
                    page = payload["results"]
                    if not isinstance(page, list) or any(
                        not isinstance(item, dict) for item in page
                    ):
                        raise TypeError
                    if payload.get("preview") is True:
                        raise SourceQueryError(
                            "Splunk returned preview rather than final results"
                        )
                    if (
                        payload.get("init_offset") is not None
                        and int(payload["init_offset"]) != offset
                    ):
                        raise SourceQueryError("Splunk result offset did not advance")
                except (KeyError, TypeError, ValueError) as error:
                    raise SourceQueryError(
                        "Splunk returned an invalid search results page"
                    ) from error
                rows.extend(page)
                self._metrics.page(len(page))
                if len(rows) > hardcap:
                    raise TraceCollectionLimitError(
                        f"Splunk search exceeded the {hardcap}-record limit"
                    )
                if len(page) < count:
                    return rows
                offset += len(page)
        finally:
            self._delete_job(sid)

    @staticmethod
    def _literal(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    def _pipeline(
        self,
        *,
        context: bool = False,
        evidence: bool = False,
    ) -> tuple[str, list[str]]:
        search = f"search index={self._literal(self.config.index)}"
        if self.config.sourcetype:
            search += f" sourcetype={self._literal(self.config.sourcetype)}"
        fields = [alias for alias, _ in self._STRUCTURAL_PATHS]
        for alias, path in self._STRUCTURAL_PATHS:
            search += f" | spath output={alias} path={path}"

        search += " | spath output=_triage_attributes path=attributes"
        attribute_fields = (
            self._CONTEXT_ATTRIBUTE_FIELDS if context else self._CORE_ATTRIBUTE_FIELDS
        )
        attribute_assignments = [
            f"_triage_attribute_{index}=json_extract_exact("
            f"_triage_attributes, {self._literal(key)})"
            for index, key in enumerate(attribute_fields)
        ]
        if attribute_assignments:
            search += " | eval " + ", ".join(attribute_assignments)
            fields.extend(
                f"_triage_attribute_{index}"
                for index in range(len(attribute_fields))
            )

        if context:
            assignments = [
                f"_triage_resource_{index}='{field}'"
                for index, field in enumerate(self._RESOURCE_FIELDS)
            ]
            search += " | eval " + ", ".join(assignments)
            fields.extend(
                f"_triage_resource_{index}"
                for index in range(len(self._RESOURCE_FIELDS))
            )
        if evidence:
            search += " | spath output=_triage_events path=events"
            fields.extend(("_triage_attributes", "_triage_events"))
        return search, fields

    @staticmethod
    def _finish(search: str, fields: Sequence[str]) -> str:
        return (
            f"{search} | fields {' '.join(fields)}"
            " | sort 0 _triage_start_time _triage_trace_id _triage_span_id"
        )

    @staticmethod
    def _one(value: Any) -> Any:
        return value[0] if isinstance(value, list) and value else value

    @classmethod
    def _json_value(cls, value: Any) -> Any:
        value = cls._one(value)
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value

    @classmethod
    def _time(cls, value: Any) -> datetime:
        value = cls._one(value)
        if isinstance(value, bool):
            raise SourceQueryError("Splunk span is missing a valid timestamp")
        try:
            return datetime.fromtimestamp(int(value) / 1_000_000_000, tz=timezone.utc)
        except (TypeError, OverflowError, OSError, ValueError) as error:
            raise SourceQueryError("Splunk returned an invalid span timestamp") from error

    def _map(self, row: dict[str, Any], *, evidence: bool = False) -> TraceRecord:
        trace_id = _text(self._one(row.get("_triage_trace_id")))
        span_id = _text(self._one(row.get("_triage_span_id")))
        if not trace_id or not span_id:
            raise SourceQueryError("Splunk span is missing trace_id or span_id")

        attributes = _mapping(self._json_value(row.get("_triage_attributes")))
        for index, key in enumerate(self._CONTEXT_ATTRIBUTE_FIELDS):
            value = self._json_value(row.get(f"_triage_attribute_{index}"))
            if value is not None:
                attributes[key] = value
        resource = {
            field: value
            for index, field in enumerate(self._RESOURCE_FIELDS)
            if (value := self._json_value(row.get(f"_triage_resource_{index}")))
            is not None
        }
        events = (
            _event_list(self._json_value(row.get("_triage_events")))
            if evidence
            else []
        )
        status_code = str(
            self._one(row.get("_triage_status_code")) or "UNSET"
        ).upper()
        status = {
            "code": status_code,
            "message": self._one(row.get("_triage_status_message")),
        }
        start = self._time(row.get("_triage_start_time"))
        end_value = self._one(row.get("_triage_end_time"))
        end = self._time(end_value) if end_value not in (None, "") else None
        parent_span_id = _text(self._one(row.get("_triage_parent_span_id")))
        record = TraceRecord(
            source_instance_id=self.instance_id,
            record_id=f"{trace_id}:{span_id}",
            trace_id=trace_id,
            span_id=span_id,
            parent_record_id=parent_span_id,
            operation_type=_operation_type(
                attributes,
                _text(self._one(row.get("_triage_kind"))) or "SPAN",
            ),
            name=_text(self._one(row.get("_triage_name"))),
            kind=_text(self._one(row.get("_triage_kind"))),
            start_time=start,
            end_time=end,
            status_code=status_code,
            status_message=_status_message(status, attributes, events),
            severity="ERROR" if status_code.endswith("ERROR") else "DEFAULT",
            is_root_observation=not bool(parent_span_id),
            version=_text(resource.get("service.version")),
            environment=_text(
                resource.get("deployment.environment.name")
                or resource.get("deployment.environment")
            ),
            trace_name=_text(attributes.get("trace.name")),
            tags=_tags(attributes),
            release=_text(
                attributes.get("release") or resource.get("service.version")
            ),
            attributes=attributes,
            resource_attributes=resource,
            events=events,
        )
        if evidence:
            exception_type, exception_message, stacktrace = _exception(events)
            record.evidence = TraceEvidence(
                input=(
                    attributes.get("input")
                    if "input" in attributes
                    else attributes.get("langfuse.observation.input")
                ),
                output=(
                    attributes.get("output")
                    if "output" in attributes
                    else attributes.get("langfuse.observation.output")
                ),
                metadata={**attributes, "resourceAttributes": resource},
                exception_type=exception_type,
                exception_message=exception_message,
                exception_stacktrace=stacktrace,
            )
        return record

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]:
        margin = timedelta(seconds=self.config.trace_time_margin_seconds)
        self._window = (query.from_time - margin, query.to_time + margin)
        search, fields = self._pipeline(context=True)
        internal_index = self._CONTEXT_ATTRIBUTE_FIELDS.index("triage.internal")
        search += (
            ' | where upper(_triage_status_code) IN ("ERROR", "STATUS_CODE_ERROR")'
        )
        search += (
            " | where coalesce(lower(tostring(_triage_attribute_"
            f"{internal_index})), \"false\")!=\"true\""
        )
        environment = query.environment or self.config.environment
        if environment:
            environment_indexes = [
                self._RESOURCE_FIELDS.index("deployment.environment.name"),
                self._RESOURCE_FIELDS.index("deployment.environment"),
            ]
            search += (
                " | where coalesce("
                + ", ".join(
                    f"_triage_resource_{index}" for index in environment_indexes
                )
                + f")={self._literal(environment)}"
            )
        search += (
            " | dedup _triage_trace_id _triage_span_id"
            f" | head {self.config.failure_hardcap + 1}"
        )
        rows = self._search(
            self._finish(search, fields),
            earliest=query.from_time,
            latest=query.to_time,
            hardcap=self.config.failure_hardcap + 1,
        )
        if len(rows) > self.config.failure_hardcap:
            raise TraceCollectionLimitError(
                f"failure discovery exceeded {self.config.failure_hardcap} records"
            )
        records = [self._map(row) for row in rows]
        return sorted(
            (
                record
                for record in records
                if record.severity == "ERROR"
                and query.from_time <= record.start_time < query.to_time
                and (not environment or record.environment == environment)
                and not _is_internal(record)
            ),
            key=lambda item: (item.start_time, item.record_id),
        )

    def _load_batch(self, trace_ids: Sequence[str]) -> list[TraceRecord]:
        search, fields = self._pipeline()
        values = ", ".join(self._literal(trace_id) for trace_id in trace_ids)
        count_field = "_triage_trace_count"
        search += (
            f" | where in(_triage_trace_id, {values})"
            " | dedup _triage_trace_id _triage_span_id"
            f" | streamstats count AS {count_field} BY _triage_trace_id"
            f" | where {count_field}<={self.config.trace_hardcap + 1}"
        )
        rows = self._search(
            self._finish(search, [*fields, count_field]),
            earliest=self._window[0] if self._window else None,
            latest=self._window[1] if self._window else None,
            hardcap=len(trace_ids) * (self.config.trace_hardcap + 1),
        )
        if any(
            int(self._one(row.get(count_field)) or 0) > self.config.trace_hardcap
            for row in rows
        ):
            raise TraceCollectionLimitError(
                f"trace exceeded the {self.config.trace_hardcap}-record limit"
            )
        records = [self._map(row) for row in rows]
        if any(record.trace_id not in trace_ids for record in records):
            raise SourceQueryError("Splunk returned records from another trace")
        return records

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]:
        requested = sorted(set(trace_ids))
        traces: dict[str, list[TraceRecord]] = {trace_id: [] for trace_id in requested}
        failures: list[TraceLoadFailure] = []
        batches = list(_chunks(requested, self.config.batch_size))
        with ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, len(batches) or 1))
        ) as pool:
            futures = {pool.submit(self._load_batch, batch): batch for batch in batches}
            for future in as_completed(futures):
                batch = futures[future]
                try:
                    for record in future.result():
                        traces[record.trace_id].append(record)
                except Exception as error:
                    failures.extend(
                        _failure(
                            self.instance_id,
                            "load_trace",
                            trace_id,
                            error,
                            transient=self._transient(error),
                        )
                        for trace_id in batch
                    )
        for records in traces.values():
            records.sort(key=lambda item: (item.start_time, item.record_id))
        return {trace_id: records for trace_id, records in traces.items() if records}, failures

    def _evidence_batch(self, records: Sequence[TraceRecord]) -> list[TraceRecord]:
        search, fields = self._pipeline(context=True, evidence=True)
        predicates = [
            "(_triage_trace_id="
            f"{self._literal(record.trace_id)} AND _triage_span_id="
            f"{self._literal(record.span_id or '')})"
            for record in records
        ]
        search += (
            " | where "
            + " OR ".join(predicates)
            + " | dedup _triage_trace_id _triage_span_id"
            + f" | head {len(records)}"
        )
        rows = self._search(
            self._finish(search, fields),
            earliest=self._window[0] if self._window else None,
            latest=self._window[1] if self._window else None,
            hardcap=len(records),
        )
        return [self._map(row, evidence=True) for row in rows]

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]:
        by_id = {record.record_id: record for record in records}
        evidence: dict[str, TraceEvidence] = {}
        failures: list[TraceLoadFailure] = []
        record_list = sorted(by_id.values(), key=lambda item: item.record_id)
        for start in range(0, len(record_list), self.config.batch_size):
            batch = record_list[start : start + self.config.batch_size]
            try:
                for record in self._evidence_batch(batch):
                    if record.record_id in by_id:
                        evidence[record.record_id] = record.evidence or TraceEvidence()
            except Exception as error:
                failures.extend(
                    _failure(
                        self.instance_id,
                        "hydrate_evidence",
                        record.trace_id,
                        error,
                        record_id=record.record_id,
                        transient=self._transient(error),
                    )
                    for record in batch
                )
        failures.extend(
            _failure(
                self.instance_id,
                "hydrate_evidence",
                by_id[record_id].trace_id,
                SourceQueryError("Splunk span disappeared during evidence hydration"),
                record_id=record_id,
            )
            for record_id in by_id.keys() - evidence.keys()
            if not any(failure.record_id == record_id for failure in failures)
        )
        return evidence, failures

    def close(self) -> None:
        self._client.close()


# Not in production yet: only the Langfuse source is deployed. Kept for provider-agnostic support; verify against a live LangSmith project before relying on it.
class LangSmithTraceSource(_TraceSourceDefaults):
    provider = "langsmith"
    _STRUCTURAL_FIELDS = [
        "ID",
        "NAME",
        "RUN_TYPE",
        "STATUS",
        "START_TIME",
        "END_TIME",
        "ERROR",
        "ERROR_PREVIEW",
        "EXTRA",
        "METADATA",
        "EVENTS",
        "PARENT_RUN_IDS",
        "PROJECT_ID",
        "TRACE_ID",
        "DOTTED_ORDER",
        "IS_ROOT",
        "TAGS",
        "APP_PATH",
    ]

    def __init__(
        self,
        config: LangSmithSourceConfig,
        *,
        request_gate: Semaphore | None = None,
    ) -> None:
        try:
            from langsmith import Client
            from langsmith.utils import LangSmithConnectionError, LangSmithRateLimitError
            from urllib3.util import Retry
        except ImportError as error:
            raise SourceDependencyError(
                "LangSmith source support requires: pip install langsmith"
            ) from error
        retry = Retry(
            total=config.max_retries,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            respect_retry_after_header=True,
        )
        self.config = config
        self.instance_id = config.instance_id
        self.safe_through = _safe_through(config)
        self._client = Client(
            api_url=config.api_url,
            api_key=os.environ[config.api_key_env],
            workspace_id=config.workspace_id,
            timeout_ms=int(config.timeout_seconds * 1000),
            retry_config=retry,
        )
        self._runs = self._client.runs
        self._transient_errors = (LangSmithConnectionError, LangSmithRateLimitError)
        self._gate = request_gate
        self._metrics = _FetchMetrics()

    def _page(self, **query: Any):
        gate_started = time.perf_counter()
        with self._gate or nullcontext():
            gate_wait = time.perf_counter() - gate_started if self._gate else 0.0
            started = time.perf_counter()
            try:
                page = self._runs.query(**query)
            except Exception:
                self._metrics.attempt(time.perf_counter() - started, gate_wait, False)
                raise
            self._metrics.attempt(time.perf_counter() - started, gate_wait, True)
        items = list(page.items)
        self._metrics.page(len(items))
        return items, page.next_cursor

    def _collect(self, *, hardcap: int, **query: Any) -> list[Any]:
        items: list[Any] = []
        cursor = None
        while True:
            page, next_cursor = self._page(cursor=cursor, **query)
            items.extend(page)
            if len(items) > hardcap:
                raise TraceCollectionLimitError(
                    f"LangSmith query exceeded the {hardcap}-record limit"
                )
            if not next_cursor:
                return items
            if next_cursor == cursor:
                raise SourceQueryError("LangSmith cursor did not advance")
            cursor = next_cursor

    def _map(self, run: Any, *, evidence: bool = False) -> TraceRecord:
        metadata = _mapping(getattr(run, "metadata", None))
        extra = _mapping(getattr(run, "extra", None))
        attributes = {**_mapping(extra.get("metadata")), **metadata}
        resource = _resource_attributes(
            attributes.get("resourceAttributes") or extra.get("resourceAttributes")
        )
        events = [
            TraceEvent(
                name=str(getattr(event, "name", None) or "event"),
                timestamp=getattr(event, "time", None),
                attributes=_mapping(getattr(event, "kwargs", None)),
            )
            for event in (getattr(run, "events", None) or [])
        ]
        parent_ids = list(getattr(run, "parent_run_ids", None) or [])
        status = str(getattr(run, "status", None) or "UNSET").upper()
        error = _text(getattr(run, "error", None)) or _text(
            getattr(run, "error_preview", None)
        )
        trace_id = str(getattr(run, "trace_id", None) or run.id)
        return TraceRecord(
            source_instance_id=self.instance_id,
            record_id=str(run.id),
            trace_id=trace_id,
            span_id=str(run.id),
            parent_record_id=parent_ids[-1] if parent_ids else None,
            operation_type=str(getattr(run, "run_type", None) or "SPAN").upper(),
            name=_text(getattr(run, "name", None)),
            start_time=_utc(getattr(run, "start_time", None)),
            end_time=(
                _utc(getattr(run, "end_time", None))
                if getattr(run, "end_time", None)
                else None
            ),
            status_code=status,
            status_message=error,
            severity="ERROR" if status == "ERROR" or error else "DEFAULT",
            is_root_observation=bool(getattr(run, "is_root", not parent_ids)),
            version=_text(attributes.get("service.version") or attributes.get("version")),
            environment=_text(
                attributes.get("deployment.environment.name")
                or attributes.get("deployment.environment")
                or attributes.get("environment")
            ),
            trace_name=_text(attributes.get("trace.name")),
            tags=[str(tag) for tag in (getattr(run, "tags", None) or [])],
            release=_text(attributes.get("release")),
            attributes=attributes,
            resource_attributes=resource,
            events=events,
            evidence=(
                TraceEvidence(
                    input=getattr(run, "inputs", None),
                    output=getattr(run, "outputs", None),
                    metadata={**attributes, "resourceAttributes": resource},
                    exception_message=error,
                )
                if evidence
                else None
            ),
        )

    def discover_failures(self, query: TraceQuery) -> list[TraceRecord]:
        runs = self._collect(
            hardcap=self.config.failure_hardcap,
            project_ids=[self.config.project_id],
            min_start_time=query.from_time,
            max_start_time=query.to_time,
            has_error=True,
            page_size=self.config.page_size,
            selects=self._STRUCTURAL_FIELDS,
        )
        environment = query.environment or self.config.environment
        records = (self._map(run) for run in runs)
        return sorted(
            (
                record
                for record in records
                if (not environment or record.environment == environment)
                and not _is_internal(record)
            ),
            key=lambda item: (item.start_time, item.record_id),
        )

    def _load_trace(self, trace_id: str) -> list[TraceRecord]:
        runs = self._collect(
            hardcap=self.config.trace_hardcap,
            project_ids=[self.config.project_id],
            trace_id=trace_id,
            page_size=self.config.page_size,
            selects=self._STRUCTURAL_FIELDS,
        )
        records = [self._map(run) for run in runs]
        if any(record.trace_id != trace_id for record in records):
            raise SourceQueryError("LangSmith returned records from another trace")
        return sorted(records, key=lambda item: (item.start_time, item.record_id))

    def load_traces(
        self, trace_ids: Iterable[str], *, max_workers: int = 4
    ) -> tuple[dict[str, list[TraceRecord]], list[TraceLoadFailure]]:
        requested = sorted(set(trace_ids))
        traces: dict[str, list[TraceRecord]] = {}
        failures: list[TraceLoadFailure] = []
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(requested) or 1))) as pool:
            futures = {pool.submit(self._load_trace, trace_id): trace_id for trace_id in requested}
            for future in as_completed(futures):
                trace_id = futures[future]
                try:
                    records = future.result()
                    if not records:
                        raise SourceQueryError("LangSmith trace has no runs")
                    traces[trace_id] = records
                except Exception as error:
                    failures.append(
                        _failure(
                            self.instance_id,
                            "load_trace",
                            trace_id,
                            error,
                            transient=isinstance(error, self._transient_errors),
                        )
                    )
        return traces, failures

    def hydrate_evidence(
        self, records: Sequence[TraceRecord]
    ) -> tuple[dict[str, TraceEvidence], list[TraceLoadFailure]]:
        by_id = {record.record_id: record for record in records}
        evidence: dict[str, TraceEvidence] = {}
        failures: list[TraceLoadFailure] = []
        fields = self._STRUCTURAL_FIELDS + ["INPUTS", "OUTPUTS"]
        for batch in _chunks(sorted(by_id), self.config.batch_size):
            try:
                runs = self._collect(
                    hardcap=len(batch),
                    project_ids=[self.config.project_id],
                    ids=batch,
                    page_size=min(self.config.page_size, len(batch)),
                    selects=fields,
                )
                for run in runs:
                    record = self._map(run, evidence=True)
                    if record.record_id in by_id:
                        evidence[record.record_id] = record.evidence or TraceEvidence()
            except Exception as error:
                failures.extend(
                    _failure(
                        self.instance_id,
                        "hydrate_evidence",
                        by_id[record_id].trace_id,
                        error,
                        record_id=record_id,
                        transient=isinstance(error, self._transient_errors),
                    )
                    for record_id in batch
                )
        failures.extend(
            _failure(
                self.instance_id,
                "hydrate_evidence",
                by_id[record_id].trace_id,
                SourceQueryError("LangSmith run disappeared during evidence hydration"),
                record_id=record_id,
            )
            for record_id in by_id.keys() - evidence.keys()
            if not any(failure.record_id == record_id for failure in failures)
        )
        return evidence, failures

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()


def _retry_delay(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), 30.0)
        except ValueError:
            pass
    # Deterministic per-process jitter prevents synchronized clients without a dependency.
    return min(0.25 * (2**attempt) + ((time.monotonic_ns() % 100) / 1000), 8.0)


def _http_request(
    request: Callable[[], Any],
    *,
    label: str,
    transport_error: type[Exception],
    gate: Semaphore | None,
    metrics: _FetchMetrics,
    max_retries: int,
) -> Any:
    for attempt in range(max_retries + 1):
        gate_started = time.perf_counter()
        retry_after = None
        try:
            with gate or nullcontext():
                gate_wait = time.perf_counter() - gate_started if gate else 0.0
                started = time.perf_counter()
                successful = False
                try:
                    response = request()
                    successful = response.status_code < 400
                finally:
                    metrics.attempt(
                        time.perf_counter() - started, gate_wait, successful
                    )
            if successful:
                return response
            if response.status_code != 429 and response.status_code < 500:
                raise SourceQueryError(
                    f"{label} failed with HTTP {response.status_code}: "
                    f"{response.text[:500]}"
                )
            if attempt == max_retries:
                response.raise_for_status()
            retry_after = response.headers.get("Retry-After")
        except transport_error:
            if attempt == max_retries:
                raise
        started = time.perf_counter()
        time.sleep(_retry_delay(attempt, retry_after))
        metrics.retry(time.perf_counter() - started)
    raise AssertionError("unreachable")


def create_trace_source(
    config: TelemetrySource,
    *,
    request_gate: Semaphore | None = None,
) -> TraceSource:
    """Create one of the six supported direct provider readers."""

    if isinstance(config, LangfuseSourceConfig):
        return LangfuseTraceSource(config, request_gate=request_gate)
    if isinstance(config, DatabricksSourceConfig):
        return DatabricksTraceSource(config, request_gate=request_gate)
    if isinstance(config, SnowflakeSourceConfig):
        return SnowflakeTraceSource(config, request_gate=request_gate)
    if isinstance(config, TempoSourceConfig):
        return TempoTraceSource(config, request_gate=request_gate)
    if isinstance(config, LangSmithSourceConfig):
        return LangSmithTraceSource(config, request_gate=request_gate)
    if isinstance(config, SplunkSourceConfig):
        return SplunkTraceSource(config, request_gate=request_gate)
    raise TypeError(f"unsupported telemetry source config: {type(config).__name__}")
