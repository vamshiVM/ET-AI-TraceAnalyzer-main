# Tools

Tools let a model ask the application to perform an operation: search
the web, read a file, run a command, or call another service. A tool is
therefore an **authority boundary**, not just a convenience function.
The model can propose arguments, but the application remains responsible
for authentication, authorization, validation, timeouts, network policy,
logging, and the scope of the tool it exposes.

Andromeda supports three common attachment patterns:

- pass concrete tool objects in Python through `AgentConfig.tools`;
- register tools by name, then reference those names in YAML or JSON; or
- let a `WorkspaceSession <workspace-sessions>` construct a scoped set
  of filesystem and optional shell tools.

Prefer the smallest set of tools and the narrowest credentials that can
complete the task. Tool output, including web pages and file contents,
is untrusted input to the model and can contain prompt-injection text.

## Attach tools in Python

Use `@tool` for an application function, then pass the resulting object
to an agent. Direct attachment does not require global registration.

``` python
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core import Agent
from andromeda.tools import tool


@tool
def lookup_order(order_id: str) -> str:
    """Return the status of an order the caller is authorized to view."""
    # Perform authorization in application code before querying the system.
    return f"Order {order_id}: pending"


agent = Agent(
    AgentConfig(
        name="order_assistant",
        model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
        tools=[lookup_order],
    )
)
```

## Use registered names in configuration

<div class="warning">

<div class="title">

Warning

</div>

**You only need to register a tool when it is referenced by name.** That
means YAML/JSON configuration, string-based config, and any other place
a tool is named rather than passed. A tool object passed directly to
`AgentConfig.tools` in Python — as in the previous section — is already
attached and must **not** be registered for the agent to use it.

Registration exists so a name in a configuration file can be resolved to
executable code. It is not what grants an agent its tools.

</div>

The default `Toolkit` is process-wide. Andromeda's research tools
register themselves when `andromeda.tools` is imported. Register
application tools before loading a configuration that references them:

``` python
from andromeda.config import AndromedaConfig
from andromeda.tools import tool
from andromeda.tools.toolkit import register_tool


@tool
def classify_priority(text: str) -> str:
    """Classify a request as high or normal priority."""
    return "high" if "urgent" in text.lower() else "normal"


register_tool(classify_priority)
config = AndromedaConfig.load_from_file("config.yaml")
```

The corresponding YAML can use the registered name:

``` yaml
agents:
  - name: triage
    model:
      name: gpt-4.1-mini
      provider: openai
    tools:
      - classify_priority
```

Registration keeps the first tool with a given name unless
`override=True` is passed to `register_tool`. Treat registration as
application startup work, not per-request work. In a multi-tenant
service, prefer a scoped `Toolkit` or tool wrappers that enforce request
identity; the default registry does not partition tools by tenant or
request.

## Built-in research tools

The following tools are exported from `andromeda.tools` and registered
by default:

| Tool                | Current behavior                                                                            | Runtime requirement                                                       |
|---------------------|---------------------------------------------------------------------------------------------|---------------------------------------------------------------------------|
| `web_search`        | Tavily general search, limited to results from the last year.                               | `TAVILY_API_KEY` must be set before Andromeda's tools module is imported. |
| `news_search`       | Tavily news search over a caller-selected number of days.                                   | `TAVILY_API_KEY`.                                                         |
| `search_historical` | Tavily general or news search bounded by `start_date` and `end_date`.                       | `TAVILY_API_KEY`.                                                         |
| `crawl_url`         | Extracts content from a caller-supplied URL and truncates the returned text to `max_chars`. | `crawl4ai` plus its browser setup; it is not part of the base package.    |

Research tool behavior

Example:

``` python
from andromeda.tools import search_historical

result = search_historical.invoke(
    {
        "query": "Open-source AI agent frameworks",
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
        "topic": "general",
    }
)
print(result)
```

The search tools maintain an in-process result cache used to assign
citation numbers and reuse prior results. That cache is not a tenant
boundary and is not a durable audit store. Isolate processes or provide
a request-scoped replacement when shared state is not acceptable.

`crawl_url` accepts an arbitrary URL. Before exposing it to untrusted
users, wrap it with an allowlist and block loopback, link-local,
instance-metadata, and private-network destinations to address
server-side request forgery. Apply the same egress policy to redirects
and DNS resolution. Retrieved content must not be trusted merely because
the request succeeded.

``` console
pip install crawl4ai
crawl4ai-setup
```

## Filesystem tool factory

