"""Severity scoring: rule baseline, confidence guardrail, systemone client, workflow wiring, issue header."""

import json
import os
from types import SimpleNamespace

import httpx
import pytest
from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver
from test_agent_prefetch import _episode_task, _github_miss, _run_workflow, _supervisor_report, _Runtime

from src.data.severity import SEVERITY_LEVELS, SeverityScorer, baseline_assessment, baseline_severity, describe_severity, calibrated_confidence, escalate_for_recurrence, seen_in_runs
from src.tools.tool import KnowledgeBaseStore, TriageToolRuntime


def test_baseline_rules():
    recovered = {"total_count": 3, "trace_count": 1, "recovery_observed": True, "ancestor_chain": ["parent"]}
    assert baseline_severity([recovered]) == "low"
    assert baseline_severity([{"total_count": 25, "trace_count": 1, "ancestor_chain": ["parent"]}]) == "high"
    assert baseline_severity([{"total_count": 1, "trace_count": 6, "ancestor_chain": ["parent"]}]) == "high"
    assert baseline_severity([{"total_count": 1, "trace_count": 1, "ancestor_chain": []}]) == "high"
    assert baseline_severity([{"total_count": 40, "trace_count": 1, "ancestor_chain": []}]) == "critical"
    assert baseline_severity([{**recovered, "total_count": 40}]) == "medium"
    assert baseline_severity([]) == "medium"


def test_severity_line_says_how_sure_and_why():
    level, reasons = baseline_assessment([{"total_count": 15, "trace_count": 6, "recovery_observed": True, "ancestor_chain": ["parent"]}])
    assert level == "medium" and reasons == [
        "the agent recovered right after (likely transient)", "15 failures, up to 6 traces (repeating or widespread)"]
    report = {"severity": "high", "confidence": 0.6, "baseline_severity": level, "baseline_reasons": reasons,
              "probabilities": {"low": 0.1242, "medium": 0.1172, "high": 0.7562, "critical": 0.0024}}
    assert describe_severity(report) == (
        "high (confidence 0.60): model 76% high, 12% low; rules say medium: the agent recovered right after "
        "(likely transient); 15 failures, up to 6 traces (repeating or widespread)")
    # Without a model: the rules alone, plus a recurrence bump.
    assert describe_severity({"severity": "high", "baseline_severity": "medium", "escalated_from": "medium", "seen_in_runs": 3}) == (
        "high (rule baseline): rules say medium; raised from medium: seen in 3 triage runs")


def test_confidence_is_capped_by_disagreement_with_the_baseline():
    assert calibrated_confidence(0.9, "high", "high") == 0.9
    assert calibrated_confidence(0.9, "high", "medium") == 0.6
    assert calibrated_confidence(0.9, "critical", "medium") == 0.4
    assert calibrated_confidence(1.7, "low", "low") == 1.0
    assert calibrated_confidence(-1, "low", "low") == 0.0


def _systemone_reply(choice="high", model="microsoft-decision-1.1"):
    probabilities = {level: 0.01 for level in SEVERITY_LEVELS}
    probabilities[choice] = 0.97
    return {"model": model, "answers": {"severity": {
        "type": "choice", "choice": choice, "probabilities": probabilities, "confidence": 0.96,
    }}, "usage": {"input_tokens": 100, "output_tokens": 0}}


def test_scorer_posts_one_choice_question_and_reads_probabilities():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_systemone_reply("medium"))

    scorer = SeverityScorer("http://gateway.invalid/v1/", "token", client=httpx.Client(transport=httpx.MockTransport(handler)))
    scored = scorer.score({"episode": {"signature": "TOOL/x/y"}})

    assert seen["url"] == "http://gateway.invalid/v1/systemone"
    assert seen["auth"] == "Bearer token"
    assert seen["body"]["model"] == "Microsoft-Decision-1.1" and seen["body"]["state"] == {"episode": {"signature": "TOOL/x/y"}}
    question = seen["body"]["questions"]["severity"]
    assert question["type"] == "choice" and set(question["criteria"]) == set(SEVERITY_LEVELS)
    assert scored == {"severity": "medium", "confidence": 0.96, "model": "microsoft-decision-1.1",
                      "probabilities": {"low": 0.01, "medium": 0.97, "high": 0.01, "critical": 0.01}}

    bad = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=_systemone_reply("urgent"))))
    with pytest.raises(ValueError, match="invalid level"):
        SeverityScorer("http://scorer.invalid", "t", client=bad).score({})
    down = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(503)))
    with pytest.raises(httpx.HTTPStatusError):
        SeverityScorer("http://scorer.invalid", "t", client=down).score({})


def test_scorer_uses_the_agents_gateway_when_configured(monkeypatch):
    monkeypatch.delenv("LAMBDA_API_BASE", raising=False)
    assert SeverityScorer.from_environment() is None
    monkeypatch.setenv("LAMBDA_API_BASE", "http://localhost:8100/v1")
    monkeypatch.setenv("LAMBDA_API_KEY", "k")
    scorer = SeverityScorer.from_environment()
    assert scorer.url == "http://localhost:8100/v1/systemone" and scorer.model == "Microsoft-Decision-1.1"


