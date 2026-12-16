"""Error cost: model calls, tokens and model time each failure pattern costs the agent.

Pins that parallel failures answered by one model call count that call once, that
a failure with no model call after it is reported as ending the run, that a source
without usage never claims "0 tokens", that the filed issue carries the summed
cost of its signatures, and that the run log ranks episodes most costly first.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver

import src.main as entrypoint
from src.data.data_models import TraceRecord, _total_tokens
from src.data.error_cost import cost_summary, error_cost, render_error_cost, total_cost
from src.tools.tool import KnowledgeBaseStore, TriageToolRuntime

T0 = datetime(2026, 11, 25, tzinfo=timezone.utc)


def _record(index, kind, name, *, error=False, tokens=None, seconds=0, trace="trace-1"):
    return TraceRecord(
        record_id=f"{trace}-{index}", trace_id=trace, operation_type=kind, name=name,
        start_time=T0 + timedelta(seconds=index), end_time=T0 + timedelta(seconds=index + seconds),
        severity="ERROR" if error else "DEFAULT", usage_tokens=tokens,
    )


def _trace():
    # One model call fans out three tool calls that all fail; one recovery call answers them.
    return [
        _record(0, "GENERATION", "ChatOpenAI", tokens=50_000, seconds=5),
        *(_record(1 + i, "TOOL", "mark_todo_complete", error=True) for i in range(3)),
        _record(4, "GENERATION", "ChatOpenAI", tokens=121_461, seconds=12),
        _record(5, "TOOL", "read_file", error=True),
        _record(6, "GENERATION", "ChatOpenAI", tokens=24_808, seconds=3),
        _record(7, "TOOL", "shell", error=True),  # nothing after it: the run ended here
    ]


def _occurrence(trace, names):
    return {"trace_id": "trace-1", "members": [r for r in trace if r.name in names and r.severity == "ERROR"]}


def test_parallel_failures_share_one_recovery_call():
    trace = _trace()
    cost = error_cost([_occurrence(trace, {"mark_todo_complete"})], {"trace-1": trace})
    assert {key: cost[key] for key in ("recovery_calls", "tokens", "model_seconds", "run_ending", "traces")} == {
        "recovery_calls": 1, "tokens": 121_461, "model_seconds": 12.0, "run_ending": 0, "traces": 1}
    assert cost_summary(cost) == "1 recovery model call(s) · 121K tokens · 12 s of model time"


def test_a_failure_with_no_model_call_after_it_ended_the_run():
    trace = _trace()
    cost = error_cost([_occurrence(trace, {"shell"})], {"trace-1": trace})
    assert cost["recovery_calls"] == 0 and cost["run_ending"] == 1
    assert cost_summary(cost) == "ended 1 run(s)"


def test_no_usage_reported_means_no_token_claim():
    trace = [r.model_copy(update={"usage_tokens": None}) for r in _trace()]
    cost = error_cost([_occurrence(trace, {"read_file"})], {"trace-1": trace})
    assert cost["tokens"] is None
    assert "tokens" not in cost_summary(cost)
    assert _total_tokens({"input": 83_967, "output": 548, "total": 84_515}) == 84_515
    assert _total_tokens({"input": 10, "output": 5}) == 15
    assert _total_tokens({}) is None and _total_tokens(None) is None


def test_the_issue_header_carries_the_summed_cost_of_its_signatures():
    trace = _trace()
    costs = {
        "TOOL/mark_todo_complete/x": error_cost([_occurrence(trace, {"mark_todo_complete"})], {"trace-1": trace}),
        "TOOL/read_file/y": error_cost([_occurrence(trace, {"read_file"})], {"trace-1": trace}),
    }
    bodies = []
    gateway = SimpleNamespace(
        organization="org", repository="repo", list_issues=lambda: [], ensure_labels=lambda labels: None,
        invalidate_search_cache=lambda: None,
        create_issue=lambda title, body, labels=None: bodies.append(body) or {"number": 3, "html_url": "u"},
    )
    runtime = TriageToolRuntime(gateway, KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="github-agent")
    runtime.error_costs, runtime.cost_window = costs, "last 7 day(s)"
    result = json.loads(runtime.create_issue(
        "org", "repo", "TOOL/mark_todo_complete/x\nTOOL/read_file/y", "Todo tools lose state", "Body.", "trace-1",
    ))
    assert result["status"] == "created"
    assert ("**Error cost (last 7 day(s)):** 2 recovery model call(s) · 146K tokens · 15 s of model time, "
            "across 1 trace(s).") in bodies[0]


def test_run_log_ranks_episodes_most_costly_first():
    def episode(signature, tokens):
        return {"status": "completed", "signatures": [signature], "occurrence_count": 1,
                "error_cost": {"recovery_calls": 1, "tokens": tokens, "model_seconds": 1, "run_ending": 0, "traces": 1},
                "supervisor_decision": {"decisions": [], "actions": []}, "specialist_reports": {}}

    artifact = {
        "project_key": "github-agent", "repository": "org/source", "run_id": "r1", "status": "completed",
        "window": {"from": "2026-11-18T00:00:00+00:00", "to": "2026-11-25T00:00:00+00:00"},
        "tracing": {"raw_error_count": 3, "affected_trace_count": 1, "similarity_group_count": 3},
        "source": {"type": "langfuse", "instance_id": "src-1"}, "metrics": {}, "dry_run": False,
        "episodes": [episode("cheap", 1_000), episode("costly", 2_000_000), episode("middle", 90_000)],
        "follow_ups": [], "failed_traces": [],
    }
    body, _ = entrypoint._run_log_update(artifact, [], "org/issues")
    table = body.split("### Episodes this run, most costly first")[1]
    assert table.index("`costly`") < table.index("`middle`") < table.index("`cheap`")
    assert "2.0M tokens" in table
    assert total_cost([]) is None and render_error_cost(None) is None


def test_only_the_failing_agents_next_model_call_counts():
    # A coworker's model call right after the error is not the failing agent's recovery.
    agent_a, agent_b = "graph-a", "graph-b"
    spans = [
        TraceRecord(record_id=scope, trace_id="trace-1", operation_type="SPAN", name="LangGraph",
                    start_time=T0, parent_record_id="supervisor")
        for scope in (agent_a, agent_b)
    ] + [
        TraceRecord(record_id=f"{scope}-{node}", trace_id="trace-1", operation_type="CHAIN", name=node,
                    start_time=T0, parent_record_id=scope)
        for scope in (agent_a, agent_b) for node in ("tools", "model")
    ]
    trace = [
        *spans,
        _record(1, "TOOL", "send_message", error=True).model_copy(update={"parent_record_id": f"{agent_a}-tools"}),
        _record(2, "GENERATION", "ChatOpenAI", tokens=90_000).model_copy(update={"parent_record_id": f"{agent_b}-model"}),
    ]
    cost = error_cost([_occurrence(trace, {"send_message"})], {"trace-1": trace})
    assert cost["recovery_calls"] == 0 and cost["run_ending"] == 1
    trace.append(_record(3, "GENERATION", "ChatOpenAI", tokens=40_000).model_copy(update={"parent_record_id": f"{agent_a}-model"}))
    assert error_cost([_occurrence(trace, {"send_message"})], {"trace-1": trace})["tokens"] == 40_000


def test_an_issue_covering_two_signatures_counts_a_shared_recovery_call_once():
    trace = _trace()
    first = error_cost([_occurrence(trace, {"mark_todo_complete"})], {"trace-1": trace})
    both = total_cost([{"error_cost": first}, {"error_cost": first}])
    assert both["recovery_calls"] == 1 and both["tokens"] == 121_461
