# Workspace agents

`WorkspaceAgent` is a long-horizon `Supervisor <supervisors>` bound to a
`WorkspaceSession <workspace-sessions>`. It can use the session's file
and optional shell tools directly, keep a plan across model iterations,
and delegate subtasks to user-created or automatically-created coworker
agents.

The workspace doesn't have to be isolated. Isolation depends on the
selected backend:

- `local_fs` and `ephemeral_fs` execute shell commands directly as the
  host service identity (could be dangerous);
- `bubblewrap_process` adds Linux namespace isolation but is not a
  VM-grade hostile multi-tenant boundary;
- `gvisor_container` uses Docker plus `runsc`;
- `postgres_vfs` is file-only virtual storage; and
- `microvm` is an experimental direct-session integration.

Read `Backend support posture <workspace-backends>` and complete a
threat model before enabling mutation, shell, network access, host
mounts, or external tools.

<figure>
<img src="/_static/diagrams/concepts/workspace-boundary.svg"
class="align-center" style="width:100.0%"
alt="/_static/diagrams/concepts/workspace-boundary.svg" />
<figcaption>The session composes authority, storage, execution, and
cleanup, but only the provider can supply an isolation
boundary.</figcaption>
</figure>

<div class="warning">

<div class="title">

Warning

</div>

The workspace may not be fully isolated depending on the backend. Please
use an abundance of caution when using the local_fs backend, as it gives
the agent access to shell and internet capabilities.

</div>

## When to use a workspace agent

Use one to:

- inspect a project, make a bounded set of edits, run tests, and revise;
- analyze a seeded workspace while retaining a plan over many tool
  calls;
- delegate independent portions of a workspace task to coworkers; or
- provision one workspace and tool policy for the duration of a
  conversation.

You can also use `WorkspaceSession` directly when the application only
needs scoped filesystem tools. Use a plain `Agent <agents>` for a short
task that does not need a workspace, or a `Supervisor <supervisors>`
when coordination does not require filesystem access.

Do not use a shared `WorkspaceAgent` as a stateless request handler. Its
conversation memory, plan, coworkers, and workspace are instance state.

## Quick start with the default sandbox

Omitting `session` asks the agent to create a workspace immediately. The
default backend is `bubblewrap_process`; construction fails if `bwrap`
or user namespaces are unavailable.

Install the selected model provider and verify bubblewrap on the
deployment host before running this example. The context manager
deterministically removes the agent-owned generated workspace:

``` python
from andromeda.config import ModelConfig, WorkspaceAgentConfig
from andromeda.core import WorkspaceAgent

config = WorkspaceAgentConfig(
    name="builder",
    model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
    allow_parallel_agents=False,
)

with WorkspaceAgent(config) as agent:
    report = agent.run(
        "Create wc_tool.py and unit tests. Run the tests, fix failures, and "
        "report the files changed plus the final test result."
    )
    print(report)
```

`run` returns the last supervisor message's content, normally a string
but possibly a structured/multimodal list; it returns `None` if no
message was produced. `arun` has the same result contract.

The default auto-created policy is writable with shell enabled unless
`WorkspaceAgentConfig.read_only=True`. Bubblewrap defaults disable
network, host environment inheritance, and host container-engine access.
They do not automatically enable cgroups or a seccomp profile.

## Bring your own session

Construct the session yourself when backend, seed, policy, settings,
root ownership, or retention needs to be explicit. The caller owns a
supplied session; `WorkspaceAgent.close()` will not clean it up.

<div class="warning">

<div class="title">

Warning

</div>

**When you supply the session, you must close it yourself.** The agent
cleans up only a session it created, and entering a `WorkspaceAgent`
context does not take ownership of a session you passed in. Stop all
agent and tool use, then call `session.cleanup()` or leave the session's
own `with` block. Skipping this leaks the workspace root, provider
resources (containers, sandboxes, database namespaces), and any
background shell processes for the lifetime of the process.

</div>

