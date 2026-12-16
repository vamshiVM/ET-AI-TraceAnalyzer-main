"""The data types passed between pipeline stages.

TraceRecord, TraceEvent and TraceEvidence are the provider-neutral form every
trace-source adapter produces. TracingRun is what tracing.py builds from them, and
EpisodeTask is one group of similar failures handed to the agents. The *Report and
*Decision models are what the specialists, the supervisor and the severity scorer
return, and EpisodeWorkflowResult is one episode's entry in the run artifact.
"""

from pydantic import BaseModel, Field
from typing import Annotated, Any, Literal
from datetime import datetime

# Tag on the triage's own agent traces; source adapters skip traces carrying it.
INTERNAL_TRACE_TAG = "lta-internal"


class SourceProvenance(BaseModel):
    repository_url: str | None = None
    revision: str | None = None
    ref_name: str | None = None
    ref_type: str | None = None
    release: str | None = None
    environment: str | None = None
    version: str | None = None
    trace_name: str | None = None
    tags: list[str] = Field(default_factory=list)

    def partition_key(self) -> tuple[str | None, ...]:
        return (
            self.repository_url,
            self.revision,
            self.ref_name,
            self.ref_type,
            self.release,
            self.environment,
            self.version,
        )

    def has_vcs_metadata(self) -> bool:
        return any((self.repository_url, self.revision, self.ref_name, self.ref_type))


class TraceEvent(BaseModel):
    """Provider-neutral event attached to a trace record."""

    name: str
    timestamp: datetime | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class TraceEvidence(BaseModel):
    """Payload fetched only for records selected as episode evidence."""

    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    exception_type: str | None = None
    exception_message: str | None = None
    exception_stacktrace: str | None = None


class TraceRecord(BaseModel):
    """Canonical trace record shared by every telemetry-source adapter."""

    source_instance_id: str = "unknown"
    record_id: Annotated[
        str,
        Field(
            description="Stable provider record ID",
        ),
    ]
    trace_id: Annotated[str, Field(description="Links back to parent trace")]
    span_id: str | None = None
    parent_record_id: Annotated[
        str | None,
        Field(
            default=None,
            description="Parent record ID used to reconstruct the trace tree",
        ),
    ]
    operation_type: Annotated[
        str,
        Field(
            description="What kind of step this is: TOOL, AGENT, CHAIN, GENERATION, SPAN, EVENT"
        ),
    ]
    name: Annotated[
        str | None,
        Field(
            description="The specific step name (e.g. 'route_to_agent', 'AzureChatOpenAI')"
        ),
    ] = None
    start_time: Annotated[datetime, Field(description="When this step started")]
    end_time: datetime | None = None
    kind: str | None = None
    status_code: str = "UNSET"
    status_message: Annotated[
        str | None, Field(description="The error message text")
    ] = None
    severity: Annotated[
        str,
        Field(
            default="DEFAULT",
            description="Normalized severity: DEBUG, DEFAULT, WARNING, ERROR",
        ),
    ]
    is_root_observation: bool | None = None
    version: str | None = None
    environment: str | None = None
    trace_name: str | None = None
    tags: list[str] | None = None
    release: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    resource_attributes: dict[str, Any] = Field(default_factory=dict)
    events: list[TraceEvent] = Field(default_factory=list)
    evidence: TraceEvidence | None = None
    # Total tokens of a model call (GENERATION), when the source reports usage.
    usage_tokens: int | None = None

def _total_tokens(usage: Any) -> int | None:
    """Langfuse usageDetails -> total tokens; input + output when no total is reported."""

    if not isinstance(usage, dict) or not usage:
        return None
    total = usage.get("total")
    if total is None:
        parts = [usage.get(key) for key in ("input", "output")]
        total = sum(part for part in parts if isinstance(part, (int, float))) if any(
            isinstance(part, (int, float)) for part in parts
        ) else None
    return int(total) if isinstance(total, (int, float)) else None


def map_observation_to_trace_record(
    obs,
    *,
    source_instance_id: str = "unknown",
) -> TraceRecord:
    """Map a Langfuse-shaped object at the adapter edge.

    This compatibility mapper contains no Langfuse imports and is intentionally
    limited to attribute access so adapter tests can use lightweight objects.
    """

    try:
        metadata = getattr(obs, "metadata", None) or {}
        resource_attributes = metadata.get("resourceAttributes", {})
        if not isinstance(resource_attributes, dict):
            resource_attributes = {}
        return TraceRecord(
            source_instance_id=source_instance_id,
            trace_id=obs.trace_id,
            span_id=getattr(obs, "id", None),
            record_id=obs.id,
            parent_record_id=obs.parent_observation_id,
            operation_type=obs.type,
            name=obs.name,
            start_time=obs.start_time,
            end_time=getattr(obs, "end_time", None),
            status_message=obs.status_message,
            status_code="ERROR" if obs.level == "ERROR" else "UNSET",
            severity=obs.level,
            is_root_observation=getattr(obs, "is_root_observation", None),
            version=getattr(obs, "version", None),
            environment=getattr(obs, "environment", None),
            trace_name=getattr(obs, "trace_name", None),
            tags=getattr(obs, "tags", None),
            release=getattr(obs, "release", None),
            attributes=metadata,
            resource_attributes=resource_attributes,
            evidence=TraceEvidence(
                input=getattr(obs, "input", None),
                output=getattr(obs, "output", None),
                metadata=metadata,
            ),
            usage_tokens=_total_tokens(getattr(obs, "usage_details", None)),
        )
    except AttributeError as error:
        field = getattr(error, "name", None) or "unknown"
        raise AttributeError(
            f"Cannot map {type(obs).__name__}: missing observation field {field!r}"
        ) from error


