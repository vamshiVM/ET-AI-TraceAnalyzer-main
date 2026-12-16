"""Regression checks for the duplicate and noise issues seen in ET-TraceAnalyzer-Issues.

Each test pins one fix: variable text no longer splits one failure into many
signatures (#51-#54, #66, #67), KB pages written before that change still match,
lanes in one run do not file the same failure from one trace twice (#49/#50,
#63-#65), expected behavior is not filed (#45, #56, #61, #62), wontfix pages need
no issue, evaluator and experiment traces are skipped (#57, #59, #68, #69), and a
deferral is reported once on the run log instead of every run.
"""

import json
from types import SimpleNamespace

from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver

from src.config.settings import TraceSourceConfig
from src.data.tracing import canonical_signature, normalize_status_message
from src.tools.tool import KnowledgeBaseStore, TriageToolRuntime, update_run_log

ENAMETOOLONG_A = "[Errno 36] File name too long: '/workspace/repo/def _hub_repo_id|def _record_pin|def _verified_hub_file'"
ENAMETOOLONG_B = "[Errno 36] File name too long: '/workspace/repo/context_window_for\\|def compaction_threshold\\|isinstance(x, int)'"
MIDSTREAM_WRAPPED = (
    "MidStreamFallbackError: litellm.MidStreamFallbackError: litellm.APIConnectionError: APIConnectionError: "
    "OpenAIException - litellm.APIConnectionError: APIConnectionError: OpenAIException - Response payload is not completed"
)
MIDSTREAM = (
    "litellm.MidStreamFallbackError: litellm.APIConnectionError: APIConnectionError: OpenAIException - "
    "Response payload is not completed"
)


def test_variable_text_does_not_split_one_failure_into_many_signatures():
    assert normalize_status_message(ENAMETOOLONG_A) == normalize_status_message(ENAMETOOLONG_B)
    assert normalize_status_message(ENAMETOOLONG_A) == "[Errno <N>] File name too long: '<VALUE>'"
    assert normalize_status_message(MIDSTREAM_WRAPPED) == normalize_status_message(MIDSTREAM)
    # Apostrophes in prose are not quotes.
    prose = "Can't connect to the database server because the network is unreachable"
    assert normalize_status_message(prose) == prose
    assert canonical_signature("SPAN/workflow:Pegasus/x") == canonical_signature("SPAN/workflow:Phoenix/x")


def test_kb_pages_written_before_the_normalization_change_still_match():
    legacy = "TOOL/shell/[Errno <N>] File name too long: '<PATH> _hub_repo_id|def _record_pin|def _verified_hub_file|def _jpeg"
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    store.add_page(
        slug="enametoolong", title="t", signatures=[legacy], issue_number=51, status="open",
        tags="", body="b", summary="s", repo_url="https://github.com/org/issues",
        issue_url="https://github.com/org/issues/issues/51",
    )
    current = f"TOOL/shell/{normalize_status_message(ENAMETOOLONG_B)}"
    assert store.lookup_exact(current)["issue_number"] == 51


class _Gateway:
    organization, repository = "org", "issues"

    def __init__(self):
        self.created = []

    def list_issues(self):
        return []

    def ensure_labels(self, labels):
        pass

    def create_issue(self, title, body, labels=None):
        self.created.append(title)
        number = 100 + len(self.created)
        return {"number": number, "html_url": f"https://github.com/org/issues/issues/{number}"}

    def invalidate_search_cache(self):
        pass


def _runtime():
    gateway = _Gateway()
    return TriageToolRuntime(gateway, KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="github-agent"), gateway


def test_a_second_lane_does_not_refile_a_failure_from_the_same_trace():
    runtime, gateway = _runtime()
    first = json.loads(runtime.create_issue(
        "org", "issues", "GENERATION/ChatLiteLLM/BadRequestError", "BadRequestError: model emits malformed tool-call JSON",
        "Qwen emits malformed JSON in tool_calls arguments with no retry.", "trace-1",
    ))
    second = json.loads(runtime.create_issue(
        "org", "issues", "SPAN/workflow:<agent>/BadRequestError", "LiteLLM BadRequestError: malformed JSON in tool_calls",
        "The model emits malformed tool-call JSON; nothing retries.", "trace-1",
    ))
    other_trace = json.loads(runtime.create_issue(
        "org", "issues", "TOOL/new_todos/validation", "new_todos receives list[dict]",
        "Validation fails on todo items.", "trace-2",
    ))
    assert first["status"] == "created"
    assert second["status"] == "blocked_similar" and second["candidate_issue_number"] == first["issue_number"]
    assert other_trace["status"] == "created" and len(gateway.created) == 2


def test_expected_behavior_is_not_filed_and_is_documented_without_an_issue():
    runtime, gateway = _runtime()
    blocked = json.loads(runtime.create_issue(
        "org", "issues", "TOOL/memory_observe/limit", "Observation 1 KiB limit",
        "**Wontfix**: the framework guardrail is working as intended.", "trace-1",
    ))
    assert blocked["match_reason"] == "not_a_defect" and gateway.created == []
    documented = json.loads(runtime.add_kb_page(
        slug="memory-limit", title="t", signatures=["TOOL/memory_observe/limit"], issue_repository="org/issues",
        issue_number=0, status="wontfix", tags="", body="b", summary="s",
    ))
    assert documented["status"] == "created"
    kb = [{"signature": "TOOL/memory_observe/limit", "match_kind": "exact", "status": "wontfix"}]
    again = json.loads(runtime.create_issue(
        "org", "issues", "TOOL/memory_observe/limit", "Observation limit hit", "Content too large.", "trace-9",
        knowledge_base_results=kb,
    ))
    assert again["match_reason"] == "documented_wontfix" and gateway.created == []


def test_evaluator_and_experiment_environments_are_excluded_by_default():
    config = TraceSourceConfig(instance_id="source")
    assert {"langfuse-llm-as-a-judge", "sdk-experiment"} <= set(config.exclude_environments)


def test_a_deferral_is_reported_once_not_every_run():
    comments = []
    gateway = SimpleNamespace(
        organization="org", repository="issues",
        ensure_labels=lambda labels: None,
        find_issue=lambda label, title: {"number": 44},
        update_issue=lambda number, **fields: None,
        list_comments=lambda number, since=None: [{"body": body} for body in comments],
        comment_on_issue=lambda number, body: comments.append(body),
    )
    deferral = "**Run `r1`** needs attention:\n\n- Deferred, needs review: `TOOL/mark_todo_complete/x` (11 occurrence(s)): conflict"
    update_run_log(gateway, "github-agent", "status", deferral)
    update_run_log(gateway, "github-agent", "status", deferral.replace("r1", "r2"))
    new_issue = deferral.replace("r1", "r3") + "\n- New issue: https://github.com/org/issues/issues/71"
    update_run_log(gateway, "github-agent", "status", new_issue)
    assert len(comments) == 2
    assert "mark_todo_complete" not in comments[1] and "issues/71" in comments[1]
