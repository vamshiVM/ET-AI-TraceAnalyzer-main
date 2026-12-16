from base64 import b64decode
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from andromeda.config import AgentConfig
from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver

import src.data.tracing as tracing
from src.data.data_models import TraceRecord
from src.agents.orchestration import ParallelEpisodeRunner
from src.agents.factory import TriageAgentConfigs
from src.config.settings import ObservabilitySettings, TempoSourceConfig, TriageSettings
from src.data.data_models import (
    EpisodeTask,
    SourceProvenance,
    TracingRun,
    TracingStats,
    map_observation_to_trace_record,
)
from src.data.metrics import ModelCallMetrics
from src.main import attach_analysis_trace_metadata, build_parser

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_REPOSITORY = "https://github.com/example/provider-project"
SOURCE_REVISION = "a" * 40


def _triage_settings(**updates):
    values = {
        "project_key": "test",
        "organization": "example",
        "repository": "private-repo",
        "github_token": "test-token",
        "database_url": "postgresql://database/triage",
        "telemetry_source": TempoSourceConfig(
            type="tempo",
            instance_id="source-test",
            endpoint="https://tempo.example",
        ),
    }
    values.update(updates)
    return TriageSettings(**values)


def _source(revision=SOURCE_REVISION, repository_url=SOURCE_REPOSITORY):
    return SourceProvenance(
        repository_url=repository_url,
        revision=revision,
        ref_name="feature/source-fix",
        ref_type="branch",
        release="release-abc123",
        environment="production",
        version="observation-v1",
        trace_name="autoforge-workflow",
        tags=["autoforge", "triage"],
    )


def _source_metadata(revision=SOURCE_REVISION):
    return {
        "phase": "test",
        "vcs.repository.url.full": SOURCE_REPOSITORY,
        "vcs.ref.head.revision": revision,
        "vcs.ref.head.name": "feature/source-fix",
        "vcs.ref.type": "branch",
    }


def _observation(
    observation_id,
    start_time,
    *,
    level="DEFAULT",
    parent_observation_id=None,
    is_root_observation=False,
    tags=None,
    metadata=None,
    trace_id="trace-1",
):
    return SimpleNamespace(
        id=observation_id,
        trace_id=trace_id,
        parent_observation_id=parent_observation_id,
        type="TOOL",
        name="grep_file",
        start_time=start_time,
        status_message="failed" if level == "ERROR" else None,
        level=level,
        is_root_observation=is_root_observation,
        version="observation-v1",
        environment="production",
        trace_name="autoforge-workflow",
        tags=["autoforge", "triage"] if tags is None else tags,
        release="release-abc123",
        input='{"pattern":"needle"}',
        output=None,
        metadata=_source_metadata() if metadata is None else metadata,
    )


def test_analysis_trace_metadata_is_deterministic():
    result = SimpleNamespace(
        status="completed",
        thread_id="triage-20260731T195148Z-2c6506da-lane-0-6359bca29395",
        analysis_trace_references=[],
    )
    skipped = SimpleNamespace(
        status="skipped",
        thread_id="triage-skipped",
        analysis_trace_references=[],
    )

    attach_analysis_trace_metadata(
        [result, skipped],
        ObservabilitySettings(
            andromeda_langfuse={
                "enabled": True,
                "host": "https://langfuse.example",
                "project_id": "project-1",
            }
        ),
    )

    reference = result.analysis_trace_references[0]
    assert reference.trace_id == "fc732df2342de1f816d5123a5cc30d2f"
    assert reference.url == (
        "https://langfuse.example/project/project-1/traces/"
        "fc732df2342de1f816d5123a5cc30d2f"
    )
    assert skipped.analysis_trace_references == []