``` python
from andromeda.config import ModelConfig, WorkspaceAgentConfig
from andromeda.core import WorkspaceAgent
from andromeda.workspace import (
    BubblewrapProcessSettings,
    DirectorySeed,
    ShellPolicy,
    WorkspacePolicy,
    WorkspaceSession,
)

policy = WorkspacePolicy(
    enable_shell=True,
    shell=ShellPolicy(
        network_enabled=False,
        timeout_seconds=60,
        allowed_commands=("python3", "pytest", "rg", "git"),
    ),
)

with WorkspaceSession.create(
    backend="bubblewrap_process",
    seed=DirectorySeed(source_dir="./my_project"),
    policy=policy,
    settings=BubblewrapProcessSettings(),
) as session:
    agent = WorkspaceAgent(
        WorkspaceAgentConfig(
            name="fixer",
            model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
        ),
        session=session,
    )
    report = agent.run(
        "Run the test suite, identify the root cause of failures, make the "
        "smallest correct fix, rerun the suite, and summarize the evidence."
    )
    print(report)

# The caller-owned session has now been cleaned up.
```

`policy` and `settings` constructor arguments apply only when the agent
creates its own session. If `session=` is supplied as well, those
arguments are ignored with a warning; configure the supplied session
instead.

Seeds are trusted host-side setup operations, not sandboxed agent
actions. `DirectorySeed` copies everything under the source unless
rejected by file policy, and `GitSeed` invokes host Git. Review seed
sources and credentials before session creation. See
`Seeds are trusted setup operations
<workspace-seeds>`.

## Read-only analysis

For an auto-created session, set the config field:

``` python
config = WorkspaceAgentConfig(
    name="reviewer",
    model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
    read_only=True,
)
```

This creates `WorkspacePolicy(read_only=True, enable_shell=False)` and
exposes only read-only file tools. If you pass an explicit `policy=`
object, that object is the complete policy and takes precedence over the
config-derived default. Express read-only mode on the policy itself:

``` python
from andromeda.workspace import WorkspacePolicy

agent = WorkspaceAgent(
    config,
    policy=WorkspacePolicy(read_only=True, enable_shell=False),
)
```

Read-only means the agent receives no shell or mutating file tools. It
does not make a host directory immutable to other processes, and seed
operations still run before tools are provisioned.

## Team and coworker behavior

A workspace agent is a supervisor with a group of coworker agents. The
default amount of coworkers is `MIN_AGENTS=4`:

- zero to three supplied specialists are padded with coworkers to four
  total;
- four or more supplied specialists receive one additional coworker; and
- duplicate supplied agent names are rejected.

`min_agents` changes the minimum and must be a positive integer:

``` python
agent = WorkspaceAgent(config, min_agents=2)
```

Automatically created coworkers use the same model as the lead and
receive the session tools. They do **not** inherit arbitrary tools from
`WorkspaceAgentConfig.tools`. Add extra coworker-only tools through
`coworker_tools`:

``` python
config = WorkspaceAgentConfig(
    name="builder",
    model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
    coworker_tools=[internal_lookup_tool],
)
```

Caller-supplied specialist agents retain their own configured tools;
Andromeda does not automatically add the workspace session tools to
those specialists. Give them explicit scoped tools if they must access
the workspace.

`coworker_tool_profile="read_only"` gives auto-created coworkers the
session's read-only file tools and no shell, while the lead retains its
normal session surface. Extra `coworker_tools` are still included, so do
not add a mutating custom tool and assume the profile will neutralize
it.

The lead's explicitly configured tools are merged before session tools
and win when names collide. Use unique, reviewed names so a custom tool
does not accidentally replace a session safeguard.

### Coworkers with a different model or toolset

Auto-created coworkers always copy the lead's model, so a coworker that
needs a different model, provider, prompt, or tool set has to be
supplied explicitly through the `agents=` constructor argument. Entries
may be `AgentConfig` objects or already-constructed `Agent` instances,
and their names must be unique across the team.

Supplied specialists receive no session tools, so pass an explicitly
scoped tool set from the session yourself. Owning the session also lets
the lead keep write and shell access while the specialist gets a
read-only view of the same workspace:

``` python
from andromeda.config import AgentConfig, ModelConfig, WorkspaceAgentConfig
from andromeda.core import WorkspaceAgent
from andromeda.workspace import ShellPolicy, WorkspacePolicy, WorkspaceSession

with WorkspaceSession.create(
    backend="bubblewrap_process",
    policy=WorkspacePolicy(
        enable_shell=True,
        shell=ShellPolicy(allowed_commands=("python3", "pytest", "rg")),
    ),
) as session:
    # Read-only, shell-free view of the same workspace for the specialist.
    review_tools = list(
        session.tools(read_only=True, enable_shell=False).values()
    )

    reviewer = AgentConfig(
        name="security_reviewer",
        # Different provider and model from the lead below.
        model=ModelConfig(name="claude-sonnet-5", provider="anthropic"),
        prompt=(
            "Review changed files for injection, secret handling, and path "
            "traversal issues. Report findings; do not edit files."
        ),
        tools=review_tools + [internal_cve_lookup_tool],
    )

    agent = WorkspaceAgent(
        WorkspaceAgentConfig(
            name="builder",
            model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
        ),
        agents=[reviewer],
        session=session,
        min_agents=2,
    )
    print(
        agent.run(
            "Implement the requested parser change, run the tests, then have "
            "the security reviewer assess the diff before you summarize."
        )
    )

# The caller-owned session has now been cleaned up.
```

`session.tools()` returns a name-to-tool mapping; pass `.values()` to
`AgentConfig.tools`. The `read_only=True, enable_shell=False` override
is rejected if the session policy pins a conflicting `tool_profile`, so
leave `tool_profile` unset on a policy you intend to narrow per agent.

Each supplied model needs its own provider package and credentials on
the deployment host; a mixed-provider team fails at construction
otherwise. Specialists count toward `min_agents`, so the example above
adds one auto-created coworker to reach a team of two. Their tools are
exactly what you list -- `coworker_tools` and `coworker_tool_profile`
apply only to auto-created coworkers and do not narrow a specialist you
built yourself.

### Parallel delegation

`allow_parallel_agents` is false by default. Enabling it allows
coworkers to operate concurrently inside the same workspace. There is no
session-wide filesystem transaction or writer lock; shell commands and
file tools can race. Assign disjoint files, reserve one worker for
integration, and serialize merge, format, and test steps. This is
especially important for microVM staging, where copy-in/copy-out
surrounds provider commands.

`allow_async_tasks` controls supervisor background delegation and is
also false by default. Run-scoped supervisor background tasks are
cancelled during supervisor cleanup, but shell processes have their own
session lifecycle. Enable each mechanism only with explicit bounds and
observability.

## Configuration reference

`WorkspaceAgentConfig` extends `SupervisorConfig`. It inherits model,
prompt, tools, middleware, checkpointer, validation, routing, debug,
planning, parallelism, and async-task options. Its workspace-specific
fields are:

| Field                   | Default                | Meaning                                                                                                               |
|-------------------------|------------------------|-----------------------------------------------------------------------------------------------------------------------|
| `workspace_backend`     | `"bubblewrap_process"` | Backend used only when the agent creates its own session.                                                             |
| `workspace_root`        | `None`                 | Explicit root for an auto-created session. `local_fs` requires one; generated backends otherwise use the agent home.  |
| `read_only`             | `False`                | Builds a read-only, shell-disabled default policy when no explicit policy is supplied.                                |
| `coworker_tools`        | empty list             | Additional tools for auto-created coworkers only.                                                                     |
| `coworker_tool_profile` | `"default"`            | `"default"` shares the normal session tools; `"read_only"` requests read-only file tools and disables coworker shell. |
| `skill_sources`         | `None`                 | Skill source paths. Skills middleware is attached only when this is set.                                              |
| `skills_backend`        | `"filesystem"`         | `"filesystem"` or `"in-memory"` for skills middleware.                                                                |
| `recursion_limit`       | `200`                  | Workspace-agent override of the inherited graph recursion limit. It is a safety bound, not a completion guarantee.    |

