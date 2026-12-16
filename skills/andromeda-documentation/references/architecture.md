# Architecture

Andromeda is organized as a set of composable layers. Applications can
use one layer without adopting every higher-level orchestration pattern.

## System map

<div class="interactive-svg"
overview-src="/_static/diagrams/system-overview-overview.svg"
api-src="/_static/diagrams/system-overview-api.svg"
full-src="/_static/diagrams/system-overview-full.svg" initial-view="api"
toggle-label="System map"
alt="Complete UML class diagram of all public Andromeda classes and their relationships."
align="center" width="100%">

*For illustrative purposes only.*

</div>

Entry points are a Python application, the `andromeda` CLI, or
`.andromeda` YAML/JSON definitions.

## Reading the UML diagrams

The focused diagrams below limit the canvas to one aspect of Andromeda.

For runtime order and state changes, follow the relevant guide: the
`agent loop <basic_concepts/agents>`,
`supervisor delegation <basic_concepts/supervisors>`,
`middleware checkpoints <advanced_concepts/middleware>`, or the
`workspace boundary <basic_concepts/workspace-agents>`.

The diagrams use:

- A hollow triangle for inheritance
- A hollow diamond for shared aggregation
- Labelled solid lines for associations
- Dashed lines for dependencies

## Package boundaries

`andromeda.config`  
Pydantic configuration models plus YAML/JSON loading, environment
interpolation, tool resolution, and MCP registration.

`andromeda.core`  
Agents, supervisors, planning, teams, workspace agents, middleware, and
the Python workflow engine.

`andromeda.runtime`  
Discovery, registry, validation, construction, and execution of named
YAML/JSON agents and workflows.

`andromeda.workspace`  
Session lifecycle, policies, provider settings, seeds, backend
capability validation, and sandbox/provider implementations.

`andromeda.tools`  
Tool registry, built-in search/context tools, filesystem and shell
factories, MCP adapters, VFS tools, image viewing, and domain-specific
factories.

`andromeda.retrievers` (and `andromeda.ports`)  
Corpus configuration, ingestion, retrieval services, rerankers, graph
expansion, and vendored FAISS/OpenSearch/BM25-compatible components.

`andromeda.reporting`  
Optional report planning/writing, sufficiency checks, and Mermaid
output.

`andromeda.utils`  
Model construction, message normalization, provider adapters, logging,
ignore rules, secure in-memory token storage, and shared schemas.

## Core orchestration

`Agent` is the base model-and-tools abstraction. `Supervisor` extends it
with delegation and planning tools. `WorkspaceAgent` extends
`Supervisor` with a workspace session and long-horizon middleware.
`Team` is composition, not a subclass: it builds planner, supervisor,
workers, optional reporting, and a temporary shared workspace into a
LangGraph workflow.

<div class="interactive-svg"
overview-src="/_static/diagrams/core-orchestration-overview.svg"
api-src="/_static/diagrams/core-orchestration-api.svg"
full-src="/_static/diagrams/core-orchestration-full.svg"
initial-view="api" toggle-label="Core orchestration"
alt="UML API diagram of agents, teams, and reporting." align="center"
width="100%">

Agent hierarchy, team composition, reporting, and their public entry
points. See `basic_concepts/agents`, `basic_concepts/supervisors`, and
`basic_concepts/teams` for more information.

</div>

This distinction affects lifecycle. Agents carry memory; supervisors
carry background task state; workspace agents own a plan and a session;
teams own a compiled workflow and temporary tool provisioning.

## Python workflow execution

There are two workflow systems (for now... we will be combining them
sometime in the near future), and this is the first of them. **Python
workflow execution** (`andromeda.core.workflow`) is the engine an
application drives from code. **Runtime discovery and execution**
(`andromeda.runtime`, further down this page) is the layer that finds a
YAML/JSON definition on disk and runs it.

<div class="interactive-svg"
overview-src="/_static/diagrams/workflow-engine-overview.svg"
api-src="/_static/diagrams/workflow-engine-api.svg"
full-src="/_static/diagrams/workflow-engine-full.svg" initial-view="api"
toggle-label="Python workflow execution"
alt="UML API diagram of workflow construction, execution, and checkpointing."
align="center" width="100%">

