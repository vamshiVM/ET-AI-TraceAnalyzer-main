import json

import pytest
from pydantic import ValidationError

from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver
from src.tools.tool import GitHubApiGateway, KnowledgeBaseStore, TriageToolRuntime

_SIGNATURE = "TOOL/grep_file/File exceeds read limit"


def _add_open_page(store: KnowledgeBaseStore) -> None:
    store.add_page(
        slug="grep-read-limit",
        title="grep_file read limit",
        signatures=[_SIGNATURE],
        issue_number=42,
        status="open",
        tags="grep_file,limit",
        body="## Root Cause\nThe file is too big.",
        summary="grep read limit",
        repo_url="https://github.com/example/repo",
        issue_url="https://github.com/example/repo/issues/42",
    )


def _runtime(driver: InMemoryFilesystemDriver, *, is_dry_run: bool) -> TriageToolRuntime:
    return TriageToolRuntime(
        GitHubApiGateway("example", "repo", "token"),
        KnowledgeBaseStore(driver),
        is_dry_run=is_dry_run,
    )


# --- KnowledgeBaseStore.update_page ---


def test_update_page_sets_status_and_preserves_body():
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    _add_open_page(store)

    result = store.update_page(signature=_SIGNATURE, status="fixed")

    assert result["status"] == "updated"
    assert result["new_status"] == "fixed"
    page = driver.read("/" + result["page"]).content
    assert "status: fixed" in page
    assert "status: open" not in page
    assert "## Root Cause" in page


def test_update_page_preserves_other_frontmatter():
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    _add_open_page(store)
    before = driver.read(str(store.find_by_signature(_SIGNATURE))).content

    store.update_page(signature=_SIGNATURE, status="wontfix")

    after = driver.read(str(store.find_by_signature(_SIGNATURE))).content
    for line in before.splitlines():
        if line.startswith("status:"):
            continue
        assert line in after


def test_update_page_leaves_body_status_line_untouched():
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    store.add_page(
        slug="body-status",
        title="body status",
        signatures=["TOOL/x/y"],
        issue_number=1,
        status="open",
        tags="x",
        body="status: this line is prose, not frontmatter",
        summary="s",
        repo_url="https://github.com/example/repo",
    )

    store.update_page(signature="TOOL/x/y", status="fixed")

    page = driver.read(str(store.find_by_signature("TOOL/x/y"))).content
    assert "status: fixed" in page
    assert "status: this line is prose, not frontmatter" in page


def test_update_page_returns_not_found_for_unknown_signature():
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())

    result = store.update_page(signature="TOOL/does/not/exist", status="fixed")

    assert result == {"status": "not_found"}


def test_update_page_rejects_invalid_status():
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    _add_open_page(store)

    with pytest.raises(ValueError, match="status must be one of"):
        store.update_page(signature=_SIGNATURE, status="documented")


def test_update_page_rejects_empty_signature():
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())

    with pytest.raises(ValueError, match="signature must not be empty"):
        store.update_page(signature="", status="fixed")


# --- TriageToolRuntime.update_kb_page ---


def test_update_kb_page_delegates_and_updates():
    driver = InMemoryFilesystemDriver()
    _add_open_page(KnowledgeBaseStore(driver))
    runtime = _runtime(driver, is_dry_run=False)

    result = json.loads(runtime.update_kb_page(signature=_SIGNATURE, status="fixed"))

    assert result["status"] == "updated"
    page = driver.read("/pages/grep-read-limit.md").content
    assert "status: fixed" in page


def test_update_kb_page_dry_run_makes_no_change():
    driver = InMemoryFilesystemDriver()
    _add_open_page(KnowledgeBaseStore(driver))
    runtime = _runtime(driver, is_dry_run=True)

    result = json.loads(runtime.update_kb_page(signature=_SIGNATURE, status="fixed"))

    assert result["status"] == "dry_run"
    page = driver.read("/pages/grep-read-limit.md").content
    assert "status: open" in page


def test_update_kb_page_not_found_passthrough():
    runtime = _runtime(InMemoryFilesystemDriver(), is_dry_run=False)

    result = json.loads(
        runtime.update_kb_page(signature="TOOL/does/not/exist", status="fixed")
    )

    assert result["status"] == "not_found"