def test_factory_loads_independent_role_configs(monkeypatch):
    monkeypatch.setenv("LAMBDA_API_BASE", "https://model.example/v1")
    monkeypatch.setenv("LAMBDA_API_KEY", "test-key")

    configs = TriageAgentConfigs.load(PROJECT_ROOT / "src/config/config.yaml")

    assert isinstance(configs.knowledge_base, AgentConfig)
    assert isinstance(configs.github_issue, AgentConfig)
    assert isinstance(configs.code_investigator, AgentConfig)
    assert isinstance(configs.supervisor, AgentConfig)
    assert not hasattr(configs.supervisor, "allowed_route_types")
    assert {
        config.model.name
        for config in (
            configs.knowledge_base,
            configs.github_issue,
            configs.code_investigator,
            configs.supervisor,
        )
    } == {"openai/gpt-6-luna"}
    credit_card_pattern = (
        configs.supervisor.middleware.guardrails.data_patterns.credit_card
    )
    assert re.search(credit_card_pattern, "4111 1111 1111 1111")
    assert not re.search(credit_card_pattern, "triage-1787591116222-lane-0")
    # Decision-model probabilities in the severity report used to block the supervisor.
    assert not re.search(credit_card_pattern, '"model_confidence": 0.4531205728050036')
    assert not re.search(credit_card_pattern, '"model_confidence": 0.30683545801891954')
    assert re.search(credit_card_pattern, "card 4111111111111111 on file")
    patterns = configs.supervisor.middleware.guardrails.data_patterns
    assert (patterns.email, patterns.ssn, patterns.phone) == ("", "", "")  # git@ URLs, timestamps