WorkspaceAgentConfig fields

Constructor-only options are `session`, `agents`, `min_agents`,
`policy`, and `settings`. `policy` and `settings` affect only
auto-created sessions. Bubblewrap and gVisor receive default settings
objects when none are provided; Postgres VFS and direct-session microVM
integrations need explicit settings.

### Backend selection for agents

| Need                        | Backend                      | Important qualification                                                                                                   |
|-----------------------------|------------------------------|---------------------------------------------------------------------------------------------------------------------------|
| Trusted local development   | `ephemeral_fs` or `local_fs` | Shell runs directly on the host. `local_fs` needs `workspace_root`.                                                       |
| Linux process sandbox       | `bubblewrap_process`         | Default agent backend; namespace isolation, not a hostile multi-tenant VM boundary.                                       |
| gVisor container            | `gvisor_container`           | Requires Docker, `runsc`, and an approved image; the workspace is a host bind mount.                                      |
| Durable file-only workspace | `postgres_vfs`               | No shell. Choose a namespace and retention/deletion process explicitly.                                                   |
| Kata/microVM experiment     | Prebuilt `microvm` session   | Agent auto-preflight currently rejects this backend; direct construction needs deployment-owned infrastructure and tests. |
| S3 snapshot persistence     | Not currently available      | `s3_snapshot` is currently an ephemeral-local alias and snapshot seeds are unimplemented.                                 |

Recommended selection

See `Workspace sessions <workspace-sessions>` for the complete backend,
tool-profile, seed, provider, and isolation contracts.

## Declarative runtime agent files

Agents discovered from `.andromeda/agents/*.yaml`, `*.yml`, or `*.json`
can declare `policy` and supported provider `settings` next to the
normal config fields:

``` yaml
# .andromeda/agents/builder.yaml
kind: agent
name: builder
model:
  name: gpt-4.1-mini
  provider: openai
workspace_backend: bubblewrap_process

policy:
  enable_shell: true
  tool_profile: shell_enabled
  file:
    max_file_size_mb: 20
    allow_symlinks: false
  shell:
    timeout_seconds: 120
    allowed_commands: [python3, pytest, rg]
    network_enabled: false

settings:
  network_mode: none
  inherit_host_env: false
```

The runtime sets `workspace_root` to the discovered project root when
the field is absent. Consequently, a declarative bubblewrap agent
operates on the actual project tree through a sandbox mount; cleanup
does not delete that caller-owned root. Set `workspace_root`
deliberately or construct a seeded generated session in Python when
in-place project mutation is not desired.

`policy` is a complete policy override. Omitted fields use
`WorkspacePolicy` defaults, including `enable_shell=False`. A YAML agent
that needs shell must state `enable_shell: true` even when its
config-level `read_only` field is false.

Runtime settings coercion supports these unambiguous mappings:

| `workspace_backend`                                     | `settings` type                                                                                                                                                           |
|---------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `bubblewrap_process`                                    | `BubblewrapProcessSettings` (including nested `ContainerEngineSettings`).                                                                                                 |
| `gvisor_container`                                      | `GVisorContainerSettings`.                                                                                                                                                |
| `postgres_vfs`                                          | `PostgresVFSSettings`.                                                                                                                                                    |
| `local_fs`, `ephemeral_fs`, and other unmapped backends | The mapping is dropped because the backend takes no settings or the type is ambiguous. In particular, runtime YAML cannot select one of the two `microvm` settings types. |

Provider settings in runtime agent files

Unknown dataclass fields and invalid nested values fail validation.
Environment interpolation occurs before coercion; the process
environment must already contain referenced variables. Avoid putting
secret tokens directly in committed agent files.

Project/global `agent_defaults` and the per-agent payload merge
recursively, with local values winning:

``` yaml
# .andromeda/andromeda.yaml
agent_defaults:
  workspace_backend: bubblewrap_process
  policy:
    enable_shell: true
    shell:
      timeout_seconds: 90
  settings:
    network_mode: none
```

For custom construction,
`andromeda.runtime.agents.resolve_agent_payload` returns
`(config, policy, settings)`. `normalize_agent_payload` intentionally
returns only the config object.