`WorkflowBuilder` extends `WorkflowBase`; a run carries an
`ExecutionContext` and returns a `WorkflowResult`. See
`basic_concepts/workflow-builder` for more information.

</div>

`WorkflowBuilder` records named nodes, routing rules, branches, retries,
timeouts, checkpoints, and evaluators. It compiles them into a LangGraph
state graph. A step receives shared state and normally returns a mapping
of updates. Parallel branches rely on the state schema's merge
semantics; conflicting writes must be designed explicitly.

Sync and async entry points are both available.

## Middleware and guardrails

Middleware adds targeted behaviour around model and tool execution:
prompt and compliance checks, privacy controls, tool-call repair, skill
discovery, and human-in-the-loop scaffolding. The diagram also includes
the encrypted token store used by the middleware that needs short-lived
credentials.

<div class="interactive-svg"
overview-src="/_static/diagrams/middleware-overview.svg"
api-src="/_static/diagrams/middleware-api.svg"
full-src="/_static/diagrams/middleware-full.svg" initial-view="api"
toggle-label="Middleware and guardrails"
alt="UML API diagram of guardrail, privacy, tooling, and secure-token middleware."
align="center" width="100%">

Guardrail, privacy, and tooling middleware with secure-storage
collaborators. See `advanced_concepts/middleware` and
`advanced_concepts/guardrails` for more information.

</div>

Skill discovery is middleware too, but with its own state channel:
activation persists in agent state, so which skills are open survives
across turns of a thread rather than being recomputed per call.

<div class="interactive-svg"
overview-src="/_static/diagrams/skills-middleware-overview.svg"
api-src="/_static/diagrams/skills-middleware-api.svg"
full-src="/_static/diagrams/skills-middleware-full.svg"
initial-view="api" toggle-label="Skills middleware"
alt="UML API diagram of skill metadata, skills state, and the skills middleware."
align="center" width="100%">

Skill metadata, the state channel that records activation, and the
middleware that reads both. See `integrations/skills` for more
information.

</div>

## Runtime discovery and execution

