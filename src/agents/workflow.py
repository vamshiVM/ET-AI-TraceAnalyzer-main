"""The steps one episode (a group of similar failures) goes through.

build_episode_workflow wires an Andromeda WorkflowBuilder graph: prepare, then the
KB and GitHub lookups in parallel, then code investigation (only for signatures
both lookups missed), then decision-model severity scoring (when configured), then the
supervisor. Lookups settle exact matches without a model and only ask one about
the rest. The supervisor gets every report plus the `required_evidence` blockers
computed here, and its writes go through the tools in tools/tool.py.
"""

from __future__ import annotations

import json
import operator
import time
from typing import Annotated, Any, TypedDict, TypeVar

from andromeda import HumanMessage
from andromeda.core.workflow import WorkflowBuilder
from pydantic import BaseModel, ValidationError

from src.agents.factory import EpisodeAgents
from src.data.data_models import (
    CandidateDecision,
    CandidateDecisionReport,
    CodeInvestigationReport,
    CodeInvestigationResponse,
    EpisodeTask,
    GitHubLookup,
    GitHubReport,
    KnowledgeBaseLookup,
    KnowledgeBaseReport,
    SeverityReport,
    SpecialistReports,
    SupervisorAction,
    SupervisorDecision,
    SupervisorReport,
    TriageDecision,
    unresolved_required_evidence,
)
from src.data.severity import baseline_assessment, calibrated_confidence, escalate_for_recurrence, seen_in_runs
from src.data.tracing import serialize_episode_task
from src.tools.tool import TriageToolRuntime


class AgentResponseError(RuntimeError):
    """Raised when an agent does not honor its structured response contract."""


class PolicyBlockedError(RuntimeError):
    """Raised when middleware blocks the supervisor response."""


class EpisodeWorkflowState(TypedDict, total=False):
    lookup_input: Annotated[dict[str, Any], operator.or_]
    kb_report: dict[str, Any]
    github_report: dict[str, Any]
    kb_metrics: dict[str, Any]
    github_metrics: dict[str, Any]
    code_reports: list[dict[str, Any]]
    code_metrics: dict[str, Any]
    routing_metrics: dict[str, Any]
    severity_report: dict[str, Any] | None
    severity_metrics: dict[str, Any]
    supervisor_report: dict[str, Any]
    specialist_reports: dict[str, Any]
    supervisor_metrics: dict[str, Any]
    action_metrics: dict[str, Any]


SchemaT = TypeVar("SchemaT", bound=BaseModel)


def _raise_if_policy_blocked(
    messages: list[Any],
    policy_block_message: str | None,
) -> None:
    if policy_block_message and any(
        getattr(message, "type", None) in {"ai", "tool"}
        and getattr(message, "content", None) == policy_block_message
        for message in messages
    ):
        raise PolicyBlockedError("Agent execution was blocked by a security policy")


def require_structured(
    output: Any,
    schema: type[SchemaT],
    *,
    policy_block_message: str | None = None,
) -> SchemaT:
    """Accept Andromeda structured output or its documented message fallback."""

    if isinstance(output, schema):
        return output
    if isinstance(output, dict):
        try:
            return schema.model_validate(output)
        except ValidationError as error:
            raise AgentResponseError(
                f"{schema.__name__} response failed validation"
            ) from error
    if isinstance(output, list) and output:
        _raise_if_policy_blocked(output, policy_block_message)
        content = getattr(output[-1], "content", None)
        validation_error = None
        if isinstance(content, str):
            try:
                return schema.model_validate(json.loads(content))
            except (json.JSONDecodeError, ValueError, TypeError) as error:
                validation_error = error
        metadata = getattr(output[-1], "response_metadata", {}) or {}
        if metadata.get("finish_reason") == "length":
            raise AgentResponseError(
                f"{schema.__name__} response exhausted the model output token limit "
                "(finish_reason=length)"
            ) from validation_error
        if validation_error is not None:
            raise AgentResponseError(
                f"{schema.__name__} response was not valid JSON"
            ) from validation_error
    raise AgentResponseError(f"Agent did not return {schema.__name__}")