`andromeda.tools.filesystem.make_filesystem_tools` returns the full
compatibility filesystem surface for one or more allowed directories:

``` python
from pathlib import Path
from andromeda.tools.filesystem import make_filesystem_tools

workspace = Path("./workspace").resolve()
workspace.mkdir(parents=True, exist_ok=True)
filesystem = make_filesystem_tools([str(workspace)])

print(filesystem["list_directory"].invoke({"path": "."}))
print(
    filesystem["read_file"].invoke(
        {"path": "README.md", "start_line": 0, "end_line": 80}
    )
)
```

The returned mapping contains exactly these tool names:

| Tool                           | Purpose                                                                    |
|--------------------------------|----------------------------------------------------------------------------|
| `read_file`                    | Read a zero-based, end-exclusive line range from a text file.              |
| `view_image`                   | Return a supported workspace image as a multimodal data block.             |
| `list_directory`               | List one directory.                                                        |
| `list_allowed_directories`     | Show the roots visible to this tool set.                                   |
| `directory_tree`               | Return a recursive JSON tree up to `max_depth`.                            |
| `grep_file`                    | Search text in one file or directory and return bounded matches.           |
| `search_files`                 | Find file or directory names with glob-like patterns.                      |
| `write_file`                   | Create or replace a text file.                                             |
| `edit_file`                    | Apply one or more fuzzy text edits.                                        |
| `search_and_replace_file_edit` | Replace exact matching text.                                               |
| `append_to_file`               | Append text, creating the file if needed.                                  |
| `apply_patch`                  | Atomically apply one structured add/update/delete patch across text files. |
| `create_directory`             | Create a directory and missing parents.                                    |
| `delete_file_or_directory`     | Permanently delete a file or directory, but never an allowed root.         |

Full compatibility filesystem tools

`apply_patch` accepts only a `patch` argument in this release; there is
no `dry_run` argument. It validates every operation before writing,
rolls back the files in that patch if a write fails, and rejects
symlinks, binary/non-UTF-8 files, and paths outside the allowed roots.
Its atomicity does not span separate tool calls or concurrent agents.

### Filesystem containment and limits

The factory provides path containment, not process isolation:

- relative paths are rooted at the first allowed directory;
- canonical paths must remain below an allowed root;
- symlink crossings are rejected by default;
- `FilePolicy` limits individual read/write size (10 MiB by default);
- `read_only=True` causes mutating tool calls to fail; and
- deleting an allowed root is refused.

Directory/search tools honor applicable `.gitignore` and
`.andromedaignore` rules. These rules reduce accidental context
exposure; they are not an authorization system. A local process, another
library, or a separate tool can still access the host according to its
own operating-system identity.

The compatibility factory returns mutating tools even when
`read_only=True`; those tools reject mutation when invoked. A workspace
session's `read_only` profile instead withholds mutating tools entirely.

## Workspace sessions

`WorkspaceSession` binds a backend, file and shell policy, optional seed
data, tool profiles, and cleanup ownership. Session creation
materializes resources immediately, so use a context manager whenever
possible:

<figure>
<img src="/_static/diagrams/concepts/workspace-boundary.svg"
class="align-center" style="width:100.0%"
alt="/_static/diagrams/concepts/workspace-boundary.svg" />
<figcaption>Policy limits the tools Andromeda exposes; the selected
provider determines whether processes are actually isolated from the
host.</figcaption>
</figure>

``` python
from andromeda.workspace import FileSeed, WorkspacePolicy, WorkspaceSession

with WorkspaceSession.create(
    backend="ephemeral_fs",
    seed=FileSeed(
        path="AGENTS.md",
        content="Work only inside this workspace.\n",
    ),
    policy=WorkspacePolicy(enable_shell=False),
) as session:
    tools = session.tools()
    print(tools["read_file"].invoke({"path": "AGENTS.md"}))

# The generated local workspace has been removed.
```

Use a session directly when an application needs scoped tools but not a
long-horizon orchestration loop. Bind the session to a
`WorkspaceAgent <workspace-agents>` when one supervisor should plan,
delegate, edit, run commands, and iterate to a final result.

### Tool profiles

If `WorkspacePolicy.tool_profile` is unset, a shell-enabled session
defaults to `shell_enabled` and a shell-disabled session defaults to
`shell_disabled`.

