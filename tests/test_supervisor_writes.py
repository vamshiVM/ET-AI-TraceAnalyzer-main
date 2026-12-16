"""Supervisor write gates with deterministic model turns and real tools: evidence
blockers force a deferral, and issue/KB writes happen in order."""

from contextlib import ExitStack
from importlib.resources import files
from types import SimpleNamespace

from andromeda import HumanMessage
from andromeda.core import Agent
from andromeda.tools.vfs_filesystem import InMemoryFilesystemDriver
from andromeda.workspace import PostgresVFSSettings, WorkspacePolicy, WorkspaceSession
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
import pytest

from src.agents.factory import AgentFactory
from src.agents.workflow import _required_evidence, build_episode_workflow
from src.data.data_models import EpisodeTask
from src.tools.tool import GitHubApiGateway, KnowledgeBaseStore, TriageToolRuntime


SIGNATURE = "TOOL/test/Test"


def call(name, args, call_id="call"):
    return AIMessage(content="", tool_calls=[{
        "name": name, "args": args, "id": call_id, "type": "tool_call",
    }])


def decision(outcome="no_action"):
    return call("SupervisorDecision", {
        "summary": "Reviewed evidence", "decisions": [{
            "signatures": [SIGNATURE], "outcome": outcome,
            "status": "confirmed", "rationale": "Reports reviewed",
        }],
    }, "decision")


class Model(BaseChatModel):
    responses: list = Field(default_factory=list)
    seen: list = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "follow-up-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        self.seen.append(messages)
        assert self.responses, "Unexpected agent invocation"
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return ChatResult(generations=[ChatGeneration(message=response)])


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("LAMBDA_API_BASE", "https://model.invalid/v1")
    monkeypatch.setenv("LAMBDA_API_KEY", "test")
    models = [Model() for _ in range(4)]
    created = []

    def get_model(model_config):
        model = models[len(created)]
        created.append(model)
        return model

    monkeypatch.setattr("andromeda.core.agent.get_chat_model", get_model)
    driver = InMemoryFilesystemDriver()
    runtime = TriageToolRuntime(
        GitHubApiGateway("example", "repo", None), KnowledgeBaseStore(driver),
        is_dry_run=True, model_concurrency=1,
    )
    (tmp_path / "source.py").write_text("raise ValueError('failed')\n")
    factory = AgentFactory.from_file(files("src.config").joinpath("config.yaml"), runtime)
    with WorkspaceSession.create(
        backend="postgres_vfs",
        settings=PostgresVFSSettings(driver=driver),
        policy=WorkspacePolicy(read_only=True),
    ) as kb_session, WorkspaceSession.create(
        backend="local_fs", root=tmp_path, policy=WorkspacePolicy(read_only=True),
    ) as code_session, ExitStack() as stack:
        agents = factory.build_agents(
            kb_session, code_session, code_investigation_available=True,
            signature_trace_ids={SIGNATURE: "trace"},
        )
        stack.callback(agents.code_investigator.close)
        assert type(agents.supervisor) is Agent
        yield SimpleNamespace(
            agents=agents, runtime=runtime, models=models, created=created,
            supervisor=models[3], tmp_path=tmp_path, driver=driver,
        )


def execute(app, monkeypatch, *, closed=False):
    monkeypatch.setattr("src.agents.workflow.serialize_episode_task", lambda task: "Trace evidence for " + SIGNATURE)
    monkeypatch.setattr(app.runtime, "prepare_knowledge_base", lambda _: {
        "lookup_status": "success", "results": [{
            "signature": SIGNATURE, "lookup_status": "success", "match_kind": "exact",
            "page": "known.md", "status": "open", "issue_number": 42,
            "issue_repository": "example/repo", "documented_evidence": "Known failure",
        }],
    })
    monkeypatch.setattr(app.runtime, "prepare_github", lambda *_: {
        "candidate_catalog": [{"issue_number": 42, "state": "closed" if closed else "open", "title": "Known failure"}],
        "results": [{"signature": SIGNATURE, "candidate_issue_numbers": [42], "signature_marker_issue_numbers": [42]}],
    })
    task = EpisodeTask(
        similarity_group_id="group", target_organization="example", target_repository="repo",
        episodes=[{"signature": SIGNATURE}], analysis_revision="a" * 40,
        analysis_source="trace_revision", trace_source_provenance="exact",
    )
    return build_episode_workflow(
        app.agents, app.runtime, task=task, thread_id="episode",
        metadata={"test": True},
    ).execute(state={})