def _lookup_view(
    task: EpisodeTask,
    signatures: list[str] | None = None,
) -> dict[str, Any]:
    selected = set(signatures) if signatures is not None else None
    episodes = [
        {
            "signature": episode["signature"],
            "occurrences": episode.get("total_count"),
            "trace_count": episode.get("trace_count"),
            "representative_trace_id": episode.get("representative_trace_id"),
            "recovery_observed": episode.get("recovery_observed"),
            "recovered_later": episode.get("recovered_later"),
            "root_of_run": not episode.get("ancestor_chain"),
        }
        for episode in task.episodes
        if selected is None or episode["signature"] in selected
    ]
    return {
        "repository": f"{task.target_organization}/{task.target_repository}",
        "similarity_group_id": task.similarity_group_id,
        "analysis_revision": task.analysis_revision,
        "analysis_source": task.analysis_source,
        "trace_source_provenance": task.trace_source_provenance,
        "episodes": episodes,
    }


def _failed_kb_report(signatures: list[str], error: Exception) -> KnowledgeBaseReport:
    reason = f"{type(error).__name__}: {error}"
    return KnowledgeBaseReport(
        lookup_status="failed",
        results=[
            KnowledgeBaseLookup(
                signature=signature,
                lookup_status="failed",
                match_kind="unknown",
                failure_reason=reason,
            )
            for signature in signatures
        ],
        failure_reason=reason,
    )


def _failed_github_report(signatures: list[str], error: Exception) -> GitHubReport:
    reason = f"{type(error).__name__}: {error}"
    return GitHubReport(
        lookup_status="failed",
        results=[
            GitHubLookup(
                signature=signature,
                lookup_status="failed",
                match_kind="unknown",
                failure_reason=reason,
            )
            for signature in signatures
        ],
        failure_reason=reason,
    )


def _require_signatures(report: BaseModel, signatures: list[str]) -> None:
    returned = [result.signature for result in report.results]
    if len(returned) != len(set(returned)) or set(returned) != set(signatures):
        raise AgentResponseError(
            f"Expected results for {sorted(signatures)}, received {sorted(returned)}"
        )


def _signature_ids(signatures: list[str]) -> dict[str, str]:
    return {f"s{index}": signature for index, signature in enumerate(signatures)}


def _decision_map(
    report: CandidateDecisionReport,
    expected: dict[str, str],
) -> dict[str, CandidateDecision]:
    returned = [result.signature_id for result in report.results]
    if len(returned) != len(set(returned)) or set(returned) != set(expected):
        raise AgentResponseError(
            f"Expected decisions for {sorted(expected)}, received {sorted(returned)}"
        )
    return {result.signature_id: result for result in report.results}


def _first_failure(results: list[Any]) -> str | None:
    return next(
        (result.failure_reason for result in results if result.failure_reason),
        None,
    )


def _validate_kb_report(
    report: KnowledgeBaseReport,
    *,
    allow_unknown: bool = False,
) -> None:
    for result in report.results:
        if result.lookup_status == "failed":
            if result.match_kind != "unknown" or not result.failure_reason:
                raise AgentResponseError("Invalid failed knowledge-base result")
        elif result.match_kind in {"exact", "semantic"}:
            if not result.page:
                raise AgentResponseError("KB match requires a page")
        elif result.match_kind != "none" and not allow_unknown:
            raise AgentResponseError("Invalid unknown knowledge-base result")
    expected_status = (
        "failed"
        if any(result.lookup_status == "failed" for result in report.results)
        else "success"
    )
    if report.lookup_status != expected_status:
        raise AgentResponseError("Knowledge-base report status is inconsistent")


def _validate_github_report(report: GitHubReport) -> None:
    for result in report.results:
        if result.lookup_status == "failed":
            if result.match_kind != "unknown" or not result.failure_reason:
                raise AgentResponseError("Invalid failed GitHub result")
        elif result.match_kind in {"signature_marker", "semantic"}:
            if result.issue_number is None or result.state is None:
                raise AgentResponseError(
                    "GitHub match requires an issue number and state"
                )
        elif result.match_kind != "none":
            raise AgentResponseError("Invalid unknown GitHub result")
    expected_status = (
        "failed"
        if any(result.lookup_status == "failed" for result in report.results)
        else "success"
    )
    if report.lookup_status != expected_status:
        raise AgentResponseError("GitHub report status is inconsistent")