### Host container-engine access

Container-engine access is a bubblewrap provider capability, not a shell
allowlist entry by itself:

``` yaml
policy:
  enable_shell: true
  shell:
    allowed_commands: [docker]

settings:
  container_engine:
    enabled: true
    engine: docker
    socket_path: ${DOCKER_SOCKET_PATH}
```

This mounts the host API socket and grants high-impact authority. A
read-only socket mount still permits API operations. See
`Container-engine access
from bubblewrap <bubblewrap-container-engine>` for security notes.

## Default isolation behavior

Python construction defaults to
`workspace_backend="bubblewrap_process"`. If preflight fails, Andromeda
raises `WorkspaceProviderError` and names explicit alternatives. It does
not downgrade to a local backend.

Applications that accept direct host execution must opt in visibly:

``` python
config = WorkspaceAgentConfig(
    name="trusted_local_builder",
    model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
    workspace_backend="ephemeral_fs",  # Direct host process execution.
)

with WorkspaceAgent(config) as agent:
    print(agent.run("Inspect the workspace and report its structure."))
```

Changing only the backend name is not a complete production isolation
design. Also define the service identity, root ownership, image/runtime,
mounts, network, credentials, quotas, cleanup, audit handling, and
concurrency policy.

## Lifecycle and ownership

An agent cleans up only the session it created. For an owned session:

- `with WorkspaceAgent(...)` and `close()` perform deterministic
  cleanup;
- repeated or concurrent `close()` calls release the session at most
  once;
- `close()` marks the agent closed and waits for an in-flight `run` body
  before destroying the workspace;
- later `run` calls raise `RuntimeError`; and
- garbage collection is a warning-emitting safety net, not the primary
  lifecycle mechanism.

For a supplied session, the caller must stop all agent/tool use and call
`session.cleanup()` or leave its context. An agent context does not take
ownership of that session.

Owned generated roots are deleted. Caller-supplied roots and Postgres
data are not. Export required artifacts and define database namespace
retention before cleanup. Do not rely on interpreter shutdown to
terminate sandboxes or processes.

## Conversation and async ownership

One `WorkspaceAgent` instance represents one conversation. Its
supervisor memory, plan, coworkers, and their mutable state are not
partitioned by `thread_id`. The identifier is still forwarded for model
checkpointing and tracing, but changing it does not isolate
conversations.

Concurrent `run` and `arun` calls on one instance queue behind a
re-entrant instance lock. Create a separate agent—and normally a
separate session—for each independent conversation. If multiple agents
share a caller-owned session, the application must coordinate both
access and cleanup.

`arun` executes the synchronous `run` path in a worker thread.
Cancelling the await does not forcibly stop that worker. Retain the
agent, allow the worker to finish or reach its own timeouts, then close
it; `close()` waits for the in-flight run before cleaning an owned
session.

## Operational checklist

Before deploying a workspace agent:

1.  Select the backend from an explicit threat model; do not infer
    isolation from the word "workspace".
2.  Preflight the backend on the same image, host, and service identity
    used in production.
3.  Pin model/provider packages and sandbox images; configure provider
    credentials outside committed config.
4.  Minimize session tools, file roots, commands, mounts, environment
    variables, network access, and coworker tools.
5.  Decide whether the runtime may mutate the project root or must use a
    seeded generated copy.
6.  Bound recursion, command duration/output, background work, provider
    TTL, and resource quotas.
7.  Test denied paths, symlink escapes, command bypasses, prompt
    injection, cancellation, cleanup, and partial provider failure.
8.  Export artifacts before owned-root deletion and define Postgres
    namespace, shell spill, log, and trace retention.

## See also

- `Workspace sessions <workspace-sessions>` -- tool profiles, policies,
  seeds, backend support, and provider settings.
- `supervisors` -- routing, planning, parallel delegation, and async
  tasks.
- `../integrations/skills` -- discovering and loading skills.
- `../integrations/mcp-servers` -- external MCP tool lifecycle and
  trust.
