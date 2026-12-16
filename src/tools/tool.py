"""Everything the triage uses to read and write GitHub issues and the knowledge base.

GitHubApiGateway is a small GitHub REST client for one repository: paced, cached
issue search, issue listing and creation. KnowledgeBaseStore keeps the KB as
Markdown pages plus an index in a Postgres-backed virtual filesystem, one namespace
per project. TriageToolRuntime sits on top: the deterministic KB and GitHub
lookups the workflow runs before any model, issue creation with duplicate
protection (hidden signature markers and similarity checks), KB page writes, and
the supervisor's write tools, which refuse signatures with unresolved evidence.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import PurePosixPath
import re
import threading
import time
from typing import Any, Literal, get_args
from urllib.parse import quote, urlparse

from andromeda.config.yaml_utils import yaml_load
from andromeda.tools import BaseTool, tool
from andromeda.tools.vfs_filesystem import FilesystemDriver, PostgresFilesystemDriver
import httpx
import psycopg

from src.data.metrics import ModelCallMetrics
from src.data.error_cost import render_error_cost, total_cost
from src.data.data_models import unresolved_required_evidence
from src.data.similarity import jaccard, signature_parts, signature_tokens
from src.data.severity import describe_severity
from src.data.tracing import canonical_signature, redact_sensitive_text

logger = logging.getLogger(__name__)

KnowledgeBaseStatus = Literal["open", "fixed", "wontfix", "duplicate"]


class ExternalToolError(RuntimeError):
    """Raised when an external tool cannot complete a requested operation."""


def signature_digest(signature: str) -> str:
    """Return a stable SHA-256 digest for an exact normalized signature."""

    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def signature_marker(signature: str) -> str:
    """Build the hidden marker used to make GitHub creation retry-safe."""

    return f"<!-- trace-signature-sha256:{signature_digest(signature)} -->"


def trace_footer(
    trace_ids,
    provider="unknown",
    source_instance_id="unknown",
    trace_url_template=None,
):
    # Several signatures often share one representative trace; list each trace once.
    ids = list(dict.fromkeys(
        trace_id.strip()
        for trace_id in trace_ids.splitlines()
        if trace_id.strip()
    ))
    if not ids:
        return ""
    label = f"{provider}/{source_instance_id}"
    references = [
        (
            f"- [{label}] {trace_url_template.format(trace_id=trace_id)}"
            if trace_url_template
            else f"- [{label}] {trace_id}"
        )
        for trace_id in ids
    ]
    return "Source trace(s):\n" + "\n".join(references)


# Labels on every issue the triage files. p0-p3 and `fix` copy ET-AI-GithubAgent's names,
# colors and descriptions exactly (github_issue_admin_tools.py) so both bots share one scheme.
ISSUE_LABELS: dict[str, tuple[str, str]] = {
    "p0": ("ff0000", "Blocker - fix immediately"),
    "p1": ("ff7f00", "High-impact - ASAP"),
    "p2": ("ffff00", "Medium - next sprint"),
    "p3": ("7fff00", "Low - when convenient"),
    "fix": ("d73a4a", "Defect handled through the normal development flow"),
    "auto-triage": ("c5def5", "Filed automatically by trace triage"),
    "area:model": ("1d76db", "Failure in a model call"),
    "area:tool": ("0052cc", "Failure in a tool call"),
    "area:orchestration": ("bfdadc", "Failure in agent or workflow orchestration"),
    "owner:andromeda": ("0e8a16", "The fix belongs in the Andromeda framework"),
    "regression": ("b60205", "A fixed failure occurred again after the issue was closed"),
    "triage-run-log": ("5319e7", "Heartbeat and attention log of scheduled trace triage runs"),
}
_PRIORITY_BY_SEVERITY = {"critical": "p0", "high": "p1", "medium": "p2", "low": "p3"}
_AREA_BY_OPERATION = {"GENERATION": "area:model", "TOOL": "area:tool"}


def issue_labels(project_key: str, signatures: list[str], severity: str | None) -> dict[str, tuple[str, str]]:
    """The labels for one new issue, by fixed rules: priority from the final severity (none
    when scoring is off), always `fix`/`auto-triage`/`project:<key>`, and the failing area
    from the first signature's span type."""

    names = [_PRIORITY_BY_SEVERITY[severity]] if severity in _PRIORITY_BY_SEVERITY else []
    names += ["fix", "auto-triage"]
    names.append(_AREA_BY_OPERATION.get(signature_parts(signatures[0])[0].upper(), "area:orchestration"))
    labels = {name: ISSUE_LABELS[name] for name in names}
    labels[f"project:{project_key}"] = ("ededed", f"Trace triage issues for the {project_key} project")
    return labels


def update_run_log(gateway: "GitHubApiGateway", project_key: str, status: str, attention: str | None) -> str:
    """Keep one pinned issue per project as the run heartbeat: its body is replaced with the
    latest run's status (no notifications), and a comment is added only when a human
    should look. Creates (or reopens) the issue on first use; returns its URL."""

    title = f"Trace triage run log: {project_key}"
    labels = {
        "triage-run-log": ISSUE_LABELS["triage-run-log"],
        f"project:{project_key}": ("ededed", f"Trace triage issues for the {project_key} project"),
    }
    gateway.ensure_labels(labels)
    issue = gateway.find_issue("triage-run-log", title)
    if issue is None:
        issue = gateway.create_issue(title, status, labels=list(labels))
    else:
        gateway.update_issue(issue["number"], body=status, state="open")
    if attention:
        # A deferral repeats every run until someone acts; report each one at most once a
        # month instead of on every run.
        since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        earlier = "\n".join(c.get("body") or "" for c in gateway.list_comments(issue["number"], since=since))
        header, _, items = attention.partition("\n\n")
        lines = items.splitlines()
        kept = [
            line for line in lines
            if not (line.startswith("- Deferred, needs review: `") and line.split("`")[1] in earlier)
        ]
        if kept or not lines:
            gateway.comment_on_issue(issue["number"], "\n\n".join([header, "\n".join(kept)]).strip())
    return issue.get("html_url") or f"https://github.com/{gateway.organization}/{gateway.repository}/issues/{issue['number']}"


_MENTION = re.compile(r"(?<![\w`])@(?=[A-Za-z0-9])")
# GitHub rejects issue and comment bodies over 65,536 characters.
_GITHUB_TEXT_LIMIT = 60_000


# ponytail: phrase match on the model's own conclusion; a structured "is_defect" field on
# the decision is the upgrade if issues slip through worded differently.
_NOT_A_DEFECT = re.compile(
    r"\bwon'?t ?fix\b"
    r"|\bworking as (?:intended|designed)\b"
    r"|\bno (?:code )?(?:change|action)s? (?:is |are )?(?:required|needed|warranted)\b"
    r"|\b(?:is|are) (?:\*\*)?expected (?:test |framework )?behaviou?r\b"
    r"|\[expected (?:test )?behaviou?r\]",
    re.IGNORECASE,
)


def _not_a_defect(title: str, body: str) -> str | None:
    """The phrase in an issue draft saying it is expected behavior, if any."""

    match = _NOT_A_DEFECT.search(f"{title}\n{body}")
    return match.group(0) if match else None


def _outbound(text: str, *, limit: int | None = _GITHUB_TEXT_LIMIT) -> str:
    """Text we post to GitHub: secrets redacted, @mentions defused, within GitHub's size limit."""

    text = _MENTION.sub("@\u200b", redact_sensitive_text(text))
    if limit is not None and len(text) > limit:
        text = text[:limit] + "\n\n_Truncated; the full run is in the JSON artifact._"
    return text