def _required_evidence(state: EpisodeWorkflowState, task: EpisodeTask) -> list[dict[str, str]]:
    """Known decision blockers; other semantic gaps remain the supervisor's judgment."""

    github = {item["signature"]: item for item in state["github_report"]["results"]}
    confirmed = {
        signature for report in state["code_reports"]
        if report["investigation_status"] == "confirmed"
        for signature in report["signatures"]
    }
    source = f"{task.target_organization}/{task.target_repository}"
    gaps = []
    for kb in state["kb_report"]["results"]:
        signature = kb["signature"]
        gh = github[signature]
        for report, lookup in ((kb, "Knowledge-base"), (gh, "GitHub")):
            if report["lookup_status"] == "failed":
                gaps.append({"signature": signature, "gap": f"{lookup} lookup failed; unknown is not a confident no-match."})
        kb_state = kb.get("status")
        conflicting_status = (
            kb_state == "open" and gh.get("state") == "closed"
            or kb_state in {"closed", "fixed", "resolved"} and gh.get("state") == "open"
        )
        if (
            kb.get("issue_number") is not None
            and kb.get("issue_number") == gh.get("issue_number")
            and kb.get("issue_repository") == source
            and conflicting_status
        ):
            gaps.append({"signature": signature, "gap": "KB and GitHub disagree on the same issue's status."})
        if kb["match_kind"] == gh["match_kind"] == "none" and signature not in confirmed:
            gaps.append({"signature": signature, "gap": "Both lookups missed and no confirmed code investigation supports a write."})
    return gaps