| Profile                 | File tools                                                                                                                                        |
|-------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------|
| `minimal` (recommended) | `read_file`, `view_image`, `apply_patch`. Recommended for most agents: it is the smallest surface that still supports reading and atomic editing. |
| `read_only`             | `read_file`, `view_image`, `list_directory`, `directory_tree`, `grep_file`, `search_files`, `list_allowed_directories`.                           |
| `full_compatibility`    | All fourteen tools returned by `make_filesystem_tools`.                                                                                           |
| `shell_enabled`         | The same three file tools as `minimal`; shell tools are added separately when `enable_shell=True`.                                                |
| `shell_disabled`        | The union of `minimal` and `read_only` (eight unique file tools).                                                                                 |

Workspace file-tool profiles

`read_only=True` forces the `read_only` profile and is incompatible with
`enable_shell=True`. On `bubblewrap_process`, `gvisor_container`, and
`microvm`, a shell-enabled session accepts only the minimal file surface
(`minimal`, `shell_enabled`, or the equivalent default). This prevents a
broad compatibility surface from being combined silently with sandbox
shell execution.

### Backend support posture

Backend names describe storage and execution mechanics; they do not all
provide the same isolation or durability.

| Backend              | Tools                                                               | Boundary and persistence                                                                                                                                 | Requirements and current posture                                                                                                                                                      |
|----------------------|---------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `local_fs`           | File tools; direct host shell when enabled.                         | No isolation. Uses a required caller-supplied root and never deletes that root on cleanup.                                                               | No provider settings. Use only when host execution is explicitly acceptable.                                                                                                          |
| `ephemeral_fs`       | File tools; direct host shell when enabled.                         | No isolation. With no explicit root, creates an owned directory below `~/.andromeda/agent-home` and removes it on cleanup.                               | No provider settings. An explicit root is caller-owned and is not removed.                                                                                                            |
| `postgres_vfs`       | File tools only; shell is rejected.                                 | Namespace-scoped virtual filesystem in Postgres. Local staging is removed, but database content is not deleted by session cleanup.                       | `PostgresVFSSettings` plus `psycopg` (currently supplied by the `retrievers-postgres` extra), or an injected filesystem driver/factory.                                               |
| `bubblewrap_process` | Minimal file surface plus foreground and optional background shell. | Linux user/mount/PID namespace process sandbox over a host workspace. It is not a VM-grade hostile multi-tenant boundary.                                | Linux, `bwrap`, enabled user namespaces, and `BubblewrapProcessSettings`. Defaults disable network and host-engine access.                                                            |
| `gvisor_container`   | Minimal file surface plus foreground and optional background shell. | Long-lived Docker container using the `runsc` user-space kernel; the workspace is a host bind mount.                                                     | Docker, configured gVisor `runsc` runtime, an approved image, and `GVisorContainerSettings`. Validate it against your threat model.                                                   |
| `microvm`            | Minimal file surface plus provider-backed shell.                    | Kata-backed sandbox reached through a control plane, or a local nerdctl/Kata development provider. A local staging tree is synchronized around commands. | Experimental in this release. Direct `WorkspaceSession` construction requires `ContainerdKataSettings` or `NerdctlDevSettings` and external infrastructure. See the limitation below. |
| `s3_snapshot`        | Currently the same local file/shell surface as `ephemeral_fs`.      | **Not S3-backed.** It currently resolves to the ephemeral local provider.                                                                                | Do not use it for persistence or recovery; S3 snapshot seeding is not implemented.                                                                                                    |

Workspace backends

<div class="warning">

<div class="title">

Warning

</div>

`WorkspaceAgent` preflight currently reports `microvm` as unavailable
even when settings are supplied, and runtime YAML cannot disambiguate
the two microVM settings types. To experiment with microVM support,
construct and validate a `WorkspaceSession` in Python and pass that
session to the agent. Do not treat this path as generally available
until your deployment owns the control-plane contract and integration
tests.

</div>

Inspect host availability for the built-in probes with:

``` console
python -m andromeda.workspace check
```

The command performs meaningful smoke checks for bubblewrap and gVisor.
A successful probe shows that prerequisites work on that host; it is not
a security certification. The current summary intentionally reports
microVM as unavailable without deployment-specific integration, and it
does not list the placeholder `s3_snapshot` backend.

### Workspace policies

The policy types are `WorkspacePolicy`, `FilePolicy`, and `ShellPolicy`:

``` python
from andromeda.workspace import (
    FilePolicy,
    ShellPolicy,
    WorkspacePolicy,
    WorkspaceSession,
)

policy = WorkspacePolicy(
    read_only=False,
    enable_shell=True,
    tool_profile="shell_enabled",
    file=FilePolicy(
        max_file_size_mb=20,
        allow_symlinks=False,
        protect_root=True,
    ),
    shell=ShellPolicy(
        timeout_seconds=60,
        max_output_chars=40_000,
        allowed_commands=("python3", "pytest", "rg", "git"),
        network_enabled=False,
        enable_background_shell=False,
    ),
)

with WorkspaceSession.create(
    backend="local_fs",
    root="./workspace",
    policy=policy,
) as session:
    tools = session.tools()
```

Important limits:

- `allowed_commands` and `denied_commands` compare the directly launched
  executable's basename. An allowed interpreter, build tool, or script
  can launch another executable. These checks are useful guardrails, not
  a sandbox.
- Raw shell parsing is disabled by default. Prefer `command` plus
  `argv`; `allow_raw_shell=True` cannot be combined with an allowlist.
- Child processes receive only `env_allowlist` variables plus
  `extra_env`. This does not scrub the parent Python process or prevent
  a permitted tool from disclosing values supplied to it.
- `network_enabled` expresses a command request. The provider must also
  have network capability: use
  `BubblewrapProcessSettings(network_mode="host")` or
  `GVisorContainerSettings(network=True)` deliberately.
- A read-only policy controls the tools Andromeda provisions. It does
  not make an ordinary host directory immutable to other processes or
  identities.
- `BubblewrapProcessSettings.read_only_workspace` changes the shell
  mount, not the separate host-side file tools. Use
  `WorkspacePolicy(read_only=True)` when the agent itself must receive
  no mutation or shell tools.

### Shell tools and output

With `enable_shell=True`, every shell-capable backend exposes `shell`.
If `ShellPolicy.enable_background_shell=True`, it also exposes:

- `shell_start`;
- `shell_status`;
- `shell_output`;
- `shell_kill`; and
- `shell_list`.

The local process manager enforces the configured background-process
count and timeout and writes logs under `.andromeda-shell/`. Bubblewrap
applies both `ShellPolicy` and provider-side caps. Other provider-backed
background implementations are less uniform; validate timeout, output,
process count, and listing behavior for the selected backend before
enabling them in a service.

Foreground output remains inline up to `max_output_chars` (40,000 by
default). Larger supported results are stored under
`.andromeda-shell/tool_results/` and the tool returns a path plus the
last ten lines. Use `read_file` with line ranges to inspect the spill
file. Treat that directory as potentially sensitive operational data and
include it in retention and cleanup rules.

Provider-backed tools may accept a workspace-relative `cwd`. Local shell
tools always run at the workspace root. `WorkspaceSession.cleanup()`
kills local background processes before provider destruction; do not
call cleanup while tools are still running.

### Seeds are trusted setup operations

Sessions accept one seed or an ordered sequence:

| Seed                   | Behavior                                                                                                                                |
|------------------------|-----------------------------------------------------------------------------------------------------------------------------------------|
| `FileSeed`             | Writes one text or binary file below the staging root and enforces the configured per-file size limit.                                  |
| `DirectorySeed`        | Recursively copies a host directory. It rejects symlinks by default but does not use `.gitignore` to filter secrets or build artifacts. |
| `GitSeed`              | Runs host `git clone` (and, when needed, `git checkout`) with an optional ref, depth, target path, and timeout.                         |
| `S3SnapshotSeed`       | Declared but raises `NotImplementedError`.                                                                                              |
| `PostgresSnapshotSeed` | Declared but raises `NotImplementedError`.                                                                                              |

Seed behavior

Seeds run on the host staging area during session creation, before agent
tools are returned and before remote providers synchronize the
workspace. They are application-authorized bootstrap actions:
`read_only` and shell command/network policies do not constrain them.
Validate source directories and Git URLs, avoid embedding credentials,
and pre-filter files before constructing a seed.

### Provider examples

Local host execution is explicit:

``` python
from andromeda.workspace import WorkspacePolicy, WorkspaceSession

session = WorkspaceSession.create(
    backend="local_fs",
    root="./workspace",  # Required for local_fs.
    policy=WorkspacePolicy(enable_shell=True),
)
```

Postgres VFS is file-only. Use a unique namespace for the intended
isolation and retention scope:

``` python
from andromeda.workspace import (
    PostgresVFSSettings,
    WorkspacePolicy,
    WorkspaceSession,
)

session = WorkspaceSession.create(
    backend="postgres_vfs",
    settings=PostgresVFSSettings(
        connection_string="postgresql://user:password@db.example/andromeda",
        namespace_key="tenant-42-run-7f6c",
        ensure_schema=False,  # Apply schema changes through deployment controls.
    ),
    policy=WorkspacePolicy(enable_shell=False),
)
```

