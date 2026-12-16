"""After-run follow-ups: known-issue comments, priority raises, regressions, and the run log.

Covers TriageToolRuntime.follow_up (which issues hear about a run, and how), the GitHub
gateway calls it uses, update_run_log (the per-project heartbeat issue), and
main._run_log_update (what the heartbeat says and when a run needs a human).
"""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver

from src import main as entrypoint
from src.data.data_models import (
    EpisodeWorkflowResult,
    GitHubReport,
    KnowledgeBaseLookup,
    KnowledgeBaseReport,
    SeverityReport,
    SpecialistReports,
)
from src.tools.tool import GitHubApiGateway, KnowledgeBaseStore, TriageToolRuntime, update_run_log

NOW = datetime(2026, 9, 28, 12, tzinfo=timezone.utc)
WINDOW = (NOW - timedelta(hours=6), NOW)
SIGNATURE = "TOOL/shell/argv must be a list"


class FakeGateway:
    """Records every write; `issues` maps number -> the issue payload GitHub would return."""

    def __init__(self, organization, repository, issues=None):
        self.organization, self.repository = organization, repository
        self.issues = issues or {}
        self.calls = []

    def get_issue(self, number):
        return self.issues[number]

    def list_comments(self, number, since=None):
        return [{"body": call[2]} for call in self.calls if call[0] == "comment" and call[1] == number]

    def comment_on_issue(self, number, body):
        self.calls.append(("comment", number, body))
        return {"html_url": f"https://github.com/{self.organization}/{self.repository}/issues/{number}#c"}

    def update_issue(self, number, **fields):
        self.calls.append(("update", number, fields))

    def ensure_labels(self, labels):
        self.calls.append(("ensure", sorted(labels)))

    def add_labels(self, number, labels):
        self.calls.append(("add_labels", number, labels))

    def remove_label(self, number, name):
        self.calls.append(("remove_label", number, name))

    def find_issue(self, label, title):
        return next((i for i in self.issues.values() if i["title"] == title), None)

    def create_issue(self, title, body, labels=None):
        self.calls.append(("create", title, labels))
        self.issues[99] = {"number": 99, "title": title, "html_url": "https://github.com/org/issues/issues/99"}
        return self.issues[99]


def _result(*, number, repository="org/issues", severity="high", escalated_from=None, seen_in_runs=2,
            counted=1, last_seen=NOW - timedelta(hours=1), status="completed", signature=SIGNATURE):
    kb = KnowledgeBaseLookup(
        signature=signature, lookup_status="success", match_kind="exact", page="pages/argv.md",
        issue_number=number, issue_repository=repository,
        issue_url=f"https://github.com/{repository}/issues/{number}", status="open",
    )
    return EpisodeWorkflowResult(
        signatures=[signature], signature_hash="h", occurrence_count=8, similarity_group_id="g0",
        lane_id=0, thread_id="t", status=status, started_at=NOW, completed_at=NOW, elapsed_s=1.0,
        last_seen_at=last_seen, stages={"record_sighting": {"output_count": counted}},
        specialist_reports=SpecialistReports(
            knowledge_base=KnowledgeBaseReport(lookup_status="success", results=[kb]),
            github=GitHubReport(lookup_status="success", results=[]),
            severity=SeverityReport(status="success", severity=severity, escalated_from=escalated_from, seen_in_runs=seen_in_runs),
        ),
    )


def _runtime(issue_gateway, source_gateway=None):
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    store.add_page(
        slug="argv", title="argv", signatures=[SIGNATURE], issue_number=5, status="fixed", tags="shell",
        body="## Root Cause\nx", summary="argv", repo_url="https://github.com/org/issues",
        issue_url="https://github.com/org/issues/issues/5",
    )
    runtime = TriageToolRuntime(source_gateway or FakeGateway("org", "source"), store, issue_github=issue_gateway)
    return runtime, store


def _issue(number, state="open", closed_at=None, labels=()):
    return {"number": number, "state": state, "closed_at": closed_at, "title": f"#{number}",
            "html_url": f"https://github.com/org/issues/issues/{number}", "labels": [{"name": n} for n in labels]}