def build_episode_workflow(
    agents: EpisodeAgents,
    runtime: TriageToolRuntime,
    *,
    task: EpisodeTask,
    thread_id: str,
    metadata: dict[str, Any],
    policy_block_message: str | None = None,
) -> WorkflowBuilder:
    """Build the workflow for one episode; ParallelEpisodeRunner runs it and owns the agents."""

    def invoke_metadata(role: str) -> dict[str, Any]:
        return {**metadata, "agent_role": role}

    def prepare(_state: EpisodeWorkflowState) -> dict[str, Any]:
        return {"lookup_input": _lookup_view(task)}

    def kb_lookup(state: EpisodeWorkflowState) -> dict[str, Any]:
        started = time.perf_counter()
        signatures = [episode["signature"] for episode in task.episodes]
        model_invoked = False
        model_wait_s = 0.0
        candidate_count = 0
        page_count = 0
        try:
            prefetch = runtime.prepare_knowledge_base(signatures)
            page_count = int(prefetch.get("page_count", 0))
            prefetch_report = KnowledgeBaseReport.model_validate(prefetch)
            _require_signatures(prefetch_report, signatures)
            _validate_kb_report(prefetch_report, allow_unknown=True)
            unresolved = [
                result
                for result in prefetch_report.results
                if result.lookup_status == "success" and result.match_kind == "unknown"
            ]
            candidate_count = sum(len(result.candidates) for result in unresolved)
            if unresolved:
                model_invoked = True
                unresolved_signatures = [result.signature for result in unresolved]
                signature_by_id = _signature_ids(unresolved_signatures)
                unresolved_by_signature = {
                    result.signature: result for result in unresolved
                }
                candidates_by_signature_id = {
                    signature_id: {
                        f"c{index}": candidate
                        for index, candidate in enumerate(
                            unresolved_by_signature[signature].candidates
                        )
                    }
                    for signature_id, signature in signature_by_id.items()
                }
                try:
                    with runtime.model_slot("knowledge_base") as model_wait_s:
                        response = agents.knowledge_base.invoke(
                            [
                                HumanMessage(
                                    content=json.dumps(
                                        {
                                            "episode": _lookup_view(
                                                task,
                                                unresolved_signatures,
                                            ),
                                            "items": [
                                                {
                                                    "signature_id": signature_id,
                                                    "signature": signature,
                                                    "candidates": [
                                                        {
                                                            "candidate_id": candidate_id,
                                                            **candidate.model_dump(
                                                                mode="json"
                                                            ),
                                                        }
                                                        for candidate_id, candidate in candidates_by_signature_id[
                                                            signature_id
                                                        ].items()
                                                    ],
                                                }
                                                for signature_id, signature in signature_by_id.items()
                                            ],
                                        },
                                        default=str,
                                    )
                                )
                            ],
                            thread_id=thread_id,
                            metadata=invoke_metadata("knowledge_base"),
                        )
                    semantic_report = require_structured(
                        response,
                        CandidateDecisionReport,
                        policy_block_message=policy_block_message,
                    )
                    decisions = _decision_map(semantic_report, signature_by_id)
                    semantic_results = []
                    for signature_id, signature in signature_by_id.items():
                        decision = decisions[signature_id]
                        uncertainty = (decision.uncertainty or "").strip()
                        if uncertainty:
                            semantic_results.append(
                                KnowledgeBaseLookup(
                                    signature=signature,
                                    lookup_status="failed",
                                    match_kind="unknown",
                                    failure_reason=uncertainty,
                                )
                            )
                        elif decision.candidate_id is None:
                            semantic_results.append(
                                KnowledgeBaseLookup(
                                    signature=signature,
                                    lookup_status="success",
                                    match_kind="none",
                                )
                            )
                        else:
                            candidate = candidates_by_signature_id[
                                signature_id
                            ].get(decision.candidate_id)
                            if candidate is None:
                                raise AgentResponseError(
                                    f"Unknown KB candidate {decision.candidate_id!r} "
                                    f"for {signature_id}"
                                )
                            semantic_results.append(
                                KnowledgeBaseLookup(
                                    signature=signature,
                                    lookup_status="success",
                                    match_kind="semantic",
                                    page=candidate.page,
                                    issue_number=candidate.issue_number,
                                    issue_repository=candidate.issue_repository,
                                    issue_url=candidate.issue_url,
                                    status=candidate.status,
                                    documented_evidence=(
                                        decision.evidence or candidate.summary
                                    ),
                                )
                            )
                    semantic_report = KnowledgeBaseReport(
                        lookup_status=(
                            "failed"
                            if any(
                                result.lookup_status == "failed"
                                for result in semantic_results
                            )
                            else "success"
                        ),
                        results=semantic_results,
                        failure_reason=_first_failure(semantic_results),
                    )
                except Exception as error:
                    semantic_report = _failed_kb_report(
                        unresolved_signatures,
                        error,
                    )
                semantic_by_signature = {
                    result.signature: result for result in semantic_report.results
                }
                results = [
                    semantic_by_signature.get(result.signature, result)
                    for result in prefetch_report.results
                ]
                report = KnowledgeBaseReport(
                    lookup_status=(
                        "failed"
                        if any(result.lookup_status == "failed" for result in results)
                        else "success"
                    ),
                    results=results,
                    failure_reason=semantic_report.failure_reason,
                )
            else:
                report = prefetch_report
            _validate_kb_report(report)
        except Exception as error:
            report = _failed_kb_report(signatures, error)
        return {
            "kb_report": report.model_dump(mode="json"),
            "kb_metrics": {
                "elapsed_s": time.perf_counter() - started,
                "model_invoked": model_invoked,
                "model_wait_s": model_wait_s,
                "page_count": page_count,
                "candidate_count": candidate_count,
                "exact_match_count": sum(
                    result.match_kind == "exact" for result in report.results
                ),
                "status": report.lookup_status,
            },
        }

    def github_lookup(state: EpisodeWorkflowState) -> dict[str, Any]:
        started = time.perf_counter()
        signatures = [episode["signature"] for episode in task.episodes]
        candidate_count = 0
        unique_candidate_count = 0
        model_invoked = False
        model_wait_s = 0.0
        try:
            prefetch = runtime.prepare_github(
                task.target_organization,
                task.target_repository,
                signatures,
            )
            catalog = {
                candidate["issue_number"]: candidate
                for candidate in prefetch.get("candidate_catalog", [])
            }
            unique_candidate_count = len(catalog)
            deterministic: dict[str, GitHubLookup] = {}
            unresolved_results = []
            for result in prefetch.get("results", []):
                candidates = [
                    catalog[number]
                    for number in result.get("candidate_issue_numbers", [])
                    if number in catalog
                ]
                marker_numbers = set(result.get("signature_marker_issue_numbers", []))
                candidate_count += len(candidates)
                markers = [
                    candidate
                    for candidate in candidates
                    if candidate.get("issue_number") in marker_numbers
                ]
                if not candidates:
                    deterministic[result["signature"]] = GitHubLookup(
                        signature=result["signature"],
                        lookup_status="success",
                        match_kind="none",
                    )
                elif len(markers) == 1:
                    marker = markers[0]
                    deterministic[result["signature"]] = GitHubLookup(
                        signature=result["signature"],
                        lookup_status="success",
                        match_kind="signature_marker",
                        issue_number=marker["issue_number"],
                        state=marker["state"],
                        title=marker["title"],
                        url=marker.get("url"),
                        evidence_excerpt=marker.get("evidence_excerpt"),
                    )
                else:
                    unresolved_results.append(result)

            unresolved_signatures = [
                signature for signature in signatures if signature not in deterministic
            ]
            if unresolved_signatures:
                model_invoked = True
                signature_by_id = _signature_ids(unresolved_signatures)
                unresolved_by_signature = {
                    result["signature"]: result for result in unresolved_results
                }
                candidates_by_signature_id = {
                    signature_id: {
                        f"c{index}": (
                            catalog[number],
                            (
                                "signature_marker"
                                if number
                                in set(
                                    unresolved_by_signature[signature].get(
                                        "signature_marker_issue_numbers", []
                                    )
                                )
                                else "semantic"
                            ),
                        )
                        for index, number in enumerate(
                            unresolved_by_signature[signature].get(
                                "candidate_issue_numbers", []
                            )
                        )
                        if number in catalog
                    }
                    for signature_id, signature in signature_by_id.items()
                }
                try:
                    with runtime.model_slot("github_issue") as model_wait_s:
                        response = agents.github_issue.invoke(
                            [
                                HumanMessage(
                                    content=json.dumps(
                                        {
                                            "episode": _lookup_view(
                                                task,
                                                unresolved_signatures,
                                            ),
                                            "items": [
                                                {
                                                    "signature_id": signature_id,
                                                    "signature": signature,
                                                    "candidates": [
                                                        {
                                                            "candidate_id": candidate_id,
                                                            "match_kind": match_kind,
                                                            **candidate,
                                                        }
                                                        for candidate_id, (
                                                            candidate,
                                                            match_kind,
                                                        ) in candidates_by_signature_id[
                                                            signature_id
                                                        ].items()
                                                    ],
                                                }
                                                for signature_id, signature in signature_by_id.items()
                                            ],
                                        },
                                        default=str,
                                    )
                                )
                            ],
                            thread_id=thread_id,
                            metadata=invoke_metadata("github_issue"),
                        )
                    semantic_report = require_structured(
                        response,
                        CandidateDecisionReport,
                        policy_block_message=policy_block_message,
                    )
                    decisions = _decision_map(semantic_report, signature_by_id)
                    semantic_results = []
                    for signature_id, signature in signature_by_id.items():
                        decision = decisions[signature_id]
                        uncertainty = (decision.uncertainty or "").strip()
                        if uncertainty:
                            semantic_results.append(
                                GitHubLookup(
                                    signature=signature,
                                    lookup_status="failed",
                                    match_kind="unknown",
                                    failure_reason=uncertainty,
                                )
                            )
                        elif decision.candidate_id is None:
                            semantic_results.append(
                                GitHubLookup(
                                    signature=signature,
                                    lookup_status="success",
                                    match_kind="none",
                                )
                            )
                        else:
                            selected = candidates_by_signature_id[
                                signature_id
                            ].get(decision.candidate_id)
                            if selected is None:
                                raise AgentResponseError(
                                    f"Unknown GitHub candidate {decision.candidate_id!r} "
                                    f"for {signature_id}"
                                )
                            candidate, match_kind = selected
                            semantic_results.append(
                                GitHubLookup(
                                    signature=signature,
                                    lookup_status="success",
                                    match_kind=match_kind,
                                    issue_number=candidate["issue_number"],
                                    state=candidate["state"],
                                    title=candidate["title"],
                                    url=candidate.get("url"),
                                    evidence_excerpt=(
                                        decision.evidence
                                        or candidate.get("evidence_excerpt")
                                    ),
                                )
                            )
                    semantic_report = GitHubReport(
                        lookup_status=(
                            "failed"
                            if any(
                                result.lookup_status == "failed"
                                for result in semantic_results
                            )
                            else "success"
                        ),
                        results=semantic_results,
                        failure_reason=_first_failure(semantic_results),
                    )
                except Exception as error:
                    semantic_report = _failed_github_report(
                        unresolved_signatures,
                        error,
                    )
                semantic_by_signature = {
                    result.signature: result for result in semantic_report.results
                }
            else:
                semantic_report = GitHubReport(lookup_status="success", results=[])
                semantic_by_signature = {}
            results = [
                deterministic.get(signature) or semantic_by_signature[signature]
                for signature in signatures
            ]
            report = GitHubReport(
                lookup_status=(
                    "failed"
                    if any(result.lookup_status == "failed" for result in results)
                    else "success"
                ),
                results=results,
                failure_reason=semantic_report.failure_reason,
            )
            _validate_github_report(report)
        except Exception as error:
            report = _failed_github_report(signatures, error)
        return {
            "github_report": report.model_dump(mode="json"),
            "github_metrics": {
                "elapsed_s": time.perf_counter() - started,
                "model_invoked": model_invoked,
                "model_wait_s": model_wait_s,
                "candidate_count": candidate_count,
                "unique_candidate_count": unique_candidate_count,
                "exact_match_count": sum(
                    result.match_kind == "signature_marker" for result in report.results
                ),
                "status": report.lookup_status,
            },
        }

    def investigate_code(state: EpisodeWorkflowState) -> dict[str, Any]:
        started = time.perf_counter()
        code_investigator = getattr(agents, "code_investigator", None)
        kb_by_signature = {
            result.signature: result
            for result in KnowledgeBaseReport.model_validate(
                state["kb_report"]
            ).results
        }
        github_by_signature = {
            result.signature: result
            for result in GitHubReport.model_validate(state["github_report"]).results
        }
        signatures = [
            episode["signature"]
            for episode in task.episodes
            if kb_by_signature[episode["signature"]].lookup_status == "success"
            and kb_by_signature[episode["signature"]].match_kind == "none"
            and github_by_signature[episode["signature"]].lookup_status == "success"
            and github_by_signature[episode["signature"]].match_kind == "none"
        ]
        model_wait_s = 0.0
        reports: list[CodeInvestigationReport] = []
        if not signatures:
            skip_reason = "not_required"
        elif code_investigator is None or not task.analysis_revision:
            skip_reason = "analysis_revision_unavailable"
        else:
            skip_reason = None
            signature_by_id = _signature_ids(signatures)
            selected_task = task.model_copy(
                update={
                    "episodes": [
                        episode
                        for episode in task.episodes
                        if episode["signature"] in signatures
                    ]
                }
            )
            try:
                with runtime.model_slot("code_investigator") as model_wait_s:
                    response = code_investigator.invoke(
                        [
                            HumanMessage(
                                content=json.dumps(
                                    {
                                        "repository": (
                                            f"{task.target_organization}/"
                                            f"{task.target_repository}"
                                        ),
                                        "analysis_revision": task.analysis_revision,
                                        "assigned_signatures": [
                                            {
                                                "signature_id": signature_id,
                                                "signature": signature,
                                            }
                                            for signature_id, signature in signature_by_id.items()
                                        ],
                                        "episode_evidence": serialize_episode_task(
                                            selected_task
                                        ),
                                    },
                                    default=str,
                                )
                            )
                        ],
                        thread_id=thread_id,
                        metadata=invoke_metadata("code_investigator"),
                    )
                investigation = require_structured(
                    response,
                    CodeInvestigationResponse,
                    policy_block_message=policy_block_message,
                )
                returned_ids = [
                    signature_id
                    for finding in investigation.findings
                    for signature_id in finding.signature_ids
                ]
                if (
                    len(returned_ids) != len(set(returned_ids))
                    or set(returned_ids) != set(signature_by_id)
                ):
                    raise AgentResponseError(
                        f"Expected code findings for {sorted(signature_by_id)}, "
                        f"received {sorted(returned_ids)}"
                    )
                for finding in investigation.findings:
                    if finding.investigation_status == "confirmed" and (
                        not finding.root_cause or not finding.evidence
                    ):
                        raise AgentResponseError(
                            "Confirmed code finding requires a root cause and evidence"
                        )
                    if (
                        finding.investigation_status == "insufficient"
                        and not finding.uncertainty
                    ):
                        raise AgentResponseError(
                            "Insufficient code finding requires uncertainty"
                        )
                    reports.append(
                        CodeInvestigationReport(
                            signatures=[
                                signature_by_id[signature_id]
                                for signature_id in finding.signature_ids
                            ],
                            investigation_status=finding.investigation_status,
                            analysis_revision=task.analysis_revision,
                            root_cause=finding.root_cause,
                            shared_mechanism=finding.shared_mechanism,
                            evidence=finding.evidence,
                            uncertainty=finding.uncertainty,
                        )
                    )
            except Exception as error:
                reports = [
                    CodeInvestigationReport(
                        signatures=signatures,
                        investigation_status="failed",
                        analysis_revision=task.analysis_revision,
                        failure_reason=f"{type(error).__name__}: {error}",
                    )
                ]
        return {
            "code_reports": [report.model_dump(mode="json") for report in reports],
            "code_metrics": {
                "elapsed_s": time.perf_counter() - started,
                "model_invoked": skip_reason is None,
                "model_wait_s": model_wait_s,
                "attempt_count": int(skip_reason is None),
                "requested_signature_count": len(signatures),
                "report_count": len(reports),
                "skip_reason": skip_reason,
                "status": (
                    "failed"
                    if any(
                        report.investigation_status == "failed" for report in reports
                    )
                    else "success"
                    if reports
                    else "skipped"
                ),
            },
        }

    def score_severity(state: EpisodeWorkflowState) -> dict[str, Any]:
        started = time.perf_counter()
        scorer = getattr(agents, "severity", None)
        baseline, baseline_reasons = baseline_assessment(task.episodes)
        model_wait_s = 0.0
        try:
            if scorer is None:
                # No LAMBDA_API_BASE: the rule baseline still sets the severity and priority label.
                raise LookupError("no severity scorer configured")
            with runtime.model_slot("severity") as model_wait_s:
                # The scorer's context is small; send only what the question needs.
                scored = scorer.score({
                    "episode": {
                        "repository": f"{task.target_organization}/{task.target_repository}",
                        "signatures": [
                            {key: value for key, value in episode.items() if key != "representative_trace_id"}
                            for episode in _lookup_view(task)["episodes"]
                        ],
                    },
                    "baseline_severity": baseline,
                    "knowledge_base": [
                        {"match": r.get("match_kind"), "status": r.get("status")} for r in state["kb_report"]["results"]
                    ],
                    "github": [
                        {"match": r.get("match_kind"), "state": r.get("state")} for r in state["github_report"]["results"]
                    ],
                    "code": [
                        {"status": r.get("investigation_status"), "root_cause": (r.get("root_cause") or "")[:300]}
                        for r in state["code_reports"]
                    ],
                })
            report = SeverityReport(
                status="success",
                severity=scored["severity"],
                model_severity=scored["severity"],
                baseline_severity=baseline,
                baseline_reasons=baseline_reasons,
                model_confidence=scored["confidence"],
                probabilities=scored["probabilities"],
                confidence=calibrated_confidence(scored["confidence"], scored["severity"], baseline),
                model=scored.get("model"),
            )
        except Exception as error:
            # Keep the rule baseline so the report still carries a level.
            report = SeverityReport(
                status="skipped" if scorer is None else "failed", severity=baseline, baseline_severity=baseline, baseline_reasons=baseline_reasons,
                failure_reason=None if scorer is None else f"{type(error).__name__}: {error}",
            )
        # Recurrence across runs is applied after the model so it cannot be double counted.
        report.seen_in_runs = seen_in_runs(state["kb_report"]["results"])
        escalated = escalate_for_recurrence(report.severity, report.seen_in_runs)
        if escalated != report.severity:
            report.escalated_from, report.severity = report.severity, escalated
        return {
            "severity_report": report.model_dump(mode="json"),
            "severity_metrics": {
                "elapsed_s": time.perf_counter() - started,
                "model_invoked": scorer is not None,
                "model_wait_s": model_wait_s,
                "status": report.status,
                "severity": report.severity,
                "confidence": report.confidence,
            },
        }

    def supervise(state: EpisodeWorkflowState) -> dict[str, Any]:
        started = time.perf_counter()
        code_available = getattr(agents, "code_investigator", None) is not None
        code_skip_reason = state["code_metrics"]["skip_reason"]
        action_context = getattr(agents, "action_context", None)
        if action_context is not None:
            action_context["knowledge_base_report"] = state["kb_report"]
            action_context["required_evidence"] = _required_evidence(state, task)
            action_context["severity_report"] = state.get("severity_report")
        supervisor_payload = {
            "episode": state["lookup_input"],
            "issue_write_repository": (
                f"{runtime.issue_organization}/{runtime.issue_repository}"
            ),
            "knowledge_base_report": state["kb_report"],
            "github_report": state["github_report"],
            "code_investigation_available": code_available,
            "code_investigation_skip_reason": code_skip_reason,
            "code_investigation_reports": state["code_reports"],
            "severity": state.get("severity_report"),
            "required_evidence": (action_context or {}).get("required_evidence", []),
        }
        supervisor_input = json.dumps(supervisor_payload, default=str)
        with runtime.model_slot("supervisor") as model_wait_s:
            response = agents.supervisor.invoke(
                [HumanMessage(content=supervisor_input)],
                thread_id=thread_id,
                metadata=invoke_metadata("supervisor"),
            )
        messages = (
            response
            if isinstance(response, list)
            else list((action_context or {}).get("supervisor_messages", []))
        )
        policy_blocked = False
        try:
            _raise_if_policy_blocked(messages, policy_block_message)
            decision = require_structured(response, SupervisorDecision)
        except PolicyBlockedError:
            # Fail safe, not closed: a deferral completes the episode instead of
            # failing the whole run on a false-positive policy block.
            policy_blocked = True
            decision = SupervisorDecision(
                summary="Security policy blocked the supervisor; no write was authorized.",
                decisions=[TriageDecision(
                    signatures=[episode["signature"] for episode in task.episodes],
                    outcome="defer", status="ambiguous",
                    rationale="Supervisor execution was blocked by a security policy; review this episode manually.",
                )],
            )
        unresolved = unresolved_required_evidence(action_context or {})
        for item in decision.decisions:
            if item.outcome != "defer" and unresolved.keys() & set(item.signatures):
                item.outcome = "defer"
                item.status = "ambiguous"
                item.rationale = "Required evidence remains unresolved; no write is authorized."
        action_results = list(getattr(agents, "action_results", []))
        actions = []
        references = []
        for result in action_results:
            action = result["action"]
            status = result["status"]
            if action == "create_issue":
                action_signatures = result["signatures"]
                issue_number = result.get("issue_number")
                reference = result.get("url") or (
                    f"#{issue_number}" if issue_number is not None else None
                )
                reference = reference or result.get("candidate_url")
            elif action == "add_kb_page":
                action_signatures = result["signatures"]
                reference = result.get("page")
            else:
                signature = result["signature"]
                action_signatures = [signature]
                reference = result.get("page")
            if reference:
                references.append(reference)
            actions.append(
                SupervisorAction(
                    action=action,
                    status=status,
                    signatures=action_signatures,
                    reference=reference,
                )
            )
        report = SupervisorReport(
            **decision.model_dump(exclude={"references"}),
            actions=actions,
            references=list(dict.fromkeys([*decision.references, *references])),
        )
        code_reports = [
            CodeInvestigationReport.model_validate(item)
            for item in state["code_reports"]
        ]
        specialist_reports = SpecialistReports(
            knowledge_base=KnowledgeBaseReport.model_validate(state["kb_report"]),
            github=GitHubReport.model_validate(state["github_report"]),
            code_investigations=code_reports,
            severity=SeverityReport.model_validate(state["severity_report"]) if state.get("severity_report") else None,
        )
        code_invoked = bool(state["code_metrics"]["model_invoked"])
        return {
            "supervisor_report": report.model_dump(mode="json"),
            "specialist_reports": specialist_reports.model_dump(mode="json"),
            "routing_metrics": {
                "code_investigation_available": code_available,
                "code_investigation_skip_reason": code_skip_reason,
                "trace_source_provenance": task.trace_source_provenance,
                "analysis_source": task.analysis_source,
            },
            "supervisor_metrics": {
                "elapsed_s": time.perf_counter() - started,
                "model_invoked": True,
                "model_wait_s": model_wait_s,
                "supervisor_turn_count": sum(
                    getattr(message, "type", None) == "ai" for message in messages
                ),
                "code_investigation_invoked": code_invoked,
                "policy_blocked": policy_blocked,
                "status": "success",
            },
            "action_metrics": {
                "elapsed_s": 0.0,
                "tool_call_count": len(action_results),
                "executed_count": len(actions),
                "status": "success" if actions else "skipped",
            },
        }

    workflow = WorkflowBuilder(
        name="episode_triage",
        state_schema=EpisodeWorkflowState,
    )
    (
        workflow.start("prepare_lookup_context")
        .run(prepare)
        .branch("initial_lookups")
        .parallel(
            [
                ("knowledge_base_lookup", kb_lookup),
                ("github_lookup", github_lookup),
            ]
        )
        .then("code_investigation")
        .run(investigate_code)
        .then("severity_scoring")
        .run(score_severity)
        .finish("supervisor")
        .run(supervise)
    )
    return workflow
