import json
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from andromeda.tools import tool
from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import AIMessage
from pydantic import TypeAdapter

from src.agents.factory import AgentFactory, _handle_validation_errors
from src.agents.workflow import (
    AgentResponseError,
    PolicyBlockedError,
    build_episode_workflow,
    require_structured,
)
from src.data.data_models import (
    CandidateDecisionReport,
    CodeInvestigationResponse,
    EpisodeTask,
    GitHubLookup,
    GitHubReport,
    KnowledgeBaseLookup,
    KnowledgeBaseReport,
    SupervisorDecision,
)
from src.tools.tool import KnowledgeBaseStore, TriageToolRuntime, signature_marker


class _GitHub:
    def __init__(self, issues=(), *, organization="example", repository="repo"):
        self.organization = organization
        self.repository = repository
        self.issues = list(issues)
        self.search_count = 0
        self.search_queries = []
        self.list_count = 0
        self.created_issues = []

    def search_issues(self, query, state="all"):
        self.search_count += 1
        self.search_queries.append((query, state))
        if query.startswith('in:body "'):
            digest = query.split('"', 2)[1]
            return [
                issue
                for issue in self.issues
                if digest in (issue.get("description") or "")
            ]
        return self.issues

    def ensure_labels(self, labels):
        self.ensured_labels = dict(labels)

    def create_issue(self, title, body, labels=None):
        self.created_issues.append({"title": title, "body": body, "labels": labels})
        payload = {
            "number": len(self.created_issues),
            "html_url": f"https://github.com/{self.organization}/{self.repository}/issues/1",
        }
        self.issues.append(
            {
                "number": payload["number"],
                "state": "open",
                "title": title,
                "description": body,
                "url": payload["html_url"],
            }
        )
        return payload

    def list_issues(self):
        self.list_count += 1
        return list(self.issues)

    def invalidate_search_cache(self):
        pass


class _Runtime:
    issue_organization = "issues"
    issue_repository = "triage"

    @staticmethod
    def model_slot(_role):
        return nullcontext(0.0)


class _NeverCalled:
    def invoke(self, *_args, **_kwargs):
        pytest.fail("this agent must not be invoked")


def _episode_task(*signatures, **updates):
    values = {
        "similarity_group_id": "similarity-0",
        "target_organization": "example",
        "target_repository": "repo",
        "episodes": [{"signature": signature} for signature in signatures],
    }
    values.update(updates)
    return EpisodeTask(**values)


def _run_workflow(runtime, agents, task, *, metadata=None):
    return build_episode_workflow(
        agents,
        runtime,
        task=task,
        thread_id="thread-1",
        metadata=metadata or {},
    ).execute(state={})


def _github_miss(signatures):
    return {
        "lookup_status": "success",
        "candidate_catalog": [],
        "results": [
            {
                "signature": signature,
                "candidate_issue_numbers": [],
                "signature_marker_issue_numbers": [],
            }
            for signature in signatures
        ],
    }


def _add_page(store, *, slug, signature):
    store.add_page(
        slug=slug,
        title=slug,
        signatures=[signature],
        issue_number=42,
        status="open",
        tags="triage",
        body=f"Evidence for {signature}",
        summary=slug,
        repo_url="https://github.com/example/repo",
    )


def _supervisor_report(rationale="covered"):
    decision = SupervisorDecision(
        summary=rationale,
        decisions=[
            {
                "signatures": ["TOOL/test/Test"],
                "outcome": "no_action",
                "status": "confirmed",
                "rationale": rationale,
            }
        ],
    )
    return [
        SimpleNamespace(type="ai", content=decision.model_dump_json(), tool_calls=[])
    ]


def test_model_tool_validation_is_returned_without_raising():
    @tool
    def read_file(path: str) -> str:
        """Read a test path."""

        return path

    configured = _handle_validation_errors([read_file])[0]

    result = configured.invoke(
        {"name": "read_file", "args": {}, "id": "call-1", "type": "tool_call"}
    )

    assert result.status == "error"
    assert "read_file requires path" in result.content


