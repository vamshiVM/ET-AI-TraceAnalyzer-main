"""Turns failing trace records into episodes, the unit the agents triage. No model is called here.

run_tracing_pipeline asks the source for failures in the window, loads their
traces, clusters errors into one pattern per signature and source revision (with
counts, recovery and ancestry facts), groups similar patterns by token similarity,
and fetches full evidence only for each pattern's representative record. It then
traces each failure back to the earlier step that caused it (attribution.py) and
merges groups that share that decisive step, so a cause and its fallout become
one issue. The
result is a TracingRun whose episode_tasks() hands each group to the agents;
serialize_episode_task renders a group as the text the supervisor reads.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from src.data.attribution import PRODUCER_TYPES, attribute_episode, root_cause_lines
from src.data.attribution import _family as tool_family
from src.data.error_cost import cost_summary, error_cost
from src.data.ownership import failure_rate, owner
from src.data.soft_errors import find_soft_failures
from src.data.data_models import (
    INTERNAL_TRACE_TAG,
    EpisodeTask,
    SourceProvenance,
    TraceLoadFailure,
    TraceRecord,
    TracingRun,
    TracingStats,
)
from src.data.metrics import StageRecorder
from src.data.similarity import jaccard, signature_parts, signature_tokens
from src.data.trace_sources import TraceQuery, TraceSource

logger = logging.getLogger(__name__)

# Tag added to the triage's own Andromeda traces so source adapters never triage them.
LTA_TRACE_TAG = INTERNAL_TRACE_TAG

_REPOSITORY_URL = "vcs.repository.url.full"
_REVISION = "vcs.ref.head.revision"
_REF_NAME = "vcs.ref.head.name"
_REF_TYPE = "vcs.ref.type"
_SERVICE_VERSION = "service.version"
_CREDENTIAL_URL = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/@\s:]+:[^@\s]+@", re.IGNORECASE)
# Credentials that show up in error text. Applied before anything reaches a model,
# the KB, or GitHub (tool.py redacts again at every outbound write).
_SECRETS = re.compile(
    r"\bgh[opsu]_[A-Za-z0-9_]{20,}"
    r"|\bgithub_pat_\w{20,}"
    r"|\b[ps]k-lf-[A-Za-z0-9-]{8,}"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bA[KS]IA[0-9A-Z]{16}\b"
    r"|(?i:\bbearer\s+)[A-Za-z0-9._~+/-]{8,}=*"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)


# Variable text that would otherwise make every occurrence its own signature: a long
# quoted argument (a grep pattern in "File name too long: '...'"), module-qualified
# exception names, and the same exception repeated down a wrapped chain.
_LONG_QUOTED = re.compile(r"(?<!\w)'[^']{40,}(?:'|$)|(?<!\w)\"[^\"]{40,}(?:\"|$)")
_MODULE_PREFIX = re.compile(r"\b[a-z_][a-z0-9_]*\.(?=[A-Z]\w*(?:Error|Exception)\b)")
_CHAIN_LINK = re.compile(r"\b(\w+(?:Error|Exception))(?::| -) ")
# Andromeda names agent spans per run (workflow:Pegasus, workflow:Phoenix, ...).
_AGENT_SPAN = re.compile(r"^workflow:.+")


def _collapse_variable_text(text: str) -> str:
    text = _LONG_QUOTED.sub("'<VALUE>'", text)
    text = _MODULE_PREFIX.sub("", text)
    seen: set[str] = set()

    def first_link_only(match: re.Match) -> str:
        if match.group(1) in seen:
            return ""
        seen.add(match.group(1))
        return match.group(0)

    return _CHAIN_LINK.sub(first_link_only, text)


def canonical_signature(signature: str) -> str:
    """Re-apply the current normalization to a stored signature, so KB pages written
    before a normalization change still match the signatures computed now."""

    kind, name, message = signature_parts(signature)
    message = re.sub(r"\s+", " ", _collapse_variable_text(message)).strip()[:200]
    return f"{kind}/{_AGENT_SPAN.sub('workflow:<agent>', name)}/{message}"


def redact_sensitive_text(text: str) -> str:
    text = _CREDENTIAL_URL.sub(r"\1<REDACTED>@", text)
    return _SECRETS.sub("<REDACTED>", text)


def normalize_status_message(status_message: str) -> str:
    if not status_message or not status_message.strip():
        return ""
    text = redact_sensitive_text(status_message)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(
        r"For (?:further information|troubleshooting),? visit:?",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(\bTodo\s+).*?(\s+not found\b)",
        r"\1<N>\2",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"input_value=('.*?'|\".*?\"|[^,\]]+)", "input_value=<VALUE>", text)
    text = re.sub(r"Did you mean one of these:\s*\[.*?\]\??", "", text)
    text = _collapse_variable_text(text)
    text = re.sub(r"0x[0-9a-fA-F]+", "<ADDR>", text)
    # Per-request IDs would otherwise make every occurrence its own signature.
    text = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<ID>", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(req|run|msg|chatcmpl|call|toolu)[_-][A-Za-z0-9]{6,}", r"\1_<ID>", text)
    text = re.sub(r"(?:Posix|Windows)?Path\(['\"].*?['\"]\)", "<PATH>", text)
    text = re.sub(r"/[^\s'\"]+", "<PATH>", text)
    text = re.sub(r"\d+", "<N>", text)
    return re.sub(r"\s+", " ", text).strip()[:200]


def compute_error_signature(record: TraceRecord) -> str:
    return (
        f"{record.operation_type}/{_AGENT_SPAN.sub('workflow:<agent>', record.name or '<none>')}/"
        f"{normalize_status_message(record.status_message or '')}"
    )


def source_provenance(record: TraceRecord) -> SourceProvenance:
    attributes = record.attributes
    resource = record.resource_attributes

    def value(key: str) -> str | None:
        for raw in (
            attributes.get(key),
            attributes.get(f"resourceAttributes.{key}"),
            resource.get(key),
        ):
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    return SourceProvenance(
        repository_url=value(_REPOSITORY_URL),
        revision=value(_REVISION),
        ref_name=value(_REF_NAME),
        ref_type=value(_REF_TYPE),
        release=record.release or value(_SERVICE_VERSION),
        environment=record.environment,
        version=record.version,
        trace_name=record.trace_name,
        tags=record.tags or [],
    )


def group_error_events_by_trace_id(error_events: list[TraceRecord]):
    groups: dict[str, list[TraceRecord]] = {}
    for error_event in error_events:
        groups.setdefault(error_event.trace_id, []).append(error_event)
    return groups


def cluster_errors_in_trace(
    errors_in_trace: list[TraceRecord],
    full_records: list[TraceRecord],
    up_and_down_to_error: int = 10,
):
    positions = {record.record_id: position for position, record in enumerate(full_records)}
    # One exception surfaces at every span level it propagates through (GENERATION ->
    # CHAIN -> SPAN). Keep the deepest error and drop ancestors re-reporting its message,
    # so one failure files one issue.
    parent = {record.record_id: record.parent_record_id for record in full_records}
    message = {e.record_id: normalize_status_message(e.status_message or "") for e in errors_in_trace}
    propagated = set()
    for error in errors_in_trace:
        ancestor = parent.get(error.record_id)
        for _ in range(50):
            if not message[error.record_id] or ancestor is None:
                break
            # Both messages are cut at 200 chars, so compare the child's head: a wrapper's
            # prefix would push the end of the child's text past the ancestor's cut.
            if message.get(ancestor) and message[error.record_id][:120] in message[ancestor]:
                propagated.add(ancestor)
            ancestor = parent.get(ancestor)
    errors_in_trace = [e for e in errors_in_trace if e.record_id not in propagated]
    bundled = []
    for error in errors_in_trace:
        if error.record_id not in positions:
            continue
        source = source_provenance(error)
        bundled.append(
            {
                "error": error,
                "signature": compute_error_signature(error),
                "position": positions[error.record_id],
                "source": source,
            }
        )
    bundled.sort(key=lambda item: item["position"])

    clusters = []
    open_clusters = {}
    for item in bundled:
        cluster_key = (item["signature"], item["source"].partition_key())
        current = open_clusters.get(cluster_key)
        if current is not None and item["position"] - current["last_position"] <= up_and_down_to_error:
            current["members"].append(item["error"])
            current["last_position"] = item["position"]
        else:
            current = {
                "signature": item["signature"],
                "members": [item["error"]],
                "first_position": item["position"],
                "last_position": item["position"],
                "source": item["source"],
            }
            clusters.append(current)
            open_clusters[cluster_key] = current
    return clusters


def cluster_all_traces(groups, traces):
    all_clusters = []
    for trace_id, errors in groups.items():
        full = traces.get(trace_id, [])
        if not full:
            continue
        clusters = cluster_errors_in_trace(errors, full)
        for cluster in clusters:
            cluster["trace_id"] = trace_id
        all_clusters.extend(clusters)
    return all_clusters


def hash_dedup_clusters(all_clusters):
    merged_by_signature = {}
    for cluster in all_clusters:
        signature = cluster["signature"]
        source = cluster["source"]
        occurrence = {
            "trace_id": cluster["trace_id"],
            "members": cluster["members"],
            "first_position": cluster["first_position"],
            "last_position": cluster["last_position"],
        }
        merged = merged_by_signature.setdefault(
            (signature, source.partition_key()),
            {
                "signature": signature,
                "source": source,
                "trace_occurrences": [],
                "total_count": 0,
            },
        )
        merged["trace_occurrences"].append(occurrence)
        merged["total_count"] += len(cluster["members"])
    for merged in merged_by_signature.values():
        merged["trace_count"] = len(
            {occurrence["trace_id"] for occurrence in merged["trace_occurrences"]}
        )
    return list(merged_by_signature.values())


def _same_source(first, second) -> bool:
    return first["source"].partition_key() == second["source"].partition_key()


def group_merged_clusters_by_similarity(
    merged_clusters,
    threshold=0.6,
):
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be between 0 and 1")
    groups = []
    for cluster in merged_clusters:
        tokens = signature_tokens(cluster["signature"])
        for group in groups:
            seed = group[0]
            if not _same_source(seed, cluster):
                continue
            similarity = jaccard(tokens, signature_tokens(seed["signature"]))
            if similarity >= threshold:
                group.append(cluster)
                break
        else:
            groups.append([cluster])
    return groups


def sample_members(members, max_members=10):
    if len(members) <= max_members:
        return members
    if max_members < 2:
        raise ValueError("max_members must be at least 2")
    last = len(members) - 1
    return [members[round(index * last / (max_members - 1))] for index in range(max_members)]


def build_episode(
    merged_cluster,
    traces_by_id,
    context_window=10,
    ancestor_depth=10,
):
    representative = max(
        merged_cluster["trace_occurrences"], key=lambda occurrence: len(occurrence["members"])
    )
    trace_id = representative["trace_id"]
    full_records = traces_by_id[trace_id]
    first_position = representative["first_position"]
    last_position = representative["last_position"]
    before_context = full_records[max(0, first_position - context_window) : first_position]
    after_end = min(len(full_records), last_position + 1 + context_window)
    after_context = full_records[last_position + 1 : after_end]

    by_id = {record.record_id: record for record in full_records}
    by_id.update({record.span_id: record for record in full_records if record.span_id})
    ancestor_chain = []
    current = representative["members"][0]
    for _ in range(ancestor_depth):
        if current.is_root_observation or current.parent_record_id is None:
            break
        parent = by_id.get(current.parent_record_id)
        if parent is None:
            break
        ancestor_chain.append(parent)
        current = parent
    ancestor_chain.reverse()

    failure_type = representative["members"][0].operation_type
    failure_name = representative["members"][0].name
    recovery_position = next(
        (
            position
            for position in range(last_position + 1, len(full_records))
            if full_records[position].operation_type == failure_type
            and full_records[position].name == failure_name
            and full_records[position].severity != "ERROR"
        ),
        None,
    )
    recovery_observed = recovery_position is not None and recovery_position < after_end
    recovered_later = recovery_position is not None and not recovery_observed
    members = sample_members(representative["members"])
    source = merged_cluster.get("source") or source_provenance(representative["members"][0])
    return {
        "signature": merged_cluster["signature"],
        "representative_trace_id": trace_id,
        "rep_count": len(representative["members"]),
        "members": members,
        "total_count": merged_cluster["total_count"],
        "trace_count": merged_cluster["trace_count"],
        "trace_occurrences": merged_cluster["trace_occurrences"],
        "first_position": first_position,
        "last_position": last_position,
        "first_seen": representative["members"][0].start_time,
        "last_seen": representative["members"][-1].start_time,
        "source_context": source.model_dump(exclude_none=True, exclude_defaults=True),
        "before_context": before_context,
        "after_context": after_context,
        "ancestor_chain": ancestor_chain,
        "recovery_observed": recovery_observed,
        "recovered_later": recovered_later,
        "recovery_position": recovery_position,
        "error_cost": error_cost(merged_cluster["trace_occurrences"], traces_by_id),
    }


def _obs_line(record: TraceRecord) -> str:
    return f"  {(record.severity or ''):8} {record.operation_type}/{record.name}"


def _render_payload(value: Any, max_chars: int) -> str:
    if value is None:
        return "(none)"
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = redact_sensitive_text(text.replace("\n", " "))
    return text[:max_chars] + "…" if len(text) > max_chars else text


def serialize_episode(episode, max_msg_chars=300, max_payload_chars=800):
    lines = ["=== EPISODE ===", f"signature:   {episode['signature']}"]
    lines.append(
        f"occurrences: {episode['total_count']} across {episode['trace_count']} trace(s)"
    )
    per_trace = {}
    for occurrence in episode["trace_occurrences"]:
        per_trace[occurrence["trace_id"]] = per_trace.get(occurrence["trace_id"], 0) + len(
            occurrence["members"]
        )
    representative_id = episode["representative_trace_id"]
    lines.append(
        f"representative: {representative_id} ({episode['rep_count']}x at positions "
        f"{episode['first_position']}-{episode['last_position']})"
    )
    if episode["source_context"]:
        source = "; ".join(
            f"{key}={_render_payload(value, 120)}"
            for key, value in episode["source_context"].items()
        )
        lines.append(f"source:         {source}")
    also_seen = []
    for trace_id, count in per_trace.items():
        extra = count - episode["rep_count"] if trace_id == representative_id else count
        if extra > 0:
            tag = "x more, same trace" if trace_id == representative_id else "x"
            also_seen.append(f"{trace_id[:12]}… ({extra}{tag})")
    if also_seen:
        lines.append(f"also_seen_in: {', '.join(also_seen)}")
    if episode["recovery_observed"]:
        lines.append(
            "recovery:    yes - same operation succeeded right after "
            f"(pos {episode['recovery_position']})"
        )
    elif episode["recovered_later"]:
        lines.append(
            "recovery:    eventually - same operation succeeded later in the trace "
            f"(pos {episode['recovery_position']})"
        )
    else:
        lines.append("recovery:    no - never seen succeeding again")
    if episode["members"][0].attributes.get("triage.soft_error"):
        lines.append(
            "reported_as: tool result text; the span is not marked ERROR, so Langfuse shows "
            "this step as successful"
        )
    if rate := failure_rate(episode):
        lines.append(f"failure_rate: {rate} in this window failed this way")
    if owner(episode) == "andromeda":
        lines.append(
            "owner:       andromeda - the step to fix is an Andromeda framework tool; the fix "
            "belongs in ET-Andromeda (tool or description), not a workaround in this repository"
        )
    if cost := cost_summary(episode.get("error_cost")):
        lines.append(f"error_cost:  {cost} in this window")
    if episode.get("root_cause"):
        lines.append(
            "root_cause:  an earlier step caused this failure; it is fallout (fix the decisive step):"
        )
        lines.extend(
            f"  - {redact_sensitive_text(line)}" for line in root_cause_lines(episode["root_cause"])
        )
    ancestors = " -> ".join(
        f"{record.operation_type}/{record.name}" for record in episode["ancestor_chain"]
    )
    lines.extend(
        (
            f"ancestors:   {ancestors or '(none)'}",
            "",
            f"[CONTEXT FROM {representative_id}]",
            "[BEFORE]",
        )
    )
    lines.extend(_obs_line(record) for record in episode["before_context"])
    first = episode["members"][0]
    lines.extend(
        (
            f"[ERRORS - {episode['rep_count']}x]",
            f"  {first.operation_type}/{first.name}",
        )
    )
    message = redact_sensitive_text(first.status_message or "").strip().replace("\n", " ")
    lines.append(f"    msg: {message[:max_msg_chars]}")
    evidence = first.evidence
    lines.append(
        f"    input:    {_render_payload(evidence.input if evidence else None, max_payload_chars)}"
    )
    lines.append(
        "    metadata: "
        + _render_payload(
            evidence.metadata if evidence and evidence.metadata else first.attributes,
            max_payload_chars,
        )
    )
    if episode["rep_count"] > 1:
        lines.append(f"  [+{episode['rep_count'] - 1} more with same signature]")
    lines.append("[AFTER]")
    lines.extend(_obs_line(record) for record in episode["after_context"])
    return "\n".join(lines)


def _serialize_episode_group(episodes, headings=()):
    lines = ["######## SUPERVISOR TASK ########", *headings]
    lines.append(f"related_patterns: {len(episodes)}")
    lines.append(f"total_errors:     {sum(episode['total_count'] for episode in episodes)}")
    lines.extend(f"  - {episode['signature'][:90]}" for episode in episodes)
    lines.append("")
    for episode in episodes:
        lines.extend((serialize_episode(episode), ""))
    return "\n".join(lines)


def serialize_episode_task(task: EpisodeTask):
    source = task.source
    return _serialize_episode_group(
        task.episodes,
        (
            f"repository:       {task.target_organization}/{task.target_repository}",
            f"source_repository: {source.repository_url or '(missing)'}",
            f"source_commit:    {source.revision or '(missing)'}",
            f"source_branch:    {source.ref_name or '(missing)'}",
            f"source_release:   {source.release or '(missing)'}",
            f"source_environment: {source.environment or '(missing)'}",
            f"analysis_repository: {task.analysis_repository or '(unresolved)'}",
            f"analysis_requested_ref: {task.analysis_requested_ref or '(unresolved)'}",
            f"analysis_revision: {task.analysis_revision or '(unresolved)'}",
            f"analysis_source:  {task.analysis_source or '(unresolved)'}",
            f"trace_source_provenance: {task.trace_source_provenance}",
            f"similarity_group: {task.similarity_group_id}",
        ),
    )


# Tool steps hydrated per representative trace to search for a failure's decisive step.
# ponytail: most recent N before the failure; a cause further back is missed. Raise it
# (or hydrate in pages) if long traces show unexplained fallout.
ATTRIBUTION_MAX_PRODUCERS = 200


def _unhydrated(record: TraceRecord) -> bool:
    # Structural loads carry an evidence object with no input or output, not None.
    evidence = record.evidence
    return evidence is None or (evidence.input is None and evidence.output is None)


def attribute_root_causes(source: TraceSource, episode_groups, traces) -> int:
    """Set episode["root_cause"] where an earlier step caused the failure; returns how many.

    Hydrates, once per trace, the sampled failures and the tool steps before them,
    then runs attribution.attribute_episode. Best effort: a hydration failure leaves
    the episodes as they were and never fails the run.
    """

    wanted: dict[str, TraceRecord] = {}
    plans = []
    for group in episode_groups:
        for episode in group:
            trace = traces.get(episode["representative_trace_id"]) or []
            candidates = [
                record
                for record in trace[: episode["last_position"]]
                if record.operation_type in PRODUCER_TYPES
            ]
            # The recent window, plus every step of the failing tool's family however far
            # back: the todo list a failure reads was usually written near the start.
            family = set().union(*(tool_family(member.name) for member in episode["members"]))
            producers = candidates[-ATTRIBUTION_MAX_PRODUCERS:] + [
                record for record in candidates[:-ATTRIBUTION_MAX_PRODUCERS]
                if family & tool_family(record.name)
            ]
            for record in [*episode["members"], *producers]:
                if _unhydrated(record):
                    wanted.setdefault(record.record_id, record)
            plans.append((episode, trace))
    if not plans:
        return 0
    try:
        evidence, failures = source.hydrate_evidence(list(wanted.values())) if wanted else ({}, [])
    except Exception:
        logger.warning("root_cause_hydration_failed", exc_info=True)
        return 0
    if failures:
        logger.info("root_cause_hydration_partial", extra={"failed_count": len(failures)})
    for record_id, payload in evidence.items():
        if record_id in wanted:
            wanted[record_id].evidence = payload
    attributed = 0
    for episode, trace in plans:
        # Discovery and structural loading return separate objects for the same record.
        by_id = {record.record_id: record for record in trace}
        for member in episode["members"]:
            if _unhydrated(member) and member.record_id in evidence:
                member.evidence = evidence[member.record_id]
            if member.record_id in by_id and _unhydrated(by_id[member.record_id]):
                by_id[member.record_id].evidence = member.evidence
        try:
            root_cause = attribute_episode(episode["members"], trace)
        except Exception:
            logger.warning("root_cause_attribution_failed", exc_info=True)
            continue
        if root_cause:
            episode["root_cause"] = root_cause
            attributed += 1
    return attributed


def merge_groups_sharing_a_cause(episode_groups):
    """One group (one issue) for a decisive step and the failures it caused.

    Joins groups when an episode's decisive step or a failed attempt in its chain is
    an error another group owns, or when two episodes share the decisive step.
    """

    owner: dict[str, int] = {}
    for index, group in enumerate(episode_groups):
        for episode in group:
            for occurrence in episode["trace_occurrences"]:
                for member in occurrence["members"]:
                    owner.setdefault(member.record_id, index)
    parent = list(range(len(episode_groups)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    by_decisive: dict[str, int] = {}
    for index, group in enumerate(episode_groups):
        for episode in group:
            root_cause = episode.get("root_cause")
            if not root_cause:
                continue
            decisive_id = root_cause["decisive"]["record_id"]
            linked = [decisive_id, *(attempt["record_id"] for attempt in root_cause["attempts"])]
            for record_id in linked:
                if record_id in owner:
                    parent[find(index)] = find(owner[record_id])
            if decisive_id in by_decisive:
                parent[find(index)] = find(by_decisive[decisive_id])
            by_decisive.setdefault(decisive_id, index)
    merged: dict[int, list] = {}
    for index, group in enumerate(episode_groups):
        merged.setdefault(find(index), []).extend(group)
    return list(merged.values())


def _soft_failures(source: TraceSource, query: TraceQuery, known: set[str], decision):
    """Failures returned as tool text (src.data.soft_errors) and each tool's call count in
    the window; never fails the run."""

    discover = getattr(source, "discover_soft_failures", None)
    if discover is None:
        return [], {}, "unsupported"
    stats: dict[str, int] = {}
    try:
        records, tool_calls = discover(query, lambda calls: find_soft_failures(calls, decision, stats))
    except Exception as error:
        # e.g. more tool calls in the window than trace_hardcap: say so in the run's stats.
        logger.warning("soft_error_discovery_failed", exc_info=True)
        return [], {}, f"failed: {type(error).__name__}"
    if decision is None:
        status = "ok (no decision model: only LangChain-flagged errors)"
    elif stats.get("failed_batches"):
        status = f"degraded: {stats['failed_batches']}/{stats['batches']} decision batches failed"
    else:
        status = "ok"
    return [record for record in records if record.record_id not in known], tool_calls, status


def _missing_trace_failure(source: TraceSource, trace_id: str) -> TraceLoadFailure:
    return TraceLoadFailure(
        source_instance_id=source.instance_id,
        operation="load_trace",
        trace_id=trace_id,
        error_type="MissingTrace",
        message="source returned no structural records for an affected trace",
    )


def _representatives(episode_groups) -> dict[str, TraceRecord]:
    return {
        episode["members"][0].record_id: episode["members"][0]
        for group in episode_groups
        for episode in group
    }


def run_tracing_pipeline(
    source: TraceSource,
    query: TraceQuery,
    *,
    max_workers: int = 4,
    decision=None,
) -> TracingRun:
    """Run narrow discovery, structural loading, then representative hydration.

    `decision` (a systemone client, src.data.severity) judges which tool results report
    a failure; without one only results LangChain flagged as errors count."""

    started = time.perf_counter()
    metrics = StageRecorder(
        "tracing",
        logger,
        {"provider": source.provider, "source_instance_id": source.instance_id},
    )
    with metrics.observe("discover_failures") as metric:
        error_events = source.discover_failures(query)
        soft, tool_calls, soft_status = _soft_failures(source, query, {event.record_id for event in error_events}, decision)
        error_events += soft
        excluded = set(getattr(getattr(source, "config", None), "exclude_environments", ()))
        error_events = [event for event in error_events if event.environment not in excluded]
        metric.update(output_count=len(error_events), soft_error_count=len(soft), soft_error_status=soft_status)

    with metrics.observe("group_errors_by_trace", input_count=len(error_events)) as metric:
        groups = group_error_events_by_trace_id(error_events)
        metric["output_count"] = len(groups)

    with metrics.observe("load_structural_traces", input_count=len(groups)) as metric:
        traces, failures = source.load_traces(groups, max_workers=max_workers)
        failed_ids = {failure.trace_id for failure in failures}
        failures.extend(
            _missing_trace_failure(source, trace_id)
            for trace_id in groups.keys() - traces.keys() - failed_ids
        )
        metric.update(
            output_count=len(traces),
            failed_count=len(failures),
            observation_count=sum(len(trace) for trace in traces.values()),
        )
        # The loaded traces still show soft failures as successful steps; mark them so
        # recovery detection and root-cause attribution read them as failures.
        soft_by_id = {record.record_id: record for record in soft}
        for trace in traces.values():
            for record in trace:
                if found := soft_by_id.get(record.record_id):
                    record.severity, record.status_message = found.severity, found.status_message

    with metrics.observe("cluster_incidents", input_count=len(traces)) as metric:
        all_clusters = cluster_all_traces(groups, traces)
        clustered_trace_ids = {cluster["trace_id"] for cluster in all_clusters}
        existing_failed_ids = {failure.trace_id for failure in failures}
        failures.extend(
            TraceLoadFailure(
                source_instance_id=source.instance_id,
                operation="load_trace",
                trace_id=trace_id,
                error_type="IncompleteTrace",
                message="structural trace did not contain its discovered error record",
            )
            for trace_id in traces.keys() - clustered_trace_ids - existing_failed_ids
            if groups.get(trace_id)
        )
        metric["output_count"] = len(all_clusters)

    with metrics.observe("deduplicate_patterns", input_count=len(all_clusters)) as metric:
        merged_clusters = hash_dedup_clusters(all_clusters)
        metric["output_count"] = len(merged_clusters)

    with metrics.observe(
        "group_similar_patterns",
        input_count=len(merged_clusters),
    ) as metric:
        similarity_groups = group_merged_clusters_by_similarity(merged_clusters)
        metric["output_count"] = len(similarity_groups)

    with metrics.observe("build_episodes", input_count=len(merged_clusters)) as metric:
        episode_groups = [
            [build_episode(cluster, traces) for cluster in group]
            for group in similarity_groups
        ]
        for episode in (episode for group in episode_groups for episode in group):
            if episode["members"][0].operation_type == "TOOL":
                episode["tool_calls"] = tool_calls.get(episode["members"][0].name)
        metric.update(
            output_count=sum(len(group) for group in episode_groups),
            similarity_group_count=len(episode_groups),
        )

    with metrics.observe(
        "hydrate_representative_evidence",
        input_count=sum(len(group) for group in episode_groups),
    ) as metric:
        representatives = _representatives(episode_groups)
        evidence, evidence_failures = source.hydrate_evidence(list(representatives.values()))
        failures.extend(evidence_failures)
        for record_id, payload in evidence.items():
            representative = representatives.get(record_id)
            if representative is None:
                continue
            representative.evidence = payload
            if not representative.status_message:
                representative.status_message = (
                    payload.exception_message or payload.exception_type
                )
        failed_record_ids = {
            failure.record_id for failure in evidence_failures if failure.record_id
        }
        episode_groups = [
            group
            for group in episode_groups
            if all(episode["members"][0].record_id not in failed_record_ids for episode in group)
        ]
        metric.update(output_count=len(evidence), failed_count=len(evidence_failures))

    with metrics.observe(
        "attribute_root_causes",
        input_count=sum(len(group) for group in episode_groups),
    ) as metric:
        attributed = attribute_root_causes(source, episode_groups, traces)
        try:
            episode_groups = merge_groups_sharing_a_cause(episode_groups)
        except Exception:
            logger.warning("root_cause_merge_failed", exc_info=True)
        metric.update(output_count=attributed, similarity_group_count=len(episode_groups))

    references =[source.trace_reference(trace_id) for trace_id in sorted(groups)]
    total = metrics.finish(
        "total",
        started,
        input_count=len(error_events),
        output_count=len(episode_groups),
    )
    source_stats = source.stats()
    logger.info("pipeline_source_metrics", extra={"metric_scope": "tracing", **source_stats})
    stats = TracingStats(
        raw_error_count=len(error_events),
        affected_trace_count=len(groups),
        observation_count=sum(len(trace) for trace in traces.values()),
        incident_count=len(all_clusters),
        exact_pattern_count=len(merged_clusters),
        similarity_group_count=len(episode_groups),
        elapsed_s=total["elapsed_s"],
        failed_trace_count=len({failure.trace_id for failure in failures}),
        stages=metrics.stages,
        source=source_stats,
    )
    return TracingRun(
        episode_groups=episode_groups,
        stats=stats,
        failed_traces=failures,
        source_trace_references=references,
    )
