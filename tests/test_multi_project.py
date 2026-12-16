from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from threading import Lock
import time
from types import SimpleNamespace

import pytest

from src import main as entrypoint
from src.config.settings import (
    DatabricksSourceConfig,
    LangfuseSourceConfig,
    LangSmithSourceConfig,
    MultiProjectSettings,
    ObservabilitySettings,
    ProjectSettings,
    RegistrySettings,
    SchedulerSettings,
    SnowflakeSourceConfig,
    SplunkSourceConfig,
    TempoSourceConfig,
    TriageSettings,
)
from src.data.data_models import TraceLoadFailure, TraceReference, TracingRun, TracingStats


def _settings(tmp_path: Path, key: str) -> TriageSettings:
    return TriageSettings(
        project_key=key,
        organization="example",
        repository=f"repo-{key}",
        github_token="github-token",
        database_url="postgresql://database/triage",
        telemetry_source=TempoSourceConfig(
            type="tempo",
            instance_id=f"langfuse-{key}",
            endpoint="https://tempo.example",
        ),
        run_directory=tmp_path / "runs" / key,
    )


def _stats(failed_trace_count: int = 0) -> TracingStats:
    return TracingStats(
        raw_error_count=0,
        affected_trace_count=0,
        observation_count=0,
        incident_count=0,
        exact_pattern_count=0,
        similarity_group_count=0,
        elapsed_s=0,
        failed_trace_count=failed_trace_count,
    )