def test_factory_wires_scoped_agents_and_structured_contracts(monkeypatch):
    monkeypatch.setenv("LAMBDA_API_BASE", "https://model.example/v1")
    monkeypatch.setenv("LAMBDA_API_KEY", "test-key")
    plain_agents = []
    class PlainAgent:
        def __init__(self, config):
            self.config = config
            plain_agents.append(self)

    monkeypatch.setattr("src.agents.factory.Agent", PlainAgent)

    class WorkspaceAgent(PlainAgent):
        def __init__(self, config, *, session, min_agents):
            super().__init__(config)
            self.session = session
            self.min_agents = min_agents

    monkeypatch.setattr("src.agents.factory.CodeInvestigatorWorkspaceAgent", WorkspaceAgent)

    runtime = SimpleNamespace(
        build_supervisor_tools=lambda *_args: [
            "github_create_issue",
            "kb_add_page",
            "kb_update_page",
        ],
    )
    factory = AgentFactory.from_file(
        Path(__file__).resolve().parents[1] / "src/config/config.yaml",
        runtime,
    )
    code_session = SimpleNamespace(
        tools=lambda **kwargs: {"read_file": "read_file"},
        backend="bubblewrap_process",
        root=Path("/workspace"),
    )

    agents = factory.build_agents(
        SimpleNamespace(
            tools=lambda: {"read_file": "read_file", "grep_file": "grep_file"}
        ),
        code_session,
        code_investigation_available=True,
        signature_trace_ids={"signature": "trace-1"},
    )

    assert [agent.config.name for agent in plain_agents] == [
        "knowledge_base_agent",
        "github_issue_agent",
        "code_investigator_workspace_agent",
        "supervisor",
    ]
    assert plain_agents[0].config.tools == ["read_file", "grep_file"]
    assert plain_agents[1].config.tools == []
    assert plain_agents[2].config.tools == ["read_file"]
    assert plain_agents[3].config.tools == [
        "github_create_issue",
        "kb_add_page",
        "kb_update_page",
    ]
    supervisor_model_args = plain_agents[3].config.model.other_args
    assert supervisor_model_args["max_tokens"] == 4096
    assert plain_agents[2].config.model.other_args == {
        **supervisor_model_args, "max_tokens": 16384,
    }
    assert all(plain_agents[i].config.model.other_args["max_tokens"] == 4096 for i in (0, 1, 3))
    # gpt-6-luna rejects non-default sampling while reasoning (litellm UnsupportedParamsError).
    assert not {"temperature", "top_p", "top_k"} & supervisor_model_args.keys()
    assert "model_kwargs" not in supervisor_model_args
    assert plain_agents[2].config.recursion_limit == 200
    assert plain_agents[3].config.recursion_limit == 200
    assert plain_agents[2].config.middleware.custom
    assert all(
        config.checkpointer.backend == "none"
        for config in (
            factory.configs.knowledge_base,
            factory.configs.github_issue,
            factory.configs.code_investigator,
            factory.configs.supervisor,
        )
    )
    assert plain_agents[0].config.response_format is CandidateDecisionReport
    assert plain_agents[1].config.response_format is CandidateDecisionReport
    assert plain_agents[2].config.response_format is CodeInvestigationResponse
    assert plain_agents[3].config.response_format is SupervisorDecision
    for agent in plain_agents:
        assert TypeAdapter(agent.config.response_format).json_schema()["type"] == "object"
    assert plain_agents[2].config.middleware.custom[0].sources == ["skills"]
    assert len(plain_agents[3].config.middleware.custom) == 3
    issue_limit = plain_agents[3].config.middleware.custom[0]
    assert isinstance(issue_limit, ToolCallLimitMiddleware)
    assert issue_limit.tool_name == "github_create_issue"
    assert issue_limit.run_limit == 1
    captured_messages = [SimpleNamespace(type="ai", content="decision")]
    plain_agents[3].config.middleware.custom[1].after_agent(
        {"messages": captured_messages}, None
    )
    assert agents.action_context.pop("supervisor_messages") == captured_messages
    assert agents.code_investigator is plain_agents[2]
    assert agents.code_investigator.session is code_session
    assert agents.code_investigator.min_agents == 0
    assert agents.code_investigator.config.read_only is True
    assert agents.code_investigator.config.workspace_backend == "bubblewrap_process"
    assert agents.code_investigator.config.enable_planning is False
    assert agents.code_investigator.config.allow_async_tasks is False
    assert agents.supervisor is plain_agents[3]
    assert agents.action_context == {}


def test_prefetch_resolves_exact_kb_and_ranks_bounded_hints(tmp_path, monkeypatch):
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    exact = "TOOL/grep_file/File exceeds read limit"
    _add_page(store, slug="exact", signature=exact)
    _add_page(
        store,
        slug="same-operation",
        signature="TOOL/grep_file/Permission denied while reading",
    )
    _add_page(
        store,
        slug="same-type",
        signature="TOOL/read_file/Permission denied while reading",
    )
    _add_page(
        store,
        slug="broader",
        signature="AGENT/worker/Permission denied while reading",
    )
    page_reads = 0
    read_page = store._page_record

    def counted_read(page_path):
        nonlocal page_reads
        page_reads += 1
        return read_page(page_path)

    monkeypatch.setattr(store, "_page_record", counted_read)
    runtime = TriageToolRuntime(_GitHub(), store)

    report = runtime.prepare_knowledge_base(
        [exact, "TOOL/grep_file/Permission denied"],
        limit=2,
    )

    assert report["results"][0]["match_kind"] == "exact"
    candidates = report["results"][1]["candidates"]
    assert len(candidates) == 2
    assert [candidate["candidate_tier"] for candidate in candidates] == [
        "same_operation",
        "same_operation",
    ]
    assert candidates[0]["similarity_score"] >= candidates[1]["similarity_score"]
    assert page_reads == 4