def test_update_kb_page_rejects_empty_signature():
    runtime = _runtime(InMemoryFilesystemDriver(), is_dry_run=False)

    with pytest.raises(ValueError, match="signature must not be empty"):
        runtime.update_kb_page(signature="", status="fixed")


def test_live_kb_writes_reject_placeholder_issue_numbers():
    driver = InMemoryFilesystemDriver()
    runtime = _runtime(driver, is_dry_run=False)
    args = dict(
        slug="test", title="Test", signatures=[_SIGNATURE],
        issue_repository="example/repo", status="open", tags="test",
        body="Evidence", summary="Evidence",
    )
    for number in (0, -1):
        with pytest.raises(ValueError, match="positive"):
            runtime.add_kb_page(issue_number=number, **args)
    assert not driver.exists("/pages")
    runtime.is_dry_run = True
    assert json.loads(runtime.add_kb_page(issue_number=0, **args))["status"] == "dry_run"
    assert not driver.exists("/pages")
    runtime.is_dry_run = False
    result = json.loads(runtime.add_kb_page(issue_number=42, **args))
    assert result["status"] == "created"  # Linking an existing issue needs no creation call.
    assert runtime._knowledge_base.lookup_exact(_SIGNATURE)["issue_url"].endswith("/issues/42")


def test_kb_tools_expose_and_enforce_allowed_statuses():
    driver = InMemoryFilesystemDriver()
    runtime = _runtime(driver, is_dry_run=True)
    actions = []
    tools = {t.name: t for t in runtime.build_supervisor_tools({_SIGNATURE: "trace"}, actions)}
    inputs = {
        "kb_add_page": dict(
            slug="test", title="Test", signatures=[_SIGNATURE],
            issue_repository="example/repo", issue_number=42, tags="test",
            body="Evidence", summary="Evidence",
        ),
        "kb_update_page": {"signature": _SIGNATURE},
    }
    for name, args in inputs.items():
        assert set(tools[name].args["status"]["enum"]) == {"open", "fixed", "wontfix", "duplicate"}
        for status in ("confirmed", "expected_behavior"):
            with pytest.raises(ValidationError):
                tools[name].invoke({**args, "status": status})
    assert actions == []
    assert not driver.exists("/pages")


def test_same_issue_merges_signatures_into_one_canonical_page():
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    first = "TOOL/shell/ps: command not found"
    second = "TOOL/shell/scancode complete; ps: command not found"
    issue_url = "https://github.com/example/issues/issues/22"
    store.add_page(
        slug="ps-command-not-found",
        title="ps is missing",
        signatures=[first],
        issue_number=22,
        status="open",
        tags="shell,procps",
        body="procps is not installed",
        summary="ps is unavailable",
        repo_url="https://github.com/example/issues",
        issue_url=issue_url,
    )

    result = store.add_page(
        slug="ps-command-not-found-variant",
        title="ps is missing after scancode",
        signatures=[second],
        issue_number=22,
        status="open",
        tags="shell,procps",
        body="same mechanism",
        summary="same mechanism",
        repo_url="https://github.com/example/issues",
        issue_url=issue_url,
    )

    assert result["status"] == "merged"
    assert len(store.page_records()) == 1
    assert store.find_by_signature(first) == store.find_by_signature(second)
    record = store.lookup_exact(second)
    assert record["signature"] == first
    assert record["signature_aliases"] == [second]
    assert record["issue_repository"] == "example/issues"
    assert record["issue_url"] == issue_url


def test_alias_can_update_the_canonical_page():
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    canonical = "TOOL/shell/ps: command not found"
    alias = "TOOL/shell/pytest done; ps: command not found"
    store.add_page(
        slug="ps-command-not-found",
        title="ps is missing",
        signatures=[canonical, alias],
        issue_number=22,
        status="open",
        tags="shell",
        body="same mechanism",
        summary="same mechanism",
        repo_url="https://github.com/example/issues",
        issue_url="https://github.com/example/issues/issues/22",
    )

    result = store.update_page(signature=alias, status="fixed")

    assert result["status"] == "updated"
    assert "status: fixed" in driver.read(
        str(store.find_by_signature(canonical))
    ).content


