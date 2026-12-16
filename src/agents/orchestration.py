"""Runs a batch of episodes in parallel and collects one result per episode.

ParallelEpisodeRunner spreads episodes over 1-4 worker lanes. For each episode it
picks the source revision to analyze (the trace's git metadata when present,
otherwise the configured branch), builds the agents, runs the workflow from
workflow.py, and after a completed live episode records the newest occurrence on
the KB pages covering its signatures so recurrence is counted per new evidence. Each lane keeps one read-only
KB workspace and one code checkout per revision for its whole lifetime.
"""

from collections import Counter
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import subprocess
from threading import Lock
from tempfile import TemporaryDirectory
import time
from andromeda.tools.vfs_filesystem import FilesystemDriver
from andromeda.workspace import (
    BubblewrapProcessSettings,
    GitSeed,
    PostgresVFSSettings,
    WorkspaceHomeConfig,
    WorkspacePolicy,
    WorkspaceSession,
)

from src.agents.factory import AgentFactory
from src.agents.workflow import build_episode_workflow
from src.data.data_models import (
    EpisodeTask,
    EpisodeWorkflowResult,
    SpecialistReports,
    SupervisorReport,
    TraceReference,
)
from src.data.metrics import StageRecorder, latency_summary
from src.data.error_cost import total_cost
from src.data.ownership import owner
from src.tools.tool import signature_digest

logger = logging.getLogger(__name__)

def _as_datetime(value) -> datetime:
    """Episode timestamps are datetimes in memory but ISO strings once serialized."""

    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_GIT_REVISION = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")