def test_github_prefetch_prioritizes_markers_through_gateway_contract(tmp_path):
    signature = "TOOL/grep_file/Permission denied"
    github = _GitHub(
        [
            {
                "number": 8,
                "state": "open",
                "title": "grep_file permission denied",
                "description": "similar words only",
                "url": "https://github.com/example/repo/issues/8",
            },
            {
                "number": 9,
                "state": "closed",
                "title": "unrelated title",
                "description": signature_marker(signature),
                "url": "https://github.com/example/repo/issues/9",
            },
        ]
    )
    runtime = TriageToolRuntime(github, KnowledgeBaseStore(InMemoryFilesystemDriver()))

    first = runtime.prepare_github("example", "repo", [signature])
    second = runtime.prepare_github("example", "repo", [signature])

    assert first == second
    assert github.search_count == 2
    assert first["results"][0]["candidate_issue_numbers"][0] == 9
    assert first["results"][0]["signature_marker_issue_numbers"] == [9]
    assert 9 in {candidate["issue_number"] for candidate in first["candidate_catalog"]}


def test_create_issue_reuses_exact_marker_search(tmp_path):
    signature = "TOOL/grep_file/Permission denied"
    github = _GitHub()
    runtime = TriageToolRuntime(
        github,
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        is_dry_run=True,
    )
    runtime.prepare_github("example", "repo", [signature])
    github.issues.append(
        {
            "number": 9,
            "state": "open",
            "title": "existing issue",
            "description": signature_marker(signature),
            "url": "https://github.com/example/repo/issues/9",
        }
    )

    result = json.loads(
        runtime.create_issue(
            "example",
            "repo",
            signature,
            "new issue",
            "details",
            "trace-1",
        )
    )

    assert result == {
        "status": "existing",
        "match_reason": "signature_marker",
        "issue_number": 9,
        "url": "https://github.com/example/repo/issues/9",
    }
    assert github.search_count == 2
    assert github.list_count == 1


def test_search_and_issue_write_repositories_are_separate(tmp_path):
    signature = "TOOL/grep_file/Permission denied"
    source = _GitHub(organization="example", repository="source")
    issue_target = _GitHub(organization="example", repository="LTA-Issues")
    runtime = TriageToolRuntime(
        source,
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        issue_github=issue_target,
        is_dry_run=True,
    )

    runtime.prepare_github("example", "source", [signature])
    result = json.loads(
        runtime.create_issue(
            "example",
            "LTA-Issues",
            signature,
            "Failure",
            "Evidence",
            "trace-1",
        )
    )

    assert result["status"] == "dry_run"
    assert source.search_count == 2
    assert issue_target.search_count == 0
    assert issue_target.list_count == 1
    with pytest.raises(ValueError, match="LTA-Issues"):
        runtime.create_issue(
            "example",
            "source",
            signature,
            "Failure",
            "Evidence",
            "trace-1",
        )


def test_created_issue_identifies_affected_project_and_repository(tmp_path):
    signature = "TOOL/grep_file/Permission denied"
    source = _GitHub(organization="example", repository="source")
    issue_target = _GitHub(organization="example", repository="LTA-Issues")
    runtime = TriageToolRuntime(
        source,
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        issue_github=issue_target,
        project_key="autoforge",
    )

    result = json.loads(
        runtime.create_issue(
            "example",
            "LTA-Issues",
            signature,
            "[autoforge] Failure",  # the model copied the tag; it must not double
            "Evidence",
            "trace-1",
        )
    )

    assert result["status"] == "created"
    assert issue_target.created_issues[0]["title"] == "[autoforge] Failure"
    body = issue_target.created_issues[0]["body"]
    assert "**Affected project:** `autoforge`" in body
    assert (
        "**Affected repository:** "
        "[`example/source`](https://github.com/example/source)" in body
    )


def test_linked_kb_issue_prevents_duplicate_creation(tmp_path):
    signature = "TOOL/shell/curl returned 404"
    source = _GitHub(organization="example", repository="source")
    issue_target = _GitHub(organization="example", repository="LTA-Issues")
    runtime = TriageToolRuntime(
        source,
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        issue_github=issue_target,
    )

    result = json.loads(
        runtime.create_issue(
            "example",
            "LTA-Issues",
            signature,
            "gitleaks download fails",
            "documented in the KB",
            "trace-1",
            knowledge_base_results=[
                {
                    "signature": signature,
                    "match_kind": "exact",
                    "issue_number": 5,
                    "issue_repository": "example/LTA-Issues",
                    "issue_url": "https://github.com/example/LTA-Issues/issues/5",
                }
            ],
        )
    )

    assert result == {
        "status": "existing",
        "match_reason": "kb_issue_reference",
        "issue_number": 5,
        "url": "https://github.com/example/LTA-Issues/issues/5",
    }
    assert issue_target.list_count == 0
    assert issue_target.created_issues == []