class TraceReference(BaseModel):
    provider: str
    source_instance_id: str
    trace_id: str
    url: str | None = None


class TraceLoadFailure(BaseModel):
    source_instance_id: str
    operation: Literal["load_trace", "hydrate_evidence"]
    trace_id: str
    record_id: str | None = None
    error_type: str
    message: str
    transient: bool = False


class SourceFetchStats(BaseModel):
    request_attempt_count: int = 0
    successful_attempt_count: int = 0
    failed_attempt_count: int = 0
    terminal_failure_count: int = 0
    retry_count: int = 0
    retry_wait_s: float = 0.0
    request_gate_wait_s: float = 0.0
    request_window_s: float = 0.0
    page_count: int = 0
    response_item_count: int = 0
    request_latency: dict[str, Any] = Field(default_factory=dict)
    request_gate_wait_latency: dict[str, Any] = Field(default_factory=dict)
    retry_wait_latency: dict[str, Any] = Field(default_factory=dict)


class EpisodeTask(BaseModel):
    project_key: str = "default"
    similarity_group_id: str
    target_organization: str
    target_repository: str
    episodes: list[dict[str, Any]]
    record_ids: list[str] = Field(default_factory=list)
    source: SourceProvenance = Field(default_factory=SourceProvenance)
    analysis_repository: str | None = None
    analysis_requested_ref: str | None = None
    analysis_revision: str | None = None
    analysis_source: str | None = None
    trace_source_provenance: str = "unknown"

LookupStatus = Literal["success", "failed"]


class KnowledgeBaseCandidate(BaseModel):
    page: str
    signature: str
    signature_aliases: list[str] = Field(default_factory=list)
    title: str | None = None
    status: str | None = None
    issue_number: int | None = None
    issue_repository: str | None = None
    issue_url: str | None = None
    similarity_score: float = 0.0
    candidate_tier: Literal["exact", "same_operation", "same_type", "broader"]
    summary: str | None = None


class KnowledgeBaseLookup(BaseModel):
    signature: str
    lookup_status: LookupStatus
    match_kind: Literal["exact", "semantic", "none", "unknown"]
    page: str | None = None
    seen_in_runs: int | None = None
    issue_number: int | None = None
    issue_repository: str | None = None
    issue_url: str | None = None
    status: str | None = None
    documented_evidence: str | None = None
    candidates: list[KnowledgeBaseCandidate] = Field(default_factory=list)
    failure_reason: str | None = None


class KnowledgeBaseReport(BaseModel):
    lookup_status: LookupStatus
    results: list[KnowledgeBaseLookup]
    failure_reason: str | None = None


class GitHubLookup(BaseModel):
    signature: str
    lookup_status: LookupStatus
    match_kind: Literal["signature_marker", "semantic", "none", "unknown"]
    issue_number: int | None = None
    state: Literal["open", "closed"] | None = None
    title: str | None = None
    url: str | None = None
    evidence_excerpt: str | None = None
    failure_reason: str | None = None


class GitHubReport(BaseModel):
    lookup_status: LookupStatus
    results: list[GitHubLookup]
    failure_reason: str | None = None


class CandidateDecision(BaseModel):
    signature_id: str
    candidate_id: str | None = None
    evidence: str | None = None
    uncertainty: str | None = Field(
        default=None,
        description=(
            "Unresolved doubt that prevents deciding the match. Use JSON null for a "
            "confident match or no match; put that explanation in evidence. Never "
            "use the string 'None' to mean no uncertainty."
        ),
    )


class CandidateDecisionReport(BaseModel):
    results: list[CandidateDecision] = Field(min_length=1)


class CodeEvidence(BaseModel):
    path: str
    symbol: str | None = None
    finding: str


class CodeInvestigationFinding(BaseModel):
    signature_ids: list[str] = Field(min_length=1)
    investigation_status: Literal["confirmed", "insufficient"]
    root_cause: str | None = None
    shared_mechanism: str | None = None
    evidence: list[CodeEvidence] = Field(default_factory=list)
    uncertainty: str | None = None


class CodeInvestigationResponse(BaseModel):
    findings: list[CodeInvestigationFinding] = Field(min_length=1)