def test_clone_url_keeps_token_out_of_process_arguments(monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    settings = _triage_settings()

    clone_url = settings.clone_url()

    assert clone_url == "https://github.com/example/private-repo.git"
    assert "test-token" not in clone_url
    assert (
        b64decode(
            os.environ["GIT_CONFIG_VALUE_0"].removeprefix("Authorization: Basic ")
        ).decode()
        == "x-access-token:test-token"
    )


def test_clone_url_returns_remote_github_url():
    settings = _triage_settings(repository="issues-repo")

    assert settings.clone_url() == (
        f"https://github.com/{settings.organization}/{settings.repository}.git"
    )


def test_cli_keeps_repository_selection_in_config():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--source-ref", "feature/source-fix"])


def test_observation_mapping_identifies_missing_field():
    with pytest.raises(
        AttributeError,
        match="missing observation field 'trace_id'",
    ):
        map_observation_to_trace_record(SimpleNamespace())


@pytest.mark.parametrize(
    "todo_id",
    [
        "42",
        "c37a91e2-1ad4-49d8-b4ce-66a2c98e1337",
        "Inspect repository structure and framework entry points",
    ],
)
def test_todo_not_found_normalizes_dynamic_identifier(todo_id):
    message = (
        f"Todo {todo_id} not found. "
        "Use get_todos tool to get todo list if it exists."
    )

    assert tracing.normalize_status_message(message) == (
        "Todo <N> not found. "
        "Use get_todos tool to get todo list if it exists."
    )


def test_trace_payloads_redact_embedded_credentials():
    token = "ghs_abcdefghijklmnopqrstuvwxyz"

    assert token not in tracing.normalize_status_message(f"failed with {token}")
    assert token not in tracing._render_payload(
        f"https://x-access-token:{token}@github.com/example/repo",
        500,
    )


def test_model_metrics_records_role_latency():
    metrics = ModelCallMetrics()
    metrics.record("knowledge_base", 0.25, failed=False)

    stats = metrics.stats()
    assert stats["completed_call_count"] == 1
    assert stats["latency"]["total_s"] == 0.25
    assert stats["latency_by_role"]["knowledge_base"]["count"] == 1


def _supervisor_report():
    return {
        "summary": "No write required; existing evidence covers the episode.",
        "decisions": [
            {
                "signatures": ["TOOL/query/failed"],
                "outcome": "no_action",
                "status": "confirmed",
                "rationale": "Existing evidence covers the episode.",
            }
        ],
        "references": ["episode input"],
        "actions": [],
    }


def _specialist_reports():
    return {
        "knowledge_base": {
            "lookup_status": "success",
            "results": [
                {
                    "signature": "TOOL/query/failed",
                    "lookup_status": "success",
                    "match_kind": "none",
                }
            ],
        },
        "github": {
            "lookup_status": "success",
            "results": [
                {
                    "signature": "TOOL/query/failed",
                    "lookup_status": "success",
                    "match_kind": "none",
                }
            ],
        },
    }


def test_episode_marks_generated_trace_as_lta(monkeypatch, tmp_path):
    captured = {}

    class Workflow:
        def execute(self, **kwargs):
            captured.update(kwargs)
            return {
                "supervisor_report": _supervisor_report(),
                "specialist_reports": _specialist_reports(),
                "kb_metrics": {"elapsed_s": 0.1, "status": "success"},
                "github_metrics": {"elapsed_s": 0.2, "status": "success"},
            }

    closer = SimpleNamespace(close=lambda: None)
    agents = SimpleNamespace(supervisor=object(), code_investigator=closer)

    factory = SimpleNamespace(
        build_agents=lambda _kb_session, _code_session, **_kwargs: agents,
        tool_runtime=SimpleNamespace(record_sighting=lambda _signatures, _seen_at: 0),
    )
    monkeypatch.setattr(
        "src.agents.orchestration.build_episode_workflow",
        lambda _agents, _runtime, **kwargs: (
            captured.update({"build": kwargs}) or Workflow()
        ),
    )
    runner = ParallelEpisodeRunner(
        factory,
        InMemoryFilesystemDriver(),
        "https://github.com/example/provider-project.git",
        "main",
    )
    task = EpisodeTask(
        similarity_group_id="similarity-0",
        target_organization="example",
        target_repository="provider-project",
        episodes=[{"signature": "TOOL/query/failed", "last_seen": datetime(2026, 9, 25, 12, tzinfo=timezone.utc)}],
        source=_source(),
        analysis_repository=f"{SOURCE_REPOSITORY}.git",
        analysis_requested_ref="feature/source-fix",
        analysis_revision=SOURCE_REVISION,
        analysis_source="trace_revision",
        trace_source_provenance="exact",
    )
    monkeypatch.setattr(tracing, "serialize_episode_task", lambda _task: "episode")

    result = runner._run_episode(task, "run-1", 0, object(), object())

    assert result.status == "completed"
    assert result.supervisor_decision.decisions[0].outcome == "no_action"
    assert result.specialist_reports.knowledge_base.results[0].match_kind == "none"
    serialized = result.model_dump(mode="json")
    assert isinstance(serialized["supervisor_decision"], dict)
    assert isinstance(serialized["specialist_reports"]["github"], dict)
    metadata = captured["metadata"]
    assert metadata["trace_revision"] == SOURCE_REVISION
    assert metadata["trace_ref_name"] == "feature/source-fix"
    assert metadata["analysis_revision"] == SOURCE_REVISION
    assert metadata["trace_source_provenance"] == "exact"
    assert metadata["langfuse_attributes"] == {
        "tags": [tracing.LTA_TRACE_TAG],
        "metadata": {"triage.internal": "true"},
    }
    assert metadata["triage.internal"] is True
    assert captured["build"]["metadata"] == metadata
    assert captured["build"]["task"] is task
    assert captured["state"] == {}
    assert set(result.stages) == {
        "prepare_episode",
        "validate_workspace",
        "build_agents",
        "episode_workflow",
        "knowledge_base_lookup",
        "github_lookup",
        "render_result",
        "record_sighting",
        "total",
    }
    assert result.stages["episode_workflow"]["output_count"] == 1
    assert result.elapsed_s == pytest.approx(result.stages["total"]["elapsed_s"])


def test_episode_tasks_keep_unique_source_observations():
    started = datetime(2026, 8, 7, tzinfo=timezone.utc)
    first = map_observation_to_trace_record(_observation("obs-1", started))
    second = map_observation_to_trace_record(_observation("obs-2", started))
    tracing_run = TracingRun(
        episode_groups=[
            [
                {
                    "signature": "failure",
                    "source_context": _source().model_dump(),
                    "trace_occurrences": [
                        {"members": [second, first, first]},
                    ],
                }
            ]
        ],
        stats=TracingStats(
            raw_error_count=2,
            affected_trace_count=1,
            observation_count=2,
            incident_count=1,
            exact_pattern_count=1,
            similarity_group_count=1,
            elapsed_s=0,
        ),
    )

    task = tracing_run.episode_tasks("example", "repo")[0]

    assert task.record_ids == ["obs-1", "obs-2"]
    assert task.source.revision == SOURCE_REVISION


def test_similarity_groups_do_not_cross_source_revisions():
    started = datetime(2026, 8, 7, tzinfo=timezone.utc)
    first = map_observation_to_trace_record(
        _observation(
            "error-1",
            started,
            level="ERROR",
            trace_id="trace-1",
            metadata=_source_metadata("a" * 40),
        )
    )
    second = map_observation_to_trace_record(
        _observation(
            "error-2",
            started,
            level="ERROR",
            trace_id="trace-2",
            metadata=_source_metadata("b" * 40),
        )
    )
    groups = {"trace-1": [first], "trace-2": [second]}
    traces = {"trace-1": [first], "trace-2": [second]}

    merged = tracing.hash_dedup_clusters(tracing.cluster_all_traces(groups, traces))
    similarity_groups = tracing.group_merged_clusters_by_similarity(merged)

    assert len(similarity_groups) == 2
    assert {
        group[0]["source"].revision for group in similarity_groups
    } == {"a" * 40, "b" * 40}


def test_checkout_resolution_records_exact_release_and_configured_sources(tmp_path):
    runner = ParallelEpisodeRunner(
        SimpleNamespace(),
        InMemoryFilesystemDriver(),
        f"{SOURCE_REPOSITORY}.git",
        "main",
    )
    task = EpisodeTask(
        similarity_group_id="similarity-0",
        target_organization="example",
        target_repository="provider-project",
        episodes=[{"signature": "failure"}],
        source=_source(),
    )

    runner._configured_revision = "c" * 40
    runner._resolve_checkout(task)
    assert task.analysis_requested_ref == "feature/source-fix"
    assert task.analysis_revision == SOURCE_REVISION
    assert task.analysis_source == "trace_revision"
    assert task.trace_source_provenance == "exact"

    task.source = SourceProvenance(release="b" * 40)
    runner._resolve_checkout(task)
    assert task.analysis_requested_ref == "b" * 40
    assert task.analysis_revision == "b" * 40
    assert task.analysis_source == "release_revision"
    assert task.trace_source_provenance == "release_revision"

    task.source = SourceProvenance()
    runner._resolve_checkout(task)
    assert task.analysis_requested_ref == "main"
    assert task.analysis_revision == "c" * 40
    assert task.analysis_source == "configured_ref"
    assert task.trace_source_provenance == "missing"


@pytest.mark.parametrize(
    "source",
    [
        _source(revision="feature/source-fix"),
        SourceProvenance(repository_url=SOURCE_REPOSITORY),
        SourceProvenance(revision=SOURCE_REVISION),
    ],
)
def test_partial_trace_provenance_uses_configured_revision(tmp_path, source):
    runner = ParallelEpisodeRunner(
        SimpleNamespace(),
        InMemoryFilesystemDriver(),
        f"{SOURCE_REPOSITORY}.git",
        "main",
    )
    task = EpisodeTask(
        similarity_group_id="similarity-0",
        target_organization="example",
        target_repository="provider-project",
        episodes=[{"signature": "failure"}],
        source=source,
    )

    runner._configured_revision = "c" * 40
    runner._resolve_checkout(task)

    assert task.analysis_requested_ref == "main"
    assert task.analysis_revision == "c" * 40
    assert task.analysis_source == "configured_ref"
    assert task.trace_source_provenance == "partial"


def test_configured_branch_resolves_once_per_run(monkeypatch, tmp_path):
    calls = []

    def ls_remote(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=f"{'c' * 40}\trefs/heads/feature/current\n",
        )

    monkeypatch.setattr("src.agents.orchestration.subprocess.run", ls_remote)
    runner = ParallelEpisodeRunner(
        SimpleNamespace(),
        InMemoryFilesystemDriver(),
        f"{SOURCE_REPOSITORY}.git",
        "feature/current",
    )
    monkeypatch.setattr(runner, "_run_lane", lambda *_args: [])
    tasks = [
        EpisodeTask(
            similarity_group_id=f"similarity-{index}",
            target_organization="example",
            target_repository="provider-project",
            episodes=[{"signature": f"failure-{index}"}],
        )
        for index in range(2)
    ]

    assert runner.run(tasks, "run-1") == []
    assert len(calls) == 1
    assert calls[0][0] == [
        "git",
        "ls-remote",
        "--exit-code",
        "--heads",
        f"{SOURCE_REPOSITORY}.git",
        "refs/heads/feature/current",
    ]
    assert calls[0][1]["timeout"] == 60
    assert runner._configured_revision == "c" * 40


def test_invalid_provenance_fails_without_cloning_or_invoking(monkeypatch, tmp_path):
    workspace_backends = []

    def create_workspace(**kwargs):
        workspace_backends.append(kwargs["backend"])
        return nullcontext(SimpleNamespace())

    monkeypatch.setattr(
        "src.agents.orchestration.WorkspaceSession.create",
        create_workspace,
    )
    monkeypatch.setattr(tracing, "serialize_episode_task", lambda _task: "episode")
    runner = ParallelEpisodeRunner(
        SimpleNamespace(
            build_agents=lambda *_args, **_kwargs: pytest.fail("agents must not run")
        ),
        InMemoryFilesystemDriver(),
        f"{SOURCE_REPOSITORY}.git",
        "main",
    )
    task = EpisodeTask(
        similarity_group_id="similarity-0",
        target_organization="example",
        target_repository="provider-project",
        episodes=[{"signature": "failure"}],
        source=_source(repository_url="https://github.com/another/repository"),
    )

    result = runner._run_lane(0, [(0, task)], "run-1")[0][1]

    assert result.status == "failed"
    assert "does not match configured repository" in result.error
    assert workspace_backends == ["postgres_vfs"]


def test_kb_workspace_failure_fails_only_that_lane(monkeypatch):
    def create_workspace(**kwargs):
        raise ConnectionError("postgres unreachable")

    monkeypatch.setattr("src.agents.orchestration.WorkspaceSession.create", create_workspace)
    monkeypatch.setattr(tracing, "serialize_episode_task", lambda _task: "episode")
    runner = ParallelEpisodeRunner(
        SimpleNamespace(build_agents=lambda *_a, **_k: pytest.fail("agents must not run")),
        InMemoryFilesystemDriver(), f"{SOURCE_REPOSITORY}.git", "main",
    )
    tasks = [(i, EpisodeTask(similarity_group_id=f"g{i}", target_organization="example",
                             target_repository="provider-project", episodes=[{"signature": f"f{i}"}],
                             source=_source())) for i in range(2)]

    results = runner._run_lane(0, tasks, "run-1")

    assert [r.status for _, r in results] == ["failed", "failed"]
    assert all("postgres unreachable" in r.error for _, r in results)


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "resourceAttributes.vcs.repository.url.full": SOURCE_REPOSITORY,
            "resourceAttributes.vcs.ref.head.revision": SOURCE_REVISION,
            "resourceAttributes.vcs.ref.head.name": "feature/source-fix",
            "resourceAttributes.vcs.ref.type": "branch",
            "resourceAttributes.service.version": "v2.4.1",
        },
        {
            "resourceAttributes": {
                "vcs.repository.url.full": SOURCE_REPOSITORY,
                "vcs.ref.head.revision": SOURCE_REVISION,
                "vcs.ref.head.name": "feature/source-fix",
                "vcs.ref.type": "branch",
                "service.version": "v2.4.1",
            }
        },
    ],
)
def test_source_provenance_accepts_otel_resource_attributes(metadata):
    observation = map_observation_to_trace_record(
        _observation(
            "error",
            datetime(2026, 8, 7, tzinfo=timezone.utc),
            level="ERROR",
            metadata=metadata,
        )
    )

    source = tracing.source_provenance(observation)

    assert source.repository_url == SOURCE_REPOSITORY
    assert source.revision == SOURCE_REVISION
    assert source.release == "release-abc123"