def test_episode_write_tool_enforces_the_validated_kb_reference(tmp_path):
    signature = "TOOL/shell/git bad object"
    actions = []
    action_context = {
        "knowledge_base_report": {
            "results": [
                {
                    "signature": signature,
                    "match_kind": "exact",
                    "issue_number": 14,
                    "issue_repository": "example/LTA-Issues",
                    "issue_url": "https://github.com/example/LTA-Issues/issues/14",
                }
            ]
        }
    }
    issue_target = _GitHub(organization="example", repository="LTA-Issues")
    runtime = TriageToolRuntime(
        _GitHub(organization="example", repository="source"),
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        issue_github=issue_target,
    )
    issue_tool = next(
        tool
        for tool in runtime.build_supervisor_tools(
            {signature: "trace-1"},
            actions,
            action_context,
        )
        if tool.name == "github_create_issue"
    )

    result = json.loads(
        issue_tool.invoke(
            {"signatures": [signature], "title": "bad object", "body": "evidence"}
        )
    )

    assert result["status"] == "existing"
    assert result["match_reason"] == "kb_issue_reference"
    assert result["issue_number"] == 14
    assert actions == [{"action": "create_issue", "signatures": [signature], **result}]
    assert issue_target.list_count == 0


def test_semantic_write_candidate_blocks_instead_of_guessing(tmp_path):
    signature = "TOOL/shell/grep: missing.py: No such file or directory"
    source = _GitHub(organization="example", repository="source")
    issue_target = _GitHub(
        [
            {
                "number": 20,
                "state": "open",
                "title": "Agent assumes file paths exist without verification",
                "description": (
                    "**Affected repository:** `example/source`\n\n"
                    "Agent assumes file paths exist without verification before "
                    "running grep on a missing file."
                ),
                "url": "https://github.com/example/LTA-Issues/issues/20",
            }
        ],
        organization="example",
        repository="LTA-Issues",
    )
    runtime = TriageToolRuntime(
        source,
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        issue_github=issue_target,
        project_key="source",
    )

    result = json.loads(
        runtime.create_issue(
            "example",
            "LTA-Issues",
            signature,
            "Agent assumes file paths exist without verification",
            "Agent assumes file paths exist without verification before running grep.",
            "trace-1",
        )
    )

    assert result["status"] == "blocked_similar"
    assert result["candidate_issue_number"] == 20
    assert result["match_reason"] == "semantic_candidate"
    assert issue_target.created_issues == []


def test_supervisor_write_tools_are_episode_scoped_and_audited(tmp_path):
    signature = "TOOL/grep_file/Permission denied"
    actions = []
    runtime = TriageToolRuntime(
        _GitHub(),
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        is_dry_run=True,
    )
    tools = {
        tool.name: tool
        for tool in runtime.build_supervisor_tools(
            {signature: "trace-1"},
            actions,
        )
    }

    result = json.loads(
        tools["github_create_issue"].invoke(
            {"signatures": [signature], "title": "Failure", "body": "Evidence"}
        )
    )

    assert result["status"] == "dry_run"
    assert actions == [{"action": "create_issue", "signatures": [signature], **result}]
    with pytest.raises(ValueError, match="current episode"):
        tools["kb_update_page"].invoke(
            {"signature": "TOOL/other/Unknown", "status": "fixed"}
        )


def test_supervisor_kb_tool_accepts_one_canonical_signature_group(tmp_path):
    signatures = [
        "TOOL/shell/ps: command not found",
        "TOOL/shell/scancode complete; ps: command not found",
    ]
    actions = []
    runtime = TriageToolRuntime(
        _GitHub(organization="example", repository="source"),
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        issue_github=_GitHub(organization="example", repository="LTA-Issues"),
        is_dry_run=True,
    )
    kb_tool = next(
        tool
        for tool in runtime.build_supervisor_tools(
            {signature: f"trace-{index}" for index, signature in enumerate(signatures)},
            actions,
        )
        if tool.name == "kb_add_page"
    )

    result = json.loads(
        kb_tool.invoke(
            {
                "slug": "ps-command-not-found",
                "title": "ps is unavailable",
                "signatures": signatures,
                "issue_repository": "example/LTA-Issues",
                "issue_number": 22,
                "status": "open",
                "tags": "shell,procps",
                "body": "procps is not installed",
                "summary": "ps is unavailable",
            }
        )
    )

    assert result["status"] == "dry_run"
    assert result["would_be"] == "created"
    assert actions == [
        {"action": "add_kb_page", "signatures": signatures, **result}
    ]