def test_conflicting_signature_and_issue_pages_fail_closed():
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    first = "TOOL/a/first"
    second = "TOOL/b/second"
    for signature, issue_number in ((first, 1), (second, 2)):
        store.add_page(
            slug=f"issue-{issue_number}",
            title=signature,
            signatures=[signature],
            issue_number=issue_number,
            status="open",
            tags="test",
            body="evidence",
            summary="evidence",
            repo_url="https://github.com/example/issues",
            issue_url=f"https://github.com/example/issues/issues/{issue_number}",
        )

    result = store.add_page(
        slug="conflict",
        title="conflict",
        signatures=[first, second],
        issue_number=1,
        status="open",
        tags="test",
        body="evidence",
        summary="evidence",
        repo_url="https://github.com/example/issues",
        issue_url="https://github.com/example/issues/issues/1",
    )

    assert result["status"] == "conflict"
    assert len(result["pages"]) == 2
    assert len(store.page_records()) == 2


# --- KnowledgeBaseStore.record_sighting ---


def test_record_sighting_counts_only_newer_occurrences_once_per_page():
    from datetime import datetime, timedelta

    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    store.add_page(
        slug="grep-read-limit", title="grep_file read limit", signatures=[_SIGNATURE, "TOOL/grep_file/alias"],
        issue_number=42, status="open", tags="grep_file", body="## Root Cause\nToo big.", summary="grep",
        repo_url="https://github.com/example/repo", issue_url="https://github.com/example/repo/issues/42",
    )
    created_at = store.lookup_exact(_SIGNATURE)["last_seen_at"]
    later = created_at + timedelta(hours=6)

    assert store.record_sighting(_SIGNATURE, created_at - timedelta(days=1))["status"] == "unchanged"  # same window re-run
    assert store.record_sighting("TOOL/other/unknown", later) == {"status": "not_found"}
    with pytest.raises(ValueError, match="timezone"):
        store.record_sighting(_SIGNATURE, datetime(2026, 9, 25))

    assert store.record_sighting(_SIGNATURE, later)["seen_in_runs"] == 2
    assert store.record_sighting("TOOL/grep_file/alias", later)["status"] == "unchanged"  # alias, same evidence
    assert store.record_sighting(_SIGNATURE, later)["status"] == "unchanged"  # re-run of that window
    assert store.record_sighting(_SIGNATURE, later + timedelta(hours=6))["seen_in_runs"] == 3

    record = store.lookup_exact(_SIGNATURE)
    assert (record["seen_in_runs"], record["last_seen_at"], record["status"]) == (3, later + timedelta(hours=6), "open")
    page = driver.read("/pages/grep-read-limit.md").content
    assert page.count("seen_in_runs:") == 1 and page.count("last_seen_at:") == 1 and "## Root Cause\nToo big." in page
    assert store.update_page(signature=_SIGNATURE, status="fixed")["status"] == "updated"
    assert store.lookup_exact(_SIGNATURE)["seen_in_runs"] == 3


def test_record_sighting_only_stamps_pages_without_a_timestamp():
    from datetime import datetime, timezone

    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    _add_open_page(store)
    path = str(store.find_by_signature(_SIGNATURE))
    legacy = "\n".join(line for line in driver.read(path).content.split("\n") if not line.startswith(("seen_in_runs:", "last_seen_at:")))
    driver.write(path, legacy)
    assert store.lookup_exact(_SIGNATURE)["last_seen_at"] is None

    now = datetime(2026, 9, 25, 18, tzinfo=timezone.utc)
    assert store.record_sighting(_SIGNATURE, now) == {"status": "stamped", "page": "pages/grep-read-limit.md", "seen_in_runs": 1}
    assert store.record_sighting(_SIGNATURE, now)["status"] == "unchanged"
    runtime = TriageToolRuntime(GitHubApiGateway("example", "repo", "token"), store)
    assert runtime.record_sighting([_SIGNATURE, "TOOL/other/unknown"], now.replace(hour=23)) == 1


# --- run report → issue comment ---


