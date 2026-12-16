from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

import httpx
import pytest

from src.tools.tool import ExternalToolError, GitHubApiGateway


@pytest.fixture(autouse=True)
def isolated_search_gate(monkeypatch):
    monkeypatch.setattr(GitHubApiGateway, "_SEARCH_CACHE", {})
    monkeypatch.setattr(GitHubApiGateway, "_NEXT_SEARCH_AT", 0.0)
    monkeypatch.setattr(GitHubApiGateway, "_AUTHENTICATED_SEARCH_INTERVAL_S", 0.0)
    monkeypatch.setattr(GitHubApiGateway, "_ANONYMOUS_SEARCH_INTERVAL_S", 0.0)


def test_search_issues_uses_the_repository_and_returns_open_and_closed():
    gateway = GitHubApiGateway("org", "repo", "token")
    request = httpx.Request("GET", "https://api.github.com/search/issues")
    response = httpx.Response(
        200,
        request=request,
        json={
            "total_count": 3,
            "incomplete_results": False,
            "items": [
                {
                    "number": 1,
                    "title": "open issue",
                    "state": "open",
                    "body": "first",
                    "html_url": "u1",
                },
                {
                    "number": 2,
                    "title": "closed issue",
                    "state": "closed",
                    "body": "second",
                    "html_url": "u2",
                },
                {
                    "number": 3,
                    "title": "pull request",
                    "state": "open",
                    "body": "third",
                    "html_url": "u3",
                    "pull_request": {},
                },
            ],
        },
    )

    with patch("httpx.get", return_value=response) as get:
        issues = gateway.search_issues('in:body "digest"')

    assert [issue["state"] for issue in issues] == ["open", "closed"]
    assert get.call_args.kwargs["params"] == {
        "q": 'repo:org/repo is:issue in:body "digest"',
        "per_page": 100,
    }


def test_search_gate_and_cache_are_shared_across_gateway_instances():
    gateways = [
        GitHubApiGateway("org", "repo", "token"),
        GitHubApiGateway("org", "repo", "token"),
    ]
    request = httpx.Request("GET", "https://api.github.com/search/issues")
    active = 0
    maximum_active = 0
    calls = 0
    call_lock = threading.Lock()

    def get(*_args, **_kwargs):
        nonlocal active, maximum_active, calls
        with call_lock:
            active += 1
            maximum_active = max(maximum_active, active)
            calls += 1
        time.sleep(0.02)
        with call_lock:
            active -= 1
        return httpx.Response(
            200,
            request=request,
            json={"total_count": 0, "incomplete_results": False, "items": []},
        )

    with patch("httpx.get", side_effect=get):
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(
                executor.map(
                    lambda item: item[0].search_issues(item[1]),
                    zip(gateways, ("first", "second")),
                )
            )
        assert gateways[1].search_issues("first") == []

    assert maximum_active == 1
    assert calls == 2


def test_search_gate_paces_unique_requests(monkeypatch):
    gateway = GitHubApiGateway("org", "repo", "token")
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://api.github.com/search/issues"),
        json={"total_count": 0, "incomplete_results": False, "items": []},
    )
    monkeypatch.setattr(GitHubApiGateway, "_AUTHENTICATED_SEARCH_INTERVAL_S", 2.1)

    with (
        patch("httpx.get", return_value=response),
        patch("src.tools.tool.time.monotonic", return_value=0.0),
        patch("src.tools.tool.time.sleep") as sleep,
    ):
        gateway.search_issues("first")
        gateway.search_issues("second")

    sleep.assert_called_once_with(2.1)


def test_search_issues_retries_past_the_rate_limit_reset_boundary():
    gateway = GitHubApiGateway("org", "repo", "token")
    request = httpx.Request("GET", "https://api.github.com/search/issues")
    limited = httpx.Response(
        403,
        request=request,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "110"},
    )
    success = httpx.Response(
        200,
        request=request,
        json={"total_count": 0, "incomplete_results": False, "items": []},
    )

    with (
        patch("httpx.get", side_effect=[limited, success]) as get,
        patch("src.tools.tool.time.time", return_value=100),
        patch("src.tools.tool.time.sleep") as sleep,
    ):
        assert gateway.search_issues("timeout") == []

    assert get.call_count == 2
    sleep.assert_called_once_with(11.0)


def test_search_issues_rejects_a_truncated_result():
    gateway = GitHubApiGateway("org", "repo", "token")
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://api.github.com/search/issues"),
        json={"total_count": 2, "incomplete_results": False, "items": []},
    )

    with patch("httpx.get", return_value=response):
        with pytest.raises(ExternalToolError, match="too broad"):
            gateway.search_issues("timeout")


