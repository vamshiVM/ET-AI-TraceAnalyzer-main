from datetime import datetime, timedelta, timezone
import json
from threading import Lock
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import (
    ResourceSpans,
    ScopeSpans,
    Span,
    Status,
)
import pytest

from src.config.settings import (
    DatabricksSourceConfig,
    LangfuseSourceConfig,
    LangSmithSourceConfig,
    SnowflakeSourceConfig,
    SplunkSourceConfig,
    TempoSourceConfig,
)
from src.data.data_models import INTERNAL_TRACE_TAG, TraceEvidence, TraceReference, map_observation_to_trace_record
from src.data.trace_sources import (
    DatabricksTraceSource,
    LangfuseTraceSource,
    LangSmithTraceSource,
    SnowflakeTraceSource,
    SplunkTraceSource,
    SourceQueryError,
    TraceCollectionLimitError,
    TraceQuery,
    TempoTraceSource,
    _FetchMetrics,
    _is_internal,
)
from src.data.tracing import run_tracing_pipeline, serialize_episode_task


class _TransportError(Exception):
    pass


class _ApiError(Exception):
    def __init__(self, status_code=400, body=None):
        self.status_code = status_code
        self.body = body


def _langfuse_config(**updates):
    values = {
        "type": "langfuse",
        "instance_id": "source-one",
        "host": "https://langfuse.example",
        "project_id": "project-one",
        "public_key_env": "SOURCE_PUBLIC",
        "secret_key_env": "SOURCE_SECRET",
        "max_retries": 0,
    }
    values.update(updates)
    return LangfuseSourceConfig(**values)


def _langfuse_source(api, **config_updates):
    source = object.__new__(LangfuseTraceSource)
    source.config = _langfuse_config(**config_updates)
    source.instance_id = source.config.instance_id
    source._api = api
    source._api_error = _ApiError
    source._transport_error = _TransportError
    source._gate = None
    source._metrics = _FetchMetrics()
    return source


def _observation(
    record_id,
    started,
    *,
    project_id="project-one",
    level="ERROR",
    status_message="boom",
    parent=None,
    operation_type="TOOL",
    name="grep_file",
    metadata=None,
    tags=None,
):
    return SimpleNamespace(
        project_id=project_id,
        id=record_id,
        trace_id="trace-1",
        parent_observation_id=parent,
        type=operation_type,
        name=name,
        start_time=started,
        end_time=started + timedelta(milliseconds=10),
        status_message=status_message,
        level=level,
        is_root_observation=parent is None,
        version="1.2.3",
        environment="production",
        trace_name="workflow",
        tags=["application"] if tags is None else tags,
        release="1.2.3",
        input={"pattern": "needle"},
        output=None,
        metadata=metadata or {},
    )