class _MissRuntime(_Runtime):
    def prepare_knowledge_base(self, signatures):
        return {"lookup_status": "success", "results": [
            {"signature": s, "lookup_status": "success", "match_kind": "none"} for s in signatures
        ]}

    def prepare_github(self, organization, repository, signatures):
        return _github_miss(signatures)


class _KnownRuntime(_MissRuntime):
    """Every signature already has a KB page that earlier runs stamped `seen_in_runs` times."""

    def __init__(self, seen_in_runs):
        super().__init__()
        self._seen = seen_in_runs

    def prepare_knowledge_base(self, signatures):
        return {"lookup_status": "success", "results": [
            {"signature": s, "lookup_status": "success", "match_kind": "exact", "page": "pages/known.md",
             "status": "open", "seen_in_runs": self._seen} for s in signatures
        ]}


def _agents(severity, supervisor_inputs):
    def investigate(messages, **_kwargs):
        from src.data.data_models import CodeInvestigationResponse
        return CodeInvestigationResponse(findings=[{
            "signature_ids": ["s0"], "investigation_status": "confirmed", "root_cause": "source bug",
            "evidence": [{"path": "src/example.py", "symbol": "run", "finding": "raises"}],
        }])

    def supervise(messages, **_kwargs):
        supervisor_inputs.append(json.loads(messages[0].content))
        return _supervisor_report("reviewed")

    return SimpleNamespace(
        knowledge_base=None, github_issue=None,
        code_investigator=SimpleNamespace(invoke=investigate),
        supervisor=SimpleNamespace(invoke=supervise),
        severity=severity,
    )


def _task():
    task = _episode_task(
        "TOOL/grep_file/New failure",
        analysis_revision="a" * 40, analysis_source="configured_ref", trace_source_provenance="missing",
    )
    task.episodes[0]["ancestor_chain"] = ["parent"]  # not a root-of-run failure by default
    return task


def test_workflow_scores_severity_and_feeds_the_supervisor(monkeypatch):
    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda _task: "evidence")
    scorer_inputs, supervisor_inputs = [], []

    def score(state):
        scorer_inputs.append(state)
        return {"severity": "high", "confidence": 0.96, "model": "microsoft-decision-1.1",
                "probabilities": {"low": 0.01, "medium": 0.02, "high": 0.96, "critical": 0.01}}

    task = _task()
    task.episodes[0].update(total_count=3, trace_count=1, ancestor_chain=[])
    result = _run_workflow(_MissRuntime(), _agents(SimpleNamespace(score=score), supervisor_inputs), task)

    assert scorer_inputs[0]["baseline_severity"] == "high"
    assert scorer_inputs[0]["episode"]["signatures"][0]["root_of_run"] is True
    assert scorer_inputs[0]["episode"]["signatures"][0]["occurrences"] == 3
    assert scorer_inputs[0]["knowledge_base"] == [{"match": "none", "status": None}]
    assert scorer_inputs[0]["code"] == [{"status": "confirmed", "root_cause": "source bug"}]
    report = result["specialist_reports"]["severity"]
    assert report["status"] == "success" and report["model"] == "microsoft-decision-1.1"
    assert report["severity"] == report["model_severity"] == report["baseline_severity"] == "high"
    assert report["model_confidence"] == 0.96 and report["confidence"] == 0.96
    assert report["probabilities"]["high"] == 0.96
    assert supervisor_inputs[0]["severity"]["severity"] == "high"
    assert result["severity_metrics"]["status"] == "success"


def test_disagreement_with_baseline_lowers_confidence(monkeypatch):
    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda _task: "evidence")
    scorer = SimpleNamespace(score=lambda _state: {"severity": "critical", "confidence": 0.99, "probabilities": {}})
    task = _task()
    task.episodes[0].update(total_count=2, trace_count=1, recovery_observed=True, ancestor_chain=["parent"])
    result = _run_workflow(_MissRuntime(), _agents(scorer, []), task)

    report = result["specialist_reports"]["severity"]
    assert report["baseline_severity"] == "low" and report["model_severity"] == "critical"
    assert report["severity"] == "critical" and report["model_confidence"] == 0.99 and report["confidence"] == 0.4


def test_recurrence_raises_severity_one_level_from_the_third_run():
    assert seen_in_runs([{"match_kind": "none"}]) == 1
    assert seen_in_runs([{"seen_in_runs": None}, {"seen_in_runs": 2}]) == 3
    assert escalate_for_recurrence("medium", 2) == "medium"
    assert escalate_for_recurrence("medium", 3) == "high"
    assert escalate_for_recurrence("critical", 9) == "critical"


