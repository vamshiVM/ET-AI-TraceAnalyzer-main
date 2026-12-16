# Andromeda 1.2.x migration guide

Andromeda 1.2 is an interface-consolidation release. It removes accepted-but-
inactive configuration, replaces the research-specific Team implementation,
and standardizes orchestration on the Agent execution contract. Upgrade the
package and configuration together:

```bash
python -m pip install "andromeda>=1.2,<1.3"
```

Generated Team projects now require `andromeda>=1.2.0` because their
`TeamConfig` shape is not compatible with 1.0 or 1.1.

## Optional dependency boundaries

The 1.2 base wheel no longer installs packages used only by particular
features. Add the extras used by each application when upgrading:

```bash
python -m pip install "andromeda[litellm,tavily,privacy]>=1.2,<1.3"
```

`tavily` supplies the Tavily provider for the built-in search tools,
`privacy` supplies `cryptography` for reversible tokenization, and `dev`
supplies `pytest`.
The `litellm`, `ollama`, and `anthropic` extras now supply those provider
integrations. `tiktoken` remains a base dependency so token-aware behavior is
consistent across retrieval and Guidewire tools.

`aiohttp`, `pydantic-settings`, and a direct `langsmith` declaration were
removed because Andromeda does not import them directly. Integrations that use
them remain responsible for their own transitive requirements. Pydantic stays
a core dependency and is explicitly constrained to `>=2.11,<3`.

Built-in search tool objects can still be imported and resolved by name without
the `tavily` extra, but invoking one gives an install-specific error.
Encrypted token storage behaves the same way for `privacy`. Existing
applications that relied on these packages arriving through the base wheel
must declare the appropriate extras.

## Declarative runner rename

The project-scoped YAML/JSON executor is now `AndromedaRunner` in
`andromeda.runner`. The former `AndromedaRuntime` class and its declarative
implementation were removed without compatibility aliases. The
`andromeda.runtime` namespace was vacated in 1.2.0 and is used by the
programmatic `ManagedRuntime` cloud execution API in later 1.2.x releases;
it does not restore the old runner API. This is an intentional 1.2.0 breaking
change, so update imports and related public names together:

```python
# Before 1.2.0
from andromeda.runtime import AndromedaRuntime

runtime = AndromedaRuntime.discover()

# 1.2.x
from andromeda.runner import AndromedaRunner

runner = AndromedaRunner.discover()
```

`RuntimeContext`, `RuntimeEntry`, `RuntimeKind`, and
`AndromedaRuntimeError` are now `ProjectContext`, `RunnableEntry`,
`RunnableKind`, and `AndromedaRunnerError`. `RunResult`, the
`.andromeda/` directory layout, and the `andromeda run` CLI remain
unchanged.

## Configuration changes

Public configuration models are strict in 1.2. Misspelled, removed, or unknown
keys now fail validation instead of being silently ignored.

### Agent configuration

Remove these `AgentConfig` keys:

- `type`: Agent now has one execution behavior. Use `WorkspaceAgent` for
  policy-bound workspace work.
- `next`: express sequencing with `WorkflowBuilder` or runner workflow
  edges.
- `citations`: enforce citation behavior through an actual middleware,
  evaluator, or task prompt.
- `validation`: use `evaluation` for observability scoring and explicit
  workflow logic for control-flow validation.
- `return_direct`: presentation belongs to the caller of `invoke`.

The passive `remember` argument and `agent.memory` surface were also
removed. Pass the complete message history to the execution method or configure
a checkpointer and stable `thread_id`.

### Model temperature

Top-level `ModelConfig.temperature` is deprecated for the 1.2 release line.
Move provider sampling options into `other_args` now:

```python
# 1.1
ModelConfig(name="gpt-4.1", provider="openai", temperature=0.2)

# 1.2
ModelConfig(
    name="gpt-4.1",
    provider="openai",
    other_args={"temperature": 0.2},
)
```

Omitting the option now preserves the provider default; Andromeda no longer
forces `1.0`. Explicit use of the old field emits `DeprecationWarning` and
is scheduled for removal after the 1.2 compatibility window.

### Legacy `AndromedaConfig` bundle

`AndromedaConfig` is deprecated in 1.2 and will be removed in Andromeda 1.3.
It combines a supervisor, a static agent catalog, and MCP server
declarations in one framework-specific application envelope. That envelope
duplicates the individual configuration models and has become costly to keep
aligned with Team, WorkspaceAgent, and the declarative runner.

There is intentionally no replacement universal wrapper. Load the narrowest
configuration type needed by the runnable:

```python
from andromeda.config import AgentConfig, SupervisorConfig
from andromeda.core.supervisor import Supervisor

researcher = AgentConfig.load_from_file("researcher.yaml")
supervisor_config = SupervisorConfig.load_from_file("supervisor.yaml")
supervisor = Supervisor(
    agents=[researcher],
    config=supervisor_config,
)
```

Use `WorkspaceAgentConfig.load_from_file(...)` for a standalone workspace
agent and `TeamConfig.load_from_file(...)` for a Team. For discovered runner
agents and workflows, keep using files under `.andromeda/` instead of adding
an application bundle.

The deprecated class remains importable and its existing
`load_from_file`/`load_from_config` behavior is unchanged in 1.2.
Constructing it emits `DeprecationWarning`. The legacy
`generate-config` and supervisor-bundle CLI helpers remain available during
this transition, but new applications should not adopt their generated bundle
shape.

### Supervisor configuration

Remove `allowed_route_types` and `allow_parallel_agents`. The
`allow_async_tasks` capability remains: it controls whether the supervisor
may start a delegation that outlives the immediate tool call.

```python
config = SupervisorConfig(
    name="supervisor",
    model=model,
    allow_async_tasks=True,
)
```

Use `delegate_task(agent_name, prompt, wait=True)` for foreground work and
`delegate_task(agent_name, prompt, wait=False)` for background work. The
separate `async_task`, `parallel_task`, and generic `wait` tools no longer
exist. Background status and cancellation use `get_task_status` and
`cancel_task`. `route_to_agent` is now replaced by
`delegate_task(..., wait=False)`.

Background tasks also expose `send_message(task_id, message, wait=True)`.
It preserves the selected member's message history for that task only. A
message sent while the member is working is queued for the next safe turn
boundary; a message sent after completion starts a follow-up turn with the
prior task history. It does not inject text into an in-flight model request,
persist history after the containing supervisor run, or require a LangChain
checkpointer. Follow-ups require a delegate result containing a normal message
list. A delegate configured for structured output returns no reusable message
history, reports `follow_up_supported=False`, and rejects `send_message`;
start a new delegation with the structured result in its prompt instead.

### Team configuration

The old fixed planner/report pipeline was removed, including `PlannerConfig`,
`PlannerAgent`, `ReportConfig`, `ReportWriter`, `planner`, `report`,
`lead`, `min_workers`, and `allow_dynamic_members`. A Team always has an
adaptive workspace supervisor and may create bounded, task-specific members.

```python
team_config = TeamConfig(
    name="delivery",
    supervisor=WorkspaceAgentConfig(
        name="lead",
        model=model,
        workspace_backend="bubblewrap_process",
        allow_async_tasks=True,
    ),
    members={
        "reviewer": TeamMemberConfig(
            kind="workspace_agent",
            workspace="isolated",
            workspace_agent=WorkspaceAgentConfig(
                name="reviewer",
                model=model,
                workspace_backend="bubblewrap_process",
                read_only=True,
            ),
        )
    },
    max_dynamic_members=6,
)
```

`members` is an optional name-keyed catalog of `TeamMemberConfig` entries.
Set `kind="workspace_agent"` with `workspace_agent=WorkspaceAgentConfig(...)`
or `kind="team"` with `team=TeamConfig(...)`. Bare `WorkspaceAgentConfig`
and `TeamConfig` member values are not accepted. A configuration containing
only `supervisor` is a valid Team. Nested teams may declare their own
`mcp_servers`.

Catalog member names are now confined to 1–64 letters, numbers, underscores,
or hyphens, beginning with a letter or number. Isolated member roots are always
created below the configured `.andromeda-members` directory. Rename entries
containing slashes, `..`, absolute paths, whitespace, or other punctuation.

Team goal/todo planning is always enabled on the adaptive supervisor. Supplying
`supervisor.enable_planning=False` no longer creates a misleading split
between the stored Team config and runtime behavior: `team.config` reports the
effective `True` value while the caller-owned input remains unchanged.

`list_team_members` and `create_workspace_agent` are reserved Team control
tool names. Supervisor orchestration names such as `delegate_task`, the
optional async-task controls, and the todo controls are reserved as well.
Configuration now fails explicitly when a supplied tool uses one of the active
reserved names; rename that application tool instead of shadowing the
orchestration contract.

Team copies configuration containers without deep-copying runtime objects.
Custom tools, middleware, evaluator instances, clients, and locks keep their
identity, while the lists and model shells that Team modifies remain private to
the Team instance.

### Ensemble search default

