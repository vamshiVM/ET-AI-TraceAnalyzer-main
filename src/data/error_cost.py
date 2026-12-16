"""Measures what a failure costs the agent in model calls, tokens and model time.

When a tool call or model call fails, the agent spends its next model call
reading the error and trying again. That recovery call is the failure's cost:
its tokens (the whole context is re-read) and its duration. Several failures
answered by one model call (parallel tool calls that all failed) share that call,
so each recovery call is counted once. Only model calls of the same agent run
count (a trace holds the supervisor and its coworkers). A failure with no later
model call in its agent run ended that run; it is counted separately because its
cost is the lost run, not a retry.

build_episode stores error_cost() as episode["error_cost"] over every
occurrence in the window; serialize_episode shows it to the supervisor and the
severity agent, create_issue appends render_error_cost() to the issue, and the
run log ranks episodes by it.
"""

from __future__ import annotations

from typing import Any

from src.data.data_models import TraceRecord

MODEL_CALL_TYPES = frozenset({"GENERATION", "LLM"})


def agent_scopes(trace: list[TraceRecord]) -> dict[str, str | None]:
    """record_id -> the agent run it belongs to: its nearest ancestor that contains both
    tool calls and model calls. That is the agent's graph span whether LangGraph nests
    calls under "tools"/"model" nodes, wraps the model in a sequence, or puts them side by
    side; sibling agents under one supervisor span get separate scopes."""

    by_id = {record.record_id: record for record in trace}
    kinds: dict[str, set[str]] = {}
    for record in trace:
        seen: set[str] = set()
        parent = record.parent_record_id
        while parent and parent in by_id and parent not in seen:
            seen.add(parent)
            kinds.setdefault(parent, set()).add(record.operation_type)
            parent = by_id[parent].parent_record_id
    scopes: dict[str, str | None] = {}
    for record in trace:
        seen = set()
        parent = record.parent_record_id
        scope = parent
        while parent and parent in by_id and parent not in seen:
            seen.add(parent)
            if {"TOOL", "GENERATION"} <= kinds.get(parent, set()):
                scope = parent
                break
            parent = by_id[parent].parent_record_id
        scopes[record.record_id] = scope
    return scopes


def _next_model_call(trace: list[TraceRecord]) -> list[TraceRecord | None]:
    """For each position, the first later model call in the same agent run (one reverse pass)."""

    scopes = agent_scopes(trace)
    following: list[TraceRecord | None] = [None] * len(trace)
    upcoming: dict[str | None, TraceRecord] = {}
    for index in range(len(trace) - 1, -1, -1):
        scope = scopes.get(trace[index].record_id)
        following[index] = upcoming.get(scope)
        if trace[index].operation_type in MODEL_CALL_TYPES:
            upcoming[scope] = trace[index]
    return following


def error_cost(trace_occurrences: list[dict[str, Any]], traces_by_id: dict[str, list[TraceRecord]]) -> dict[str, Any]:
    """Recovery calls, tokens and model seconds spent on one failure pattern in the window."""

    recovery: dict[str, TraceRecord] = {}
    run_ending = 0
    traces_hit = set()
    for occurrence in trace_occurrences:
        trace = traces_by_id.get(occurrence["trace_id"]) or []
        if not trace:
            continue
        positions = {record.record_id: index for index, record in enumerate(trace)}
        following = _next_model_call(trace)
        for member in occurrence["members"]:
            index = positions.get(member.record_id)
            if index is None:
                continue
            traces_hit.add(occurrence["trace_id"])
            call = following[index]
            if call is None:
                run_ending += 1
            else:
                recovery.setdefault(call.record_id, call)
    calls = {
        record_id: {
            "tokens": call.usage_tokens,
            "seconds": max(0.0, (call.end_time - call.start_time).total_seconds()) if call.end_time else 0.0,
        }
        for record_id, call in recovery.items()
    }
    return _summarize(calls, run_ending, len(traces_hit))


def _summarize(calls: dict[str, dict[str, Any]], run_ending: int, traces: int) -> dict[str, Any]:
    tokens = [call["tokens"] for call in calls.values() if call["tokens"] is not None]
    return {
        "recovery_calls": len(calls),
        # None when the source reports no usage, so "0 tokens" is never claimed.
        "tokens": sum(tokens) if tokens else None,
        "model_seconds": round(sum(call["seconds"] for call in calls.values()), 1),
        "run_ending": run_ending,
        "traces": traces,
        # Per recovery call, so an issue covering several signatures counts a shared call once.
        "calls": calls,
    }


def _tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}K"
    return str(count)


def _duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 60:
        return f"{seconds / 60:.1f} min"
    return f"{seconds:.0f} s"


def cost_summary(cost: dict[str, Any] | None) -> str | None:
    """One line, e.g. "4 recovery model calls · 306K tokens · 1.2 min of model time"."""

    if not cost or not (cost.get("recovery_calls") or cost.get("run_ending")):
        return None
    parts = []
    if cost["recovery_calls"]:
        parts.append(f"{cost['recovery_calls']} recovery model call(s)")
        if cost.get("tokens") is not None:
            parts.append(f"{_tokens(cost['tokens'])} tokens")
        if cost.get("model_seconds"):
            parts.append(f"{_duration(cost['model_seconds'])} of model time")
    if cost.get("run_ending"):
        parts.append(f"ended {cost['run_ending']} run(s)")
    return " · ".join(parts)


def total_cost(episodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Sum of several episodes' costs (one issue can cover several signatures)."""

    costs = [episode["error_cost"] for episode in episodes if episode.get("error_cost")]
    if not costs:
        return None
    calls: dict[str, dict[str, Any]] = {}
    for cost in costs:
        calls.update(cost.get("calls") or {})
    return _summarize(
        calls,
        sum(cost.get("run_ending") or 0 for cost in costs),
        max(cost.get("traces") or 0 for cost in costs),
    )


def render_error_cost(cost: dict[str, Any] | None, window: str | None = None) -> str | None:
    """Issue section: what this failure cost the agent in the triage window."""

    summary = cost_summary(cost)
    if summary is None:
        return None
    scope = f" ({window})" if window else ""
    return (
        f"**Error cost{scope}:** {summary}, across {cost['traces']} trace(s). "
        "Each recovery call re-reads the agent's whole context to handle the error."
    )