Bubblewrap defaults to no network, no inherited host environment, no
host container engine, dropped capabilities, and disabled nested user
namespaces:

``` python
from andromeda.workspace import (
    BubblewrapProcessSettings,
    ShellPolicy,
    WorkspacePolicy,
    WorkspaceSession,
)

session = WorkspaceSession.create(
    backend="bubblewrap_process",
    settings=BubblewrapProcessSettings(),
    policy=WorkspacePolicy(
        enable_shell=True,
        shell=ShellPolicy(
            allowed_commands=("python3", "pytest", "rg"),
            timeout_seconds=60,
        ),
    ),
)
```

Resource limits such as cgroup quotas and seccomp are not active merely
because their default values exist. Configure `cgroup_parent` (and
whether cgroups are required) and/or `seccomp_profile_path` when your
deployment requires those controls. Additional read/write binds and host
networking expand the trust boundary.

gVisor requires Docker with `runsc` configured:

``` python
from andromeda.workspace import (
    GVisorContainerSettings,
    WorkspacePolicy,
    WorkspaceSession,
)

session = WorkspaceSession.create(
    backend="gvisor_container",
    settings=GVisorContainerSettings(
        image="registry.example/andromeda-agent@sha256:<approved-digest>",
        runtime="runsc",
        network=False,
        read_only_rootfs=True,
    ),
    policy=WorkspacePolicy(enable_shell=True),
)
```

Pin and scan the image, restrict access to the Docker daemon, and
remember that `read_only_rootfs=True` does not make the separately
mounted workspace read-only.

MicroVM support has two direct-session settings types:

``` python
from andromeda.workspace import (
    ContainerdKataSettings,
    FileSeed,
    WorkspacePolicy,
    WorkspaceSession,
)

session = WorkspaceSession.create(
    backend="microvm",
    settings=ContainerdKataSettings(
        control_plane_url="https://sandbox-control-plane.internal",
        token="short-lived-service-token",
        image="registry.example/andromeda-agent@sha256:<approved-digest>",
        runtime="io.containerd.kata.v2",
        ttl_seconds=3600,
        quotas={"memory_bytes": 2 * 1024**3, "vcpus": 2},
    ),
    seed=FileSeed("README.md", "Temporary experimental workspace.\n"),
    policy=WorkspacePolicy(enable_shell=True),
)
```

`ContainerdKataSettings` expects a deployment-owned HTTP control plane
that implements Andromeda's preflight, sandbox, copy, exec, process, and
destroy contract. `NerdctlDevSettings` is a local development
alternative that shells out to nerdctl and Kata; it is not the
production control plane.

### Container-engine access from bubblewrap

Use `ContainerEngineSettings` only when a trusted bubblewrap agent must
access a host Docker, Podman, or Colima API. Enabling it discovers or
validates a Unix socket, bind-mounts the socket at
`/run/container-engine.sock` by default, sets the matching host
variable, and exempts the selected CLI basename from the default
deny-list.

``` python
from andromeda.workspace import (
    BubblewrapProcessSettings,
    ContainerEngineSettings,
    ShellPolicy,
    WorkspacePolicy,
    WorkspaceSession,
)

session = WorkspaceSession.create(
    backend="bubblewrap_process",
    settings=BubblewrapProcessSettings(
        container_engine=ContainerEngineSettings(
            enabled=True,
            engine="docker",  # docker, podman, or colima conventions
            socket_path="/run/docker.sock",  # Strict explicit override.
        )
    ),
    policy=WorkspacePolicy(
        enable_shell=True,
        shell=ShellPolicy(allowed_commands=("docker",)),
    ),
)
```

Without `socket_path`, discovery checks an applicable Unix host variable
and then engine-specific standard locations. `command` overrides the
executable; `sandbox_socket_path` overrides the in-sandbox mount path
and must be an absolute, non-root path without `..` segments.

Container-engine access is configured through the nested
`container_engine` object. A read-only socket bind does **not** make the
API read-only: control of a host container engine commonly enables
privileged containers and arbitrary host mounts. Prefer a dedicated
remote builder or isolated engine for untrusted workloads.

`ShellPolicy.allow_denied_commands` can remove other basenames from the
deny-list, but it does not grant operating-system capabilities or create
mounts. Docker, Podman, and nerdctl are intentionally rejected in that
field; provision container-engine access through settings instead.