def test_open_issue_gets_one_comment_and_a_higher_priority_label():
    issues = FakeGateway("org", "issues", {5: _issue(5, labels=("p2", "fix", "project:source"))})
    runtime, _ = _runtime(issues)

    actions = runtime.follow_up(
        [_result(number=5, severity="high", escalated_from="medium", seen_in_runs=3), _result(number=5, severity="low")],
        WINDOW, "run-1",
    )

    assert actions == [{"issue": "https://github.com/org/issues/issues/5", "action": "recurrence_commented", "priority": "p1"}]
    comments = [c for c in issues.calls if c[0] == "comment"]
    assert len(comments) == 1  # two episodes, one issue, one comment
    assert "16 occurrence(s) in the window 2026-09-28 06:00 → 2026-09-28 12:00 UTC" in comments[0][2]
    assert "Seen in 3 triage run(s). Severity: **high** (raised from medium)." in comments[0][2]
    assert ("remove_label", 5, "p2") in issues.calls and ("add_labels", 5, ["p1"]) in issues.calls


def test_priority_is_never_lowered_and_quiet_episodes_are_ignored():
    issues = FakeGateway("org", "issues", {5: _issue(5, labels=("p0", "project:source"))})
    runtime, _ = _runtime(issues)

    actions = runtime.follow_up([_result(number=5, severity="medium")], WINDOW, "run-1")
    assert actions[0] == {"issue": "https://github.com/org/issues/issues/5", "action": "recurrence_commented"}
    assert not [c for c in issues.calls if c[0] in ("remove_label", "add_labels")]

    issues.calls.clear()
    assert runtime.follow_up([_result(number=5, counted=0), _result(number=5, status="failed")], WINDOW, "run-2") == []
    assert issues.calls == []  # no new evidence, no GitHub traffic


def test_closed_issue_with_newer_occurrences_is_reopened_as_a_regression():
    closed = (NOW - timedelta(days=2)).isoformat()
    issues = FakeGateway("org", "issues", {5: _issue(5, state="closed", closed_at=closed)})
    runtime, store = _runtime(issues)

    actions = runtime.follow_up([_result(number=5)], WINDOW, "run-1")

    assert actions == [{"issue": "https://github.com/org/issues/issues/5", "action": "regression_reopened"}]
    assert ("update", 5, {"state": "open"}) in issues.calls and ("add_labels", 5, ["regression"]) in issues.calls
    assert "**Regression detected**" in next(c[2] for c in issues.calls if c[0] == "comment")
    assert store.lookup_exact(SIGNATURE)["status"] == "open"


def test_issues_in_the_source_repository_are_never_touched():
    # STLC files in a shared issues repo; the source team's own issues get no comments.
    source = FakeGateway("org", "source", {67: {**_issue(67, state="closed", closed_at=(NOW - timedelta(days=2)).isoformat()),
                                              "html_url": "https://github.com/org/source/issues/67"}})
    runtime, store = _runtime(FakeGateway("org", "issues"), source)

    assert runtime.follow_up([_result(number=67, repository="org/source")], WINDOW, "run-1") == []
    assert source.calls == []
    assert store.lookup_exact(SIGNATURE)["status"] == "fixed"


def test_priority_is_not_raised_on_another_projects_issue():
    issues = FakeGateway("org", "issues", {3: _issue(3, labels=("p3", "project:autoforge"))})
    runtime, _ = _runtime(issues)

    actions = runtime.follow_up([_result(number=3, severity="critical")], WINDOW, "run-1")

    assert actions == [{"issue": "https://github.com/org/issues/issues/3", "action": "recurrence_commented"}]
    assert not [c for c in issues.calls if c[0] in ("remove_label", "add_labels")]


