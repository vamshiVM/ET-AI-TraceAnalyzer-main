"""Ownership: failures in tools the app does not define are routed to Andromeda.

No tool list: the owner comes from the app's own source (a shallow clone, test files
excluded). Pins that the owner follows the step to fix (the root cause's decisive tool
when one was found), that nothing is assigned when the repository cannot be read, that
the draft carries the failure rate, chain, cost and an example trace, that the filed
issue gets the draft and the owner:andromeda label, and that the run log lists these.
"""

import json
import subprocess
from types import SimpleNamespace

import pytest
from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver

from src import main as entrypoint
from src.data.ownership import app_defined_tools, assign_owners, owner, upstream_sections
from src.tools.tool import KnowledgeBaseStore, TriageToolRuntime
from tests.test_root_cause import _record
from tests.test_run_follow_up import _artifact, _episode


def _ep(name, signature_message="boom", **extra):
    return {
        "signature": f"TOOL/{name}/{signature_message}", "members": [_record(1, name, error=signature_message)],
        "total_count": 24, "trace_count": 6, "representative_trace_id": "trace-1", **extra,
    }


@pytest.fixture
def app_repo(tmp_path):
    """A git repository defining post_pr_review and git_diff; read_file only in a test fake."""

    repo = tmp_path / "app"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "tools.py").write_text(
        "def make_tools():\n    def post_pr_review(event: str) -> str: ...\n"
        "    return [StructuredTool.from_function(func, name='git_diff')]\n"
        "ANDROMEDA_NAMES = {'read_file', 'shell'}  # mentioned, not defined\n"
    )
    (repo / "tests" / "test_tools.py").write_text("def read_file(path): ...\n")
    for command in (["init", "-q", "-b", "main"], ["add", "."],
                    ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init"]):
        subprocess.run(["git", *command], cwd=repo, check=True)
    return f"file://{repo}"


def test_the_app_source_decides_which_tools_are_its_own(app_repo):
    assert app_defined_tools(app_repo, "main", ["post_pr_review", "git_diff", "read_file", "shell", "a.b"]) == {
        "post_pr_review", "git_diff"}
    assert app_defined_tools(app_repo, "no-such-branch", ["post_pr_review"]) is None


def test_owner_follows_the_step_to_fix(app_repo):
    framework_cause = {"decisive": {"operation_type": "TOOL", "name": "new_todos"}}
    episodes = {
        "framework tool": _ep("shell"),
        "app tool": _ep("post_pr_review"),
        "fake only in tests": _ep("read_file"),
        # App-named fallout of a framework tool's failure is the framework's, and the reverse is the app's.
        "framework cause": _ep("post_pr_review", root_cause=framework_cause),
        "app cause": _ep("read_file", root_cause={"decisive": {"operation_type": "TOOL", "name": "git_diff"}}),
        "model call": {"signature": "GENERATION/ChatOpenAI/x", "members": [_record(1, "ChatOpenAI", "GENERATION", error="x")]},
    }
    assign_owners(list(episodes.values()), app_repo, "main")
    assert {key: owner(episode) for key, episode in episodes.items()} == {
        "framework tool": "andromeda", "app tool": "app", "fake only in tests": "andromeda",
        "framework cause": "andromeda", "app cause": "app", "model call": "app",
    }


def test_nothing_is_guessed_when_the_app_cannot_be_read(tmp_path):
    episode = _ep("shell")
    assign_owners([episode], f"file://{tmp_path}/missing", "main")
    assert "owner" not in episode and owner(episode) == "app"
    assert not upstream_sections([episode], "last 7 day(s)")


def test_upstream_draft_carries_rate_cost_and_example():
    episode = _ep("mark_todo_complete", "Todo <N> not found", tool_calls=24, owner="andromeda",
                  error_cost={"recovery_calls": 5, "tokens": 565_000, "model_seconds": 32, "run_ending": 3, "traces": 6})
    sections = upstream_sections([episode, _ep("post_pr_review")], "last 7 day(s)", "https://lf.example/t/{trace_id}")
    assert list(sections) == ["TOOL/mark_todo_complete/Todo <N> not found"]
    draft = sections["TOOL/mark_todo_complete/Todo <N> not found"]
    assert "### Fix belongs in Andromeda" in draft and "<details><summary>Draft issue for ET-Andromeda</summary>" in draft
    assert "**Title:** `mark_todo_complete`: `Todo <N> not found`" in draft
    assert "24 of 24 `mark_todo_complete` calls failed this way (last 7 day(s)), across 6 trace(s)" in draft
    assert "5 recovery model call(s) · 565K tokens" in draft and "ended 3 run(s)" in draft
    assert "[trace](https://lf.example/t/trace-1)" in draft


def test_upstream_draft_is_redacted():
    draft = upstream_sections([_ep("shell", "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789", owner="andromeda")], "last 7 day(s)")
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in next(iter(draft.values()))


class _Gateway:
    organization, repository = "org", "repo"

    def __init__(self):
        self.created = []

    def list_issues(self):
        return []

    def ensure_labels(self, labels):
        pass

    def create_issue(self, title, body, labels=None):
        self.created.append(SimpleNamespace(body=body, labels=labels))
        return {"number": 7, "html_url": "https://github.com/org/repo/issues/7"}

    def invalidate_search_cache(self):
        pass


def test_filed_issue_gets_the_draft_and_the_owner_label():
    gateway = _Gateway()
    runtime = TriageToolRuntime(gateway, KnowledgeBaseStore(InMemoryFilesystemDriver()), project_key="github-agent")
    episode = _ep("shell", "argv must be a list", tool_calls=100, owner="andromeda")
    runtime.upstream = upstream_sections([episode], "last 7 day(s)")
    result = json.loads(runtime.create_issue("org", "repo", episode["signature"], "shell argv", "Body.", "trace-1"))
    assert result["status"] == "created"
    issue = gateway.created[0]
    assert "owner:andromeda" in issue.labels and "### Fix belongs in Andromeda" in issue.body

    runtime.create_issue("org", "repo", "TOOL/post_pr_review/500", "review 500", "Body.", "trace-2")
    assert "owner:andromeda" not in gateway.created[1].labels
    assert "Fix belongs in Andromeda" not in gateway.created[1].body


def test_run_log_lists_failures_that_belong_in_andromeda():
    framework = {**_episode(), "owner": "andromeda"}
    body, _ = entrypoint._run_log_update(_artifact([framework, _episode()]), [], "org/issues")
    assert "| known · Andromeda |" in body
    assert "### Belongs in Andromeda" in body and body.count("- `TOOL/shell/argv must be a list`") == 1


def test_a_tool_name_with_a_slash_keeps_its_message():
    episode = _ep("mcp/github/x", "Error: boom", owner="andromeda")
    draft = next(iter(upstream_sections([episode], "last 7 day(s)").values()))
    assert "**What fails:** `Error: boom`" in draft


def test_branch_refs_and_commit_shas_both_check_out(app_repo):
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app_repo.removeprefix("file://"),
                         capture_output=True, text=True, check=True).stdout.strip()
    for ref in ("refs/heads/main", sha):
        assert app_defined_tools(app_repo, ref, ["post_pr_review", "shell"]) == {"post_pr_review"}, ref