### Lifecycle, durability, and concurrency

Generated session homes use this layout:

``` text
~/.andromeda/agent-home/<session_id>/workspace
~/.andromeda/agent-home/<session_id>/metadata.json
```

Metadata records the backend, root ownership, session ID, seed type
names, redacted policy summary, and provider metadata. It is diagnostic
metadata, not an immutable audit trail. `ShellPolicy.extra_env` values
are redacted from the policy summary; do not put secrets in paths,
labels, seed contents, or other metadata fields.

Cleanup destroys the provider, kills locally tracked background
processes, and removes an owned generated root. It does not remove
caller-provided roots or a Postgres VFS namespace. Copy any needed
artifacts to durable storage before leaving an owned session context.

Workspace filesystem operations do not provide a session-wide
transaction or a global writer lock. `apply_patch` is atomic only for
one invocation. Parallel coworkers, shell commands, host processes, and
file tools can race on the same files; remote staging/copy providers add
another synchronization boundary. Partition files by worker, avoid
simultaneous shell and file mutations, and serialize merge/test steps.
Ensure all calls have stopped before cleanup.

## Guidewire tool factory

`andromeda.tools.guidewire.make_guidewire_tools` builds twelve
ClaimCenter lookup tools:

`get_claim_details`, `get_claim_activities`, `get_claim_notes`,
`get_claim_exposures`, `get_claim_contacts`,
`get_claim_vehicle_incidents`, `get_claim_reserves`,
`get_claim_payments`, `get_claim_checks`, `get_claim_history_events`,
`search_claim_documents`, and `get_policy_details`.

The module uses Basic authentication and PDF extraction. Install the
optional extra, supply credentials from an approved secret source, and
use only a trusted HTTPS endpoint:

``` console
pip install "andromeda[guidewire]"
```

Then construct the tool set:

``` python
import os
from andromeda.tools.guidewire import make_guidewire_tools

guidewire = make_guidewire_tools(
    base_url=os.environ["GUIDEWIRE_BASE_URL"],
    username=os.environ["GUIDEWIRE_USERNAME"],
    password=os.environ["GUIDEWIRE_PASSWORD"],
)

result = guidewire["get_claim_details"].invoke({"claim_id": "cc:123"})
```

These tools can return claims, contacts, notes, payments, and
document-derived text. Apply claim-level authorization before exposing
them, minimize scopes, redact logs/traces, and set retention rules for
model prompts and outputs. The factory does not provide user-to-claim
authorization on its own.

## MCP tools

MCP tools can be discovered and registered during configuration loading,
then resolved by name like other registry tools. Stdio servers execute a
configured local process; HTTP servers send data and credentials to a
remote endpoint. Review the server, command, environment, headers,
network destinations, tool filter, and lifecycle before use. See
`../integrations/mcp-servers`.

## Production checklist

Before deploying an agent with tools:

1.  Inventory every tool and the identity/credentials it uses.
2.  Enforce authorization in code or the downstream service, not in the
    prompt.
3.  Minimize filesystem roots, command allowlists, network destinations,
    and token scopes.
4.  Select and test a workspace backend against the actual threat model.
5.  Bound file size, command duration, output size, background
    processes, and model iterations.
6.  Treat tool arguments, outputs, web content, and repository text as
    untrusted.
7.  Keep secrets out of prompts, workspace seeds, metadata, traces, and
    spill files.
8.  Test denied paths, symlink escapes, command bypass attempts, network
    failures, cleanup, and concurrent mutation.
9.  Define artifact, Postgres namespace, log, and trace retention
    explicitly.

## Common errors

`Unknown tool '...'`  
Register the tool before loading YAML, import the module that performs
registration, or provide the correct scoped `Toolkit`.

Search tools cannot initialize  
Set `TAVILY_API_KEY` before importing `andromeda.tools` and confirm the
deployment permits Tavily egress.

`crawl_url` reports a missing dependency  
Install `crawl4ai` and run `crawl4ai-setup` in the deployment image.

Filesystem path validation fails  
Use a path under the configured root. Avoid symlinks unless the policy
and security review explicitly allow them.

Shell is missing  
Confirm `WorkspacePolicy.enable_shell=True`, the backend supports shell,
the policy is not read-only, and the tool profile is compatible.

Sandbox creation fails  
Run `python -m andromeda.workspace check`, then verify the selected
executable/runtime, user namespaces, image, socket permissions, and
provider settings on the same host and identity used by the service.