def test_langfuse_uses_narrow_bounded_discovery_then_representative_io():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    error = _observation(
        "error",
        started,
        metadata={
            "vcs.repository.url.full": "https://github.com/example/repo",
            "resourceAttributes": {"service.version": "1.2.3"},
        },
    )
    calls = []

    def get_many(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(data=[error], meta=SimpleNamespace(cursor=None))

    source = _langfuse_source(
        SimpleNamespace(observations=SimpleNamespace(get_many=get_many))
    )
    query = TraceQuery(started - timedelta(minutes=1), started + timedelta(minutes=1))

    records = source.discover_failures(query)

    assert [record.record_id for record in records] == ["error"]
    assert records[0].evidence is None
    assert [call["fields"] for call in calls] == [
        "core,basic",
        "core,basic,metadata,trace_context",
    ]
    assert all("io" not in call["fields"] for call in calls)
    filters = json.loads(calls[0]["filter"])
    assert any(item["column"] == "level" and item["value"] == "ERROR" for item in filters)

    evidence, failures = source.hydrate_evidence(records)

    assert failures == []
    assert evidence["error"].input == {"pattern": "needle"}
    assert calls[-1]["fields"] == "core,basic,io,metadata,trace_context"
    hydration_filters = json.loads(calls[1]["filter"])
    assert [item["column"] for item in hydration_filters] == [
        "id",
        "startTime",
        "startTime",
    ]


def test_langfuse_splits_timed_out_record_hydration():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    observations = {
        f"error-{index}": _observation(
            f"error-{index}", started + timedelta(seconds=index)
        )
        for index in range(4)
    }
    batch_sizes = []

    def get_many(**kwargs):
        filters = json.loads(kwargs["filter"])
        ids = next(item["value"] for item in filters if item["column"] == "id")
        batch_sizes.append(len(ids))
        if len(ids) > 2:
            raise _ApiError(422, {"error": "Request timed out"})
        return SimpleNamespace(
            data=[observations[record_id] for record_id in ids],
            meta=SimpleNamespace(cursor=None),
        )

    source = _langfuse_source(
        SimpleNamespace(observations=SimpleNamespace(get_many=get_many)),
        evidence_batch_size=4,
    )

    evidence, failures = source.hydrate_evidence(
        [map_observation_to_trace_record(observation) for observation in observations.values()]
    )

    assert failures == []
    assert sorted(evidence) == sorted(observations)
    assert batch_sizes == [4, 2, 2]
    assert source.stats()["retry_count"] == 1


def test_langfuse_failed_evidence_batch_drops_only_its_own_records():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    observations = {f"error-{i}": _observation(f"error-{i}", started + timedelta(seconds=i)) for i in range(4)}

    def get_many(**kwargs):
        ids = next(item["value"] for item in json.loads(kwargs["filter"]) if item["column"] == "id")
        if "error-3" in ids:
            raise _ApiError(400, {"error": "bad request"})
        return SimpleNamespace(data=[observations[i] for i in ids], meta=SimpleNamespace(cursor=None))

    source = _langfuse_source(SimpleNamespace(observations=SimpleNamespace(get_many=get_many)), evidence_batch_size=2)
    evidence, failures = source.hydrate_evidence([map_observation_to_trace_record(o) for o in observations.values()])

    assert sorted(evidence) == ["error-0", "error-1"]
    assert sorted(f.record_id for f in failures) == ["error-2", "error-3"]


def test_langfuse_discovery_excludes_the_triage_own_traces():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    filters = []

    def get_many(**kwargs):
        filters.append(json.loads(kwargs["filter"]))
        return SimpleNamespace(data=[], meta=SimpleNamespace(cursor=None))

    source = _langfuse_source(SimpleNamespace(observations=SimpleNamespace(get_many=get_many)))
    source.discover_failures(TraceQuery(from_time=started, to_time=started + timedelta(hours=6)))

    assert {"type": "arrayOptions", "column": "traceTags", "operator": "none of", "value": [INTERNAL_TRACE_TAG]} in filters[0]
    record = map_observation_to_trace_record(_observation("e", started))
    record.attributes = {"triage.internal": "true"}
    assert _is_internal(record)


def test_langfuse_cursor_dedupes_sorts_and_enforces_project_and_hardcap():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    first = _observation("first", started, level="DEFAULT", status_message=None)
    second = _observation(
        "second", started + timedelta(seconds=1), level="DEFAULT", status_message=None
    )
    third = _observation(
        "third", started + timedelta(seconds=2), level="DEFAULT", status_message=None
    )
    pages = {
        None: SimpleNamespace(data=[second, first], meta=SimpleNamespace(cursor="next")),
        "next": SimpleNamespace(data=[second, third], meta=SimpleNamespace(cursor=None)),
    }
    calls = []

    def get_many(**kwargs):
        calls.append(kwargs)
        return pages[kwargs["cursor"]]

    source = _langfuse_source(
        SimpleNamespace(observations=SimpleNamespace(get_many=get_many)),
        page_size=2,
    )
    records = source._load_trace("trace-1")
    assert [record.record_id for record in records] == ["first", "second", "third"]
    assert [call["cursor"] for call in calls] == [None, "next"]
    assert all(call["fields"] == "core,basic,usage" for call in calls)

    wrong = _observation("wrong", started, project_id="other")
    source._api = SimpleNamespace(
        observations=SimpleNamespace(
            get_many=lambda **_kwargs: SimpleNamespace(
                data=[wrong], meta=SimpleNamespace(cursor=None)
            )
        )
    )
    with pytest.raises(SourceQueryError, match="outside the configured project"):
        source._fetch(fields="core,basic", label="test")

    source._api = SimpleNamespace(
        observations=SimpleNamespace(
            get_many=lambda **_kwargs: SimpleNamespace(
                data=[first, second], meta=SimpleNamespace(cursor=None)
            )
        )
    )
    with pytest.raises(TraceCollectionLimitError):
        source._fetch(fields="core,basic", label="test", hardcap=1)


def test_langfuse_splits_windows_when_the_backend_query_times_out():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    calls = []

    def get_many(**kwargs):
        filters = json.loads(kwargs["filter"])
        bounds = {
            item["operator"]: datetime.fromisoformat(item["value"])
            for item in filters
            if item["column"] == "startTime"
        }
        calls.append((bounds[">="], bounds["<"]))
        if bounds["<"] - bounds[">="] > timedelta(seconds=2):
            raise _ApiError(422, {"error": "Request timed out"})
        record = _observation(
            f"error-{len(calls)}",
            bounds[">="],
        )
        return SimpleNamespace(data=[record], meta=SimpleNamespace(cursor=None))

    source = _langfuse_source(
        SimpleNamespace(observations=SimpleNamespace(get_many=get_many))
    )
    source._add_context = lambda records: list(records)
    records = source.discover_failures(
        TraceQuery(started, started + timedelta(seconds=4))
    )

    assert len(records) == 2
    assert calls == [
        (started, started + timedelta(seconds=4)),
        (started, started + timedelta(seconds=2)),
        (started + timedelta(seconds=2), started + timedelta(seconds=4)),
    ]
    assert source.stats()["retry_count"] == 1


def _otel_payload(started: datetime) -> bytes:
    span = Span(
        trace_id=bytes.fromhex("1" * 32),
        span_id=bytes.fromhex("2" * 16),
        name="grep_file",
        start_time_unix_nano=int(started.timestamp() * 1_000_000_000),
        end_time_unix_nano=int(
            (started + timedelta(milliseconds=10)).timestamp() * 1_000_000_000
        ),
        status=Status(code=Status.STATUS_CODE_ERROR, message="boom"),
        attributes=[
            KeyValue(
                key="langfuse.observation.type",
                value=AnyValue(string_value="tool"),
            ),
            KeyValue(key="input", value=AnyValue(string_value='{"pattern":"needle"}')),
            KeyValue(
                key="deployment.environment.name",
                value=AnyValue(string_value="production"),
            ),
        ],
    )
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(
                    attributes=[
                        KeyValue(
                            key="service.version",
                            value=AnyValue(string_value="1.2.3"),
                        )
                    ]
                ),
                scope_spans=[ScopeSpans(spans=[span])],
            )
        ]
    )
    return request.SerializeToString()