@pytest.mark.parametrize(
    ("record_sightings", "invoke_error", "policy_blocked", "expected_status", "recorded"),
    [
        (True, False, False, "completed", 1),
        (False, False, False, "completed", 0),
        (True, True, False, "failed", 0),
        (True, False, True, "failed", 0),
    ],
)
def test_episode_records_sighting_only_when_completed_live(
    monkeypatch,
    tmp_path,
    record_sightings,
    invoke_error,
    policy_blocked,
    expected_status,
    recorded,
):
    class Workflow:
        def execute(self, **_kwargs):
            if invoke_error:
                raise RuntimeError("failed")
            if policy_blocked:
                from src.agents.workflow import PolicyBlockedError

                raise PolicyBlockedError(
                    "Supervisor execution was blocked by a security policy"
                )
            return {
                "supervisor_report": _supervisor_report(),
                "specialist_reports": _specialist_reports(),
            }

    sightings = []
    runner = ParallelEpisodeRunner(
        SimpleNamespace(
            build_agents=lambda *_args, **_kwargs: SimpleNamespace(
                supervisor=object(),
                code_investigator=SimpleNamespace(close=lambda: None),
            ),
            tool_runtime=SimpleNamespace(record_sighting=lambda signatures, seen_at: sightings.append((signatures, seen_at)) or 1),
            policy_block_message=(
                "Security policy blocked untrusted triage content."
            ),
        ),
        InMemoryFilesystemDriver(),
        "https://github.com/example/provider-project.git",
        "main",
        record_sightings=record_sightings,
    )
    monkeypatch.setattr(
        "src.agents.orchestration.build_episode_workflow",
        lambda *_args, **_kwargs: Workflow(),
    )
    task = EpisodeTask(
        similarity_group_id="similarity-0",
        target_organization="example",
        target_repository="provider-project",
        episodes=[{"signature": "TOOL/query/failed", "last_seen": datetime(2026, 9, 25, 12, tzinfo=timezone.utc)}],
        record_ids=["obs-1"],
        source=_source(),
    )
    monkeypatch.setattr(tracing, "serialize_episode_task", lambda _task: "episode")

    result = runner._run_episode(task, "run-1", 0, object(), object())

    assert result.status == expected_status
    # Only a completed live episode counts as a sighting; dry runs and failures do not.
    assert sightings == ([(["TOOL/query/failed"], datetime(2026, 9, 25, 12, tzinfo=timezone.utc))] if recorded else [])
    if recorded:
        assert result.stages["record_sighting"]["output_count"] == 1
    if policy_blocked:
        assert result.error == (
            "PolicyBlockedError: Supervisor execution was blocked by a security policy"
        )


