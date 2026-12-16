"""A guardrail block on the supervisor defers the episode instead of failing it."""

import json
from types import SimpleNamespace

from test_agent_prefetch import _episode_task, _github_miss, _run_workflow, _Runtime

from src.agents.workflow import build_episode_workflow

BLOCKED = "Security policy blocked untrusted triage content."


class _MissRuntime(_Runtime):
    def prepare_knowledge_base(self, signatures):
        return {"lookup_status": "success", "results": [
            {"signature": s, "lookup_status": "success", "match_kind": "none"} for s in signatures
        ]}

    def prepare_github(self, organization, repository, signatures):
        return _github_miss(signatures)


def test_blocked_supervisor_defers_every_signature_and_completes(monkeypatch):
    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda _task: "evidence")
    first, second = "TOOL/shell/first failure", "TOOL/shell/second failure"
    task = _episode_task(first, second, analysis_revision="a" * 40, analysis_source="configured_ref")
    agents = SimpleNamespace(
        knowledge_base=None, github_issue=None, code_investigator=None,
        supervisor=SimpleNamespace(invoke=lambda messages, **_kw: [SimpleNamespace(type="ai", content=BLOCKED, tool_calls=[])]),
        action_context={}, action_results=[],
    )

    result = build_episode_workflow(
        agents, _MissRuntime(), task=task, thread_id="thread-1", metadata={}, policy_block_message=BLOCKED,
    ).execute(state={})

    report = result["supervisor_report"]
    assert [d["outcome"] for d in report["decisions"]] == ["defer"]
    assert report["decisions"][0]["status"] == "ambiguous"
    assert sorted(report["decisions"][0]["signatures"]) == sorted([first, second])
    assert "blocked by a security policy" in report["decisions"][0]["rationale"]
    assert report["actions"] == []
    assert result["supervisor_metrics"]["policy_blocked"] is True
    assert json.loads(json.dumps(result["specialist_reports"]))["github"]["lookup_status"] == "success"


def test_unblocked_supervisor_reports_no_policy_block(monkeypatch):
    from test_agent_prefetch import _supervisor_report

    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda _task: "evidence")
    task = _episode_task("TOOL/shell/first failure", analysis_revision="a" * 40, analysis_source="configured_ref")
    agents = SimpleNamespace(
        knowledge_base=None, github_issue=None, code_investigator=None,
        supervisor=SimpleNamespace(invoke=lambda messages, **_kw: _supervisor_report("fine")),
    )
    result = _run_workflow(_MissRuntime(), agents, task)
    assert result["supervisor_metrics"]["policy_blocked"] is False