def test_tempo_uses_traceql_then_caches_otlp_trace_for_progressive_hydration():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    trace_id = "1" * 32
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, dict(request.url.params), request.headers["accept"]))
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": [{"traceID": trace_id}]})
        return httpx.Response(
            200,
            content=_otel_payload(started),
            headers={"Content-Type": "application/protobuf"},
        )

    source = TempoTraceSource(
        TempoSourceConfig(
            type="tempo",
            instance_id="tempo-one",
            endpoint="https://tempo.example",
            settling_seconds=0,
            max_retries=0,
            trace_url_template="https://grafana.example/explore/{trace_id}",
        )
    )
    source._client.close()
    source._client = httpx.Client(
        base_url="https://tempo.example",
        transport=httpx.MockTransport(handler),
    )
    query = TraceQuery(
        started - timedelta(minutes=1),
        started + timedelta(minutes=1),
        environment="production",
    )

    failures = source.discover_failures(query)
    traces, load_failures = source.load_traces([trace_id])
    evidence, evidence_failures = source.hydrate_evidence(failures)

    assert [record.record_id for record in failures] == [f"{trace_id}:{'2' * 16}"]
    assert failures[0].evidence is None
    assert load_failures == evidence_failures == []
    assert traces[trace_id][0].evidence is None
    assert evidence[failures[0].record_id].input == {"pattern": "needle"}
    assert [path for path, _, _ in calls] == ["/api/search", f"/api/traces/{trace_id}"]
    assert calls[0][1]["q"] == "{ status = error }"
    assert calls[1][2] == "application/protobuf"
    source.close()