class GitHubApiGateway:
    """Minimal GitHub Issues REST adapter scoped to one repository."""

    # ponytail: one process-wide gate; shard by credential only if multi-token
    # throughput becomes a measured requirement.
    _SEARCH_LOCK = threading.Lock()
    _SEARCH_CACHE: dict[
        tuple[str, str, str, str], tuple[float, list[dict[str, Any]]]
    ] = {}
    _NEXT_SEARCH_AT = 0.0
    _SEARCH_CACHE_TTL_S = 300.0
    _ENSURED_LABELS: set[tuple[str, str, str]] = set()
    _AUTHENTICATED_SEARCH_INTERVAL_S = 2.1
    _ANONYMOUS_SEARCH_INTERVAL_S = 6.1
    _MAX_RATE_LIMIT_WAIT_S = 61.0

    def __init__(
        self,
        organization: str,
        repository: str,
        token: str | None,
        timeout_s: float = 30.0,
    ) -> None:
        """Initialize target repository, credentials, and request timeout."""

        if not organization or not repository:
            raise ValueError("organization and repository must not be empty")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self.organization = organization
        self.repository = repository
        self._token = token
        self._timeout_s = timeout_s
        self._base_url = (
            f"https://api.github.com/repos/{organization}/{repository}/issues"
        )

    def _headers(self, require_token: bool = False) -> dict[str, str]:
        if require_token and not self._token:
            raise ExternalToolError("GITHUB_TOKEN is required for live issue creation")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def search_issues(
        self,
        query: str,
        *,
        state: str = "all",
    ) -> list[dict[str, Any]]:
        """Return one bounded, relevance-sorted GitHub issue search page."""

        if not query.strip():
            raise ValueError("query must not be empty")
        if state not in {"open", "closed", "all"}:
            raise ValueError("state must be open, closed, or all")
        qualified = (
            f"repo:{self.organization}/{self.repository} is:issue {query.strip()}"
        )
        if state != "all":
            qualified += f" is:{state}"

        gateway_type = type(self)
        cache_key = (
            signature_digest(self._token or ""),
            self.organization,
            self.repository,
            qualified,
        )
        with gateway_type._SEARCH_LOCK:
            now = time.monotonic()
            cached = gateway_type._SEARCH_CACHE.get(cache_key)
            if cached is not None and now - cached[0] < self._SEARCH_CACHE_TTL_S:
                logger.debug("github_issue_search_shared_cache_hit")
                return [dict(issue) for issue in cached[1]]
            if cached is not None:
                del gateway_type._SEARCH_CACHE[cache_key]

            wait_s = max(0.0, gateway_type._NEXT_SEARCH_AT - now)
            if wait_s:
                time.sleep(wait_s)
            interval_s = (
                self._AUTHENTICATED_SEARCH_INTERVAL_S
                if self._token
                else self._ANONYMOUS_SEARCH_INTERVAL_S
            )
            gateway_type._NEXT_SEARCH_AT = time.monotonic() + interval_s
            issues = self._search_issues_uncached(qualified)
            gateway_type._SEARCH_CACHE[cache_key] = (
                time.monotonic(),
                [dict(issue) for issue in issues],
            )
            return issues

    def invalidate_search_cache(self) -> None:
        """Drop shared cached searches for this credential and repository."""

        gateway_type = type(self)
        prefix = (
            signature_digest(self._token or ""),
            self.organization,
            self.repository,
        )
        with gateway_type._SEARCH_LOCK:
            gateway_type._SEARCH_CACHE = {
                key: value
                for key, value in gateway_type._SEARCH_CACHE.items()
                if key[:3] != prefix
            }

    def _search_issues_uncached(self, qualified: str) -> list[dict[str, Any]]:
        """Execute one paced GitHub Search request with bounded retries."""

        response = None
        for attempt in range(3):
            try:
                response = httpx.get(
                    "https://api.github.com/search/issues",
                    headers=self._headers(),
                    params={"q": qualified, "per_page": 100},
                    timeout=self._timeout_s,
                )
            except httpx.TransportError as error:
                if attempt == 2:
                    raise ExternalToolError(
                        "GitHub issue search failed for "
                        f"{self.organization}/{self.repository}: {error}"
                    ) from error
                wait_s = 0.25 * (2**attempt)
            else:
                limited = response.status_code == 429 or (
                    response.status_code == 403
                    and (
                        response.headers.get("retry-after") is not None
                        or response.headers.get("x-ratelimit-remaining") == "0"
                    )
                )
                retryable = limited or response.status_code >= 500
                if response.status_code < 400:
                    break
                if not retryable or attempt == 2:
                    raise ExternalToolError(
                        "GitHub issue search failed for "
                        f"{self.organization}/{self.repository}: "
                        f"HTTP {response.status_code}"
                    )
                retry_after = response.headers.get("retry-after")
                if retry_after:
                    try:
                        wait_s = max(0.0, float(retry_after))
                    except ValueError:
                        wait_s = 0.25 * (2**attempt)
                elif response.headers.get("x-ratelimit-remaining") == "0":
                    try:
                        wait_s = max(
                            1.0,
                            float(response.headers["x-ratelimit-reset"])
                            - time.time()
                            + 1.0,
                        )
                    except (KeyError, ValueError):
                        wait_s = 0.25 * (2**attempt)
                else:
                    wait_s = 0.25 * (2**attempt)
                if limited and wait_s > self._MAX_RATE_LIMIT_WAIT_S:
                    raise ExternalToolError(
                        "GitHub issue search is rate limited for more than one minute; "
                        "retry on the next run"
                    )
            logger.warning(
                "github_issue_search_retry",
                extra={
                    "attempt": attempt + 1,
                    "wait_s": wait_s,
                    "status_code": (
                        response.status_code if response is not None else None
                    ),
                },
            )
            time.sleep(wait_s)
        if response is None:
            raise AssertionError("unreachable")

        try:
            payload = response.json()
        except ValueError as error:
            raise ExternalToolError(
                "GitHub issue search returned invalid JSON"
            ) from error
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ExternalToolError("GitHub issue search returned an invalid payload")
        if payload.get("incomplete_results"):
            raise ExternalToolError("GitHub issue search returned incomplete results")
        try:
            total_count = int(payload.get("total_count", len(items)))
        except (TypeError, ValueError) as error:
            raise ExternalToolError(
                "GitHub issue search returned an invalid result count"
            ) from error
        if total_count > len(items):
            raise ExternalToolError(
                "GitHub issue search was too broad; use a narrower signature query"
            )
        try:
            return [
                {
                    "number": item["number"],
                    "title": item["title"],
                    "state": item["state"],
                    "description": item.get("body") or "",
                    "url": item.get("html_url"),
                }
                for item in items
                if "pull_request" not in item
            ]
        except (KeyError, TypeError) as error:
            raise ExternalToolError(
                "GitHub issue search returned malformed issue data"
            ) from error

    def list_issues(self) -> list[dict[str, Any]]:
        """List the bounded issue-write catalog without search-index lag."""

        issues: list[dict[str, Any]] = []
        for page in range(1, 11):
            try:
                response = httpx.get(
                    self._base_url,
                    headers=self._headers(),
                    params={"state": "all", "per_page": 100, "page": page},
                    timeout=self._timeout_s,
                )
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError) as error:
                raise ExternalToolError(
                    "GitHub issue catalog failed for "
                    f"{self.organization}/{self.repository}: {error}"
                ) from error
            if not isinstance(payload, list):
                raise ExternalToolError("GitHub issue catalog returned invalid JSON")
            try:
                issues.extend(
                    {
                        "number": item["number"],
                        "title": item["title"],
                        "state": item["state"],
                        "description": item.get("body") or "",
                        "url": item.get("html_url"),
                    }
                    for item in payload
                    if "pull_request" not in item
                )
            except (KeyError, TypeError) as error:
                raise ExternalToolError(
                    "GitHub issue catalog returned malformed issue data"
                ) from error
            if len(payload) < 100:
                return issues
        # ponytail: duplicate checks see the newest 1,000 issues only; filter by label if the repo outgrows it.
        logger.warning("github_issue_catalog_truncated", extra={"repository": f"{self.organization}/{self.repository}"})
        return issues

    def ensure_labels(self, labels: dict[str, tuple[str, str]]) -> None:
        """Create missing repository labels with a fixed color and description (as
        ET-AI-GithubAgent does), checking each label once per process."""

        for name, (color, description) in labels.items():
            key = (self.organization, self.repository, name)
            if key in GitHubApiGateway._ENSURED_LABELS:
                continue
            try:
                response = httpx.post(
                    f"https://api.github.com/repos/{self.organization}/{self.repository}/labels",
                    headers=self._headers(require_token=True),
                    json={"name": name, "color": color, "description": description},
                    timeout=self._timeout_s,
                )
                # 422 means the label already exists; keep whatever a human set on it.
                if response.status_code != 422:
                    response.raise_for_status()
            except httpx.HTTPError as exc:
                raise ExternalToolError(f"GitHub label setup failed for {name!r}: {exc}") from exc
            GitHubApiGateway._ENSURED_LABELS.add(key)

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> dict[str, Any]:
        """Create one issue on the configured repository."""

        try:
            response = httpx.post(
                self._base_url,
                headers=self._headers(require_token=True),
                # No truncation here: hidden signature markers sit at the end of the body.
                json={"title": _outbound(title), "body": _outbound(body, limit=None), **({"labels": labels} if labels else {})},
                timeout=self._timeout_s,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ExternalToolError(
                f"GitHub issue creation failed for "
                f"{self.organization}/{self.repository}: {exc}"
            ) from exc
        payload = response.json()
        if "number" not in payload:
            raise ExternalToolError("GitHub issue creation response has no issue number")
        return payload

    def comment_on_issue(self, number: int, body: str) -> dict[str, Any]:
        """Add one comment to an existing issue on the configured repository."""

        try:
            response = httpx.post(
                f"{self._base_url}/{int(number)}/comments",
                headers=self._headers(require_token=True),
                json={"body": _outbound(body)},
                timeout=self._timeout_s,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ExternalToolError(
                f"GitHub comment failed for {self.organization}/{self.repository}#{number}: {exc}"
            ) from exc
        return response.json()


    def _issues_request(self, method: str, path: str = "", *, params: dict | None = None, allow: tuple[int, ...] = (), **body: Any) -> Any:
        """One authenticated call under /repos/{org}/{repo}/issues; statuses in `allow` return None."""

        try:
            response = httpx.request(
                method, f"{self._base_url}{path}", headers=self._headers(require_token=True),
                params=params, json=body or None, timeout=self._timeout_s,
            )
            if response.status_code in allow:
                return None
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ExternalToolError(f"GitHub {method} issues{path} failed for {self.organization}/{self.repository}: {exc}") from exc
        return response.json() if response.content else None

    def get_issue(self, number: int) -> dict[str, Any]:
        return self._issues_request("GET", f"/{int(number)}")

    def update_issue(self, number: int, **fields: Any) -> dict[str, Any]:
        """PATCH an issue, e.g. body= or state="open"."""

        if "body" in fields:
            fields["body"] = _outbound(fields["body"])
        return self._issues_request("PATCH", f"/{int(number)}", **fields)

    def list_comments(self, number: int, *, since: str | None = None) -> list[dict[str, Any]]:
        return self._issues_request("GET", f"/{int(number)}/comments", params={"per_page": 100, **({"since": since} if since else {})}) or []

    def add_labels(self, number: int, labels: list[str]) -> None:
        self._issues_request("POST", f"/{int(number)}/labels", labels=list(labels))

    def remove_label(self, number: int, name: str) -> None:
        self._issues_request("DELETE", f"/{int(number)}/labels/{quote(name, safe='')}", allow=(404,))

    def find_issue(self, label: str, title: str) -> dict[str, Any] | None:
        """The issue with this exact title among those carrying `label` (open or closed)."""

        issues = self._issues_request("GET", params={"labels": label, "state": "all", "per_page": 100}) or []
        return next((issue for issue in issues if issue.get("title") == title), None)


# How long a KB write waits for another process's write before failing the episode.
_KB_LOCK_ACQUIRE_TIMEOUT_S = 30.0


class _NamespaceAdvisoryLock:
    """Cross-process lock over one KB namespace, using a Postgres session advisory lock.

    A KB write reads the index and pages, changes them and writes them back, so two
    runs (separate AgentCore jobs or processes) writing at once would drop each
    other's changes. Every write holds this lock. Only the Postgres driver supports
    it; the in-memory test driver is single-process and relies on
    TriageToolRuntime's thread lock.
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        namespace_key: str,
    ) -> None:
        self._connection_factory = connection_factory
        # pg_advisory_lock takes a signed 64-bit key; derive a stable one from
        # the namespace so every process collides on the same lock for one KB.
        digest = hashlib.blake2b(namespace_key.encode("utf-8"), digest_size=8).digest()
        self._key = int.from_bytes(digest, "big", signed=True)

    @classmethod
    def for_driver(cls, driver: FilesystemDriver) -> "_NamespaceAdvisoryLock | None":
        """Return a lock for a PostgreSQL-backed driver, else None (no database)."""

        if isinstance(driver, PostgresFilesystemDriver):
            return cls(driver.connection_factory, driver.namespace_key)
        return None

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Hold the namespace lock for the block; closing the connection releases it."""

        connection = self._connection_factory()
        try:
            connection.execute(
                f"SET LOCAL statement_timeout = {int(_KB_LOCK_ACQUIRE_TIMEOUT_S * 1000)}"
            )
            try:
                connection.execute("SELECT pg_advisory_lock(%s)", (self._key,))
            except psycopg.errors.QueryCanceled as error:
                raise ExternalToolError(
                    "timed out acquiring the KB namespace lock; retry the episode"
                ) from error
            connection.commit()
            yield
        finally:
            connection.close()


def _parse_timestamp(value: Any) -> datetime | None:
    """Frontmatter timestamp → aware datetime, or None when missing or unreadable."""

    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class KnowledgeBaseStore:
    """Idempotent Markdown KB writer over a VFS filesystem driver, with catalog repair on retries."""

    _VALID_STATUSES = set(get_args(KnowledgeBaseStatus))
    _PAGES_DIR = "/pages"
    _INDEX_PATH = "/index.md"

    def __init__(self, driver: FilesystemDriver) -> None:
        """Bind the store to a VFS driver: pages under /pages, the index at /index.md."""

        self._driver = driver
        self._namespace_advisory = _NamespaceAdvisoryLock.for_driver(driver)

    def _namespace_lock(self):
        """Cross-process lock over this KB namespace (no-op off PostgreSQL)."""

        if self._namespace_advisory is None:
            return nullcontext()
        return self._namespace_advisory.hold()

    def page_paths(self) -> list[PurePosixPath]:
        """Return sorted virtual paths of all Markdown pages (empty when none exist)."""

        # ls() raises on a real error; exists() would report False and hide an outage.
        try:
            entries = self._driver.ls(self._PAGES_DIR)
        except FileNotFoundError:
            return []
        return sorted(
            PurePosixPath(entry.path)
            for entry in entries
            if entry.node_type == "file" and entry.path.endswith(".md")
        )

    @staticmethod
    def _safe_slug(slug: str) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")
        if not normalized:
            raise ValueError("slug must contain at least one letter or number")
        return normalized[:80]

    def find_by_signature(
        self,
        signature: str,
        *,
        records: list[dict[str, Any]] | None = None,
    ) -> PurePosixPath | None:
        """Find an existing page by canonical signature or alias."""

        record = self.lookup_exact(signature, records=records)
        return PurePosixPath("/") / record["page"] if record else None

    def find_by_issue_url(
        self,
        issue_url: str,
        *,
        records: list[dict[str, Any]] | None = None,
    ) -> list[PurePosixPath]:
        """Return every page linked to one repo-qualified issue URL."""

        normalized = issue_url.rstrip("/")
        if not normalized:
            return []
        return [
            PurePosixPath("/") / record["page"]
            for record in (self.page_records() if records is None else records)
            if str(record.get("issue_url") or "").rstrip("/") == normalized
        ]

    def _write(self, path: PurePosixPath | str, content: str) -> None:
        """Write one page or the index file (versioned, single-transaction atomic)."""

        self._driver.write(str(path), content)

    @staticmethod
    def _signature_fields(frontmatter: dict[str, Any]) -> tuple[str, list[str]]:
        canonical = str(frontmatter.get("signature") or "")
        raw_aliases = frontmatter.get("signature_aliases")
        aliases = (
            [str(value) for value in raw_aliases if isinstance(value, str) and value]
            if isinstance(raw_aliases, list)
            else []
        )
        aliases = [value for value in dict.fromkeys(aliases) if value != canonical]
        return canonical, aliases

    @staticmethod
    def _repository_from_url(repo_url: str, issue_url: str) -> str | None:
        parsed = urlparse(repo_url or issue_url)
        parts = [part for part in parsed.path.split("/") if part]
        if parsed.netloc.lower() != "github.com" or len(parts) < 2:
            return None
        return "/".join(parts[:2])

    def _page_record(self, page_path: PurePosixPath) -> dict[str, Any]:
        content = self._driver.read(str(page_path)).content
        frontmatter: dict[str, Any] = {}
        body = content
        if content.startswith("---\n"):
            parts = content.split("---\n", 2)
            if len(parts) == 3:
                body = parts[2].strip()
                parsed = yaml_load(parts[1])
                if isinstance(parsed, dict):
                    frontmatter = parsed
        issue_number = frontmatter.get("issue_number")
        try:
            issue_number = int(issue_number) if issue_number is not None else None
        except (TypeError, ValueError):
            issue_number = None
        signature, signature_aliases = self._signature_fields(frontmatter)
        repo_url = str(frontmatter.get("repo_url") or "")
        issue_url = str(frontmatter.get("issue_url") or "")
        try:
            seen_in_runs = max(int(frontmatter.get("seen_in_runs") or 1), 1)
        except (TypeError, ValueError):
            seen_in_runs = 1
        return {
            "page": f"pages/{page_path.name}",
            "signature": signature,
            "signature_aliases": signature_aliases,
            "signatures": list(dict.fromkeys(
                form
                for value in [signature, *signature_aliases] if value
                for form in (value, canonical_signature(value))
            )),
            "signature_hash": str(frontmatter.get("signature_hash") or ""),
            "title": frontmatter.get("title"),
            "status": frontmatter.get("status"),
            "issue_number": issue_number,
            "issue_repository": self._repository_from_url(repo_url, issue_url),
            "repo_url": repo_url or None,
            "issue_url": issue_url or None,
            "seen_in_runs": seen_in_runs,
            "last_seen_at": _parse_timestamp(frontmatter.get("last_seen_at")),
            "summary": re.sub(r"\s+", " ", body).strip()[:500] or None,
            "documented_evidence": body[:2_000] or None,
        }

    def page_records(self) -> list[dict[str, Any]]:
        # ponytail: one connection per page read; pool if the KB passes ~1k pages.
        return [self._page_record(page_path) for page_path in self.page_paths()]

    def lookup_exact(
        self,
        signature: str,
        *,
        records: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        records = self.page_records() if records is None else records
        digest = signature_digest(signature)
        return next(
            (
                record
                for record in records
                if signature in record["signatures"]
                or record["signature_hash"] == digest
            ),
            None,
        )

    def find_candidates(
        self,
        signature: str,
        *,
        limit: int = 5,
        records: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("limit must be positive")
        query_type, query_operation, _ = signature_parts(signature)
        query_tokens = signature_tokens(signature)
        ranked = []
        for record in self.page_records() if records is None else records:
            best: tuple[int, float, str, str] | None = None
            for stored_signature in record["signatures"]:
                if not stored_signature or stored_signature == signature:
                    continue
                stored_type, stored_operation, _ = signature_parts(stored_signature)
                if stored_type == query_type and stored_operation == query_operation:
                    tier = "same_operation"
                    tier_rank = 0
                elif stored_type == query_type:
                    tier = "same_type"
                    tier_rank = 1
                else:
                    tier = "broader"
                    tier_rank = 2
                score = jaccard(query_tokens, signature_tokens(stored_signature))
                candidate = (tier_rank, -score, stored_signature, tier)
                if best is None or candidate < best:
                    best = candidate
            if best is None:
                continue
            tier_rank, negative_score, _, tier = best
            score = -negative_score
            ranked.append(
                (
                    tier_rank,
                    -score,
                    record["page"],
                    {
                        key: value
                        for key, value in record.items()
                        if key not in {
                            "documented_evidence",
                            "signature_hash",
                            "signatures",
                            "repo_url",
                        }
                    }
                    | {
                        "similarity_score": round(score, 4),
                        "candidate_tier": tier,
                    },
                )
            )
        ranked.sort(key=lambda item: item[:3])
        return [item[3] for item in ranked[:limit]]

    def _ensure_index_entry(
        self,
        *,
        page_path: PurePosixPath,
        title: str,
        signature: str,
        issue_number: int,
        status: str,
        summary: str,
    ) -> None:
        relative_page = f"pages/{page_path.name}"
        # read() raises on a real error; an exists() probe would wipe the index on a blip.
        try:
            index_content = self._driver.read(self._INDEX_PATH).content
        except FileNotFoundError:
            index_content = "# Error Knowledge Base\n"
        if relative_page not in index_content:
            index_block = (
                f"\n\n### {title}\n"
                f"- **page:** {relative_page}\n"
                f"- **signature:** `{signature}`\n"
                f"- **issue:** #{issue_number} · **status:** {status}\n"
                f"- **summary:** {summary}\n"
            )
            self._write(self._INDEX_PATH, index_content + redact_sensitive_text(index_block))

    def _merge_signature_aliases(
        self,
        page_path: PurePosixPath,
        signatures: list[str],
    ) -> bool:
        """Add missing signatures as aliases without rewriting page prose."""

        content = self._driver.read(str(page_path)).content
        if not content.startswith("---\n"):
            raise ExternalToolError(f"KB page has no frontmatter: {page_path}")
        parts = content.split("---\n", 2)
        if len(parts) != 3:
            raise ExternalToolError(f"KB page has invalid frontmatter: {page_path}")
        parsed = yaml_load(parts[1])
        if not isinstance(parsed, dict):
            raise ExternalToolError(f"KB page has invalid frontmatter: {page_path}")
        canonical, aliases = self._signature_fields(parsed)
        if not canonical:
            raise ExternalToolError(f"KB page has no canonical signature: {page_path}")
        merged = [
            value
            for value in dict.fromkeys([*aliases, *signatures])
            if value and value != canonical
        ]
        if merged == aliases:
            return False

        lines = parts[1].splitlines()
        replacement = f"signature_aliases: {json.dumps(merged, ensure_ascii=False)}"
        for position, line in enumerate(lines):
            if line.startswith("signature_aliases:"):
                lines[position] = replacement
                break
        else:
            insert_at = next(
                (
                    position + 1
                    for position, line in enumerate(lines)
                    if line.startswith("signature_hash:")
                ),
                len(lines),
            )
            lines.insert(insert_at, replacement)
        self._write(
            page_path,
            "---\n" + "\n".join(lines) + "\n---\n" + parts[2],
        )
        return True

    def _link_issue(self, page_path: PurePosixPath, issue_number: int, repo_url: str, issue_url: str) -> None:
        """Set the issue fields in one page's frontmatter, leaving the body untouched."""

        fields = {
            "issue_number": str(issue_number),
            "repo_url": json.dumps(repo_url, ensure_ascii=False),
            "issue_url": json.dumps(issue_url, ensure_ascii=False),
        }
        lines = self._driver.read(str(page_path)).content.split("\n")
        end = lines.index("---", 1) if lines[0] == "---" and "---" in lines[1:] else 0
        head = [line for line in lines[1:end] if line.split(":", 1)[0] not in fields]
        lines[1:end] = [*head, *(f"{key}: {value}" for key, value in fields.items())]
        self._write(page_path, "\n".join(lines))
        self._sync_index(page_path, issue_number=issue_number)

    def _sync_index(self, page_path: PurePosixPath, *, issue_number: int | None = None, status: str | None = None) -> None:
        """Keep the page's index line (the KB agent reads it) in step with its frontmatter."""

        try:
            index = self._driver.read(self._INDEX_PATH).content
        except FileNotFoundError:
            return
        blocks = index.split("\n### ")
        for position, block in enumerate(blocks):
            if f"- **page:** pages/{page_path.name}\n" not in block:
                continue
            if issue_number is not None:
                block = re.sub(r"(- \*\*issue:\*\* #)\S+", rf"\g<1>{issue_number}", block)
            if status is not None:
                block = re.sub(r"(\*\*status:\*\* )\S+", rf"\g<1>{status}", block)
            blocks[position] = block
        updated = "\n### ".join(blocks)
        if updated != index:
            self._write(self._INDEX_PATH, updated)

    def add_page(
        self,
        *,
        slug: str,
        title: str,
        signatures: list[str],
        issue_number: int,
        status: str,
        tags: str,
        body: str,
        summary: str,
        repo_url: str,
        issue_url: str = "",
    ) -> dict[str, Any]:
        """Create one canonical page for related signatures, or add them to an existing
        page as aliases. Runs entirely under the namespace lock."""

        with self._namespace_lock():
            return self._add_page(
                slug=slug,
                title=title,
                signatures=signatures,
                issue_number=issue_number,
                status=status,
                tags=tags,
                body=body,
                summary=summary,
                repo_url=repo_url,
                issue_url=issue_url,
            )

    def _add_page(
        self,
        *,
        slug: str,
        title: str,
        signatures: list[str],
        issue_number: int,
        status: str,
        tags: str,
        body: str,
        summary: str,
        repo_url: str,
        issue_url: str = "",
    ) -> dict[str, Any]:
        if status not in self._VALID_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(self._VALID_STATUSES)}"
            )
        if issue_number < 0:
            raise ValueError("issue_number must be non-negative")
        signatures = [value.strip() for value in signatures if value.strip()]
        if not signatures or len(signatures) != len(set(signatures)):
            raise ValueError("signatures must be unique and non-empty")

        records = self.page_records()
        matching_paths = {
            path
            for signature in signatures
            if (path := self.find_by_signature(signature, records=records)) is not None
        }
        if issue_number > 0 and issue_url:
            matching_paths.update(self.find_by_issue_url(issue_url, records=records))
        if len(matching_paths) > 1:
            return {
                "status": "conflict",
                "pages": [
                    f"pages/{path.name}" for path in sorted(matching_paths)
                ],
                "issue_number": issue_number,
            }
        if matching_paths:
            existing_path = next(iter(matching_paths))
            existing_record = self._page_record(existing_path)
            existing_issue_url = str(existing_record.get("issue_url") or "").rstrip("/")
            if (
                issue_url
                and existing_issue_url
                and existing_issue_url != issue_url.rstrip("/")
            ):
                return {
                    "status": "conflict",
                    "pages": [f"pages/{existing_path.name}"],
                    "issue_number": issue_number,
                }
            merged = self._merge_signature_aliases(existing_path, signatures)
            # A page saved before its issue existed (issue_number 0) gets the issue now,
            # otherwise every run re-attempts filing for an already documented failure.
            linked = bool(issue_number > 0 and issue_url and not existing_issue_url)
            if linked:
                self._link_issue(existing_path, issue_number, repo_url, issue_url)
            self._ensure_index_entry(
                page_path=existing_path,
                title=title,
                signature=existing_record["signature"],
                issue_number=issue_number,
                status=status,
                summary=summary,
            )
            return {
                "status": "linked" if linked else "merged" if merged else "existing",
                "page": f"pages/{existing_path.name}",
                "issue_number": issue_number,
            }

        signature = signatures[0]
        safe_slug = self._safe_slug(slug)
        page_path = PurePosixPath(self._PAGES_DIR) / f"{safe_slug}.md"
        if self._driver.exists(str(page_path)):
            page_path = PurePosixPath(self._PAGES_DIR) / (
                f"{safe_slug}-{signature_digest(signature)[:8]}.md"
            )

        tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()]
        page_content = (
            "---\n"
            f"slug: {page_path.stem}\n"
            f"title: {json.dumps(title, ensure_ascii=False)}\n"
            f"signature: {json.dumps(signature, ensure_ascii=False)}\n"
            f"signature_hash: {signature_digest(signature)}\n"
            f"signature_aliases: {json.dumps(signatures[1:], ensure_ascii=False)}\n"
            f"issue_number: {issue_number}\n"
            f"repo_url: {json.dumps(repo_url, ensure_ascii=False)}\n"
            f"issue_url: {json.dumps(issue_url, ensure_ascii=False)}\n"
            f"status: {status}\n"
            f"tags: {json.dumps(tag_list, ensure_ascii=False)}\n"
            "seen_in_runs: 1\n"
            f"last_seen_at: {json.dumps(datetime.now(timezone.utc).isoformat())}\n"
            "---\n\n"
            f"{body.rstrip()}\n"
        )
        try:
            self._driver.write(str(page_path), redact_sensitive_text(page_content), overwrite=False)
        except FileExistsError as exc:
            raise ExternalToolError(
                f"KB page collision at {page_path}; retry the episode"
            ) from exc

        self._ensure_index_entry(
            page_path=page_path,
            title=title,
            signature=signature,
            issue_number=issue_number,
            status=status,
            summary=summary,
        )
        return {
            "status": "created",
            "page": f"pages/{page_path.name}",
            "issue_number": issue_number,
        }

    def update_page(self, *, signature: str, status: str) -> dict[str, Any]:
        """Set the status of one signature's existing page, under the namespace lock."""

        with self._namespace_lock():
            return self._update_page(signature=signature, status=status)

    def _update_page(self, *, signature: str, status: str) -> dict[str, Any]:
        if status not in self._VALID_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(self._VALID_STATUSES)}"
            )
        if not signature:
            raise ValueError("signature must not be empty")

        page_path = self.find_by_signature(signature)
        if page_path is None:
            return {"status": "not_found"}

        lines = self._driver.read(str(page_path)).content.splitlines()
        for position, line in enumerate(lines):
            if line.startswith("status:"):
                lines[position] = f"status: {status}"
                break
        self._write(page_path, "\n".join(lines) + "\n")
        self._sync_index(page_path, status=status)
        return {
            "status": "updated",
            "page": f"pages/{page_path.name}",
            "new_status": status,
        }


    def record_sighting(self, signature: str, seen_at: datetime) -> dict[str, Any]:
        """Count one more run that found NEW occurrences of this signature.

        `seen_at` is the newest occurrence the run saw. It only counts when it is
        later than the page's `last_seen_at`, so re-running the same window, an
        overlapping window, or several aliases of one page never count twice.
        A page without a timestamp (written before this field existed) is only
        stamped, not counted.
        """

        if not signature:
            raise ValueError("signature must not be empty")
        if seen_at.tzinfo is None:
            raise ValueError("seen_at must include a timezone")
        with self._namespace_lock():
            page_path = self.find_by_signature(signature)
            if page_path is None:
                return {"status": "not_found"}
            record = self._page_record(page_path)
            last = record["last_seen_at"]
            if last is not None and seen_at <= last:
                return {"status": "unchanged", "page": record["page"], "seen_in_runs": record["seen_in_runs"]}
            seen = record["seen_in_runs"] + (1 if last is not None else 0)
            lines = self._driver.read(str(page_path)).content.split("\n")
            end = lines.index("---", 1) if lines[0] == "---" and "---" in lines[1:] else 0
            head = [line for line in lines[1:end] if not line.startswith(("seen_in_runs:", "last_seen_run:", "last_seen_at:"))]
            lines[1:end] = [*head, f"seen_in_runs: {seen}", f"last_seen_at: {json.dumps(seen_at.isoformat(), ensure_ascii=False)}"]
            self._write(page_path, "\n".join(lines))
            return {"status": "updated" if last is not None else "stamped", "page": record["page"], "seen_in_runs": seen}