def test_comment_on_issue_posts_to_the_issue_comments_endpoint(monkeypatch):
    posted = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"html_url": "https://github.com/example/repo/issues/7#issuecomment-1"}

    def post(url, **kwargs):
        posted.update(url=url, **kwargs)
        return Response()

    monkeypatch.setattr("src.tools.tool.httpx.post", post)
    runtime = _runtime(InMemoryFilesystemDriver(), is_dry_run=False)

    assert runtime.comment_on_issue(7, "# report") == "https://github.com/example/repo/issues/7#issuecomment-1"
    assert posted["url"] == "https://api.github.com/repos/example/repo/issues/7/comments"
    assert posted["json"] == {"body": "# report"}
    assert posted["headers"]["Authorization"] == "Bearer token"


# --- KnowledgeBaseStore.add_page on a page without an issue ---


def test_add_page_links_an_issue_to_an_existing_unlinked_page():
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    page = {
        "slug": "stream-truncation", "title": "Stream truncation", "signatures": [_SIGNATURE],
        "status": "open", "tags": "llm", "body": "## Root Cause\nGateway drops.", "summary": "truncation",
    }
    store.add_page(**page, issue_number=0, repo_url="", issue_url="")
    assert store.lookup_exact(_SIGNATURE)["issue_url"] is None

    issue = {"issue_number": 35, "repo_url": "https://github.com/org/issues", "issue_url": "https://github.com/org/issues/issues/35"}
    assert store.add_page(**page, **issue)["status"] == "linked"
    record = store.lookup_exact(_SIGNATURE)
    assert (record["issue_number"], record["issue_url"], record["issue_repository"]) == (35, issue["issue_url"], "org/issues")
    content = driver.read("/pages/stream-truncation.md").content
    assert content.count("issue_number:") == 1 and "## Root Cause\nGateway drops." in content

    assert store.add_page(**page, **issue)["status"] == "existing"  # already linked: no rewrite
    other = {**issue, "issue_number": 36, "issue_url": "https://github.com/org/issues/issues/36"}
    assert store.add_page(**page, **other)["status"] == "conflict"  # never relinks to a different issue


def test_index_follows_status_and_issue_link_changes():
    driver = InMemoryFilesystemDriver()
    store = KnowledgeBaseStore(driver)
    page = {"slug": "argv", "title": "argv", "signatures": [_SIGNATURE], "status": "open", "tags": "",
            "body": "b", "summary": "s"}
    store.add_page(**page, issue_number=0, repo_url="", issue_url="")
    store.add_page(**page, issue_number=35, repo_url="https://github.com/o/r", issue_url="https://github.com/o/r/issues/35")
    store.update_page(signature=_SIGNATURE, status="fixed")

    index = driver.read("/index.md").content
    assert "- **issue:** #35 · **status:** fixed" in index and "#0" not in index


def test_blocked_similar_issue_can_still_be_documented(monkeypatch):
    from src.tools.tool import _outbound

    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    runtime = TriageToolRuntime(GitHubApiGateway("example", "repo", "token"), store)
    monkeypatch.setattr(runtime, "create_issue", lambda *a, **k: json.dumps({
        "status": "blocked_similar", "candidate_issue_number": 7,
        "candidate_url": "https://github.com/example/repo/issues/7"}))
    create, add_page, _ = runtime.build_supervisor_tools({_SIGNATURE: "trace-1"}, [])
    create.invoke({"signatures": [_SIGNATURE], "title": "t", "body": "b"})

    result = json.loads(add_page.invoke({
        "slug": "s", "title": "t", "signatures": [_SIGNATURE], "issue_repository": "example/repo",
        "issue_number": 7, "status": "open", "tags": "", "body": "b", "summary": "s"}))
    assert result["status"] == "created"

    # Everything posted to GitHub: no secrets, no @-pings, bounded size.
    text = _outbound("cc @octocat and @org/team, mail a@b.com, key sk-proj-abcDEF123ghiJKL456mno " + "x" * 70_000)
    assert "@\u200boctocat" in text and "@\u200borg/team" in text and "a@b.com" in text
    assert "sk-proj" not in text and len(text) < 61_000