def test_tempo_splits_saturated_search_windows_instead_of_dropping_traces():
    source = object.__new__(TempoTraceSource)
    source.config = TempoSourceConfig(
        type="tempo",
        instance_id="tempo-one",
        endpoint="https://tempo.example",
        search_limit=2,
    )
    calls = []

    def search(start, end, *, limit=None):
        calls.append((start, end, limit))
        if (start, end) == (0, 4):
            return ["trace-one", "trace-two"]
        return ["trace-one"] if start == 0 else ["trace-two"]

    source._search_once = search

    assert source._search_interval(0, 4) == {"trace-one", "trace-two"}
    assert calls == [(0, 4, None), (0, 2, None), (2, 4, None)]


def test_splunk_uses_blocking_search_jobs_pages_results_and_cleans_up(monkeypatch):
    monkeypatch.setenv("SOURCE_SPLUNK_TOKEN", "secret-token")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["authorization"] == "Bearer secret-token"
        if request.method == "POST":
            return httpx.Response(201, json={"sid": "job/one"})
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        offset = int(request.url.params["offset"])
        if offset == 0 and sum(call.method == "GET" for call in calls) == 1:
            return httpx.Response(503, headers={"Retry-After": "0"})
        rows = [{"row": "one"}, {"row": "two"}] if offset == 0 else [{"row": "three"}]
        return httpx.Response(
            200,
            json={"preview": False, "init_offset": offset, "results": rows},
        )

    source = SplunkTraceSource(
        SplunkSourceConfig(
            type="splunk_platform",
            instance_id="splunk-one",
            management_url="https://splunk.example:8089",
            token_env="SOURCE_SPLUNK_TOKEN",
            index="otel_traces",
            page_size=2,
            max_retries=1,
        )
    )
    source._client.close()
    source._client = httpx.Client(
        base_url="https://splunk.example:8089",
        headers={"Authorization": "Bearer secret-token"},
        transport=httpx.MockTransport(handler),
    )
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)

    rows = source._search(
        "search index=otel_traces | head 3",
        earliest=started,
        latest=started + timedelta(minutes=1),
        hardcap=3,
    )

    assert [row["row"] for row in rows] == ["one", "two", "three"]
    assert [request.method for request in calls] == [
        "POST",
        "GET",
        "GET",
        "GET",
        "DELETE",
    ]
    assert [request.url.raw_path.decode().split("?", 1)[0] for request in calls] == [
        "/services/search/jobs",
        "/services/search/v2/jobs/job%2Fone/results",
        "/services/search/v2/jobs/job%2Fone/results",
        "/services/search/v2/jobs/job%2Fone/results",
        "/services/search/jobs/job%2Fone",
    ]
    form = parse_qs(calls[0].content.decode())
    assert form["exec_mode"] == ["blocking"]
    assert form["output_mode"] == ["json"]
    assert form["max_count"] == ["3"]
    assert form["max_time"] == ["0"]
    assert [request.url.params.get("offset") for request in calls[1:4]] == [
        "0",
        "0",
        "2",
    ]
    assert [request.url.params.get("count") for request in calls[1:4]] == ["2", "2", "1"]
    assert source.stats()["retry_count"] == 1
    source.close()