def test_issue_tool_rejects_bad_episode_signatures_without_retrying(tmp_path):
    signature = "TOOL/grep_file/Permission denied"
    actions = []
    runtime = TriageToolRuntime(
        _GitHub(),
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
        is_dry_run=True,
    )
    issue_tool = next(
        tool
        for tool in runtime.build_supervisor_tools({signature: "trace-1"}, actions)
        if tool.name == "github_create_issue"
    )

    rejected = issue_tool.invoke(
        {
            "signatures": ["TOOL/other/Unknown"],
            "title": "Failure",
            "body": "Evidence",
        }
    )
    repeated = issue_tool.invoke(
        {"signatures": [signature], "title": "Failure", "body": "Evidence"}
    )

    assert json.loads(rejected) == {
        "status": "rejected",
        "retryable": False,
        "reason": "signatures must exactly match the current episode",
    }
    assert repeated == rejected
    assert actions == []


def test_github_marker_provenance_is_scoped_to_its_signature(tmp_path):
    exact = "TOOL/grep_file/Permission denied"
    similar = "TOOL/grep_file/Permission denied elsewhere"
    runtime = TriageToolRuntime(
        _GitHub(
            [
                {
                    "number": 9,
                    "state": "open",
                    "title": "grep_file permission denied",
                    "description": signature_marker(exact),
                }
            ]
        ),
        KnowledgeBaseStore(InMemoryFilesystemDriver()),
    )

    report = runtime.prepare_github("example", "repo", [exact, similar])

    assert report["results"][0]["signature_marker_issue_numbers"] == [9]
    assert report["results"][1]["signature_marker_issue_numbers"] == []


def test_empty_kb_reports_no_match_without_candidates(tmp_path):
    runtime = TriageToolRuntime(_GitHub(), KnowledgeBaseStore(InMemoryFilesystemDriver()))

    report = runtime.prepare_knowledge_base(["TOOL/grep_file/New failure"])

    assert report["page_count"] == 0
    assert report["results"] == [
        {
            "signature": "TOOL/grep_file/New failure",
            "lookup_status": "success",
            "match_kind": "none",
            "candidates": [],
        }
    ]


def test_prefetch_exception_propagates_to_workflow_boundary(tmp_path):
    class FailingGitHub(_GitHub):
        def search_issues(self, query, state="all"):
            raise RuntimeError("GitHub unavailable")

    runtime = TriageToolRuntime(FailingGitHub(), KnowledgeBaseStore(InMemoryFilesystemDriver()))
    with pytest.raises(RuntimeError, match="GitHub unavailable"):
        runtime.prepare_github("example", "repo", ["TOOL/grep_file/Unavailable"])


def test_workflow_runs_initial_lookups_in_parallel_and_skips_exact_kb_model():
    rendezvous = Barrier(2)
    calls = []

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            rendezvous.wait(timeout=2)
            return KnowledgeBaseReport(
                lookup_status="success",
                results=[
                    KnowledgeBaseLookup(
                        signature=signatures[0],
                        lookup_status="success",
                        match_kind="exact",
                        page="pages/exact.md",
                        documented_evidence="known",
                    )
                ],
            ).model_dump(mode="json")

        def prepare_github(self, organization, repository, signatures):
            rendezvous.wait(timeout=2)
            return _github_miss(signatures)

    class Supervisor:
        def invoke(self, messages, **kwargs):
            calls.append(("supervisor", messages, kwargs))
            return _supervisor_report("exact KB match needs no source investigation")

    agents = SimpleNamespace(
        knowledge_base=_NeverCalled(),
        github_issue=_NeverCalled(),
        supervisor=Supervisor(),
    )
    task = _episode_task("TOOL/grep_file/Permission denied")
    result = _run_workflow(Runtime(), agents, task, metadata={"run_id": "run-1"})

    assert result["kb_metrics"]["model_invoked"] is False
    assert result["github_metrics"]["model_invoked"] is False
    assert [call[0] for call in calls] == ["supervisor"]
    assert calls[0][2]["metadata"]["agent_role"] == "supervisor"
    supervisor_input = json.loads(calls[0][1][0].content)
    assert supervisor_input["code_investigation_available"] is False
    assert supervisor_input["code_investigation_reports"] == []
    assert supervisor_input["code_investigation_skip_reason"] == "not_required"