class ParallelEpisodeRunner:
    """Run episode tasks across one to four worker lanes, preserving input order."""

    def __init__(
        self,
        agent_factory: AgentFactory,
        kb_driver: FilesystemDriver,
        clone_url: str,
        source_ref: str,
        max_workflows: int = 4,
        *,
        record_sightings: bool = True,
        code_workspace_backend: str = "bubblewrap_process",
    ) -> None:
        self.agent_factory = agent_factory
        self.kb_driver = kb_driver
        self.max_workflows = max_workflows
        self.clone_url = clone_url
        self.source_ref = source_ref
        self.record_sightings = record_sightings
        if code_workspace_backend not in {"bubblewrap_process", "local_fs"}:
            raise ValueError("Unsupported code workspace backend")
        self.code_workspace_backend = code_workspace_backend
        self.policy_block_message = getattr(
            agent_factory, "policy_block_message", None
        )
        self.metrics: dict = {}
        self._metrics_lock = Lock()
        self._lane_metrics: dict[str, dict] = {}
        self._configured_revision: str | None = None
        self._configured_resolution_error: Exception | None = None
        if not 1 <= max_workflows <= 4:
            raise ValueError("max_workflows must be between 1 and 4")
        if not clone_url or not source_ref:
            raise ValueError("clone_url and source_ref must be non-empty")

    @staticmethod
    def _canonical_repository(url: str) -> str:
        return url.rstrip("/").removesuffix(".git")

    def _resolve_configured_ref(self) -> str:
        if _GIT_REVISION.fullmatch(self.source_ref):
            return self.source_ref.lower()

        branch = self.source_ref.removeprefix("refs/heads/")
        target = f"refs/heads/{branch}"
        try:
            result = subprocess.run(
                [
                    "git",
                    "ls-remote",
                    "--exit-code",
                    "--heads",
                    self.clone_url,
                    target,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(
                f"Could not resolve configured source branch {self.source_ref!r}"
            ) from error
        if result.returncode:
            raise RuntimeError(
                f"Could not resolve configured source branch {self.source_ref!r}"
            )

        revisions = set()
        for line in result.stdout.splitlines():
            parts = line.split()
            if (
                len(parts) == 2
                and parts[1] == target
                and _GIT_REVISION.fullmatch(parts[0])
            ):
                revisions.add(parts[0].lower())
        if len(revisions) != 1:
            raise RuntimeError(
                f"Configured source branch {self.source_ref!r} was ambiguous"
            )
        return revisions.pop()

    def _requires_configured_ref(self, task: EpisodeTask) -> bool:
        source = task.source
        if source.repository_url and self._canonical_repository(
            source.repository_url
        ) != self._canonical_repository(self.clone_url):
            return False
        if (
            source.repository_url
            and source.revision
            and _GIT_REVISION.fullmatch(source.revision)
        ):
            return False
        return not (source.release and _GIT_REVISION.fullmatch(source.release))

    def _resolve_checkout(self, task: EpisodeTask) -> None:
        source = task.source
        if source.repository_url and self._canonical_repository(
            source.repository_url
        ) != self._canonical_repository(self.clone_url):
            raise ValueError("Source repository does not match configured repository")

        task.analysis_repository = self.clone_url
        if (
            source.repository_url
            and source.revision
            and _GIT_REVISION.fullmatch(source.revision)
        ):
            task.analysis_requested_ref = source.ref_name or source.revision
            task.analysis_revision = source.revision.lower()
            task.analysis_source = "trace_revision"
            task.trace_source_provenance = "exact"
            return
        if source.release and _GIT_REVISION.fullmatch(source.release):
            task.analysis_requested_ref = source.release
            task.analysis_revision = source.release.lower()
            task.analysis_source = "release_revision"
            task.trace_source_provenance = "release_revision"
            return
        if self._configured_resolution_error:
            raise RuntimeError(
                f"Configured source ref {self.source_ref!r} could not be resolved"
            ) from self._configured_resolution_error
        if not self._configured_revision:
            raise RuntimeError(
                f"Configured source ref {self.source_ref!r} was not resolved"
            )

        task.analysis_requested_ref = self.source_ref
        task.analysis_revision = self._configured_revision
        task.analysis_source = "configured_ref"
        task.trace_source_provenance = (
            "partial" if source.has_vcs_metadata() or source.release else "missing"
        )

    @staticmethod
    def _source_metadata(task: EpisodeTask) -> dict[str, str]:
        source = task.source
        values = {
            "trace_repository_url": source.repository_url,
            "trace_revision": source.revision,
            "trace_ref_name": source.ref_name,
            "trace_ref_type": source.ref_type,
            "trace_release": source.release,
            "trace_environment": source.environment,
            "trace_version": source.version,
            "trace_name": source.trace_name,
            "analysis_repository": task.analysis_repository,
            "analysis_requested_ref": task.analysis_requested_ref,
            "analysis_revision": task.analysis_revision,
            "analysis_source": task.analysis_source,
            "trace_source_provenance": task.trace_source_provenance,
        }
        return {key: value for key, value in values.items() if value}

    def _run_episode(
        self,
        task: EpisodeTask,
        run_id: str,
        lane_id: int,
        kb_session: WorkspaceSession,
        code_session: WorkspaceSession | None,
        setup_error: Exception | None = None,
    ) -> EpisodeWorkflowResult:
        from src.data.tracing import LTA_TRACE_TAG, serialize_episode_task

        started_at = datetime.now(timezone.utc)
        started = time.perf_counter()
        log_context = {
            "project_key": task.project_key,
            "run_id": run_id,
            "lane_id": lane_id,
        }
        metrics = StageRecorder("episode", logger, log_context, root_span=True)
        with metrics.observe(
            "prepare_episode",
            input_count=len(task.episodes),
        ) as metric:
            signatures = [episode["signature"] for episode in task.episodes]
            digest = signature_digest(
                "\n".join(
                    [
                        *(value or "" for value in task.source.partition_key()),
                        task.analysis_revision or "unresolved",
                        *signatures,
                    ]
                )
            )
            log_context["signature_hash"] = digest
            thread_id = f"triage-{run_id}-lane-{lane_id}-{digest[:12]}"
            episode_input = serialize_episode_task(task)
            metric.update(output_count=1, input_chars=len(episode_input))
        result_fields = {
            "project_key": task.project_key,
            "signatures": signatures,
            "signature_hash": digest,
            "occurrence_count": sum(int(episode.get("total_count") or 0) for episode in task.episodes),
            "last_seen_at": max((_as_datetime(e["last_seen"]) for e in task.episodes if e.get("last_seen")), default=None),
            "error_cost": total_cost(task.episodes),
            "owner": "andromeda" if any(owner(episode) == "andromeda" for episode in task.episodes) else "app",
            "similarity_group_id": task.similarity_group_id,
            "lane_id": lane_id,
            "thread_id": thread_id,
            "started_at": started_at,
            "episode_input": episode_input,
            "source": task.source,
            "analysis_repository": task.analysis_repository,
            "analysis_requested_ref": task.analysis_requested_ref,
            "analysis_revision": task.analysis_revision,
            "analysis_source": task.analysis_source,
            "trace_source_provenance": task.trace_source_provenance,
            "analysis_trace_references": (
                [
                    TraceReference(
                        provider="otlp",
                        source_instance_id=f"analysis:{task.project_key}",
                        trace_id=metrics.trace_id,
                    )
                ]
                if metrics.trace_id
                else []
            ),
        }
        agents = None
        try:
            with metrics.observe("validate_workspace") as metric:
                if setup_error:
                    raise setup_error
                if code_session is None:
                    raise RuntimeError("Source workspace was not created")
                metric["output_count"] = 1
            with metrics.observe("build_agents") as metric:
                agents = self.agent_factory.build_agents(
                    kb_session,
                    code_session,
                    code_investigation_available=bool(
                        task.analysis_revision and task.analysis_source
                    ),
                    signature_trace_ids={
                        episode["signature"]: episode.get(
                            "representative_trace_id"
                        )
                        for episode in task.episodes
                    },
                )
                metric["output_count"] = 1
            source_metadata = self._source_metadata(task)
            workflow_metadata = {
                "run_id": run_id,
                "source_project_key": task.project_key,
                "lane_id": lane_id,
                "signature_hash": digest,
                "similarity_group_id": task.similarity_group_id,
                "triage.internal": True,
                **source_metadata,
                "langfuse_attributes": {
                    "tags": [LTA_TRACE_TAG],
                    "metadata": {"triage.internal": "true"},
                },
            }
            with metrics.observe(
                "episode_workflow",
                input_count=1,
            ) as metric:
                workflow = build_episode_workflow(
                    agents,
                    self.agent_factory.tool_runtime,
                    task=task,
                    thread_id=thread_id,
                    metadata=workflow_metadata,
                    policy_block_message=self.policy_block_message,
                )
                workflow_result = workflow.execute(
                    state={},
                    thread_id=thread_id,
                    metadata=workflow_metadata,
                )
                metric["output_count"] = 1
                for stage_name, stage_metric in (
                    ("knowledge_base_lookup", workflow_result.get("kb_metrics")),
                    ("github_lookup", workflow_result.get("github_metrics")),
                    ("code_investigation", workflow_result.get("code_metrics")),
                    ("severity_scoring", workflow_result.get("severity_metrics")),
                    ("routing", workflow_result.get("routing_metrics")),
                    ("supervisor", workflow_result.get("supervisor_metrics")),
                    ("actions", workflow_result.get("action_metrics")),
                ):
                    if stage_metric:
                        metrics.stages[stage_name] = stage_metric
            with metrics.observe("render_result") as metric:
                supervisor_report = workflow_result.get("supervisor_report")
                if supervisor_report is None:
                    raise ValueError("Episode workflow returned no supervisor report")
                supervisor_decision = SupervisorReport.model_validate(
                    supervisor_report
                )
                specialist_reports = SpecialistReports.model_validate(
                    workflow_result.get("specialist_reports")
                )
                metric.update(
                    output_count=1,
                    tool_call_count=(
                        workflow_result.get("action_metrics", {}).get(
                            "tool_call_count", 0
                        )
                    ),
                )
            with metrics.observe("record_sighting") as metric:
                metric["output_count"] = 0
                if self.record_sightings:
                    try:
                        metric["output_count"] = self.agent_factory.tool_runtime.record_sighting(
                            [episode["signature"] for episode in task.episodes],
                            max(_as_datetime(episode["last_seen"]) for episode in task.episodes),
                        )
                    except Exception:
                        # The triage itself succeeded; a missed sighting only undercounts recurrence.
                        logger.exception("episode_sighting_record_failed", extra=log_context)
            total = metrics.finish(
                "total",
                started,
                output_count=1,
                status="completed",
            )
            return EpisodeWorkflowResult(
                **result_fields,
                status="completed",
                supervisor_decision=supervisor_decision,
                specialist_reports=specialist_reports,
                completed_at=datetime.now(timezone.utc),
                elapsed_s=total["elapsed_s"],
                stages=metrics.stages,
            )
        except Exception as exc:
            logger.exception(
                "episode_workflow_failed",
                extra={"run_id": run_id, "lane_id": lane_id, "signature_hash": digest},
            )
            total = metrics.finish(
                "total",
                started,
                output_count=0,
                status="failed",
                error_type=type(exc).__name__,
            )
            return EpisodeWorkflowResult(
                **result_fields,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                completed_at=datetime.now(timezone.utc),
                elapsed_s=total["elapsed_s"],
                stages=metrics.stages,
            )

        finally:
            if agents is not None and agents.code_investigator is not None:
                agents.code_investigator.close()

    def _run_lane(
        self,
        lane_id: int,
        tasks: list[tuple[int, EpisodeTask]],
        run_id: str,
    ) -> list[tuple[int, EpisodeWorkflowResult]]:
        started = time.perf_counter()
        log_context = {
            "run_id": run_id,
            "lane_id": lane_id,
            "project_key": tasks[0][1].project_key,
        }
        metrics = StageRecorder("workflow_lane", logger, log_context)
        with ExitStack() as stack:
            try:
                with metrics.observe("initialize_kb_workspace") as metric:
                    # Keep postgres_vfs's local staging dir out of ~/.andromeda (may be read-only).
                    kb_home = Path(stack.enter_context(TemporaryDirectory(prefix="triage-kb-")))
                    kb_session = stack.enter_context(
                        WorkspaceSession.create(
                            backend="postgres_vfs",
                            settings=PostgresVFSSettings(driver=self.kb_driver),
                            policy=WorkspacePolicy(read_only=True),
                            home=WorkspaceHomeConfig(base_dir=kb_home),
                        )
                    )
                    metric["output_count"] = 1
            except Exception as error:
                # Fail this lane's episodes, not the run: other lanes may already have
                # filed issues that the run report must still list.
                logger.exception("kb_workspace_failed", extra=log_context)
                return [
                    (order, self._run_episode(task, run_id, lane_id, None, None, setup_error=error))
                    for order, task in tasks
                ]

            results = []
            tasks_by_revision: dict[str, list[tuple[int, EpisodeTask]]] = {}
            with metrics.observe(
                "resolve_checkouts",
                input_count=len(tasks),
            ) as metric:
                checkout_failures = 0
                for order, task in tasks:
                    try:
                        self._resolve_checkout(task)
                    except Exception as error:
                        checkout_failures += 1
                        results.append(
                            (
                                order,
                                self._run_episode(
                                    task,
                                    run_id,
                                    lane_id,
                                    kb_session,
                                    None,
                                    setup_error=error,
                                ),
                            )
                        )
                        continue
                    tasks_by_revision.setdefault(task.analysis_revision, []).append(
                        (order, task)
                    )
                metric.update(
                    output_count=len(tasks) - checkout_failures,
                    failed_count=checkout_failures,
                    revision_count=len(tasks_by_revision),
                )

            workspace_setup_durations = []
            processed_result_count = len(results)
            with metrics.observe(
                "process_revisions",
                input_count=len(tasks_by_revision),
            ) as metric:
                for analysis_revision, revision_tasks in tasks_by_revision.items():
                    processed = 0
                    try:
                        with ExitStack() as code_stack:
                            workspace_started = time.perf_counter()
                            try:
                                workspace_options = (
                                    {"root": code_stack.enter_context(TemporaryDirectory(prefix="triage-code-"))}
                                    if self.code_workspace_backend == "local_fs"
                                    else {"settings": BubblewrapProcessSettings()}
                                )
                                code_session = code_stack.enter_context(
                                    WorkspaceSession.create(
                                        backend=self.code_workspace_backend,
                                        seed=GitSeed(
                                            repo_url=self.clone_url,
                                            ref=analysis_revision,
                                        ),
                                        policy=WorkspacePolicy(read_only=True),
                                        **workspace_options,
                                    )
                                )
                            finally:
                                workspace_setup_durations.append(
                                    time.perf_counter() - workspace_started
                                )
                            for order, task in revision_tasks:
                                result = self._run_episode(
                                    task,
                                    run_id,
                                    lane_id,
                                    kb_session,
                                    code_session,
                                )
                                results.append((order, result))
                                processed += 1
                    except Exception as error:
                        logger.exception(
                            "source_workspace_failed",
                            extra={
                                "run_id": run_id,
                                "lane_id": lane_id,
                                "analysis_revision": analysis_revision,
                            },
                        )
                        for order, task in revision_tasks[processed:]:
                            results.append(
                                (
                                    order,
                                    self._run_episode(
                                        task,
                                        run_id,
                                        lane_id,
                                        kb_session,
                                        None,
                                        setup_error=RuntimeError(
                                            f"Source checkout failed: {error}"
                                        ),
                                    ),
                                )
                            )
                metric.update(
                    output_count=len(results) - processed_result_count,
                    workspace_count=len(workspace_setup_durations),
                )
            total = metrics.finish(
                "total",
                started,
                input_count=len(tasks),
                output_count=len(results),
            )
            lane_metrics = {
                "task_count": len(tasks),
                "result_count": len(results),
                "revision_count": len(tasks_by_revision),
                "elapsed_s": total["elapsed_s"],
                "stages": metrics.stages,
                "workspace_setup_latency": latency_summary(
                    workspace_setup_durations
                ),
                "episode_latency": latency_summary(
                    [getattr(result, "elapsed_s", 0.0) for _, result in results],
                    wall_elapsed_s=total["elapsed_s"],
                ),
            }
            with self._metrics_lock:
                self._lane_metrics[str(lane_id)] = lane_metrics
            return results

    def run(
        self,
        tasks: list[EpisodeTask],
        run_id: str,
    ) -> list[EpisodeWorkflowResult]:
        """Run the supplied episodes and preserve their original order."""

        with self._metrics_lock:
            self._lane_metrics = {}
        if not tasks:
            self.metrics = {
                "configured_lane_count": self.max_workflows,
                "active_lane_count": 0,
                "task_count": 0,
                "status_counts": {},
                "stages": {},
                "episode_latency": latency_summary([]),
                "episode_queue_latency": latency_summary([]),
                "episode_latency_by_lane": {},
                "lanes": {},
            }
            return []

        started = time.perf_counter()
        scheduled_at = datetime.now(timezone.utc)
        log_context = {
            "run_id": run_id,
            "project_key": getattr(tasks[0], "project_key", "unknown"),
        }
        metrics = StageRecorder("workflow_runner", logger, log_context)
        self._configured_revision = None
        self._configured_resolution_error = None
        with metrics.observe("resolve_source_ref") as metric:
            requires_configured_ref = any(
                self._requires_configured_ref(task) for task in tasks
            )
            metric["required"] = requires_configured_ref
            if requires_configured_ref:
                try:
                    self._configured_revision = self._resolve_configured_ref()
                    metric["status"] = "resolved"
                    logger.info(
                        "configured_source_ref_resolved",
                        extra={
                            "source_ref": self.source_ref,
                            "analysis_revision": self._configured_revision,
                        },
                    )
                except Exception as error:
                    self._configured_resolution_error = error
                    metric.update(
                        status="failed",
                        error_type=type(error).__name__,
                    )
                    logger.warning(
                        "configured_source_ref_resolution_failed",
                        extra={"source_ref": self.source_ref, "error": str(error)},
                    )
            else:
                metric["status"] = "not_required"

        with metrics.observe(
            "schedule_lanes",
            input_count=len(tasks),
        ) as metric:
            lane_count = min(self.max_workflows, len(tasks))
            lanes: list[list[tuple[int, EpisodeTask]]] = [
                [] for _ in range(lane_count)
            ]
            for order, task in enumerate(tasks):
                lanes[order % lane_count].append((order, task))
            metric.update(
                output_count=lane_count,
                configured_lane_count=self.max_workflows,
            )

        completed: list[tuple[int, EpisodeWorkflowResult]] = []
        with metrics.observe(
            "execute_lanes",
            input_count=len(tasks),
        ) as metric:
            with ThreadPoolExecutor(max_workers=lane_count) as pool:
                futures = [
                    pool.submit(self._run_lane, lane_id, lane, run_id)
                    for lane_id, lane in enumerate(lanes)
                ]
                for future in as_completed(futures):
                    completed.extend(future.result())
            metric["output_count"] = len(completed)

        completed.sort(key=lambda item: item[0])
        results = [result for _, result in completed]
        for result in results:
            if hasattr(result, "started_at"):
                result.queue_wait_s = max(
                    0.0,
                    (result.started_at - scheduled_at).total_seconds(),
                )
        total = metrics.finish(
            "total",
            started,
            input_count=len(tasks),
            output_count=len(results),
        )
        by_lane = {
            str(lane_id): latency_summary(
                [
                    getattr(result, "elapsed_s", 0.0)
                    for result in results
                    if getattr(result, "lane_id", None) == lane_id
                ],
                wall_elapsed_s=self._lane_metrics.get(str(lane_id), {}).get(
                    "elapsed_s"
                ),
            )
            for lane_id in range(lane_count)
        }
        self.metrics = {
            "configured_lane_count": self.max_workflows,
            "active_lane_count": lane_count,
            "task_count": len(tasks),
            "status_counts": dict(
                Counter(getattr(result, "status", "unknown") for result in results)
            ),
            "stages": metrics.stages,
            "episode_latency": latency_summary(
                [getattr(result, "elapsed_s", 0.0) for result in results],
                wall_elapsed_s=metrics.stages["execute_lanes"]["elapsed_s"],
            ),
            "episode_queue_latency": latency_summary(
                [getattr(result, "queue_wait_s", 0.0) for result in results]
            ),
            "episode_latency_by_lane": by_lane,
            "lanes": dict(self._lane_metrics),
            "elapsed_s": total["elapsed_s"],
        }
        return results