def test_splunk_maps_official_hec_spans_with_progressive_evidence(monkeypatch):
    monkeypatch.setenv("SOURCE_SPLUNK_TOKEN", "secret-token")
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    trace_id = "1" * 32
    root_span_id = "2" * 16
    error_span_id = "3" * 16

    def row(span_id, *, parent=None, status="Unset", context=False, evidence=False):
        result = {
            "_triage_trace_id": trace_id,
            "_triage_span_id": span_id,
            "_triage_parent_span_id": parent or "",
            "_triage_name": "grep_file" if parent else "workflow",
            "_triage_kind": "Internal",
            "_triage_start_time": str(int(started.timestamp() * 1_000_000_000)),
            "_triage_end_time": str(
                int((started + timedelta(milliseconds=10)).timestamp() * 1_000_000_000)
            ),
            "_triage_status_code": status,
            "_triage_status_message": "boom" if status == "Error" else "",
            "_triage_attribute_0": "TOOL" if parent else "CHAIN",
        }
        if context:
            result.update(
                {
                    "_triage_resource_1": "1.2.3",
                    "_triage_resource_2": "production",
                    "_triage_resource_4": "https://github.com/example/repo",
                }
            )
        if evidence:
            result.update(
                {
                    "_triage_attributes": json.dumps(
                        {
                            "langfuse.observation.type": "TOOL",
                            "input": {"pattern": "needle"},
                            "output": {"ok": False},
                        }
                    ),
                    "_triage_events": json.dumps(
                        [
                            {
                                "name": "exception",
                                "attributes": {
                                    "exception.type": "LookupError",
                                    "exception.message": "boom",
                                    "exception.stacktrace": "stack",
                                },
                            }
                        ]
                    ),
                }
            )
        return result

    source = SplunkTraceSource(
        SplunkSourceConfig(
            type="splunk_platform",
            instance_id="splunk-one",
            management_url="https://splunk.example:8089",
            token_env="SOURCE_SPLUNK_TOKEN",
            index="otel_traces",
            sourcetype="httpevent",
            environment="production",
            max_retries=0,
        )
    )
    searches = []

    def search(query, **kwargs):
        searches.append((query, kwargs))
        if "upper(_triage_status_code)" in query:
            return [row(error_span_id, parent=root_span_id, status="Error", context=True)]
        if "_triage_trace_count" in query:
            root = row(root_span_id)
            root["_triage_trace_count"] = "1"
            error = row(error_span_id, parent=root_span_id, status="Error")
            error["_triage_trace_count"] = "2"
            return [root, error]
        return [
            row(
                error_span_id,
                parent=root_span_id,
                status="Error",
                context=True,
                evidence=True,
            )
        ]

    source._search = search
    query = TraceQuery(started - timedelta(minutes=1), started + timedelta(minutes=1))

    failures = source.discover_failures(query)
    traces, load_failures = source.load_traces([trace_id])
    evidence, evidence_failures = source.hydrate_evidence(failures)

    assert [record.record_id for record in failures] == [f"{trace_id}:{error_span_id}"]
    assert 'STATUS_CODE_ERROR' in searches[0][0]
    assert failures[0].operation_type == "TOOL"
    assert failures[0].resource_attributes["service.version"] == "1.2.3"
    assert failures[0].evidence is None
    assert [record.operation_type for record in traces[trace_id]] == ["CHAIN", "TOOL"]
    assert load_failures == evidence_failures == []
    assert evidence[failures[0].record_id].input == {"pattern": "needle"}
    assert evidence[failures[0].record_id].exception_type == "LookupError"
    discovery_fields = searches[0][0].split("| fields ", 1)[1].split("| sort", 1)[0]
    evidence_fields = searches[2][0].split("| fields ", 1)[1].split("| sort", 1)[0]
    assert "_triage_attributes" not in discovery_fields.split()
    assert "_triage_attributes" in evidence_fields.split()
    assert searches[1][1]["earliest"] == query.from_time - timedelta(minutes=5)
    assert searches[1][1]["latest"] == query.to_time + timedelta(minutes=5)
    source.close()


def _langsmith_run(
    record_id: str,
    started: datetime,
    *,
    error: str | None = "boom",
    parent_ids=None,
    inputs=None,
    outputs=None,
):
    return SimpleNamespace(
        id=record_id,
        trace_id="trace-one",
        parent_run_ids=parent_ids or [],
        name="grep_file" if parent_ids else "workflow",
        run_type="TOOL" if parent_ids else "CHAIN",
        start_time=started,
        end_time=started + timedelta(milliseconds=10),
        status="ERROR" if error else "SUCCESS",
        error=error,
        error_preview=error,
        metadata={
            "deployment.environment.name": "production",
            "service.version": "1.2.3",
            "langfuse.observation.type": "TOOL" if parent_ids else "CHAIN",
            "error.type": "boom" if error else None,
        },
        extra={},
        events=[],
        is_root=not parent_ids,
        tags=["application"],
        inputs=inputs,
        outputs=outputs,
    )