class CodeInvestigationReport(BaseModel):
    signatures: list[str] = Field(min_length=1)
    investigation_status: Literal["confirmed", "insufficient", "failed"]
    analysis_revision: str | None = None
    root_cause: str | None = None
    shared_mechanism: str | None = None
    evidence: list[CodeEvidence] = Field(default_factory=list)
    uncertainty: str | None = None
    failure_reason: str | None = None


def unresolved_required_evidence(context: dict) -> dict[str, str]:
    """Signatures with an application-detected blocker: write tools refuse them and
    the final decision for them is forced to defer."""

    return {
        gap["signature"]: f"Required evidence unresolved: {gap['gap']} Defer without writes."
        for gap in context.get("required_evidence", [])
    }


Severity = Literal["low", "medium", "high", "critical"]


class SeverityReport(BaseModel):
    """One episode group's severity: the model's probabilities plus the rule baseline."""

    status: Literal["success", "failed", "skipped"]
    severity: Severity | None = None
    model_severity: Severity | None = None
    baseline_severity: Severity | None = None
    baseline_reasons: list[str] = Field(default_factory=list)
    model_confidence: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None
    model: str | None = None
    seen_in_runs: int = 1
    escalated_from: Severity | None = None
    failure_reason: str | None = None


class TriageDecision(BaseModel):
    signatures: list[str] = Field(min_length=1)
    outcome: Literal[
        "no_action",
        "create_issue",
        "add_kb_page",
        "update_kb_page",
        "create_issue_and_add_kb",
        "defer",
    ]
    status: Literal["confirmed", "ambiguous", "failed"]
    rationale: str
    evidence_refs: list[str] = Field(default_factory=list)


class SupervisorDecision(BaseModel):
    summary: str
    decisions: list[TriageDecision] = Field(min_length=1)
    references: list[str] = Field(default_factory=list)


class SupervisorAction(BaseModel):
    action: Literal["create_issue", "add_kb_page", "update_kb_page"]
    status: str
    signatures: list[str] = Field(min_length=1)
    reference: str | None = None


class SupervisorReport(SupervisorDecision):
    actions: list[SupervisorAction] = Field(default_factory=list)


class SpecialistReports(BaseModel):
    knowledge_base: KnowledgeBaseReport
    github: GitHubReport
    code_investigations: list[CodeInvestigationReport] = Field(default_factory=list)
    severity: SeverityReport | None = None


class TracingStats(BaseModel):
    raw_error_count: int
    affected_trace_count: int
    observation_count: int
    incident_count: int
    exact_pattern_count: int
    similarity_group_count: int
    elapsed_s: float
    failed_trace_count: int = 0
    stages: dict[str, dict[str, Any]] = Field(default_factory=dict)
    source: dict[str, Any] = Field(default_factory=dict)

class TracingRun(BaseModel):
    episode_groups: list[list[dict[str, Any]]]
    stats: TracingStats
    failed_traces: list[TraceLoadFailure] = Field(default_factory=list)
    source_trace_references: list[TraceReference] = Field(default_factory=list)

    def episode_tasks(self, organization, repository, project_key="default"):
        # one task per similarity group so the supervisor can merge patterns
        # the code investigation proves share a single root cause
        tasks = []
        for group_number, episodes in enumerate(self.episode_groups):
            record_ids = sorted(
                {
                    observation.record_id
                    for episode in episodes
                    for occurrence in episode["trace_occurrences"]
                    for observation in occurrence["members"]
                }
            )
            tasks.append(
                EpisodeTask(
                    project_key=project_key,
                    similarity_group_id=f"similarity-{group_number}",
                    target_organization=organization,
                    target_repository=repository,
                    episodes=episodes,
                    record_ids=record_ids,
                    source=SourceProvenance.model_validate(
                        episodes[0].get("source_context", {})
                    ),
                )
            )
        return tasks


class EpisodeWorkflowResult(BaseModel):
    project_key: str = "default"
    signatures: list[str]
    signature_hash: str
    occurrence_count: int = 0
    similarity_group_id: str
    lane_id: int
    thread_id: str
    status: str
    skip_reason: str | None = None
    supervisor_decision: SupervisorReport | None = None
    specialist_reports: SpecialistReports | None = None
    error: str | None = None
    started_at: datetime
    completed_at: datetime
    elapsed_s: float
    queue_wait_s: float = 0.0
    last_seen_at: datetime | None = None  # newest occurrence in the episode's traces
    error_cost: dict[str, Any] | None = None  # error_cost.total_cost over the task's episodes
    owner: str = "app"  # "andromeda" when the step to fix is an Andromeda tool (src.data.ownership)
    stages: dict[str, dict[str, Any]] = Field(default_factory=dict)
    source: SourceProvenance = Field(default_factory=SourceProvenance)
    analysis_repository: str | None = None
    analysis_requested_ref: str | None = None
    analysis_revision: str | None = None
    analysis_source: str | None = None
    trace_source_provenance: str = "unknown"
    episode_input: str | None = None
    analysis_trace_references: list[TraceReference] = Field(default_factory=list)