def test_closed_issue_with_only_older_occurrences_is_left_alone():
    issues = FakeGateway("org", "issues", {5: _issue(5, state="closed", closed_at=NOW.isoformat())})
    runtime, _ = _runtime(issues)

    actions = runtime.follow_up([_result(number=5, last_seen=NOW - timedelta(hours=3))], WINDOW, "run-1")

    assert actions[0]["action"] == "closed_before_occurrences" and issues.calls == []


def test_a_github_error_is_reported_not_raised():
    class Broken(FakeGateway):
        def get_issue(self, number):
            raise RuntimeError("rate limited")

    runtime, _ = _runtime(Broken("org", "issues"))
    actions = runtime.follow_up([_result(number=5)], WINDOW, "run-1")
    assert actions[0]["action"] == "failed" and "rate limited" in actions[0]["error"]


def test_run_log_is_created_once_then_updated_and_comments_only_on_attention():
    gateway = FakeGateway("org", "issues")

    url = update_run_log(gateway, "github-agent", "status 1", None)
    assert url == "https://github.com/org/issues/issues/99"
    assert ("create", "Trace triage run log: github-agent", ["triage-run-log", "project:github-agent"]) in gateway.calls
    assert not [c for c in gateway.calls if c[0] == "comment"]

    gateway.calls.clear()
    update_run_log(gateway, "github-agent", "status 2", "needs a human")
    assert ("update", 99, {"body": "status 2", "state": "open"}) in gateway.calls
    assert ("comment", 99, "needs a human") in gateway.calls
    assert not [c for c in gateway.calls if c[0] == "create"]


def _artifact(episodes, follow_ups=(), failed_traces=()):
    return {
        "project_key": "github-agent", "repository": "org/source", "run_id": "run-7", "status": "completed",
        "window": {"from": "2026-09-28T06:00:00+00:00", "to": "2026-09-28T12:00:00+00:00"},
        "tracing": {"raw_error_count": 16, "affected_trace_count": 4, "similarity_group_count": len(episodes)},
        "source": {"type": "langfuse", "instance_id": "src-1"}, "metrics": {}, "dry_run": False,
        "episodes": episodes, "follow_ups": list(follow_ups), "failed_traces": list(failed_traces),
    }


def _episode(status="completed", outcome="no_action", rationale="documented", error=None):
    return {"status": status, "signatures": [SIGNATURE], "occurrence_count": 2, "error": error,
            "supervisor_decision": {"decisions": [{"outcome": outcome, "rationale": rationale}]}}


def test_quiet_run_updates_the_heartbeat_without_a_comment():
    body, attention = entrypoint._run_log_update(
        _artifact([_episode()], [{"issue": "u", "action": "recurrence_commented"}]), [], "org/issues")

    assert attention is None
    assert "| Last run | `run-7` |" in body and "| Window | 2026-09-28 06:00 → 2026-09-28 12:00 UTC |" in body
    assert "| Episodes | 1: 0 new issue(s), 0 deferred, 0 failed |" in body
    assert "| Known issues updated | 1 still occurring, 0 regression(s) |" in body
    # The full run report follows the heartbeat, its headings nested one level down.
    assert "\n---\n\n## Triage run report — github-agent" in body and "\n### Summary\n" in body


def test_heartbeat_lists_each_episode_with_its_linked_issues():
    known = _episode()
    known["specialist_reports"] = {
        "knowledge_base": {"results": [
            {"match_kind": "exact", "issue_url": "https://github.com/org/issues/issues/30"},
            {"match_kind": "semantic", "issue_url": "https://github.com/org/issues/issues/30"},
            {"match_kind": "none", "issue_url": "https://github.com/org/issues/issues/99"},
        ]},
        "github": {"results": [{"match_kind": "signature_marker", "url": "https://github.com/org/source/issues/67"}]},
    }
    created = _episode(outcome="create_issue")
    created["supervisor_decision"]["actions"] = [
        {"action": "create_issue", "status": "created", "reference": "https://github.com/org/issues/issues/40"}]

    body, _ = entrypoint._run_log_update(_artifact([known, created, _episode()]), [40], "org/issues")

    assert "| Failure | Occurrences | Error cost | Outcome | Issue |" in body
    assert f"| `{SIGNATURE}` | 2 | n/a | known | #30 org/source#67 |" in body  # deduped, cross-repo qualified
    assert f"| `{SIGNATURE}` | 2 | n/a | new issue | #40 |" in body
    assert f"| `{SIGNATURE}` | 2 | n/a | known | none |" in body