def test_langsmith_uses_cursor_query_and_fetches_io_only_for_evidence():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    root = _langsmith_run("root", started - timedelta(seconds=1), error=None)
    error = _langsmith_run("error", started, parent_ids=["root"])
    hydrated = _langsmith_run(
        "error",
        started,
        parent_ids=["root"],
        inputs={"pattern": "needle"},
        outputs={"ok": False},
    )
    calls = []

    class Runs:
        def query(self, **kwargs):
            calls.append(kwargs)
            if kwargs.get("ids"):
                return SimpleNamespace(items=[hydrated], next_cursor=None)
            if kwargs.get("trace_id"):
                return SimpleNamespace(items=[root, error], next_cursor=None)
            if kwargs.get("cursor") is None:
                return SimpleNamespace(items=[error], next_cursor="next")
            return SimpleNamespace(items=[], next_cursor=None)

    source = object.__new__(LangSmithTraceSource)
    source.config = LangSmithSourceConfig(
        type="langsmith",
        instance_id="langsmith-one",
        project_id="00000000-0000-0000-0000-000000000001",
        page_size=100,
    )
    source.instance_id = source.config.instance_id
    source.safe_through = started + timedelta(minutes=1)
    source._runs = Runs()
    source._transient_errors = ()
    source._gate = None
    source._metrics = _FetchMetrics()
    query = TraceQuery(
        started - timedelta(minutes=1),
        started + timedelta(minutes=1),
        environment="production",
    )

    failures = source.discover_failures(query)
    traces, load_failures = source.load_traces(["trace-one"])
    evidence, evidence_failures = source.hydrate_evidence(failures)

    assert [record.record_id for record in failures] == ["error"]
    assert failures[0].evidence is None
    assert [record.record_id for record in traces["trace-one"]] == ["root", "error"]
    assert load_failures == evidence_failures == []
    assert evidence["error"].input == {"pattern": "needle"}
    discovery_calls = [call for call in calls if call.get("has_error")]
    assert [call["cursor"] for call in discovery_calls] == [None, "next"]
    assert all("INPUTS" not in call["selects"] for call in discovery_calls)
    assert "INPUTS" in calls[-1]["selects"]


class _FixtureSource:
    def __init__(self, provider, error, root):
        self.provider = provider
        self.instance_id = f"{provider}-one"
        self.error = error
        self.root = root

    def discover_failures(self, _query):
        return [self.error]

    def load_traces(self, _trace_ids, *, max_workers=4):
        return {"trace-1": [self.root, self.error]}, []

    def hydrate_evidence(self, records):
        return {
            records[0].record_id: TraceEvidence(
                input={"pattern": "needle"},
                metadata={"error.type": "boom"},
            )
        }, []

    def trace_reference(self, trace_id):
        return TraceReference(
            provider=self.provider,
            source_instance_id=self.instance_id,
            trace_id=trace_id,
        )

    def stats(self):
        return {"provider": self.provider, "source_instance_id": self.instance_id}