def test_candidate_decisions_are_normalized_from_trusted_ids():
    signature = "TOOL/grep_file/Permission denied"
    specialist_inputs = {}
    supervisor_inputs = []

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            return {
                "lookup_status": "success",
                "page_count": 1,
                "results": [
                    {
                        "signature": signatures[0],
                        "lookup_status": "success",
                        "match_kind": "unknown",
                        "candidates": [
                            {
                                "page": "pages/other.md",
                                "signature": "TOOL/grep_file/Other failure",
                                "candidate_tier": "same_operation",
                                "issue_number": 8,
                                "issue_repository": "example/LTA-Issues",
                                "issue_url": (
                                    "https://github.com/example/LTA-Issues/issues/8"
                                ),
                                "summary": "different failure",
                            }
                        ],
                    }
                ],
            }

        def prepare_github(self, organization, repository, signatures):
            return {
                "lookup_status": "success",
                "candidate_catalog": [
                    {
                        "issue_number": 9,
                        "state": "open",
                        "title": "matching issue",
                        "url": "https://github.com/example/repo/issues/9",
                    }
                ],
                "results": [
                    {
                        "signature": signatures[0],
                        "candidate_issue_numbers": [9],
                        "signature_marker_issue_numbers": [],
                    }
                ],
            }

    def decide(role, candidate_id):
        def invoke(messages, **_kwargs):
            specialist_inputs[role] = json.loads(messages[0].content)
            return CandidateDecisionReport(
                results=[
                    {
                        "signature_id": "s0",
                        "candidate_id": candidate_id,
                        "evidence": "same underlying failure" if candidate_id else None,
                    }
                ]
            )

        return SimpleNamespace(invoke=invoke)

    def supervise(messages, **_kwargs):
        supervisor_inputs.append(json.loads(messages[0].content))
        return _supervisor_report()

    task = _episode_task(signature)
    result = _run_workflow(
        Runtime(),
        SimpleNamespace(
            knowledge_base=decide("kb", "c0"),
            github_issue=decide("github", "c0"),
            supervisor=SimpleNamespace(invoke=supervise),
        ),
        task,
    )

    assert specialist_inputs["kb"]["items"][0]["signature_id"] == "s0"
    assert specialist_inputs["github"]["items"][0]["candidates"][0][
        "candidate_id"
    ] == "c0"
    kb = result["kb_report"]["results"][0]
    assert kb["match_kind"] == "semantic"
    assert kb["issue_repository"] == "example/LTA-Issues"
    assert kb["issue_url"] == "https://github.com/example/LTA-Issues/issues/8"
    github = result["github_report"]["results"][0]
    assert github["signature"] == signature
    assert github["match_kind"] == "semantic"
    assert github["issue_number"] == 9
    assert supervisor_inputs[0]["code_investigation_reports"] == []


def test_linked_open_issue_still_reaches_supervisor():
    signature = "TOOL/grep_file/Permission denied"

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            return KnowledgeBaseReport(
                lookup_status="success",
                results=[
                    KnowledgeBaseLookup(
                        signature=signatures[0],
                        lookup_status="success",
                        match_kind="exact",
                        page="pages/known.md",
                        issue_number=9,
                        status="open",
                        documented_evidence="known failure",
                    )
                ],
            ).model_dump(mode="json")

        def prepare_github(self, organization, repository, signatures):
            return {
                "lookup_status": "success",
                "candidate_catalog": [
                    {
                        "issue_number": 9,
                        "state": "open",
                        "title": "known issue",
                        "url": "https://github.com/example/repo/issues/9",
                    }
                ],
                "results": [
                    {
                        "signature": signatures[0],
                        "candidate_issue_numbers": [9],
                        "signature_marker_issue_numbers": [9],
                    }
                ],
            }

    supervisor_calls = []

    class Supervisor:
        def invoke(self, messages, **_kwargs):
            supervisor_calls.append(json.loads(messages[0].content))
            return _supervisor_report("Documented and linked to an open issue.")

    task = _episode_task(signature)
    result = _run_workflow(
        Runtime(),
        SimpleNamespace(
            knowledge_base=_NeverCalled(),
            github_issue=_NeverCalled(),
            supervisor=Supervisor(),
        ),
        task,
    )

    assert result["routing_metrics"]["code_investigation_available"] is False
    assert result["supervisor_metrics"]["model_invoked"] is True
    assert len(supervisor_calls) == 1
    assert supervisor_calls[0]["knowledge_base_report"]["results"][0][
        "match_kind"
    ] == "exact"
    assert result["supervisor_report"]["actions"] == []


def test_closed_issue_reaches_supervisor_and_records_direct_action():
    signature = "TOOL/grep_file/Permission denied"
    action_results = []

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            return KnowledgeBaseReport(
                lookup_status="success",
                results=[
                    KnowledgeBaseLookup(
                        signature=signatures[0],
                        lookup_status="success",
                        match_kind="exact",
                        page="pages/known.md",
                        issue_number=9,
                        status="open",
                    )
                ],
            ).model_dump(mode="json")

        def prepare_github(self, organization, repository, signatures):
            return {
                "lookup_status": "success",
                "candidate_catalog": [
                    {
                        "issue_number": 9,
                        "state": "closed",
                        "title": "fixed issue",
                    }
                ],
                "results": [
                    {
                        "signature": signatures[0],
                        "candidate_issue_numbers": [9],
                        "signature_marker_issue_numbers": [9],
                    }
                ],
            }

    supervisor_calls = []

    def supervise(messages, **_kwargs):
        supervisor_calls.append(json.loads(messages[0].content))
        action_results.append(
            {
                "action": "update_kb_page",
                "signature": signature,
                "status": "updated",
                "page": "pages/known.md",
            }
        )
        return _supervisor_report("The linked issue is closed; update the KB.")

    task = _episode_task(signature)
    result = _run_workflow(
        Runtime(),
        SimpleNamespace(
            knowledge_base=_NeverCalled(),
            github_issue=_NeverCalled(),
            supervisor=SimpleNamespace(invoke=supervise),
            action_results=action_results,
        ),
        task,
    )

    assert len(supervisor_calls) == 1
    assert result["supervisor_report"]["actions"] == [
        {
            "action": "update_kb_page",
            "status": "updated",
            "signatures": [signature],
            "reference": "pages/known.md",
        }
    ]
    assert result["action_metrics"]["executed_count"] == 1