This is the second of the two workflow systems compared under [Python
workflow execution](#python-workflow-execution) above: the one that runs
YAML definitions it finds on disk rather than graphs an application
builds in code.

<div class="interactive-svg"
overview-src="/_static/diagrams/runtime-overview.svg"
api-src="/_static/diagrams/runtime-api.svg"
full-src="/_static/diagrams/runtime-full.svg" initial-view="api"
toggle-label="Runtime discovery and execution"
alt="UML API diagram of runtime discovery, registry resolution, and validation."
align="center" width="100%">

The runtime context discovers definitions and the registry resolves
them. See `basic_concepts/runtime-workflows` and `cli-usage` for more
information.

</div>

`AndromedaRuntime.discover()` builds a `RuntimeContext` from a project
`.andromeda` root and, by default, a global `~/.andromeda` root. A
`RunnableRegistry` resolves agent/workflow names and surfaces ambiguity
rather than silently choosing a scope.

Runtime workflow edges are dependencies. The engine plans topological
stages, renders all inputs against a stage snapshot, executes ready
nodes concurrently, then applies results in YAML declaration order. An
edge-less workflow remains a sequential compatibility chain.

<div class="interactive-svg"
overview-src="/_static/diagrams/runtime-workflows-overview.svg"
api-src="/_static/diagrams/runtime-workflows-api.svg"
full-src="/_static/diagrams/runtime-workflows-full.svg"
initial-view="api" toggle-label="Runtime workflow definitions"
alt="UML API diagram of runtime workflow nodes, definitions, the function resolver, and execution results."
align="center" width="100%">

The classes a YAML workflow becomes: `WorkflowDefinition` holds the
parsed nodes, `WorkflowFunctionResolver` is the trust boundary around
function nodes, and `RuntimeWorkflow` executes the stages. See
`basic_concepts/runtime-workflows` for more information.

</div>

Function nodes import trusted Python modules inside the workflow bundle.
Path containment prevents a module reference from escaping the bundle,
but module import executes arbitrary Python and is therefore a trust
boundary. A module is loaded once per workflow run; parallel functions
from that module share globals.

Runtime agent nodes receive workflow- and node-qualified cached
instances. `AndromedaRuntime` protects its build caches with a
re-entrant lock and releases built objects through `close()`.

The diagram shows collaborators, not failure modes.
`RunnableNotFoundError`, `RunnableAmbiguousError`, `AgentBuildError`,
and `RunError` are listed in `api_reference/andromeda.runtime`.

## Workspace architecture

<div class="interactive-svg"
overview-src="/_static/diagrams/workspace-overview.svg"
api-src="/_static/diagrams/workspace-api.svg"
full-src="/_static/diagrams/workspace-full.svg" initial-view="api"
toggle-label="Workspace architecture"
alt="Focused UML overview of workspace capabilities and policies."
align="center" width="100%">

Workspace capabilities constrain policies, settings, provider contracts,
implementations, seeds, and session lifecycle. See
`basic_concepts/workspace-agents` for more information.

</div>

`WorkspaceSession` combines four concerns:

1.  A backend/provider that owns storage and execution.
2.  `WorkspacePolicy` and nested file/shell limits.
3.  Optional file, directory, Git, or backend-specific seeds.
4.  A tool profile that determines which file/shell tools are exposed.

<div class="interactive-svg"
overview-src="/_static/diagrams/workspace-session-overview.svg"
api-src="/_static/diagrams/workspace-session-api.svg"
full-src="/_static/diagrams/workspace-session-full.svg"
initial-view="api" toggle-label="Workspace session and seeds"
alt="UML API diagram of workspace session lifecycle, the seed hierarchy, the toolset, and the sandbox providers."
align="center" width="100%">

The session itself, its lifecycle methods, the seed hierarchy applied
before a run, and the sandbox providers that supply isolation. See
`basic_concepts/workspace-agents` for more information.

</div>

The policy is an authority filter, while the provider is the isolation
mechanism. A path allowlist on `local_fs` does not sandbox a subprocess.
Similarly, a direct-command deny list does not constrain executables
launched by an allowed interpreter or shell. Production isolation must
come from the host, container, VM, network, identity, and storage
controls appropriate to the threat model.

Workspace ownership is explicit. Caller-created sessions are
caller-owned. Auto-created workspace-agent sessions are agent-owned.
Cleanup terminates tracked background processes before destroying an
owned provider/root.

## Configuration data flow

<div class="interactive-svg"
overview-src="/_static/diagrams/configuration-overview.svg"
api-src="/_static/diagrams/configuration-api.svg"
full-src="/_static/diagrams/configuration-full.svg" initial-view="api"
toggle-label="Configuration data flow"
alt="Focused UML overview of orchestration configuration models."
align="center" width="100%">

Configuration models compose agents, planners, supervisors, workspaces,
models, and reporting. See `basic_concepts/configuration` for more
information.

</div>

Configuration loaders can perform more than schema validation:

``` text
YAML/JSON
   -> ${ENV_VAR} interpolation
   -> built-in/custom tool-name resolution
   -> optional MCP server registration
   -> Pydantic validation
   -> runtime object construction
```

Load only trusted configuration. MCP registration may start/connect to
external servers, and resolving a tool name makes that tool available to
the configured agent. Runtime workflow function modules execute at
import time.

<div class="interactive-svg"
overview-src="/_static/diagrams/configuration-controls-overview.svg"
api-src="/_static/diagrams/configuration-controls-api.svg"
full-src="/_static/diagrams/configuration-controls-full.svg"
initial-view="api"
toggle-label="Validation, middleware and loading configuration"
alt="Focused UML overview of validation, guardrail pattern, middleware, MCP server, and YAML loader configuration models."
align="center" width="100%">

The models behind the steps above: guardrail pattern sets, middleware
selection, MCP server declarations, and the YAML loader and dumper. See
`basic_concepts/configuration` and `integrations/mcp-servers` for more
information.

</div>

## Model providers

These adapters are Andromeda's additions to the LangChain provider
ecosystem. Every provider LangChain already supports remains available
through `ModelConfig(provider=...)`, which falls through to LangChain's
own `init_chat_model` / `init_embeddings`.

<div class="interactive-svg"
overview-src="/_static/diagrams/model-providers-overview.svg"
api-src="/_static/diagrams/model-providers-api.svg"
full-src="/_static/diagrams/model-providers-full.svg" initial-view="api"
toggle-label="Model providers"
alt="UML class diagram of GitHub Copilot, OpenAI Codex, and OpenAI response model adapters, and the langtils module that constructs them."
align="center" width="100%">

The four classes above are the Andromeda-authored adapters.
`andromeda.utils.langtils` is the package that builds them. See
`basic_concepts/models`, `integrations/github-copilot`, and
`integrations/openai-codex` for more information.

</div>

See `basic_concepts/models` for choosing between them.

## Tools

Tools are what Andromeda agents use to read, write, search, call MCP
servers, or run workspace-scoped operations. Filesystem, shell, VFS,
toolkit, and MCP classes share the same tooling surface while preserving
the permissions and lifecycle of their owning workspace or runtime.

<div class="interactive-svg"
overview-src="/_static/diagrams/tools-overview.svg"
api-src="/_static/diagrams/tools-api.svg"
full-src="/_static/diagrams/tools-full.svg"
tools-src="/_static/diagrams/tools-tools.svg" initial-view="api"
toggle-label="Tools"
alt="UML API diagram of filesystem, shell, MCP, and toolkit integrations."
align="center" width="100%">

Built-in tool factories and runtime adapters, including filesystem and
shell implementations, MCP runtime, and search-context support. See
`basic_concepts/tools` and `integrations/mcp-servers` for more
information.

</div>

This diagram has a fourth detail level the others do not. **Tools** —
use that view to answer "what can the agent actually call?" rather than
"which types collaborate?".

## Retrieval corpus and processing

The retrieval corpus view covers document and source models, ingestion
indices, document stores, knowledge-graph extraction, and processing. It
is the path from imported source material to a persisted, queryable
corpus.

<div class="interactive-svg"
overview-src="/_static/diagrams/retrieval-corpus-overview.svg"
api-src="/_static/diagrams/retrieval-corpus-api.svg"
full-src="/_static/diagrams/retrieval-corpus-full.svg"
initial-view="api" toggle-label="Retrieval corpus and processing"
alt="UML API diagram of retrieval corpus configuration and document processing."
align="center" width="100%">

Corpus configuration and processing models for document ingestion. See
`advanced_concepts/retrievers` for more information.

</div>

## Retrieval and ranking

This view follows the synchronous retrievers into the retrieval service.
Every retriever has an `Async`-prefixed counterpart with the same shape,
and the vector, lexical, and document-store backends they read through
are listed in `api_reference/andromeda.retrievers`.

<div class="interactive-svg"
overview-src="/_static/diagrams/retrieval-search-overview.svg"
api-src="/_static/diagrams/retrieval-search-api.svg"
full-src="/_static/diagrams/retrieval-search-full.svg"
initial-view="api" toggle-label="Retrieval and ranking"
alt="UML API diagram of synchronous retrievers and the retrieval service."
align="center" width="100%">

Synchronous retrieval and graph classes. See
`advanced_concepts/retrievers` for more information.

</div>

## Observability and evaluation

Workflow execution enables Langfuse integration only when andromeda
\[ops\] is installed and environment variables are present. The root
observation can record complete workflow input/output state. Metadata
can propagate user/session identifiers, version, environment, trace
name, tags, and other metadata. Evaluators submit scores asynchronously.

These are observability mechanisms, not an immutable audit system.
Applications must decide what may be exported, redact before export
where required, restrict access, set retention, monitor background score
delivery, and correlate trace identity with the authoritative
application identity.

## Extension points

Andromeda is designed to be extended at narrow interfaces:

- Register a LangChain-compatible tool or tool factory.
- Add custom LangChain middleware through `MiddlewareConfig.custom`.
- Configure an MCP server rather than embedding a remote integration.
- Implement a retrieval backend/reranker against the retriever
  protocols.
- Provide a workspace provider implementing the provider lifecycle
  protocol.
- Reference trusted workflow functions from a runtime workflow bundle.
- Use provider-specific `ModelConfig.other_args` without changing
  orchestration.

Keep extensions least-privileged and document their I/O, credentials,
network destinations, retry/idempotency behavior, and cleanup
requirements.

## See also

- `overview` for selecting a public surface.
- `governance_and_responsible_ai` for control ownership.
- `api_reference/index` for public modules.