def test_list_issues_reads_the_write_catalog_without_pull_requests():
    gateway = GitHubApiGateway("org", "repo", "token")
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://api.github.com/repos/org/repo/issues"),
        json=[
            {
                "number": 1,
                "title": "canonical issue",
                "state": "open",
                "body": "root cause",
                "html_url": "u1",
            },
            {
                "number": 2,
                "title": "pull request",
                "state": "open",
                "body": "not an issue",
                "html_url": "u2",
                "pull_request": {},
            },
        ],
    )

    with patch("httpx.get", return_value=response) as get:
        issues = gateway.list_issues()

    assert issues == [
        {
            "number": 1,
            "title": "canonical issue",
            "state": "open",
            "description": "root cause",
            "url": "u1",
        }
    ]
    assert get.call_args.kwargs["params"] == {
        "state": "all",
        "per_page": 100,
        "page": 1,
    }


# --- issue labels ---

from src.tools.tool import ISSUE_LABELS, issue_labels, trace_footer  # noqa: E402


@pytest.mark.parametrize(
    ("severity", "signature", "expected"),
    [
        ("critical", "GENERATION/ChatLiteLLM/timeout", ["p0", "fix", "auto-triage", "area:model"]),
        ("high", "TOOL/shell/argv", ["p1", "fix", "auto-triage", "area:tool"]),
        ("medium", "CHAIN/LangGraph/cancelled", ["p2", "fix", "auto-triage", "area:orchestration"]),
        ("low", "AGENT/sub-agent/cancelled", ["p3", "fix", "auto-triage", "area:orchestration"]),
        (None, "TOOL/shell/argv", ["fix", "auto-triage", "area:tool"]),  # scoring off: no priority
    ],
)
def test_issue_labels_follow_severity_and_failing_span(severity, signature, expected):
    labels = issue_labels("github-agent", [signature], severity)

    assert list(labels) == [*expected, "project:github-agent"]
    assert labels["p0" if severity == "critical" else "fix"] == ISSUE_LABELS["p0" if severity == "critical" else "fix"]
    assert labels["project:github-agent"][1] == "Trace triage issues for the github-agent project"


def test_ensure_labels_creates_once_and_accepts_existing_labels(monkeypatch):
    monkeypatch.setattr(GitHubApiGateway, "_ENSURED_LABELS", set())
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs["json"]["name"]))
        status = 422 if kwargs["json"]["name"] == "fix" else 201
        return httpx.Response(status, request=httpx.Request("POST", url))

    monkeypatch.setattr("src.tools.tool.httpx.post", post)
    gateway = GitHubApiGateway("org", "issues", "token")
    labels = {"fix": ISSUE_LABELS["fix"], "p1": ISSUE_LABELS["p1"]}

    gateway.ensure_labels(labels)
    gateway.ensure_labels(labels)  # second run in the same process makes no calls

    assert calls == [
        ("https://api.github.com/repos/org/issues/labels", "fix"),
        ("https://api.github.com/repos/org/issues/labels", "p1"),
    ]


def test_ensure_labels_reports_real_failures(monkeypatch):
    monkeypatch.setattr(GitHubApiGateway, "_ENSURED_LABELS", set())
    monkeypatch.setattr(
        "src.tools.tool.httpx.post",
        lambda url, **kwargs: httpx.Response(403, request=httpx.Request("POST", url)),
    )
    with pytest.raises(ExternalToolError, match="label setup failed"):
        GitHubApiGateway("org", "issues", "token").ensure_labels({"fix": ISSUE_LABELS["fix"]})


def test_create_issue_sends_labels(monkeypatch):
    sent = {}

    def post(url, **kwargs):
        sent.update(kwargs["json"])
        return httpx.Response(201, json={"number": 9}, request=httpx.Request("POST", url))

    monkeypatch.setattr("src.tools.tool.httpx.post", post)
    GitHubApiGateway("org", "issues", "token").create_issue("T", "B", labels=["p1", "fix"])

    assert sent == {"title": "T", "body": "B", "labels": ["p1", "fix"]}


def test_trace_footer_lists_each_trace_once():
    footer = trace_footer("t1\nt1\nt2\nt1", "langfuse", "src", "https://lf/{trace_id}")

    assert footer.count("https://lf/t1") == 1 and footer.count("https://lf/t2") == 1