def test_project_registry_resolves_two_isolated_sources(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    monkeypatch.setenv("TRIAGE_DATABASE_URL", "postgresql://database/triage")
    registry = tmp_path / "triage.toml"
    registry.write_text(
        """
schema_version = 5

[[sources]]
type = "tempo"
instance_id = "source-one"
endpoint = "https://tempo-one.example/"

[[sources]]
type = "tempo"
instance_id = "source-two"
endpoint = "https://tempo-two.example"

[scheduler]
max_active_projects = 2

[[projects]]
key = "one"
github_organization = "example"
github_repository = "repo-one"
issue_organization = "central"
issue_repository = "triage-issues"
trace_source_id = "source-one"

[[projects]]
key = "two"
github_organization = "example"
github_repository = "repo-two"
source_ref = "release"
trace_source_id = "source-two"
""",
        encoding="utf-8",
    )

    settings = MultiProjectSettings.from_toml(
        registry,
        window_minutes=30,
        max_workflows_per_project=4,
        is_dry_run=True,
    )

    assert [project.project_key for project in settings.projects] == ["one", "two"]
    assert settings.projects[0].telemetry_source.endpoint == "https://tempo-one.example"
    assert settings.projects[0].source_provider == "tempo"
    assert settings.projects[0].source_instance_id == "source-one"
    assert not hasattr(settings.projects[0], "source_langfuse_public_key")
    assert settings.projects[1].source_ref == "release"
    assert settings.projects[0].issue_target == ("central", "triage-issues")
    assert settings.projects[1].issue_target == ("example", "repo-two")
    assert settings.projects[1].run_directory.name == "two"
    assert settings.max_active_projects == 2
    assert settings.max_workflows_per_project == 4


def test_provider_config_rejects_unknown_fields_and_unsafe_templates():
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        LangfuseSourceConfig(
            type="langfuse",
            instance_id="source-one",
            host="https://langfuse.example",
            project_id="project-one",
            public_key_env="SOURCE_PUBLIC",
            secret_key_env="SOURCE_SECRET",
            invented_option=True,
        )
    with pytest.raises(ValueError, match="trace_url_template"):
        LangfuseSourceConfig(
            type="langfuse",
            instance_id="source-one",
            host="https://langfuse.example",
            project_id="project-one",
            public_key_env="SOURCE_PUBLIC",
            secret_key_env="SOURCE_SECRET",
            trace_url_template="https://langfuse.example/traces/{}",
        )
    with pytest.raises(ValueError, match="SQL identifier"):
        DatabricksSourceConfig(
            type="databricks_otel_v2",
            instance_id="source-one",
            server_hostname="workspace.example",
            http_path="/sql/warehouse",
            catalog="telemetry; DROP TABLE traces",
            schema_name="production",
            spans_table="otel_spans",
        )
    with pytest.raises(ValueError, match="exact names"):
        SplunkSourceConfig(
            type="splunk_platform",
            instance_id="source-one",
            management_url="https://splunk.example:8089",
            index="otel_traces | delete",
        )


def test_registry_accepts_exactly_the_six_supported_source_types():
    registry = RegistrySettings(
        schema_version=5,
        sources=[
            LangfuseSourceConfig(
                type="langfuse",
                instance_id="langfuse",
                host="https://langfuse.example",
                project_id="project",
                public_key_env="LANGFUSE_PUBLIC",
                secret_key_env="LANGFUSE_SECRET",
            ),
            DatabricksSourceConfig(
                type="databricks_otel_v2",
                instance_id="databricks",
                server_hostname="workspace.example",
                http_path="/sql/warehouse",
                catalog="telemetry",
                schema_name="production",
                spans_table="otel_spans",
            ),
            SnowflakeSourceConfig(
                type="snowflake_event_table",
                instance_id="snowflake",
                connection_name="telemetry",
            ),
            TempoSourceConfig(
                type="tempo",
                instance_id="tempo",
                endpoint="https://tempo.example",
            ),
            LangSmithSourceConfig(
                type="langsmith",
                instance_id="langsmith",
                project_id="00000000-0000-0000-0000-000000000001",
            ),
            SplunkSourceConfig(
                type="splunk_platform",
                instance_id="splunk",
                management_url="https://splunk.example:8089",
                index="otel_traces",
            ),
        ],
        projects=[
            ProjectSettings(
                key="one",
                github_organization="example",
                github_repository="repo-one",
                trace_source_id="tempo",
            )
        ],
    )

    assert {source.type for source in registry.sources} == {
        "langfuse",
        "databricks_otel_v2",
        "snowflake_event_table",
        "tempo",
        "langsmith",
        "splunk_platform",
    }


def test_registry_rejects_unregistered_project_source():
    with pytest.raises(ValueError, match="unregistered trace source"):
        RegistrySettings(
            schema_version=5,
            sources=[
                TempoSourceConfig(
                    type="tempo",
                    instance_id="registered",
                    endpoint="https://tempo.example",
                )
            ],
            projects=[
                ProjectSettings(
                    key="one",
                    github_organization="example",
                    github_repository="repo-one",
                    trace_source_id="missing",
                )
            ],
        )


def test_registry_rejects_duplicate_source_instance_ids(monkeypatch, tmp_path):
    monkeypatch.setenv("TRIAGE_DATABASE_URL", "postgresql://database/triage")
    registry = tmp_path / "triage.toml"
    registry.write_text(
        """
schema_version = 5

[[sources]]
type = "tempo"
instance_id = "shared-source"
endpoint = "https://tempo.example"

[[projects]]
key = "one"
github_organization = "example"
github_repository = "repo-one"
trace_source_id = "shared-source"

[[projects]]
key = "two"
github_organization = "example"
github_repository = "repo-two"
trace_source_id = "shared-source"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate telemetry source instance_id"):
        MultiProjectSettings.from_toml(registry, is_dry_run=True)


def test_v5_project_rejects_provider_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("TRIAGE_DATABASE_URL", "postgresql://database/triage")
    registry = tmp_path / "triage.toml"
    registry.write_text(
        """
schema_version = 5
[[sources]]
type = "tempo"
instance_id = "source-one"
endpoint = "https://tempo.example"
[[projects]]
key = "one"
github_organization = "example"
github_repository = "repo-one"
trace_source_id = "source-one"
provider = "langfuse"
public_key_env = "SOURCE_PUBLIC"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        MultiProjectSettings.from_toml(registry, is_dry_run=True)


def test_query_window_is_the_last_window_up_to_now(tmp_path):
    settings = _settings(tmp_path, "one")
    now = datetime(2026, 8, 24, 12, tzinfo=timezone.utc)

    from_time, to_time = entrypoint._query_window(settings, now)

    assert (from_time, to_time) == (now - timedelta(minutes=settings.window_minutes), now)
    # A late start (scheduler jitter) still ends on the same boundary, so 6h runs tile exactly.
    six_hours = settings.model_copy(update={"window_minutes": 360})
    late = entrypoint._query_window(six_hours, now + timedelta(minutes=17, seconds=40))
    assert late == (now - timedelta(hours=6), now)
    with pytest.raises(ValueError, match="timezone"):
        entrypoint._query_window(settings, datetime(2026, 8, 24, 12))


@pytest.mark.parametrize(
    ("failed_trace_ids", "expected_exit"),
    [([], 0), (["trace-failed"], 1)],
)
def test_project_run_writes_artifact_and_no_report_without_issues(
    monkeypatch,
    tmp_path,
    failed_trace_ids,
    expected_exit,
):
    source_state = {"closed": False}

    class Source:
        provider = "langfuse"
        instance_id = "langfuse-one"
        safe_through = datetime(2026, 8, 24, 12, tzinfo=timezone.utc)

        def trace_reference(self, trace_id):
            return TraceReference(
                provider=self.provider,
                source_instance_id=self.instance_id,
                trace_id=trace_id,
                url=f"https://langfuse.example/traces/{trace_id}",
            )

        def close(self):
            source_state["closed"] = True

    captured_pipeline = {}

    def run_pipeline(source, query, **kwargs):
        captured_pipeline.update(source=source, query=query)
        captured_pipeline.update(kwargs)
        return TracingRun(
            episode_groups=[],
            stats=_stats(len(failed_trace_ids)),
            failed_traces=[
                TraceLoadFailure(
                    source_instance_id="langfuse-one",
                    operation="load_trace",
                    trace_id=trace_id,
                    error_type="Timeout",
                    message="failed",
                )
                for trace_id in failed_trace_ids
            ],
        )

    monkeypatch.setattr("src.data.tracing.run_tracing_pipeline", run_pipeline)
    run_logs = []
    monkeypatch.setattr(
        "src.tools.tool.update_run_log",
        lambda gateway, key, body, attention: run_logs.append((gateway.repository, key, body, attention)) or "https://log",
    )
    monkeypatch.setattr(
        "src.data.trace_sources.create_trace_source", lambda *_args, **_kwargs: Source()
    )
    settings = _settings(tmp_path, "one")

    summary = entrypoint.run_project(settings)

    assert summary["exit_code"] == expected_exit
    assert summary["report_issues"] == []
    # Even a run with no episodes updates the run log; only trace failures need a human here.
    assert summary["run_log"] == "https://log" and summary["follow_ups"] == []
    [(repository, key, body, attention)] = run_logs
    assert (repository, key) == ("repo-one", "one") and "| Episodes | 0: 0 new issue(s), 0 deferred, 0 failed |" in body
    assert (attention is None) is (not failed_trace_ids)
    assert source_state == {"closed": True}
    assert captured_pipeline["max_workers"] == 4
    assert captured_pipeline["source"].instance_id == "langfuse-one"
    assert captured_pipeline["query"].to_time == Source.safe_through
    result = json.loads(Path(summary["result_path"]).read_text(encoding="utf-8"))
    assert result["schema_version"] == 4
    assert not list(Path(summary["result_path"]).parent.glob("*.md"))
    assert summary["metrics"]["stages"]["publish_report"]["status"] == "no_issue"
    assert {
        "validate_configuration",
        "resolve_query_window",
        "initialize_source",
        "trace_pipeline",
        "build_episode_tasks",
        "initialize_analyzer",
        "analyze_episodes",
        "attach_analysis_trace_metadata",
    } <= result["metrics"]["stages"].keys()
    assert summary["metrics"]["stages"]["total"]["elapsed_s"] >= 0
    assert summary["metrics"]["episode_latency"]["count"] == 0
    assert result["window"]["to"] == Source.safe_through.isoformat()


def test_created_issue_numbers_come_from_created_issue_actions():
    def result(actions):
        return SimpleNamespace(supervisor_decision=SimpleNamespace(actions=[SimpleNamespace(**a) for a in actions]))

    results = [
        result([{"action": "create_issue", "status": "created", "reference": "https://github.com/o/r/issues/12"}]),
        result([{"action": "create_issue", "status": "duplicate", "reference": "https://github.com/o/r/issues/3"}]),
        result([{"action": "add_kb_page", "status": "created", "reference": "pages/x.md"}]),
        result([{"action": "create_issue", "status": "created", "reference": "https://github.com/o/r/issues/12"}]),
        SimpleNamespace(supervisor_decision=None),
    ]

    assert entrypoint._created_issue_numbers(results) == [12]


def test_human_report_summarizes_episode_decisions():
    report = entrypoint._render_project_report(
        {
            "project_key": "example",
            "run_id": "run-1",
            "status": "completed",
            "dry_run": True,
            "repository": "example/repo",
            "source": {"type": "langfuse", "instance_id": "production"},
            "window": {"from": "2026-09-21T00:00:00Z", "to": "2026-09-22T00:00:00Z"},
            "tracing": {
                "raw_error_count": 4,
                "affected_trace_count": 2,
                "similarity_group_count": 1,
                "failed_trace_count": 0,
                "elapsed_s": 1.25,
            },
            "metrics": {
                "runner": {"elapsed_s": 3.5},
                "episode_latency": {"average_s": 3.25},
                "models": {"completed_call_count": 2, "failed_call_count": 0},
            },
            "episodes": [
                {
                    "status": "completed",
                    "signatures": ["TOOL/shell/invalid arguments"],
                    "analysis_source": "trace_revision",
                    "trace_source_provenance": "exact",
                    "analysis_revision": "a" * 40,
                    "specialist_reports": {
                        "knowledge_base": {"results": [{"match_kind": "none"}]},
                        "github": {"results": [{"match_kind": "none"}]},
                        "code_investigations": [{}],
                    },
                    "supervisor_decision": {
                        "summary": "The failure is new and actionable.",
                        "decisions": [
                            {
                                "outcome": "create_issue",
                                "status": "confirmed",
                                "signatures": ["TOOL/shell/invalid arguments"],
                                "rationale": "No existing issue or KB page covers it.",
                            }
                        ],
                        "actions": [
                            {
                                "action": "create_issue",
                                "status": "dry_run",
                                "reference": "https://github.com/example/repo/issues/1",
                            }
                        ],
                        "references": ["https://github.com/example/repo/issues/1"],
                    },
                },
                {
                    "status": "completed",
                    "signatures": ["TOOL/git_add/list_type validation error"],
                    "occurrence_count": 12,
                    "analysis_source": "configured_ref",
                    "trace_source_provenance": "missing",
                    "analysis_revision": "b" * 40,
                    "specialist_reports": {
                        "knowledge_base": {"results": [{
                            "match_kind": "exact", "page": "pages/git-add.md", "status": "open",
                            "issue_url": "https://github.com/example/issues/issues/60",
                        }]},
                        "github": {"results": [{"match_kind": "none"}]},
                        "code_investigations": [],
                    },
                    "supervisor_decision": {
                        "summary": "Already documented with an open issue.",
                        "decisions": [{
                            "outcome": "no_action", "status": "confirmed",
                            "signatures": ["TOOL/git_add/list_type validation error"],
                            "rationale": "Documented and linked to an open issue.",
                        }],
                        "actions": [],
                        "references": [],
                    },
                },
            ],
        }
    )

    assert "grouped them into 1 episode(s). 1 new failure(s): 1 GitHub issue(s) filed" in report
    assert "1 already documented failure(s) recurred 12 time(s); no write was needed." in report
    assert "### New failures (1)" in report
    assert "issue https://github.com/example/repo/issues/1" in report
    assert "### Known failures that recurred (1)" in report
    assert "`pages/git-add.md` → https://github.com/example/issues/issues/60 (open) · 12 occurrence(s) in window" in report
    assert "**Round trip**" in report and "trace collection 1.2s" in report
    assert "commit recorded on the trace for 1 episode(s)" in report
    assert "Code investigations run: 1" in report
    assert "### " not in report.split("## Findings")[0]  # no per-episode blocks


@pytest.mark.parametrize("max_workflows_per_project", [4, 1])
def test_batch_bounds_projects_and_keeps_running_after_failure(
    monkeypatch,
    tmp_path,
    max_workflows_per_project,
    capsys,
):
    projects = [_settings(tmp_path, key) for key in ("one", "broken", "three")]
    settings = MultiProjectSettings(
        projects=projects,
        scheduler=SchedulerSettings(
            max_active_projects=2,
            max_workflows_per_project=max_workflows_per_project,
        ),
        observability=ObservabilitySettings(),
        run_directory=tmp_path / "batch-runs",
    )
    lock = Lock()
    active = 0
    peak = 0
    workflow_limits = {}

    class Memory:
        def __init__(self, **_kwargs):
            pass

        def stats(self):
            return {"active_work": 0}

    def run_project(project, **_kwargs):
        nonlocal active, peak
        assert "request_gate" not in _kwargs
        with lock:
            active += 1
            peak = max(peak, active)
            workflow_limits[project.project_key] = project.max_workflows
        try:
            time.sleep(0.02)
            if project.project_key == "broken":
                raise RuntimeError("project unavailable")
            return {
                "project_key": project.project_key,
                "source": {
                    "type": project.source_provider,
                    "instance_id": project.source_instance_id,
                },
                "status": "completed",
                "exit_code": 0,
            }
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(entrypoint, "run_project", run_project)
    crash_logs = []
    monkeypatch.setattr(
        "src.tools.tool.update_run_log",
        lambda gateway, key, body, attention: crash_logs.append((gateway.repository, key, attention)),
    )

    exit_code = entrypoint.run_batch(settings)
    # Only the crashed project gets a crash notice on its run log.
    assert [(repo, key) for repo, key, _ in crash_logs] == [("repo-broken", "broken")]
    assert "project unavailable" in crash_logs[0][2]

    assert exit_code == 1
    assert peak == 2
    assert workflow_limits == {
        "one": max_workflows_per_project,
        "broken": max_workflows_per_project,
        "three": max_workflows_per_project,
    }
    batch_file = next(settings.run_directory.glob("triage_batch_*.json"))
    summary = json.loads(batch_file.read_text(encoding="utf-8"))
    assert summary["max_workflows_per_project"] == max_workflows_per_project
    assert summary["metrics"]["status_counts"] == {"completed": 2, "failed": 1}
    assert summary["metrics"]["stages"]["execute_projects"]["output_count"] == 3
    assert [project["project_key"] for project in summary["projects"]] == [
        "broken",
        "one",
        "three",
    ]
    assert (
        next(
            project
            for project in summary["projects"]
            if project["project_key"] == "broken"
        )["status"]
        == "failed"
    )
    failed_project = next(
        project
        for project in summary["projects"]
        if project["project_key"] == "broken"
    )
    assert failed_project["error"] == "RuntimeError: project unavailable"
    assert not list(settings.run_directory.rglob("*.md"))
    terminal_output = json.loads(capsys.readouterr().out)
    assert terminal_output["result_path"] == str(batch_file)
    assert terminal_output["metrics"]["batch"]["status_counts"] == {"completed": 2, "failed": 1}
    assert set(terminal_output["metrics"]["projects"]) == {
        "broken",
        "one",
        "three",
    }
    assert terminal_output["metrics"]["report_issues"]["broken"] == []


def test_committed_production_config_loads_github_agent_and_stlc(monkeypatch):
    # The AgentCore image ships deploy/production.toml; it must load with only the secret bundle's env vars.
    for name in ("GITHUB_AGENT_LANGFUSE_PUBLIC_KEY", "GITHUB_AGENT_LANGFUSE_SECRET_KEY", "STLC_LANGFUSE_PUBLIC_KEY",
                 "STLC_LANGFUSE_SECRET_KEY", "TRIAGE_DATABASE_URL"):
        monkeypatch.setenv(name, "set")
    path = Path(__file__).resolve().parents[1] / "deploy" / "production.toml"

    settings = MultiProjectSettings.from_toml(path)

    assert [project.project_key for project in settings.projects] == ["github-agent", "stlc"]
    assert settings.projects[0].andromeda_config_path.is_file()
    assert settings.projects[0].window_minutes == 10080
    # Issues land in the team's repo; the run-log heartbeat stays in the shared issues repo.
    assert settings.projects[0].issue_target == ("VM-AI-Emerging-Tech", "ET-AI-GithubAgent")
    assert settings.projects[0].files_in_source_repository
    assert settings.projects[0].run_log_target == ("VM-AI-Emerging-Tech", "ET-TraceAnalyzer-Issues")
    # STLC is being tested: its code is read from ET-AI-STLC, its issues go to the shared repo.
    stlc = settings.projects[1]
    assert (stlc.organization, stlc.repository) == ("VM-AI-Emerging-Tech", "ET-AI-STLC")
    assert stlc.issue_target == stlc.run_log_target == ("VM-AI-Emerging-Tech", "ET-TraceAnalyzer-Issues")