@pytest.mark.parametrize(
    (
        "provenance",
        "analysis_source",
        "analysis_revision",
        "allowed",
        "reason",
    ),
    [
        ("unknown", None, None, False, "not_required"),
        ("exact", "trace_revision", "a" * 40, True, "not_required"),
        ("missing", "configured_ref", "b" * 40, True, "not_required"),
    ],
)
def test_exact_github_hit_skips_specialist_model_and_reports_code_availability(
    monkeypatch,
    provenance,
    analysis_source,
    analysis_revision,
    allowed,
    reason,
):
    signature = "TOOL/grep_file/Permission denied"
    supervisor_inputs = []

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            return {
                "lookup_status": "success",
                "page_count": 31,
                "results": [
                    {
                        "signature": signatures[0],
                        "lookup_status": "success",
                        "match_kind": "none",
                    }
                ],
            }

        def prepare_github(self, organization, repository, signatures):
            return {
                "lookup_status": "success",
                "candidate_catalog": [
                    {
                        "issue_number": 9,
                        "state": "open",
                        "title": "known issue",
                        "url": "https://github.com/example/repo/issues/9",
                    }
                ],
                "results": [
                    {
                        "signature": signatures[0],
                        "candidate_issue_numbers": [9],
                        "signature_marker_issue_numbers": [9],
                    }
                ],
            }

    def supervise(messages, **_kwargs):
        supervisor_inputs.append(json.loads(messages[0].content))
        return _supervisor_report()

    monkeypatch.setattr(
        "src.agents.workflow.serialize_episode_task",
        lambda _task: "code candidate evidence",
    )

    task = _episode_task(
        signature,
        trace_source_provenance=provenance,
        analysis_source=analysis_source,
        analysis_revision=analysis_revision,
    )
    result = _run_workflow(
        Runtime(),
        SimpleNamespace(
            knowledge_base=_NeverCalled(),
            github_issue=_NeverCalled(),
            code_investigator=SimpleNamespace() if allowed else None,
            supervisor=SimpleNamespace(invoke=supervise),
        ),
        task,
    )

    assert result["kb_metrics"]["model_invoked"] is False
    assert result["github_metrics"]["model_invoked"] is False
    assert supervisor_inputs[0]["code_investigation_available"] is allowed
    assert supervisor_inputs[0]["code_investigation_skip_reason"] == reason


def test_kb_agent_failure_does_not_discard_deterministic_exact_hits():
    exact = "TOOL/grep_file/Known"
    unresolved = "TOOL/grep_file/New"

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            return {
                "lookup_status": "success",
                "results": [
                    {
                        "signature": exact,
                        "lookup_status": "success",
                        "match_kind": "exact",
                        "page": "pages/known.md",
                    },
                    {
                        "signature": unresolved,
                        "lookup_status": "success",
                        "match_kind": "unknown",
                    },
                ],
            }

        def prepare_github(self, organization, repository, signatures):
            return _github_miss(signatures)

    github_report = GitHubReport(
        lookup_status="success",
        results=[
            GitHubLookup(
                signature=signature,
                lookup_status="success",
                match_kind="none",
            )
            for signature in (exact, unresolved)
        ],
    )
    agents = SimpleNamespace(
        knowledge_base=SimpleNamespace(
            invoke=lambda *_args, **_kwargs: [
                SimpleNamespace(type="ai", content="invalid prose")
            ]
        ),
        github_issue=SimpleNamespace(invoke=lambda *_args, **_kwargs: github_report),
        supervisor=SimpleNamespace(
            invoke=lambda *_args, **_kwargs: _supervisor_report(
                "unresolved specialist failure"
            )
        ),
    )
    task = _episode_task(exact, unresolved)
    result = _run_workflow(Runtime(), agents, task)

    report = KnowledgeBaseReport.model_validate(result["kb_report"])
    assert report.lookup_status == "failed"
    assert report.results[0].match_kind == "exact"
    assert report.results[1].lookup_status == "failed"


