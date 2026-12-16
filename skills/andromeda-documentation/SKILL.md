---
name: andromeda-documentation
description: Official reference documentation for the Andromeda framework, bundled as browsable markdown. Load this when investigating or building on Andromeda-based code and you need to understand a construct — agents, supervisors, teams, ensembles, workspace agents, workflows (WorkflowBuilder and the YAML/JSON runner), managed runtimes, models, tools, middleware, guardrails, retrieval, MCP, Langfuse tracing, the 1.2.x migration, or the package API. After loading, read the specific file with read_skill_file.
---

# Andromeda Documentation

Andromeda is a multi-agent orchestration framework built on LangGraph and
LangChain — it coordinates models, tools, and workflows to run complex tasks and
produce structured output. This skill bundles the **full official Andromeda
documentation** as markdown under `references/`; use it to understand any
Andromeda construct you encounter while reading or investigating Andromeda-based
code.

## Andromeda in brief

- **Agents & orchestration** — a single `Agent`; a `Supervisor` that routes to
  specialist agents; a `Team` with an adaptive workspace supervisor and optional
  members; an `Ensemble` for independent approaches to one request; and a
  `WorkspaceAgent`, a long-horizon supervisor bound to a workspace session with
  file/shell tools.
- **Two workflow systems** — `WorkflowBuilder` (Python-first, LangGraph-backed
  graphs) and YAML/JSON dependency graphs discovered by `AndromedaRunner` from
  `.andromeda/workflows`. Pick one owner per workflow.
- **Managed execution** — `ManagedRuntime` packages and executes importable
  programmatic applications locally or on AWS AgentCore and Azure Foundry.
- **Cross-cutting capabilities** — `ModelConfig` for provider selection; tool
  registration (LangChain + MCP); opt-in middleware (tool errors, summarization,
  human approval, screening); workspace policies for file/shell scoping and
  isolation; retrieval as a separate service layer; and optional Langfuse
  tracing.

## References

The complete Andromeda documentation is bundled under `references/`. When this
skill loads, every file below is listed for you; read any of them with
`read_skill_file`.

### Start here

- [Overview](references/overview.md)
- [Installation](references/installation.md)
- [Quickstart](references/quickstart.md)
- [Andromeda 1.2.x migration guide](references/andromeda_1_2_x_migration_guide.md)

### Build

#### Basic Concepts

- [Models](references/basic_concepts/models.md)
- [Agents](references/basic_concepts/agents.md)
- [Tools](references/basic_concepts/tools.md)
- [Supervisors](references/basic_concepts/supervisors.md)
- [Teams](references/basic_concepts/teams.md)
- [Ensembles](references/basic_concepts/ensembles.md)
- [Workspace agents](references/basic_concepts/workspace_agents.md)
- [Workflow Builder](references/basic_concepts/workflow_builder.md)
- [YAML and JSON runner workflows](references/basic_concepts/yaml_and_json_runtime_workflows.md)
- [Using Configuration](references/basic_concepts/using_configuration.md)

#### Advanced Concepts

- [Structured Outputs](references/advanced_concepts/structured_outputs.md)
- [Streaming Patterns](references/advanced_concepts/streaming_patterns.md)
- [Middleware](references/advanced_concepts/middleware.md)
- [Retrievers](references/advanced_concepts/retrievers.md)
- [Guardrails](references/advanced_concepts/guardrails.md)
- [Debugging Workflows](references/advanced_concepts/debugging_workflows.md)
- [Managed Runtimes](references/advanced_concepts/managed_runtimes.md)

#### Integrations

- [Databricks Model Serving](references/integrations/databricks_model_serving.md)
- [GitHub Copilot Models](references/integrations/github_copilot_models.md)
- [ChatGPT / Codex Models](references/integrations/chatgpt_codex_models.md)
- [Langfuse Tracing and Evaluation](references/integrations/langfuse_tracing_and_evaluation.md)
- [Model Context Protocol (MCP)](references/integrations/model_context_protocol.md)
- [Skills](references/integrations/skills.md)

#### Command-line interface (CLI)

- [Command-line interface (CLI)](references/command_line_interface.md)

### Operate and govern

- [Architecture](references/architecture.md)
- [Governance & Responsible AI](references/governance_and_responsible_ai.md)

### Reference

- [Examples](references/examples.md)

#### API Reference

- [andromeda package](references/api_reference/andromeda_package/andromeda_package.md)
  - [andromeda.config package](references/api_reference/andromeda_package/andromeda_config_package.md)
  - [andromeda.core package](references/api_reference/andromeda_package/andromeda_core_package.md)
  - [andromeda.ports package](references/api_reference/andromeda_package/andromeda_ports_package.md)
  - [andromeda.reporting package](references/api_reference/andromeda_package/andromeda_reporting_package.md)
  - [andromeda.retrievers package](references/api_reference/andromeda_package/andromeda_retrievers_package.md)
  - [andromeda.runtime package](references/api_reference/andromeda_package/andromeda_runtime_package.md)
  - [andromeda.tools package](references/api_reference/andromeda_package/andromeda_tools_package.md)
  - [andromeda.utils package](references/api_reference/andromeda_package/andromeda_utils_package.md)
  - [andromeda.workspace package](references/api_reference/andromeda_package/andromeda_workspace_package.md)

#### Changelog

- [Changelog](references/changelog.md)

#### Proprietary notice

- [Proprietary notice](references/proprietary_notice.md)