def test_consistent_reports_decide_directly(application, monkeypatch):
    application.supervisor.responses = [decision()]
    result = execute(application, monkeypatch)
    assert result["supervisor_report"]["decisions"][0]["outcome"] == "no_action"
    assert len(application.created) == 4
    assert not application.models[2].seen  # Code investigation is skipped: the KB lookup matched.


@pytest.mark.parametrize("dry_run", [False, True])
def test_issue_and_kb_writes_wait_for_the_returned_issue(application, monkeypatch, dry_run):
    app = application
    app.runtime.is_dry_run = dry_run
    gateway = GitHubApiGateway("example", "issues", None)
    app.runtime._issue_github = gateway
    app.runtime.issue_repository = "issues"
    created = []

    def create_issue(title, body, labels=None):
        created.append(title)
        return {"number": 35, "html_url": "https://github.com/example/issues/issues/35"}

    monkeypatch.setattr(gateway, "list_issues", lambda: [])
    monkeypatch.setattr(gateway, "create_issue", create_issue)
    kb_args = {
        "slug": "test", "title": "Test", "signatures": [SIGNATURE],
        "issue_repository": "example/issues", "issue_number": 0,
        "status": "open", "tags": "test", "body": "Evidence", "summary": "Evidence",
    }
    issue = call("github_create_issue", {"signatures": [SIGNATURE], "title": "Test", "body": "Evidence"}, "issue")
    premature = call("kb_add_page", kb_args, "premature")
    app.supervisor.responses = [
        AIMessage(content="", tool_calls=issue.tool_calls + premature.tool_calls),
        call("kb_add_page", {**kb_args, "issue_number": 36}, "wrong-number"),
        call("kb_add_page", {**kb_args, "issue_number": 0 if dry_run else 35, "issue_repository": "example/repo"}, "wrong-repo"),
        call("kb_add_page", {**kb_args, "issue_number": 0 if dry_run else 35}, "linked"),
        decision("create_issue_and_add_kb"),
    ]

    app.agents.supervisor.invoke([HumanMessage(content="Create the issue and its linked KB page.")])

    assert created == ([] if dry_run else ["[repo] Test"])
    assert [a["action"] for a in app.agents.action_results] == ["create_issue", "add_kb_page"]
    assert all(a["status"] == ("dry_run" if dry_run else "created") for a in app.agents.action_results)
    messages = {m.tool_call_id: m for m in app.supervisor.seen[-1] if m.type == "tool"}
    assert "separate turn" in messages["premature"].content
    assert "returned issue" in messages["wrong-number"].content
    assert "returned issue" in messages["wrong-repo"].content
    if dry_run:
        assert not app.driver.exists("/pages")
    else:
        record = app.runtime._knowledge_base.lookup_exact(SIGNATURE)
        assert record["issue_number"] == 35
        assert record["issue_url"] == "https://github.com/example/issues/issues/35"


def test_status_conflict_blocks_writes_and_defers(application, monkeypatch):
    app = application
    app.supervisor.responses = [
        call("kb_update_page", {"signature": SIGNATURE, "status": "fixed"}), decision(),
    ]
    result = execute(app, monkeypatch, closed=True)
    assert not app.agents.action_results
    assert result["supervisor_report"]["decisions"][0]["outcome"] == "defer"
    assert any(m.type == "tool" and "Required evidence unresolved" in m.content for m in app.supervisor.seen[-1])


def test_required_evidence_distinguishes_failure_miss_and_repository_identity():
    task = EpisodeTask(similarity_group_id="g", target_organization="example", target_repository="repo", episodes=[])
    kb = {"signature": SIGNATURE, "lookup_status": "success", "match_kind": "exact", "issue_number": 42, "issue_repository": "other/repo", "status": "open"}
    gh = {"signature": SIGNATURE, "lookup_status": "success", "match_kind": "signature_marker", "issue_number": 42, "state": "closed"}
    state = {"kb_report": {"results": [kb]}, "github_report": {"results": [gh]}, "code_reports": []}
    assert not _required_evidence(state, task)
    kb["issue_repository"] = "example/repo"
    assert ["disagree" in g["gap"] for g in _required_evidence(state, task)] == [True]
    kb.update(issue_number=None, match_kind="none")
    gh.update(issue_number=None, match_kind="none")
    assert ["Both lookups missed" in g["gap"] for g in _required_evidence(state, task)] == [True]
    state["code_reports"] = [{"signatures": [SIGNATURE], "investigation_status": "confirmed"}]
    assert not _required_evidence(state, task)
    kb.update(lookup_status="failed", match_kind="unknown")
    assert [g["gap"] for g in _required_evidence(state, task)] == ["Knowledge-base lookup failed; unknown is not a confident no-match."]