class TriageToolRuntime:
    """Shared, thread-safe implementation behind all four workflow lanes."""

    # ponytail: issue creation is rare; one process-wide lock is enough until
    # multiple scheduler hosts require a database-backed advisory lock.
    _ISSUE_WRITE_LOCK = threading.Lock()

    def __init__(
        self,
        github: GitHubApiGateway,
        knowledge_base: KnowledgeBaseStore,
        *,
        issue_github: GitHubApiGateway | None = None,
        is_dry_run: bool = False,
        source_provider: str = "unknown",
        source_instance_id: str = "unknown",
        trace_url_template: str | None = None,
        model_concurrency: int = 4,
        project_key: str | None = None,
    ) -> None:
        """Inject external adapters and live/dry-run behavior once per run."""

        self._github = github
        self._issue_github = issue_github or github
        self._knowledge_base = knowledge_base
        self.organization = github.organization
        self.repository = github.repository
        self.issue_organization = self._issue_github.organization
        self.issue_repository = self._issue_github.repository
        self.project_key = project_key or self.repository
        self.is_dry_run = is_dry_run
        self.source_provider = source_provider
        self.source_instance_id = source_instance_id
        self.trace_url_template = trace_url_template
        if model_concurrency < 1:
            raise ValueError("model_concurrency must be positive")
        self.model_metrics = ModelCallMetrics()
        self._model_gate = threading.BoundedSemaphore(model_concurrency)
        self._kb_lock = threading.Lock()
        # Issues filed by any lane in this run, with the traces they came from.
        self._issues_this_run: list[dict[str, Any]] = []
        # Signature -> rendered root-cause chain (attribution.render_root_cause), set by
        # main for this run; create_issue appends it so the chain never depends on the model.
        self.root_causes: dict[str, str] = {}
        # Signature -> error_cost.error_cost() for this run, and the window it covers;
        # create_issue sums the costs of the signatures it files.
        self.error_costs: dict[str, dict[str, Any]] = {}
        self.cost_window: str | None = None
        # Signature -> ownership.render_upstream() for Andromeda-owned failures; create_issue
        # appends it and labels the issue owner:andromeda.
        self.upstream: dict[str, str] = {}

    @contextmanager
    def model_slot(self, role: str = "unknown") -> Iterator[float]:
        """Bound top-level model work to the configured server capacity."""

        waiting_started = time.perf_counter()
        self._model_gate.acquire()
        wait_s = max(0.0, time.perf_counter() - waiting_started)
        started = time.perf_counter()
        failed = False
        try:
            yield wait_s
        except Exception:
            failed = True
            raise
        finally:
            self.model_metrics.record(
                role,
                time.perf_counter() - started,
                failed=failed,
            )
            self._model_gate.release()

    def _knowledge_base_records(self) -> list[dict[str, Any]]:
        # ponytail: re-read per episode (other runtimes share the namespace); TTL-cache if slow.
        return self._knowledge_base.page_records()

    @staticmethod
    def _validate_target(
        github: GitHubApiGateway,
        organization: str,
        repository: str,
    ) -> None:
        if organization != github.organization or repository != github.repository:
            raise ValueError(
                "Tools are restricted to "
                f"{github.organization}/{github.repository}; received "
                f"{organization}/{repository}"
            )

    @staticmethod
    def _keyword_query(signature: str) -> str | None:
        _, operation, message = signature_parts(signature)
        operation_tokens = sorted(signature_tokens(operation))
        message_tokens = sorted(
            signature_tokens(message) - set(operation_tokens),
            key=lambda token: (-len(token), token),
        )
        selected = list(dict.fromkeys(operation_tokens + message_tokens[:3]))
        if not selected:
            selected = sorted(signature_tokens(signature))[:4]
        if not selected:
            return None
        return "in:title,body " + " ".join(f'"{token}"' for token in selected[:6])

    def prepare_knowledge_base(
        self,
        signatures: list[str],
        *,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Resolve exact KB hits and return bounded metadata for misses."""

        with self._kb_lock:
            records = self._knowledge_base_records()
            results = []
            for signature in signatures:
                exact = self._knowledge_base.lookup_exact(
                    signature,
                    records=records,
                )
                if exact is not None:
                    results.append(
                        {
                            "signature": signature,
                            "lookup_status": "success",
                            "match_kind": "exact",
                            "page": exact["page"],
                            "issue_number": exact["issue_number"],
                            "issue_repository": exact["issue_repository"],
                            "issue_url": exact["issue_url"],
                            "status": exact["status"],
                            "seen_in_runs": exact["seen_in_runs"],
                            "documented_evidence": exact["documented_evidence"],
                            "candidates": [],
                        }
                    )
                    continue
                if not records:
                    results.append(
                        {
                            "signature": signature,
                            "lookup_status": "success",
                            "match_kind": "none",
                            "candidates": [],
                        }
                    )
                    continue
                results.append(
                    {
                        "signature": signature,
                        "lookup_status": "success",
                        "match_kind": "unknown",
                        "candidates": self._knowledge_base.find_candidates(
                            signature,
                            limit=limit,
                            records=records,
                        ),
                    }
                )
        return {
            "lookup_status": "success",
            "page_count": len(records),
            "results": results,
        }

    def prepare_github(
        self,
        organization: str,
        repository: str,
        signatures: list[str],
        *,
        limit: int = 3,
    ) -> dict[str, Any]:
        """Return a deduplicated, episode-bounded issue candidate catalog."""

        if not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        self._validate_target(self._github, organization, repository)
        ranked_by_signature: dict[str, list[dict[str, Any]]] = {}
        for signature in signatures:
            marker = signature_marker(signature)
            query_tokens = signature_tokens(signature)
            marker_query = f'in:body "{signature_digest(signature)}"'
            marker_issues = [
                issue
                for issue in self._github.search_issues(marker_query, state="all")
                if marker in (issue.get("description") or "")
            ]
            if marker_issues:
                issues = marker_issues
            elif keyword_query := self._keyword_query(signature):
                issues = self._github.search_issues(keyword_query, state="all")
            else:
                issues = []
            ranked = []
            for issue in issues:
                description = issue.get("description") or ""
                marker_match = marker in description
                score = (
                    1.0
                    if marker_match
                    else jaccard(
                        query_tokens,
                        signature_tokens(
                            f"{issue.get('title') or ''} {description}"
                        ),
                    )
                )
                if not marker_match and score <= 0:
                    continue
                ranked.append(
                    (
                        int(not marker_match),
                        -score,
                        issue["number"],
                        {
                            "issue_number": issue["number"],
                            "state": issue["state"],
                            "title": issue["title"],
                            "url": issue.get("url"),
                            "similarity_score": round(score, 4),
                            "match_kind": (
                                "signature_marker"
                                if marker_match
                                else "semantic_candidate"
                            ),
                            "evidence_excerpt": description[:800] or None,
                        },
                    )
                )
            ranked.sort(key=lambda item: item[:3])
            ranked_by_signature[signature] = [
                item[3] for item in ranked[:limit]
            ]

        catalog: dict[int, dict[str, Any]] = {}
        selected = {signature: [] for signature in signatures}
        exact_numbers = {signature: [] for signature in signatures}
        for signature, candidates in ranked_by_signature.items():
            for candidate in candidates:
                if candidate["match_kind"] != "signature_marker":
                    continue
                number = candidate["issue_number"]
                catalog.setdefault(
                    number,
                    {
                        key: value
                        for key, value in candidate.items()
                        if key not in {"match_kind", "similarity_score"}
                    },
                )
                selected[signature].append(number)
                exact_numbers[signature].append(number)

        for rank in range(limit):
            for signature in signatures:
                candidates = ranked_by_signature[signature]
                if rank >= len(candidates):
                    continue
                candidate = candidates[rank]
                number = candidate["issue_number"]
                if number in selected[signature]:
                    continue
                if number not in catalog and len(catalog) >= 20:
                    continue
                catalog.setdefault(
                    number,
                    {
                        key: value
                        for key, value in candidate.items()
                        if key not in {"match_kind", "similarity_score"}
                    },
                )
                selected[signature].append(number)

        return {
            "lookup_status": "success",
            "candidate_catalog": list(catalog.values()),
            "results": [
                {
                    "signature": signature,
                    "candidate_issue_numbers": selected[signature],
                    "signature_marker_issue_numbers": exact_numbers[signature],
                }
                for signature in signatures
            ],
        }

    def _linked_kb_issue(
        self,
        signatures: list[str],
        knowledge_base_results: list[dict[str, Any]] | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve one validated canonical issue from the episode KB report."""

        allowed_repositories = {
            f"{self.organization}/{self.repository}",
            f"{self.issue_organization}/{self.issue_repository}",
        }
        references: dict[tuple[str, int], dict[str, Any]] = {}
        for result in knowledge_base_results or []:
            if result.get("signature") not in signatures or result.get(
                "match_kind"
            ) not in {"exact", "semantic"}:
                continue
            number = result.get("issue_number")
            if not isinstance(number, int) or number <= 0:
                continue
            issue_repository = result.get("issue_repository")
            issue_url = result.get("issue_url")
            if not isinstance(issue_repository, str) or not isinstance(issue_url, str):
                return None, "matched KB page has an incomplete issue reference"
            if issue_repository not in allowed_repositories:
                return None, "matched KB page points outside the configured repositories"
            expected_url = f"https://github.com/{issue_repository}/issues/{number}"
            if issue_url.rstrip("/") != expected_url:
                return None, "matched KB page has an inconsistent issue URL"
            references[(issue_repository, number)] = {
                "status": "existing",
                "match_reason": "kb_issue_reference",
                "issue_number": number,
                "url": expected_url,
            }
        if len(references) > 1:
            return None, "matched KB pages point to conflicting canonical issues"
        return (next(iter(references.values())) if references else None), None

    @staticmethod
    def _issue_similarity(
        signatures: list[str],
        title: str,
        body: str,
        issue: dict[str, Any],
    ) -> float:
        proposed = [
            *(signature_tokens(signature) for signature in signatures),
            signature_tokens(title),
            signature_tokens(f"{title} {body[:2_000]}"),
        ]
        issue_title = str(issue.get("title") or "")
        issue_body = str(issue.get("description") or "")
        existing = [
            signature_tokens(issue_title),
            signature_tokens(f"{issue_title} {issue_body[:2_000]}"),
        ]
        return max(
            (jaccard(left, right) for left in proposed for right in existing),
            default=0.0,
        )

    def create_issue(
        self,
        organization: str,
        repository: str,
        signatures: str,
        title: str,
        body: str,
        trace_ids: str,
        knowledge_base_results: list[dict[str, Any]] | None = None,
        severity: dict[str, Any] | None = None,
    ) -> str:
        """Create at most one issue marked with every covered signature."""

        self._validate_target(self._issue_github, organization, repository)
        signature_list = [s.strip() for s in signatures.splitlines() if s.strip()]
        if not signature_list:
            raise ValueError("signatures must contain at least one signature")
        markers = [signature_marker(s) for s in signature_list]
        joined_digest = signature_digest("\n".join(signature_list))
        with self._ISSUE_WRITE_LOCK:
            linked_issue, linked_error = self._linked_kb_issue(
                signature_list,
                knowledge_base_results,
            )
            if linked_error:
                return json.dumps(
                    {
                        "status": "blocked",
                        "retryable": False,
                        "match_reason": "invalid_kb_issue_reference",
                        "reason": linked_error,
                    }
                )
            if linked_issue is not None:
                return json.dumps(linked_issue)

            catalog = self._issue_github.list_issues()
            existing_issue = next(
                (
                    issue
                    for marker in markers
                    for issue in catalog
                    if marker in (issue.get("description") or "")
                ),
                None,
            )
            if existing_issue is not None:
                return json.dumps(
                    {
                        "status": "existing",
                        "match_reason": "signature_marker",
                        "issue_number": existing_issue["number"],
                        "url": existing_issue.get("url"),
                    }
                )

            # The model sometimes copies the project tag itself; it is added once below (#178).
            title = title.removeprefix(f"[{self.project_key}]").strip()
            if reason := _not_a_defect(title, body):
                return json.dumps(
                    {
                        "status": "blocked",
                        "retryable": False,
                        "match_reason": "not_a_defect",
                        "reason": (
                            f"The issue text says this is {reason}. Do not file it: document it "
                            "with kb_add_page status wontfix and issue_number 0."
                        ),
                    }
                )
            wontfix = next(
                (
                    result for result in knowledge_base_results or []
                    if result.get("signature") in signature_list
                    and result.get("match_kind") in {"exact", "semantic"}
                    and result.get("status") == "wontfix"
                ),
                None,
            )
            if wontfix is not None:
                return json.dumps(
                    {
                        "status": "blocked",
                        "retryable": False,
                        "match_reason": "documented_wontfix",
                        "reason": "The KB documents this signature as wontfix (expected behavior).",
                    }
                )

            # Lanes in one run triage different spans of the same failing traces; an issue
            # another lane just filed from one of these traces is the same failure.
            trace_set = {value for value in trace_ids.splitlines() if value.strip()}
            same_run = [
                (self._issue_similarity(signature_list, title, body, issue), issue)
                for issue in self._issues_this_run
                if trace_set & issue["trace_ids"]
            ]
            same_run = [(score, issue) for score, issue in same_run if score >= 0.25]

            affected_repository = f"{self.organization}/{self.repository}"
            similar = list(same_run)
            for issue in catalog:
                description = str(issue.get("description") or "")
                if (
                    "**Affected repository:**" in description
                    and affected_repository not in description
                ):
                    continue
                score = self._issue_similarity(signature_list, title, body, issue)
                if score >= 0.6:
                    similar.append((score, issue))
            if similar:
                score, candidate = max(
                    similar,
                    key=lambda item: (item[0], -int(item[1]["number"])),
                )
                return json.dumps(
                    {
                        "status": "blocked_similar",
                        "retryable": False,
                        "match_reason": "semantic_candidate",
                        "candidate_issue_number": candidate["number"],
                        "candidate_url": candidate.get("url"),
                        "candidate_title": candidate.get("title"),
                        "similarity_score": round(score, 4),
                    }
                )
            labels = issue_labels(self.project_key, signature_list, (severity or {}).get("severity"))
            upstream = list(dict.fromkeys(self.upstream[s] for s in signature_list if s in self.upstream))
            if upstream:
                labels["owner:andromeda"] = ISSUE_LABELS["owner:andromeda"]
            if self.is_dry_run:
                self._issues_this_run.append(
                    {"number": 0, "title": title, "description": body, "url": None, "trace_ids": trace_set}
                )
                return json.dumps(
                    {
                        "status": "dry_run",
                        "issue_number": 0,
                        "title": f"[{self.project_key}] {title}",
                        "labels": list(labels),
                        "signature_hash": joined_digest,
                    }
                )

            footer = trace_footer(
                trace_ids,
                self.source_provider,
                self.source_instance_id,
                self.trace_url_template,
            )
            severity_line = f"  \n**Severity:** {describe_severity(severity)}" if severity and severity.get("severity") else ""
            cost_line = render_error_cost(
                total_cost([
                    {"error_cost": self.error_costs[signature]}
                    for signature in signature_list
                    if signature in self.error_costs
                ]),
                self.cost_window,
            )
            body_out = (
                f"**Affected project:** `{self.project_key}`  \n"
                f"**Affected repository:** "
                f"[`{affected_repository}`](https://github.com/{affected_repository})"
                f"{severity_line}"
                + (f"  \n{cost_line}" if cost_line else "")
                + f"\n\n{body.rstrip()[:50_000]}"
            )
            for chain in dict.fromkeys(
                self.root_causes[signature] for signature in signature_list if signature in self.root_causes
            ):
                body_out = f"{body_out}\n\n{chain}"
            for section in upstream:
                body_out = f"{body_out}\n\n{section}"
            if footer:
                body_out = f"{body_out}\n\n{footer}"
            body_out = f"{body_out}\n\n" + "\n".join(markers)

            try:
                self._issue_github.ensure_labels(labels)
            except Exception:
                # A missing label must never block filing the bug; GitHub still applies the names.
                logger.warning("github_label_setup_failed", exc_info=True)
            payload = self._issue_github.create_issue(
                title=f"[{self.project_key}] {title}",
                body=body_out,
                labels=list(labels),
            )
            self._issue_github.invalidate_search_cache()
            self._issues_this_run.append(
                {
                    "number": payload["number"],
                    "title": title,
                    "description": body,
                    "url": payload.get("html_url"),
                    "trace_ids": trace_set,
                }
            )
            logger.info(
                "github_issue_created",
                extra={
                    "issue_number": payload["number"],
                    "signature_hash": joined_digest,
                },
            )
            return json.dumps(
                {
                    "status": "created",
                    "issue_number": payload["number"],
                    "url": payload.get("html_url"),
                }
            )

    def add_kb_page(
        self,
        *,
        slug: str,
        title: str,
        signatures: list[str],
        issue_repository: str,
        issue_number: int,
        status: str,
        tags: str,
        body: str,
        summary: str,
    ) -> str:
        """Upsert one canonical KB page for related episode signatures."""

        if issue_number <= 0 and not (issue_number == 0 and (self.is_dry_run or status == "wontfix")):
            raise ValueError(
                "issue_number must be positive for live KB writes (or 0 with status wontfix); "
                "use the returned GitHub issue number"
            )
        signatures = [value.strip() for value in signatures if value.strip()]
        if not signatures or len(signatures) != len(set(signatures)):
            raise ValueError("signatures must be unique and non-empty")
        allowed_repositories = {
            f"{self.organization}/{self.repository}",
            f"{self.issue_organization}/{self.issue_repository}",
        }
        if issue_repository not in allowed_repositories:
            raise ValueError("issue_repository must be a configured repository")
        repo_url = f"https://github.com/{issue_repository}"
        issue_url = f"{repo_url}/issues/{issue_number}" if issue_number > 0 else ""
        with self._kb_lock:
            if self.is_dry_run:
                records = self._knowledge_base.page_records()
                matching_paths = {
                    path
                    for signature in signatures
                    if (
                        path := self._knowledge_base.find_by_signature(
                            signature, records=records
                        )
                    )
                    is not None
                }
                if issue_url:
                    matching_paths.update(
                        self._knowledge_base.find_by_issue_url(
                            issue_url, records=records
                        )
                    )
                if len(matching_paths) > 1:
                    return json.dumps(
                        {
                            "status": "conflict",
                            "pages": [
                                f"pages/{path.name}"
                                for path in sorted(matching_paths)
                            ],
                        }
                    )
                if matching_paths:
                    existing_path = next(iter(matching_paths))
                    record = self._knowledge_base._page_record(existing_path)
                    missing_aliases = set(signatures) - set(record["signatures"])
                    return json.dumps(
                        {
                            "status": "dry_run" if missing_aliases else "existing",
                            "would_be": "merged" if missing_aliases else "existing",
                            "page": f"pages/{existing_path.name}",
                        }
                    )
                return json.dumps(
                    {
                        "status": "dry_run",
                        "page": f"pages/{KnowledgeBaseStore._safe_slug(slug)}.md",
                        "signature_hash": signature_digest(signatures[0]),
                        "would_be": "created",
                    }
                )
            result = self._knowledge_base.add_page(
                slug=slug,
                title=title,
                signatures=signatures,
                issue_number=issue_number,
                status=status,
                tags=tags,
                body=body,
                summary=summary,
                repo_url=repo_url,
                issue_url=issue_url,
            )
            logger.info(
                "kb_page_processed",
                extra={
                    "status": result["status"],
                    "page": result.get("page"),
                    "signature_hash": signature_digest("\n".join(signatures)),
                },
            )

            return json.dumps(result)

    def update_kb_page(self, *, signature: str, status: str) -> str:
        """Set the status of one existing KB page."""

        if not signature:
            raise ValueError("signature must not be empty")
        with self._kb_lock:
            if self.is_dry_run:
                return json.dumps({"status": "dry_run"})
            result = self._knowledge_base.update_page(
                signature=signature,
                status=status,
            )
            logger.info(
                "kb_page_updated",
                extra={
                    "status": result["status"],
                    "signature_hash": signature_digest(signature),
                },
            )
            return json.dumps(result)

    def record_sighting(self, signatures: list[str], seen_at: datetime) -> int:
        """Count new occurrences (newest at `seen_at`) on the pages covering the signatures; returns pages counted."""

        with self._kb_lock:
            return sum(
                self._knowledge_base.record_sighting(signature, seen_at)["status"] == "updated"
                for signature in signatures
            )

    def follow_up(self, results: list[Any], window: tuple[datetime, datetime], run_id: str) -> list[dict[str, Any]]:
        """Tell known issues about this run's new evidence, without any model.

        An episode counts only when its KB sighting moved (occurrences newer than the page
        had seen), so quiet windows and re-runs stay silent. Each linked issue gets at most
        one action per run:
        - open: a "still occurring" comment; in the issue repo, a higher priority label if
          the (escalated) severity now outranks the current one (never lowered);
        - closed, and the failure occurred after it was closed: a regression: reopened,
          labeled `regression`, and its KB page set back to open;
        - closed with only older occurrences: nothing (traces from before the fix).
        Only issues in the issue repository are touched: when it differs from the source
        repository (STLC), the source team's issues are never commented on.
        """

        issue_repo = f"{self.issue_organization}/{self.issue_repository}"
        gateways = {issue_repo: self._issue_github}
        rank = {level: index for index, level in enumerate(("critical", "high", "medium", "low"))}
        linked: dict[tuple[str, int], dict[str, Any]] = {}
        for result in results:
            reports = result.specialist_reports
            if result.status != "completed" or reports is None or not result.stages.get("record_sighting", {}).get("output_count"):
                continue
            severity = reports.severity
            for kb in reports.knowledge_base.results:
                if kb.match_kind not in ("exact", "semantic") or not kb.issue_number or kb.issue_repository not in gateways:
                    continue
                entry = linked.setdefault((kb.issue_repository, kb.issue_number), {
                    "occurrences": 0, "signatures": [], "last_seen": None, "severity": None, "escalated_from": None, "seen_in_runs": 1,
                })
                entry["occurrences"] += result.occurrence_count
                entry["signatures"].append(kb.signature)
                if result.last_seen_at and (entry["last_seen"] is None or result.last_seen_at > entry["last_seen"]):
                    entry["last_seen"] = result.last_seen_at
                if severity and severity.severity and rank[severity.severity] < rank.get(entry["severity"], len(rank)):
                    entry.update(severity=severity.severity, escalated_from=severity.escalated_from, seen_in_runs=severity.seen_in_runs)

        start, end = (moment.strftime("%Y-%m-%d %H:%M") for moment in window)
        actions = []
        for (repo, number), entry in linked.items():
            gateway = gateways[repo]
            try:
                issue = gateway.get_issue(number)
                url = issue.get("html_url") or f"https://github.com/{repo}/issues/{number}"
                # Windows overlap when runs are more frequent than the window, so this is the
                # count in this run's window, not a count since the last comment.
                evidence = f"{entry['occurrences']} occurrence(s) in the window {start} → {end} UTC"
                if issue.get("state") == "closed":
                    closed_at = _parse_timestamp(issue.get("closed_at"))
                    if entry["last_seen"] is None or closed_at is None or entry["last_seen"] <= closed_at:
                        actions.append({"issue": url, "action": "closed_before_occurrences"})
                        continue
                    if any(c.get("body", "").startswith("**Regression detected**")
                           for c in gateway.list_comments(number, since=issue.get("closed_at"))):
                        actions.append({"issue": url, "action": "regression_already_reported"})
                        continue
                    gateway.comment_on_issue(number, (
                        f"**Regression detected** by trace triage run `{run_id}`. This issue was closed "
                        f"{closed_at:%Y-%m-%d %H:%M} UTC, but the failure occurred again: {evidence}, most recently "
                        f"{entry['last_seen']:%Y-%m-%d %H:%M} UTC.\n\n"
                        + "Reopened and labeled `regression`."
                    ))
                    gateway.update_issue(number, state="open")
                    gateway.ensure_labels({"regression": ISSUE_LABELS["regression"]})
                    gateway.add_labels(number, ["regression"])
                    with self._kb_lock:
                        for signature in dict.fromkeys(entry["signatures"]):
                            self._knowledge_base.update_page(signature=signature, status="open")
                    actions.append({"issue": url, "action": "regression_reopened"})
                    continue
                severity = entry["severity"]
                line = f"**Still occurring** (trace triage run `{run_id}`): {evidence}. Seen in {entry['seen_in_runs']} triage run(s)."
                if severity:
                    line += f" Severity: **{severity}**" + (f" (raised from {entry['escalated_from']})." if entry["escalated_from"] else ".")
                gateway.comment_on_issue(number, line)
                action = {"issue": url, "action": "recurrence_commented"}
                wanted = _PRIORITY_BY_SEVERITY.get(severity)
                current = sorted(label["name"] for label in issue.get("labels", []) if label.get("name") in _PRIORITY_BY_SEVERITY.values())
                own = f"project:{self.project_key}" in {label.get("name") for label in issue.get("labels", [])}
                if own and wanted and (not current or wanted < current[0]):
                    for name in current:
                        gateway.remove_label(number, name)
                    gateway.ensure_labels({wanted: ISSUE_LABELS[wanted]})
                    gateway.add_labels(number, [wanted])
                    action["priority"] = wanted
                actions.append(action)
            except Exception as error:
                # A follow-up is best effort; the triage itself already completed.
                logger.warning("issue_follow_up_failed", extra={"issue_repository": repo, "issue_number": number}, exc_info=True)
                actions.append({"issue": f"https://github.com/{repo}/issues/{number}", "action": "failed", "error": f"{type(error).__name__}: {error}"})
        return actions

    def comment_on_issue(self, number: int, body: str) -> str:
        """Post a comment on an issue in the issue repository; returns the comment URL."""

        payload = self._issue_github.comment_on_issue(number, body)
        logger.info("github_issue_commented", extra={"issue_number": number})
        return str(payload.get("html_url") or f"{self.issue_organization}/{self.issue_repository}#{number}")

    def build_supervisor_tools(
        self,
        signature_trace_ids: dict[str, str | None],
        action_results: list[dict[str, Any]],
        action_context: dict[str, Any] | None = None,
    ) -> list[BaseTool]:
        """Build episode-scoped, audited write tools for the supervisor."""

        runtime = self
        action_context = action_context if action_context is not None else {}
        allowed = set(signature_trace_ids)
        kb_signatures: set[str] = set()
        issue_attempt_lock = threading.Lock()
        issue_attempt_result: list[str] = []

        def require_evidence(signatures):
            unresolved = unresolved_required_evidence(action_context)
            for signature in signatures:
                if signature in unresolved:
                    raise ValueError(unresolved[signature])

        def checked_issue_signatures(
            raw: list[str],
        ) -> tuple[list[str] | None, str | None]:
            if not isinstance(raw, list) or not all(
                isinstance(value, str) for value in raw
            ):
                return None, "signatures must be a JSON array of strings"
            signatures = [value.strip() for value in raw if value.strip()]
            if not signatures or len(signatures) != len(set(signatures)):
                return None, "signatures must be unique and non-empty"
            if not set(signatures) <= allowed:
                return None, "signatures must exactly match the current episode"
            require_evidence(signatures)
            return signatures, None

        def rejected(reason: str) -> str:
            return json.dumps(
                {"status": "rejected", "retryable": False, "reason": reason}
            )

        def record(action: str, raw: str, **context: Any) -> str:
            try:
                result = json.loads(raw)
            except (json.JSONDecodeError, TypeError) as error:
                raise ExternalToolError(f"{action} returned invalid JSON") from error
            if not isinstance(result, dict) or not isinstance(result.get("status"), str):
                raise ExternalToolError(f"{action} returned an invalid result")
            action_results.append({"action": action, **context, **result})
            return raw

        @tool
        def github_create_issue(signatures: list[str], title: str, body: str) -> str:
            """Create one issue for episode signatures in the configured repository."""

            with issue_attempt_lock:
                if issue_attempt_result:
                    return issue_attempt_result[0]
                values, error = checked_issue_signatures(signatures)
                if error is not None or values is None:
                    result = rejected(error or "invalid signatures")
                else:
                    raw = runtime.create_issue(
                        runtime.issue_organization,
                        runtime.issue_repository,
                        "\n".join(values),
                        title,
                        body,
                        "\n".join(
                            trace_id
                            for signature in values
                            if (trace_id := signature_trace_ids.get(signature))
                        ),
                        knowledge_base_results=(
                            action_context.get("knowledge_base_report") or {}
                        ).get("results"),
                        severity=action_context.get("severity_report"),
                    )
                    result = record("create_issue", raw, signatures=values)
                issue_attempt_result.append(result)
                return result

        @tool
        def kb_add_page(
            slug: str,
            title: str,
            signatures: list[str],
            issue_repository: str,
            issue_number: int,
            status: KnowledgeBaseStatus,
            tags: str,
            body: str,
            summary: str,
        ) -> str:
            """Upsert one KB page for related signatures from this episode."""

            values, error = checked_issue_signatures(signatures)
            if error is not None or values is None:
                raise ValueError(error or "invalid signatures")
            if set(values) & kb_signatures:
                raise ValueError("a signature may have one KB write only")
            for issue in action_results:
                if issue["action"] != "create_issue" or not set(values).intersection(issue["signatures"]):
                    continue
                if issue["status"] == "blocked" and status == "wontfix" and issue_number == 0:
                    continue  # refused as expected behavior: documented without an issue
                # blocked_similar returns no issue_number: the KB page links the candidate instead.
                returned = issue["issue_number"] if "issue_number" in issue else issue.get("candidate_issue_number")
                expected_url = issue.get("url") or issue.get("candidate_url") or (
                    f"https://github.com/{runtime.issue_organization}/{runtime.issue_repository}"
                    f"/issues/{returned}"
                )
                if (
                    issue_number != returned
                    or f"https://github.com/{issue_repository}/issues/{issue_number}" != expected_url.rstrip("/")
                ):
                    raise ValueError("KB write must use the returned issue number and repository from github_create_issue")
            raw = runtime.add_kb_page(
                slug=slug,
                title=title,
                signatures=values,
                issue_repository=issue_repository,
                issue_number=issue_number,
                status=status,
                tags=tags,
                body=body,
                summary=summary,
            )
            recorded = record("add_kb_page", raw, signatures=values)
            kb_signatures.update(values)
            return recorded

        @tool
        def kb_update_page(signature: str, status: KnowledgeBaseStatus) -> str:
            """Update one existing KB page for one signature from this episode."""

            if signature not in allowed:
                raise ValueError("signature must come from the current episode")
            if signature in kb_signatures:
                raise ValueError("a signature may have one KB write only")
            require_evidence([signature])
            raw = runtime.update_kb_page(signature=signature, status=status)
            recorded = record("update_kb_page", raw, signature=signature)
            kb_signatures.add(signature)
            return recorded

        return [github_create_issue, kb_add_page, kb_update_page]