def _provider_records():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    metadata = {
        "vcs.repository.url.full": "https://github.com/example/repo",
        "vcs.ref.head.revision": "a" * 40,
        "langfuse.observation.type": "TOOL",
        "error.type": "boom",
        "trace.name": "workflow",
        "trace.tags": ["application"],
    }
    resource = {"service.version": "1.2.3", "deployment.environment": "production"}

    langfuse_error = map_observation_to_trace_record(
        _observation("error", started, parent="root", metadata={**metadata, "resourceAttributes": resource}),
        source_instance_id="langfuse-one",
    )
    langfuse_root = map_observation_to_trace_record(
        _observation(
            "root",
            started - timedelta(seconds=1),
            level="DEFAULT",
            status_message=None,
            operation_type="CHAIN",
            name="workflow",
            metadata={"resourceAttributes": resource},
        ),
        source_instance_id="langfuse-one",
    )

    databricks = object.__new__(DatabricksTraceSource)
    databricks.instance_id = "databricks-one"
    nanos = int(started.timestamp() * 1_000_000_000)
    databricks_error = databricks._map(
        {
            "record_id": "error",
            "time": started,
            "trace_id": "trace-1",
            "span_id": "error",
            "parent_span_id": "root",
            "name": "grep_file",
            "kind": "SPAN_KIND_INTERNAL",
            "start_time_unix_nano": nanos,
            "end_time_unix_nano": nanos + 10_000_000,
            "status": {"code": "STATUS_CODE_ERROR", "message": "boom"},
            "attributes": metadata,
            "resource": {"attributes": resource},
            "events": [],
        },
        context=True,
    )
    databricks_root = databricks._map(
        {
            "record_id": "root",
            "time": started - timedelta(seconds=1),
            "trace_id": "trace-1",
            "span_id": "root",
            "parent_span_id": None,
            "name": "workflow",
            "kind": "SPAN_KIND_INTERNAL",
            "status": {"code": "STATUS_CODE_UNSET", "message": None},
            "attributes": {"langfuse.observation.type": "CHAIN"},
        },
        context=True,
    )

    snowflake = object.__new__(SnowflakeTraceSource)
    snowflake.instance_id = "snowflake-one"
    snowflake_error = snowflake._map_span(
        {
            "record_id": "error",
            "trace_id": "trace-1",
            "span_id": "error",
            "parent_span_id": "root",
            "start_timestamp": started,
            "timestamp": started + timedelta(milliseconds=10),
            "record": {"name": "grep_file", "status": "STATUS_CODE_ERROR"},
            "record_attributes": metadata,
            "resource_attributes": resource,
            "events": [],
        },
        context=True,
    )
    snowflake_root = snowflake._map_span(
        {
            "record_id": "root",
            "trace_id": "trace-1",
            "span_id": "root",
            "parent_span_id": None,
            "start_timestamp": started - timedelta(seconds=1),
            "timestamp": started,
            "record": {"name": "workflow", "status": "STATUS_CODE_UNSET"},
            "record_attributes": {"langfuse.observation.type": "CHAIN"},
        },
        context=True,
    )
    return {
        "langfuse": (langfuse_error, langfuse_root),
        "databricks_otel_v2": (databricks_error, databricks_root),
        "snowflake_event_table": (snowflake_error, snowflake_root),
    }


def test_same_trace_fixture_produces_same_episode_contract_across_providers():
    started = datetime(2026, 8, 26, tzinfo=timezone.utc)
    outputs = []
    for provider, (error, root) in _provider_records().items():
        run = run_tracing_pipeline(
            _FixtureSource(provider, error, root),
            TraceQuery(started - timedelta(minutes=1), started + timedelta(minutes=1)),
        )
        task = run.episode_tasks("example", "repo")[0]
        outputs.append(
            (
                task.episodes[0]["signature"],
                task.source.partition_key(),
                serialize_episode_task(task),
            )
        )
    assert outputs[0] == outputs[1] == outputs[2]


def test_sql_sources_batch_trace_ids_without_n_plus_one_queries():
    databricks = object.__new__(DatabricksTraceSource)
    databricks.instance_id = "dbx"
    databricks.config = DatabricksSourceConfig(
        type="databricks_otel_v2",
        instance_id="dbx",
        server_hostname="workspace.example",
        http_path="/sql/warehouse",
        catalog="telemetry",
        schema_name="production",
        spans_table="otel_spans",
        auth_mode="pat",
        access_token_env="DATABRICKS_TOKEN",
        batch_size=100,
    )
    databricks._table = "telemetry.production.otel_spans"
    calls = []
    lock = Lock()

    def query(sql, parameters=()):
        with lock:
            calls.append((sql, list(parameters)))
        return []

    databricks._query = query
    databricks.load_traces([f"trace-{index}" for index in range(205)])
    assert sorted(len(parameters) for _, parameters in calls) == [5, 100, 100]
    assert all("trace_id IN" in sql for sql, _ in calls)

    snowflake = object.__new__(SnowflakeTraceSource)
    snowflake.instance_id = "snow"
    snowflake.config = SnowflakeSourceConfig(
        type="snowflake_event_table",
        instance_id="snow",
        connection_name="readonly",
        batch_size=100,
    )
    calls.clear()
    snowflake._query = query
    snowflake.load_traces([f"trace-{index}" for index in range(205)])
    assert sorted(len(parameters) for _, parameters in calls) == [5, 100, 100]
    assert all("TRACE:\"trace_id\"::string IN" in sql for sql, _ in calls)
