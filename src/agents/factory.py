"""Builds the fresh set of agents each episode runs with.

TriageAgentConfigs loads each role's model and middleware settings from
config/config.yaml. AgentFactory.build_agents then creates, for one episode, the KB
specialist, the GitHub specialist, the read-only code investigator, the supervisor
(with its three write tools and the middleware that orders issue and KB writes),
and the optional decision-model severity scorer. Nothing is reused across episodes, so no
conversation state leaks from one to the next.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from andromeda.config import AgentConfig, WorkspaceAgentConfig
from andromeda.config.yaml_utils import yaml_load
from andromeda.core import Agent, WorkspaceAgent
from andromeda.core.middleware import SkillsMiddleware
from andromeda.workspace import WorkspaceSession
from langchain.agents.middleware import ToolCallLimitMiddleware, after_agent, wrap_tool_call
from langchain_core.messages import ToolMessage
from pydantic import BaseModel

from src.agents.prompts import (
    CODE_INVESTIGATION_WORKSPACE_AGENT_PROMPT,
    GITHUB_ISSUE_AGENT_PROMPT,
    KNOWLEDGE_BASE_AGENT_PROMPT,
    SUPERVISOR_AGENT_PROMPT,
)
from src.data.severity import SeverityScorer
from src.data.data_models import (
    CandidateDecisionReport,
    CodeInvestigationResponse,
    SupervisorDecision,
)
from src.config.settings import SOURCE_ROOT
from src.tools.tool import TriageToolRuntime


_TOOL_INPUT_ERROR = (
    "Invalid tool arguments. Include every required field (read_file requires path) "
    "and use the JSON types from the tool schema, then retry once."
)
_ISSUE_INPUT_ERROR = (
    "Invalid github_create_issue arguments. signatures must be a JSON array of "
    "exact signatures from this episode. This issue action is rejected; do not retry."
)


def _handle_validation_errors(tools: list[Any]) -> list[Any]:
    """Return tools that report model argument mistakes without raising."""

    for tool in tools:
        if hasattr(tool, "handle_validation_error"):
            tool.handle_validation_error = _TOOL_INPUT_ERROR
    return tools


class TriageAgentConfigs(BaseModel):
    """Per-role agent settings from config.yaml, shared by every project."""

    knowledge_base: AgentConfig
    github_issue: AgentConfig
    code_investigator: WorkspaceAgentConfig
    supervisor: AgentConfig

    @classmethod
    def load(cls, path: Path) -> "TriageAgentConfigs":
        payload = yaml_load(path.read_text(encoding="utf-8"))
        agents = payload.get("agents", {})
        return cls.model_validate(
            {
                "knowledge_base": AgentConfig.load_from_config(agents.get("knowledge_base"), source=path),
                "github_issue": AgentConfig.load_from_config(agents.get("github_issue"), source=path),
                "code_investigator": WorkspaceAgentConfig.load_from_config(agents.get("code_investigator"), source=path),
                "supervisor": AgentConfig.load_from_config(payload.get("supervisor"), source=path),
            }
        )


@dataclass(frozen=True)
class EpisodeAgents:
    knowledge_base: Agent
    github_issue: Agent
    code_investigator: WorkspaceAgent | None
    supervisor: Agent
    severity: SeverityScorer | None
    action_results: list[dict[str, Any]]
    action_context: dict[str, Any]


class CodeInvestigatorWorkspaceAgent(WorkspaceAgent):
    """A WorkspaceAgent that only reads the checked-out source: the SDK's delegation
    tools, prompt additions, and context editing are all switched off."""

    def _build_system_prompt(self, *, extended_prompt: str) -> str:
        return extended_prompt

    def make_supervisor_tools(
        self, agents: list[Any], required_plan: bool = False
    ) -> list[Any]:
        # This specialist has no delegates or planning responsibilities.
        return []

    def _configure_middleware(
        self, config: WorkspaceAgentConfig, workspace_path: Any
    ) -> None:
        # Keep configured middleware and skills; do not add SDK context editing.
        pass


class AgentFactory:
    """Build a fresh specialist team for each episode."""

    def __init__(
        self,
        configs: TriageAgentConfigs,
        tool_runtime: TriageToolRuntime,
    ) -> None:
        self.configs = configs
        self.tool_runtime = tool_runtime
        # Decision-1.1 on the agents' gateway; None without LAMBDA_API_BASE (rules only).
        self.severity_scorer = SeverityScorer.from_environment()
        self.policy_block_message = (
            configs.supervisor.middleware.guardrails.blocked_message
        )

    @classmethod
    def from_file(
        cls,
        config_path: Path,
        tool_runtime: TriageToolRuntime,
    ) -> "AgentFactory":
        return cls(TriageAgentConfigs.load(config_path), tool_runtime)

    def build_agents(
        self,
        kb_session: WorkspaceSession,
        code_session: WorkspaceSession,
        *,
        code_investigation_available: bool,
        signature_trace_ids: dict[str, str | None],
    ) -> EpisodeAgents:
        """Create one episode's agents. The KB and code workspace sessions belong to the calling lane."""

        kb_workspace_tools = kb_session.tools()
        kb_tools = _handle_validation_errors(
            [kb_workspace_tools[name] for name in ("read_file", "grep_file")]
        )
        kb_config = self.configs.knowledge_base.model_copy(
            deep=True,
            update={
                "prompt": KNOWLEDGE_BASE_AGENT_PROMPT,
                "tools": kb_tools,
                "response_format": CandidateDecisionReport,
            },
        )
        knowledge_base = Agent(kb_config)

        github_config = self.configs.github_issue.model_copy(
            deep=True,
            update={
                "prompt": GITHUB_ISSUE_AGENT_PROMPT,
                "tools": [],
                "response_format": CandidateDecisionReport,
            },
        )
        github_issue = Agent(github_config)

        code_base = self.configs.code_investigator.model_copy(deep=True)
        code_base.middleware.custom.append(
            SkillsMiddleware(
                backend="filesystem",
                repo_root=SOURCE_ROOT.parent,
                sources=["skills"],
            )
        )
        code_tools = _handle_validation_errors(
            list(code_session.tools(read_only=True, enable_shell=False).values())
        )
        code_config = code_base.model_copy(
            deep=True,
            update={
                "prompt": CODE_INVESTIGATION_WORKSPACE_AGENT_PROMPT,
                "tools": [*code_tools, *code_base.tools],
                "response_format": CodeInvestigationResponse,
                "read_only": True,
                "enable_planning": False,
                "allow_async_tasks": False,
            }
        )
        code_investigator = (
            CodeInvestigatorWorkspaceAgent(code_config, session=code_session, min_agents=0)
            if code_investigation_available else None
        )

        action_results: list[dict[str, Any]] = []
        action_context: dict[str, Any] = {}

        @after_agent
        def capture_supervisor_messages(state, runtime):
            # invoke() returns only the structured decision; keep the raw messages so the
            # workflow can detect guardrail blocks and count supervisor turns.
            action_context["supervisor_messages"] = list(state["messages"])

        @wrap_tool_call
        def wait_for_issue_result(request, handler):
            if request.tool_call["name"] == "kb_add_page":
                last_ai = next((m for m in reversed(request.state["messages"]) if m.type == "ai"), None)
                if "github_create_issue" in {call["name"] for call in getattr(last_ai, "tool_calls", [])}:
                    return ToolMessage(
                        content="KB write rejected: wait for github_create_issue, then use its returned issue number and repository in a separate turn.",
                        tool_call_id=request.tool_call["id"], status="error",
                    )
            return handler(request)

        action_tools = _handle_validation_errors(
            self.tool_runtime.build_supervisor_tools(
                signature_trace_ids,
                action_results,
                action_context,
            )
        )
        for action_tool in action_tools:
            if getattr(action_tool, "name", None) == "github_create_issue":
                action_tool.handle_validation_error = _ISSUE_INPUT_ERROR
        supervisor_config = self.configs.supervisor.model_copy(deep=True)
        supervisor_config.middleware.custom.append(
            ToolCallLimitMiddleware(
                tool_name="github_create_issue",
                run_limit=1,
                exit_behavior="continue",
            )
        )
        supervisor_config.middleware.custom.append(capture_supervisor_messages)
        supervisor_config.middleware.custom.append(wait_for_issue_result)
        supervisor_config = supervisor_config.model_copy(
            update={
                "prompt": SUPERVISOR_AGENT_PROMPT,
                "tools": action_tools,
                "response_format": SupervisorDecision,
            }
        )
        supervisor = Agent(supervisor_config)
        return EpisodeAgents(
            knowledge_base=knowledge_base,
            github_issue=github_issue,
            code_investigator=code_investigator,
            supervisor=supervisor,
            severity=self.severity_scorer,
            action_results=action_results,
            action_context=action_context,
        )