def test_episode_keeps_trace_context_and_stops_at_logical_root():
    started = datetime(2026, 8, 7, tzinfo=timezone.utc)
    outside = map_observation_to_trace_record(_observation("outside", started))
    logical_root = map_observation_to_trace_record(
        _observation(
            "logical-root",
            started + timedelta(seconds=1),
            parent_observation_id="outside",
            is_root_observation=True,
        )
    )
    error = map_observation_to_trace_record(
        _observation(
            "error",
            started + timedelta(seconds=2),
            level="ERROR",
            parent_observation_id="logical-root",
        )
    )
    episode = tracing.build_episode(
        {
            "signature": tracing.compute_error_signature(error),
            "trace_occurrences": [
                {
                    "trace_id": "trace-1",
                    "members": [error],
                    "first_position": 2,
                    "last_position": 2,
                }
            ],
            "total_count": 1,
            "trace_count": 1,
        },
        {"trace-1": [outside, logical_root, error]},
    )

    assert [record.record_id for record in episode["ancestor_chain"]] == [
        "logical-root"
    ]
    assert episode["source_context"]["repository_url"] == SOURCE_REPOSITORY
    assert episode["source_context"]["revision"] == SOURCE_REVISION
    assert episode["source_context"]["release"] == "release-abc123"
    rendered = tracing.serialize_episode(episode)
    assert "environment=production" in rendered
    assert "release=release-abc123" in rendered
    assert 'tags=["autoforge", "triage"]' in rendered