`EnsembleConfig.web_search` now defaults to `False` so a base installation
does not silently depend on Tavily. Set it to `True`, install
`andromeda[tavily]`, and provide `TAVILY_API_KEY` to retain the former
default behavior.

## Execution changes

`Agent`, `Supervisor`, and `Team` use the same public execution surface:
`invoke`, `ainvoke`, `stream`, `astream`, and
`astream_with_structured_events`. Team's old `run`/`arun` pipeline and
Supervisor's `supervise` loop were removed. Pass a list of messages and read
the returned message list:

```python
messages = team.invoke([
    HumanMessage(content="Audit the service and prove the fixes.")
])
response = messages[-1].content
```

Foreground calls on one stateful Supervisor, WorkspaceAgent, or Team instance
are serialized across sync and async entry points. Use separate instances for
independent concurrent top-level objectives. Async callers wait cooperatively,
and independent background delegates may still run concurrently on distinct
members.

Team is async-native in 1.2. `invoke` and `stream` are compatibility
adapters over `ainvoke` and `astream` rather than separate synchronous
implementations. Calling `Team.invoke()`, `Team.stream()`, or
`Team.close()` from an already-running event loop now raises an explicit
error; async applications must use `ainvoke`, `astream`, and `aclose`.
This is a breaking behavior change for notebooks, ASGI handlers, and other
event-loop hosts that previously called the synchronous methods.

Open Team streams are now owned by cancellable producer tasks. `close()` and
`aclose()` stop a stream even when its consumer is paused between chunks or
calls `aclose()` from the async consumer task. Callers should still close or
exhaust stream iterators normally so resources can be reclaimed immediately.
If a synchronous stream is executing non-cooperative blocking code when its
shutdown deadline expires, closing the iterator raises `TimeoutError` and
keeps the live adapter tracked for a later `Team.close()` retry.

Team follows Agent's debug tracing contract. Its five public execution methods
are traced only when `supervisor.debug == 2`; private construction and cleanup
methods are not traced automatically.

## Permission and lifecycle tightening

`WorkspaceAgentConfig.read_only=True` is now enforced even when a Team member
shares a caller-supplied, write-enabled session. The member receives read-only
filesystem tools and no shell tool. Applications that accidentally depended on
that permission bypass must request a write-enabled member explicitly.

Team background delegates created through its async engine are cancellable
`asyncio` tasks. Shutdown requests cancellation and waits up to five seconds
for acknowledgement before reporting a timeout and leaving member workspaces
attached. It never silently detaches a live task.

The five-second limit is one deadline for the complete hierarchy, not a fresh
timeout per member or nested Team. Members are removed from the live registry
only after their cleanup succeeds. If cleanup raises or times out, the unclosed
members and supervisor workspace remain attached and a subsequent `close()`
or `aclose()` retries them; already-closed members are not closed twice.

Direct synchronous Supervisor background delegation retains a thread-backed
compatibility path. Python cannot force-stop a thread that is already inside a
provider or tool, so cleanup waits only to the same finite deadline and keeps an
unfinished task and executor registered until the worker returns. Configure
finite model, network, and tool timeouts. Foreground local shell timeouts and
interrupts now terminate the command's process group, including descendants.
Provider-backed foreground shell calls remain session-tracked after async
cancellation. Workspace cleanup is bounded by the hierarchy deadline and keeps
session ownership on timeout or error so a later close can finish or retry it.

## Upgrade checklist

1. Raise generated and application dependency floors to `andromeda>=1.2.0`.
2. Add provider and feature extras explicitly; enable Ensemble web search when
   the application intends to use Tavily.
3. Move `temperature` into `ModelConfig.other_args`.
4. Replace `AndromedaConfig` bundles with direct, runnable-specific config
   loaders before upgrading to Andromeda 1.3.
5. Remove obsolete Agent and Supervisor keys; fix all newly rejected unknown
   keys.
6. Replace planner/report Team configuration with a workspace `supervisor`
   and optional `members` catalog.
7. Replace `supervise` and Team `run` calls with the standard execution
   methods.
8. Replace separate async/parallel tools with `delegate_task(..., wait=False)`
   and retain `allow_async_tasks=True` only where background work is allowed.
9. Replace synchronous Team calls made from event loops with `ainvoke`,
   `astream`, and `aclose`. Use `send_message` when a background member
   needs a task-local follow-up turn.
10. Rename unsafe catalog members and verify shared versus isolated workspace
    policies.
11. Add finite timeouts, exercise `close()`/`aclose()`, and test both sync and
    async entry points before deployment.