def test_workflow_invokes_scoped_code_once_before_supervisor(monkeypatch):
    signature = "TOOL/grep_file/New failure"
    code_inputs = []
    supervisor_inputs = []
    monkeypatch.setattr(
        "src.agents.workflow.serialize_episode_task",
        lambda _task: "code candidate evidence",
    )

    class Runtime(_Runtime):
        def prepare_knowledge_base(self, signatures):
            return {
                "lookup_status": "success",
                "results": [
                    {
                        "signature": signatures[0],
                        "lookup_status": "success",
                        "match_kind": "none",
                    }
                ],
            }

        def prepare_github(self, organization, repository, signatures):
            return _github_miss(signatures)

    def investigate(messages, **_kwargs):
        code_inputs.append(json.loads(messages[0].content))
        return CodeInvestigationResponse(
            findings=[
                {
                    "signature_ids": ["s0"],
                    "investigation_status": "confirmed",
                    "root_cause": "source bug",
                    "evidence": [
                        {
                            "path": "src/example.py",
                            "symbol": "run",
                            "finding": "raises this failure",
                        }
                    ],
                }
            ]
        )

    def supervise(messages, **_kwargs):
        supervisor_inputs.append(json.loads(messages[0].content))
        return _supervisor_report("Code report reviewed; no action.")

    task = _episode_task(
        signature,
        analysis_revision="a" * 40,
        analysis_source="configured_ref",
        trace_source_provenance="missing",
    )
    result = _run_workflow(
        Runtime(),
        SimpleNamespace(
            knowledge_base=_NeverCalled(),
            github_issue=_NeverCalled(),
            code_investigator=SimpleNamespace(invoke=investigate),
            supervisor=SimpleNamespace(invoke=supervise),
        ),
        task,
    )

    assert len(code_inputs) == 1
    assert code_inputs[0]["assigned_signatures"] == [
        {"signature_id": "s0", "signature": signature}
    ]
    assert code_inputs[0]["episode_evidence"] == "code candidate evidence"
    assert len(supervisor_inputs) == 1
    code_report = supervisor_inputs[0]["code_investigation_reports"][0]
    assert code_report["signatures"] == [signature]
    assert code_report["analysis_revision"] == "a" * 40
    assert result["supervisor_metrics"]["supervisor_turn_count"] == 1
    assert result["supervisor_metrics"]["code_investigation_invoked"] is True
    assert result["specialist_reports"]["code_investigations"] == [code_report]
    assert result["supervisor_report"]["actions"] == []


def test_structured_specialist_response_rejects_prose_and_preserves_policy_blocks():
    with pytest.raises(AgentResponseError):
        require_structured(
            [SimpleNamespace(type="ai", content="looks fine")],
            GitHubReport,
        )

    with pytest.raises(PolicyBlockedError):
        require_structured(
            [SimpleNamespace(type="ai", content="blocked")],
            GitHubReport,
            policy_block_message="blocked",
        )


@pytest.mark.parametrize("content", ["", [{"type": "reasoning", "reasoning": "No answer yet."}]])
def test_structured_response_reports_token_exhaustion(content):
    response = AIMessage(content=content, response_metadata={"finish_reason": "length"})
    with pytest.raises(AgentResponseError, match="CodeInvestigationResponse.*output token limit"):
        require_structured([response], CodeInvestigationResponse)
    # finish_reason=length alone is not an error when the content is a complete, valid answer.
    valid = CandidateDecisionReport(results=[{"signature_id": "s0"}])
    response.content = valid.model_dump_json()
    assert require_structured([response], CandidateDecisionReport) == valid


@pytest.mark.parametrize("uncertainty", [None, "The available evidence cannot settle the match."])
def test_kb_confident_miss_and_genuine_uncertainty_keep_distinct_routing(tmp_path, uncertainty):
    store = KnowledgeBaseStore(InMemoryFilesystemDriver())
    _add_page(store, slug="other", signature="TOOL/grep_file/File too large")
    runtime = TriageToolRuntime(_GitHub(), store, is_dry_run=True)
    decision = CandidateDecisionReport(results=[{
        "signature_id": "s0", "candidate_id": None,
        "evidence": "The candidate describes a different failure.",
        "uncertainty": uncertainty,
    }])
    investigation = CodeInvestigationResponse(findings=[{
        "signature_ids": ["s0"], "investigation_status": "insufficient",
        "uncertainty": "Source evidence is inconclusive.",
    }])
    result = _run_workflow(
        runtime,
        SimpleNamespace(
            knowledge_base=SimpleNamespace(invoke=lambda *_args, **_kwargs: decision),
            github_issue=_NeverCalled(),
            code_investigator=SimpleNamespace(invoke=lambda *_args, **_kwargs: investigation),
            supervisor=SimpleNamespace(invoke=lambda *_args, **_kwargs: _supervisor_report()),
        ),
        _episode_task("TOOL/grep_file/Permission denied", analysis_revision="a" * 40),
    )
    assert result["kb_metrics"]["model_invoked"] is True
    assert result["kb_report"]["lookup_status"] == ("failed" if uncertainty else "success")
    assert result["code_metrics"]["model_invoked"] is (uncertainty is None)