def test_redaction_ids_and_span_propagation():
    redact = tracing.redact_sensitive_text
    for secret in ("sk-proj-abcDEF123ghiJKL456mno", "sk-lf-12345678-aaaa", "AKIAIOSFODNN7EXAMPLE",
                   "Bearer eyJhbGciOiJIUzI1NiJ9.e30.abc", "github_pat_11ABCDEFG0123456789abcd",
                   "postgresql://admin:hunter2@db/x"):
        assert "hunter2" not in redact(secret) and redact(secret) != secret, secret
    assert redact("git@github.com:org/repo.git task-runner") == "git@github.com:org/repo.git task-runner"

    norm = tracing.normalize_status_message
    assert norm("failed request_id req_011CTx9fAbC") == norm("failed request_id req_022QwZpLmNo")
    assert norm("run 3f2b1c4e-9a7d-4e21-b0c3-1a2b3c4d5e6f lost") == norm("run 9e8d7c6b-5a4f-4e3d-a2c1-b0a9f8e7d6c5 lost")

    start = datetime(2026, 10, 6, tzinfo=timezone.utc)
    def rec(record_id, parent, kind, message):
        return TraceRecord(record_id=record_id, trace_id="t", parent_record_id=parent, operation_type=kind,
                           name=kind.lower(), start_time=start, severity="ERROR" if message else "DEFAULT",
                           status_message=message)
    msg = "litellm.MidStreamFallbackError: Connection reset"
    records = [rec("s", None, "SPAN", msg), rec("c", "s", "CHAIN", f"chain failed: {msg}"), rec("g", "c", "GENERATION", msg)]
    clusters = tracing.cluster_errors_in_trace(records, records)
    assert [c["members"][0].record_id for c in clusters] == ["g"]  # one failure, one signature