def test_recurring_group_is_escalated_after_the_model(monkeypatch):
    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda _task: "evidence")
    scorer_inputs = []

    def score(state):
        scorer_inputs.append(state)
        return {"severity": "medium", "confidence": 0.9, "probabilities": {}}

    task = _task()
    task.episodes[0].update(total_count=2, trace_count=1)
    result = _run_workflow(_KnownRuntime(seen_in_runs=2), _agents(SimpleNamespace(score=score), []), task)

    report = result["specialist_reports"]["severity"]
    assert report["model_severity"] == "medium" and report["escalated_from"] == "medium"
    assert report["severity"] == "high" and report["seen_in_runs"] == 3
    assert "seen_in_runs" not in json.dumps(scorer_inputs[0])  # the model never double counts it


def test_scoring_is_skipped_without_a_scorer_and_survives_a_failing_one(monkeypatch):
    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda _task: "evidence")
    supervisor_inputs = []
    result = _run_workflow(_MissRuntime(), _agents(None, supervisor_inputs), _task())
    report = result["specialist_reports"]["severity"]
    # No scorer: the rule baseline still gives the issue a level (and so a priority label).
    assert report["status"] == "skipped" and report["failure_reason"] is None
    assert report["severity"] == report["baseline_severity"] == "medium" and report["confidence"] is None
    assert result["severity_metrics"]["status"] == "skipped" and result["severity_metrics"]["model_invoked"] is False
    assert supervisor_inputs[0]["severity"]["severity"] == "medium"

    def broken(_state):
        raise RuntimeError("scorer offline")

    supervisor_inputs.clear()
    result = _run_workflow(_MissRuntime(), _agents(SimpleNamespace(score=broken), supervisor_inputs), _task())
    report = result["specialist_reports"]["severity"]
    assert report["status"] == "failed" and "scorer offline" in report["failure_reason"]
    assert report["severity"] == report["baseline_severity"] == "medium" and report["confidence"] is None
    assert supervisor_inputs and result["supervisor_report"]["decisions"]


def test_created_issue_carries_the_severity_header():
    bodies = []

    class Gateway:
        organization, repository = "example", "repo"

        def list_issues(self):
            return []

        def ensure_labels(self, labels):
            pass

        def create_issue(self, title, body, labels=None):
            bodies.append(body)
            return {"number": 7, "html_url": "https://github.com/example/repo/issues/7"}

        def invalidate_search_cache(self):
            pass

    runtime = TriageToolRuntime(Gateway(), KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="autoforge")
    result = json.loads(runtime.create_issue(
        "example", "repo", "TOOL/x/y", "Title", "Body", "trace-1",
        severity={"severity": "high", "confidence": 0.82},
    ))
    assert result["status"] == "created"
    assert "**Severity:** high (confidence 0.82)" in bodies[0]
    runtime.create_issue("example", "repo", "TOOL/x/z", "Title", "Body", "trace-2", severity={"severity": "medium", "confidence": None})
    assert "**Severity:** medium (rule baseline)" in bodies[1]


def test_created_issue_is_labeled_and_label_setup_failure_does_not_block_it():
    created = []

    class Gateway:
        organization, repository = "example", "repo"

        def list_issues(self):
            return []

        def ensure_labels(self, labels):
            raise RuntimeError("no permission to create labels")

        def create_issue(self, title, body, labels=None):
            created.append(labels)
            return {"number": 8, "html_url": "https://github.com/example/repo/issues/8"}

        def invalidate_search_cache(self):
            pass

    runtime = TriageToolRuntime(Gateway(), KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="github-agent")
    result = json.loads(runtime.create_issue(
        "example", "repo", "TOOL/shell/argv", "Title", "Body", "trace-1",
        severity={"severity": "high", "confidence": 0.9, "escalated_from": "medium", "seen_in_runs": 3},
    ))

    assert result["status"] == "created"
    assert created == [["p1", "fix", "auto-triage", "area:tool", "project:github-agent"]]

    dry = TriageToolRuntime(Gateway(), KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="github-agent", is_dry_run=True)
    preview = json.loads(dry.create_issue("example", "repo", "GENERATION/llm/timeout", "Title", "Body", "trace-1"))
    assert preview["status"] == "dry_run" and preview["labels"] == ["fix", "auto-triage", "area:model", "project:github-agent"]


@pytest.mark.skipif(not os.getenv("LIVE_DECISION_TEST"), reason="set LIVE_DECISION_TEST=1 to call Decision-1.1 on the gateway")
def test_live_decision_scores_a_real_episode():
    scored = SeverityScorer.from_environment().score({
        "episode": {"signature": "TOOL/git_add/validation error for git_add paths Input should be a valid list",
                    "occurrences": 12, "trace_count": 3, "recovery_observed": False, "root_of_run": False},
        "baseline_severity": "medium",
        "code_investigation_reports": [{"investigation_status": "confirmed",
                                        "root_cause": "The model passes a JSON string where the tool expects a list; pydantic rejects it and the step fails without retry."}],
    })
    assert scored["severity"] in SEVERITY_LEVELS
    assert 0 <= scored["confidence"] <= 1
    assert abs(sum(scored["probabilities"].values()) - 1) < 0.01