def test_deferrals_failures_regressions_and_new_issues_need_attention():
    episodes = [
        _episode(outcome="defer", rationale="Supervisor execution was blocked by a security policy"),
        _episode(status="failed", error="RuntimeError: checkout failed"),
    ]
    follow_ups = [{"issue": "https://github.com/org/issues/issues/5", "action": "regression_reopened"},
                  {"issue": "https://github.com/org/issues/issues/6", "action": "failed", "error": "RuntimeError: 502"}]

    _, attention = entrypoint._run_log_update(_artifact(episodes, follow_ups, [{"trace_id": "t"}]), [12], "org/issues")

    assert attention.startswith("**Run `run-7`** (2026-09-28 06:00 → 2026-09-28 12:00 UTC) needs attention:")
    for line in (
        "- New issue: https://github.com/org/issues/issues/12",
        "- Regression: https://github.com/org/issues/issues/5",
        f"- Deferred, needs review: `{SIGNATURE}` (2 occurrence(s)): Supervisor execution was blocked by a security policy",
        f"- Failed: `{SIGNATURE}`: RuntimeError: checkout failed",
        "- 1 trace(s) could not be loaded; their failures were not triaged.",
        "- Follow-up failed for https://github.com/org/issues/issues/6: RuntimeError: 502",
    ):
        assert line in attention


def test_gateway_issue_calls_use_the_issues_api(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json"), kwargs.get("params")))
        status = 404 if method == "DELETE" else 200
        payload = [{"number": 3, "title": "Trace triage run log: x"}] if method == "GET" and kwargs.get("params") else {"number": 3}
        return httpx.Response(status, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr("src.tools.tool.httpx.request", request)
    gateway = GitHubApiGateway("org", "issues", "token")

    gateway.update_issue(3, state="open")
    gateway.add_labels(3, ["regression"])
    gateway.remove_label(3, "p2")  # 404 (label not on the issue) is fine
    assert gateway.find_issue("triage-run-log", "Trace triage run log: x")["number"] == 3
    assert gateway.find_issue("triage-run-log", "other") is None

    base = "https://api.github.com/repos/org/issues/issues"
    assert calls[0] == ("PATCH", f"{base}/3", {"state": "open"}, None)
    assert calls[1] == ("POST", f"{base}/3/labels", {"labels": ["regression"]}, None)
    assert calls[2][:2] == ("DELETE", f"{base}/3/labels/p2")
    assert calls[3][3] == {"labels": "triage-run-log", "state": "all", "per_page": 100}

    monkeypatch.setattr(
        "src.tools.tool.httpx.request",
        lambda method, url, **kwargs: httpx.Response(500, request=httpx.Request(method, url)),
    )
    with pytest.raises(Exception, match="failed for org/issues"):
        gateway.get_issue(3)


def test_an_issue_filed_against_the_final_decision_is_flagged():
    # Seen live: the issue tool ran, then the supervisor settled on a wontfix KB page.
    regretted = _episode(outcome="add_kb_page")
    regretted["supervisor_decision"]["actions"] = [
        {"action": "create_issue", "status": "created", "reference": "https://github.com/org/issues/issues/41"}]
    meant = _episode(outcome="create_issue_and_add_kb")
    meant["supervisor_decision"]["actions"] = [
        {"action": "create_issue", "status": "created", "reference": "https://github.com/org/issues/issues/42"}]

    body, _ = entrypoint._run_log_update(_artifact([regretted, meant]), [41, 42], "org/issues")

    assert body.count("⚠️ filed, but the supervisor then decided") == 1
    assert "issue https://github.com/org/issues/issues/41 · ⚠️ filed, but the supervisor then decided add_kb_page: review it" in body
