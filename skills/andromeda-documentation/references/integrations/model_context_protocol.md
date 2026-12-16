# Model Context Protocol (MCP)

Andromeda can discover tools from Model Context Protocol (MCP) servers
and expose them as ordinary LangChain tools. Use this integration when a
tool is already available through MCP or when a separately operated tool
service is a better ownership boundary than in-process Python.

<div class="important">

<div class="title">

Important

</div>

MCP expands the authority available to an agent. Andromeda does not
authenticate users, approve individual MCP calls, or make an untrusted
MCP server safe. Treat server processes, remote endpoints, tool
descriptions, and returned content as part of your application's trust
boundary.

</div>

Install the pinned MCP client:

``` bash
python -m pip install "andromeda[mcp]"
```

The extra installs `mcp==1.22.0`. It is optional and does not change a
base Andromeda installation unless the `mcp` extra is selected.

## Create an agent with MCP tools

This walkthrough builds one agent that can open GitHub issues through
GitHub's own MCP server. Every step runs in Python. Running the same
agent from a YAML configuration is a separate process, described in [Run
the same agent from a YAML
configuration](#run-the-same-agent-from-a-yaml-configuration).

### Step 1: have a reachable MCP server and a credential

Andromeda is an MCP *client*. The server, its tool names, and its
permission model belong to whoever operates it.

For example purposes, we will be using Github's MCP to showcase
Andromeda's integration with an MCP server.

GitHub offers two forms:

| Form   | Endpoint or command                                                                   | Notes                                                                                                             |
|--------|---------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------|
| Hosted | `https://api.githubcopilot.com/mcp/`                                                  | Streamable HTTP. `.../mcp/x/issues` serves only the issues toolset, and a `/readonly` suffix removes write tools. |
| Local  | `docker run -i --rm -e GITHUB_PERSONAL_ACCESS_TOKEN ghcr.io/github/github-mcp-server` | stdio. The container runs with your host's Docker authority.                                                      |

Both authenticate with a GitHub personal access token whose scopes cover
the toolsets you enable; issue tools need `repo`. Export it before the
process starts, and scope it to the repositories the agent may touch:

``` bash
export GITHUB_MCP_TOKEN="github_pat_..."
```

### Step 2: describe the server in a dictionary

The key is the server name. Every field is described under
`Server fields <mcp-server-fields>`. `include_tools` is the allowlist of
advertised short names you intend to expose:

``` python
import os

MCP_SERVERS = {
    "github": {
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/",
        "headers": {
            "Authorization": f"Bearer {os.environ['GITHUB_MCP_TOKEN']}",
            "X-MCP-Toolsets": "issues",
        },
        "include_tools": ["issue_write", "issue_read", "list_issues"],
    },
}
```

`X-MCP-Toolsets` is GitHub's own header and narrows what the server
advertises. `include_tools` narrows what Andromeda registers from
whatever was advertised. Use both: the first limits the credential's
exposed surface, the second limits the agent's.

The same declaration in a configuration file is the `mcp_servers:` block
shown in [Run the same agent from a YAML
configuration](#run-the-same-agent-from-a-yaml-configuration). There,
`${NAME}` placeholders replace `os.environ` lookups.

### Step 3: build the tools

`build_mcp_tools` connects to each server, lists its tools, applies the
filters, and returns ordinary LangChain tools. The registered name is
the prefix (the server key by default), an underscore, and the
advertised short name:

``` python
from andromeda.tools.mcp_adapter import build_mcp_tools

tools = build_mcp_tools(MCP_SERVERS)
print([tool.name for tool in tools])
# ['github_issue_write', 'github_issue_read', 'github_list_issues']
```

This call is synchronous and does real work: it fails here if the
endpoint is unreachable, the token is rejected, or a tool schema is
invalid. Run it during application startup, not on the first request.

### Step 4: check what the model will actually see

Tool names, descriptions, and argument schemas come from the server,
change with the server's version, and go straight into the model's
prompt. Print the tools to ensure what you actually receive:

``` python
issue_write = next(tool for tool in tools if tool.name == "github_issue_write")

print(issue_write.description)
print(issue_write.args_schema.model_json_schema())
```

For `issue_write`, `method`, `owner`, and `repo` are required; `method`
accepts `create` or `update`. `title`, `body`, `labels`, and `assignees`
are the usual creation arguments. Call it once yourself, in a scratch
repository, before an agent is allowed to:

``` python
print(
    issue_write.invoke(
        {
            "method": "create",
            "owner": "my-org",
            "repo": "mcp-sandbox",
            "title": "Andromeda MCP connectivity check",
            "body": "Opened directly from the tool, before any model was involved.",
        }
    )
)
```

<div class="warning">

<div class="title">

Warning

</div>

That call creates a real issue. `issue_write` also updates and closes
existing issues, and a personal access token is a coarse credential: it
carries your own permissions on every repository in scope. For an agent
that should only read, use the hosted server's `/readonly` suffix or the
`X-MCP-Readonly` header rather than relying on the prompt.

</div>

### Step 5: give the tools to an agent

MCP tools are passed in `AgentConfig.tools` like any other tool. Pass
the whole list, or a filtered subset when one agent should only see part
of the server's surface:

``` python
from andromeda import HumanMessage
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core.agent import Agent

agent = Agent(
    AgentConfig(
        name="triage",
        model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
        prompt=(
            "You file GitHub issues for my-org/mcp-sandbox. Search existing "
            "issues first, never modify or close one, and report the number "
            "and URL of anything you create."
        ),
        tools=tools,
    )
)

response = agent.invoke(
    [
        HumanMessage(
            content=(
                "The nightly export job failed twice with a timeout. Open an "
                "issue titled 'Nightly export times out' describing both runs."
            )
        )
    ]
)
print(response)
```

Each call made through these tools opens its own short-lived MCP
connection, because the tools are bound to the configuration rather than
to a live session. Bind them to an `MCPRuntime` instead when call volume
or per-request isolation matters; see [Choose a
lifecycle](#choose-a-lifecycle).

## Run the same agent from a YAML configuration

| Python                                   | YAML                                                              |
|------------------------------------------|-------------------------------------------------------------------|
| The `MCP_SERVERS` dictionary (step 2)    | The `mcp_servers:` block                                          |
| `os.environ["GITHUB_MCP_TOKEN"]`         | `"${GITHUB_MCP_TOKEN}"`, expanded during loading                  |
| `build_mcp_tools(MCP_SERVERS)` (step 3)  | Performed by `AndromedaConfig.load_from_file` itself              |
| Inspecting `tool.args_schema` (step 4)   | No equivalent; inspect in Python or with the server's own tooling |
| `AgentConfig(..., tools=tools)` (step 5) | An `agents:` entry whose `tools:` lists registered names          |

Each Python step and its declarative equivalent

``` yaml
mcp_servers:
  github:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    headers:
      Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
      X-MCP-Toolsets: issues
    include_tools:
      - issue_write
      - issue_read
      - list_issues

agents:
  triage:
    name: triage
    model:
      provider: openai
      name: gpt-4.1-mini
    prompt: >-
      You file GitHub issues for my-org/mcp-sandbox. Search existing issues
      first, never modify or close one, and report the number and URL of
      anything you create.
    tools:
      - github_issue_write
      - github_issue_read
      - github_list_issues

supervisor:
  name: supervisor
  model:
    provider: openai
    name: gpt-4.1-mini

planner:
  model:
    provider: openai
    name: gpt-4.1-mini
```

Export the referenced secrets first. Andromeda expands only the
`${NAME}` form, fails if a referenced variable is missing, and does not
load a `.env` file automatically:

``` bash
export GITHUB_MCP_TOKEN="github_pat_..."
```

`AndromedaConfig.load_from_file` returns a supervisor-level
configuration, so the `supervisor` and `planner` blocks are required
with a `model` each, even when the file declares a single agent.
Omitting either one fails validation, and it fails only after MCP
discovery has already run.

``` python
from andromeda import HumanMessage
from andromeda.config import AndromedaConfig
from andromeda.core.agent import Agent

config = AndromedaConfig.load_from_file("config.yaml")
agent = Agent(config.agents["triage"])

print(
    agent.invoke(
        [HumanMessage(content="Open an issue for the nightly export timeout.")]
    )
)
```

A name in `tools:` that does not match a registered tool fails during
loading. If that happens, work through [A tool name does not
resolve](#a-tool-name-does-not-resolve).

Loading is not a passive parse. With the default `register_mcp=True`,
`AndromedaConfig.load_from_file` connects to every configured server,
lists its tools, registers the selected tools, and only then resolves
agent tool names. Startup can therefore fail because a command is
absent, an endpoint is unreachable, authentication is rejected, or
discovery returns an invalid tool schema. Perform this loading in a
controlled initialization phase rather than on the first production
request. `register_mcp=False` skips that discovery, but then agent tool
names resolve only if the same tools were already registered another
way, such as an earlier `build_mcp_tools(..., register=True)` call.

Several servers of mixed transports can be declared together. Each one
gets its own prefix, so names never collide:

``` yaml
mcp_servers:
  github:
    transport: http
    url: https://api.githubcopilot.com/mcp/x/issues
    headers:
      Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
    include_tools:
      - issue_write

  files:
    transport: stdio
    command: /usr/local/bin/python
    args:
      - /opt/company-mcp/files_server.py
      - --root
      - /srv/andromeda/input
    env:
      LOG_LEVEL: INFO
    prefix: fs
    include_tools:
      - read_file
      - list_directory
```

The registered names are `github_issue_write`, `fs_read_file`, and
`fs_list_directory`.

## Choose a lifecycle

Andromeda provides two MCP lifecycles. Pick one deliberately:

| Lifecycle            | Behavior                                                                                                                                               | Appropriate use                                                                                           |
|----------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------|
| Configuration-driven | Loading `AndromedaConfig` discovers tools and registers them in the process-global default toolkit. Each tool call opens a short-lived MCP connection. | Small applications, command-line jobs, and processes with one trusted MCP configuration.                  |
| Execution-scoped     | A dedicated `Toolkit` and `MCPRuntime` hold registrations and long-lived sessions for one execution context.                                           | Concurrent services, request or tenant isolation, and workloads that make many calls to the same servers. |

## Server fields

`mcp_servers` normally maps a server name to these fields:

| Field           | Applies to | Meaning                                                                                                                              |
|-----------------|------------|--------------------------------------------------------------------------------------------------------------------------------------|
| `transport`     | Both       | `stdio` or `http`. The default is `stdio`. A configuration with `url` and no `command` is also treated as HTTP by the adapter.       |
| `command`       | stdio      | Executable string or an argv list. Required for stdio.                                                                               |
| `args`          | stdio      | Additional argument string or list. Strings are not shell-split.                                                                     |
| `cwd`           | stdio      | Working directory for the child process.                                                                                             |
| `env`           | stdio      | Environment map passed to the SDK's server parameters.                                                                               |
| `url`           | HTTP       | Streamable HTTP MCP endpoint. Required for HTTP.                                                                                     |
| `headers`       | HTTP       | String-to-string request headers, commonly including authorization.                                                                  |
| `include_tools` | Both       | Allowlist of advertised short names. If omitted, all advertised tools are candidates.                                                |
| `exclude_tools` | Both       | Denylist of advertised short names, applied after the allowlist.                                                                     |
| `prefix`        | Both       | Registered-name prefix. It defaults to the server key. The empty string removes the prefix; avoid that when collisions are possible. |

In Python the same fields are dictionary keys:

``` python
MCP_SERVERS = {
    "github": {
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/",
        "headers": {"Authorization": f"Bearer {token}"},
        "include_tools": ["issue_write"],
        "exclude_tools": [],
        "prefix": "github",
    },
}
```

In YAML a list of one-server mappings is also accepted and normalized to
a mapping:

``` yaml
mcp_servers:
  - github:
      transport: http
      url: https://api.githubcopilot.com/mcp/
      headers:
        Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
  - files:
      command: /usr/local/bin/python
      args: [/opt/company-mcp/files_server.py]
```

Prefer mapping style for maintainability and to prevent accidental
duplicate keys during composition. Python has no equivalent list form.

## Transport behavior

### stdio

The adapter starts `command` directly; it does not invoke a shell. Put
each argument in `command` or `args` separately. The child process runs
with the application's operating-system identity and is not
automatically placed in a WorkspaceAgent sandbox.

GitHub's local server is a container, so the command is the container
runtime and the image is the last argument. `-i` is required because MCP
speaks over the child's stdin and stdout.

In Python:

``` python
import os

MCP_SERVERS = {
    "github": {
        "transport": "stdio",
        "command": "/usr/bin/docker",
        "args": [
            "run",
            "-i",
            "--rm",
            "-e",
            "GITHUB_PERSONAL_ACCESS_TOKEN",
            "-e",
            "GITHUB_TOOLSETS",
            "ghcr.io/github/github-mcp-server",
        ],
        "env": {
            "GITHUB_PERSONAL_ACCESS_TOKEN": os.environ["GITHUB_MCP_TOKEN"],
            "GITHUB_TOOLSETS": "issues",
        },
        "include_tools": ["issue_write", "list_issues"],
    },
}
```

In YAML:

``` yaml
mcp_servers:
  github:
    transport: stdio
    command: /usr/bin/docker
    args:
      - run
      - -i
      - --rm
      - -e
      - GITHUB_PERSONAL_ACCESS_TOKEN
      - -e
      - GITHUB_TOOLSETS
      - ghcr.io/github/github-mcp-server
    env:
      GITHUB_PERSONAL_ACCESS_TOKEN: "${GITHUB_MCP_TOKEN}"
      GITHUB_TOOLSETS: issues
    include_tools:
      - issue_write
      - list_issues
```

`env` does not replace the child environment: the MCP SDK starts the
process with a safe inherited subset (`HOME`, `LOGNAME`, `PATH`,
`SHELL`, `TERM`, `USER`) and merges `env` on top. Nothing else from the
parent process is passed through, so name every variable the server
needs.

Use an absolute executable and script path in services. Pin and review
the server package or image tag, restrict its service account, constrain
its network and file access outside Andromeda, and capture its stderr in
application logging. Reaching the container runtime this way also grants
the agent's process whatever authority that runtime has.

### Streamable HTTP

The `http` transport uses the MCP SDK's Streamable HTTP client. It is
not a generic JSON `POST` endpoint, so a simple `curl -X POST` is not an
adequate compatibility test.

GitHub's hosted server accepts the toolset in the path, in a header, or
both. The `/readonly` suffix is the strongest of the three because the
server, not the client, drops the write tools.

In Python:

``` python
import os

MCP_SERVERS = {
    "github": {
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/x/issues",
        "headers": {
            "Authorization": f"Bearer {os.environ['GITHUB_MCP_TOKEN']}",
            "X-MCP-Toolsets": "issues",
        },
        "include_tools": ["issue_write", "issue_read", "list_issues"],
    },
}
```

In YAML:

``` yaml
mcp_servers:
  github:
    transport: http
    url: https://api.githubcopilot.com/mcp/x/issues
    headers:
      Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
      X-MCP-Toolsets: issues
    include_tools: [issue_write, issue_read, list_issues]
```

Use TLS verification, private networking where appropriate, short-lived
scoped credentials, and server-side authorization. Header values are
ordinary Python strings after configuration loading; do not log the
resolved configuration.

## Filtering and names

Filters compare exact names advertised by the MCP server, before
prefixing. `include_tools` is an allowlist; `exclude_tools` can remove
entries from that allowlist. `prefix` replaces the server key in the
registered name.

In Python:

``` python
MCP_SERVERS = {
    "github": {
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/",
        "headers": {"Authorization": f"Bearer {token}"},
        "prefix": "gh",
        "include_tools": ["issue_write", "issue_read", "list_issues"],
        "exclude_tools": ["issue_write"],
    },
}
```

In YAML:

``` yaml
mcp_servers:
  github:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    headers:
      Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
    prefix: gh
    include_tools:
      - issue_write
      - issue_read
      - list_issues
    exclude_tools:
      - issue_write
```

Either way the registered names are `gh_issue_read` and
`gh_list_issues`: the denylist removed the issue-creation tool that the
allowlist had admitted. Filtering reduces accidental exposure, but it is
not an authorization system. The token still permits `issue_write` at
GitHub; only a read-only endpoint or a narrower token changes that.

## Tool schemas and results

Andromeda converts each advertised JSON Schema to a Pydantic argument
model on a best-effort basis. Common object properties, required fields,
primitives, arrays, and enums are supported; not every JSON Schema
construct can be represented exactly. Exercise every approved tool with
representative inputs before rollout.

Text content is joined into the string returned to the model. Non-text
content is rendered with a representation, and an MCP result marked as
an error raises `RuntimeError`. Do not assume returned content is
trusted just because the transport or server is trusted; it can contain
prompt injection or sensitive data.

## Execution-scoped isolation

The default registry is process-global. Do not use it to load different
tenant-specific server or credential configurations concurrently. A
per-tenant GitHub token is exactly this case: registering it globally
would let any other request reach GitHub as that tenant. Instead, create
an `ExecutionContext`, a scoped `Toolkit`, and an `MCPRuntime` for each
isolation boundary.

The configuration is still ordinary data, so it can be written inline or
read from a file. In YAML, with the token left as a placeholder that the
execution context supplies per request:

``` yaml
mcp_servers:
  github:
    transport: http
    url: https://api.githubcopilot.com/mcp/x/issues
    headers:
      Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
    include_tools:
      - issue_write
      - list_issues

agents:
  triage:
    name: triage
    model:
      provider: openai
      name: gpt-4.1-mini
    prompt: File and read issues for this tenant's repository only.
    tools:
      - github_issue_write
      - github_list_issues

supervisor:
  name: supervisor
  model:
    provider: openai
    name: gpt-4.1-mini

planner:
  model:
    provider: openai
    name: gpt-4.1-mini
```

In Python, each request gets its own context, toolkit, runtime, and
token:

``` python
import asyncio
import copy

import yaml

from andromeda import HumanMessage
from andromeda.config import AndromedaConfig
from andromeda.core.agent import Agent
from andromeda.core.workflow import ExecutionContext
from andromeda.tools.mcp_adapter import MCPRuntime
from andromeda.tools.toolkit import Toolkit

config_data = yaml.safe_load(open("tenant-config.yaml"))


async def run_request(config_data: dict, tenant_token: str) -> object:
    context = ExecutionContext(
        name="tenant-a",
        env={"GITHUB_MCP_TOKEN": tenant_token},
    )
    context.toolkit = Toolkit()

    # MCPRuntime.open uses the mapping exactly as written, so substitute the
    # per-request credential before the sessions are opened.
    servers = copy.deepcopy(config_data["mcp_servers"])
    servers["github"]["headers"]["Authorization"] = f"Bearer {tenant_token}"

    context.mcp_runtime = await MCPRuntime.open(
        servers,
        execution_context=context,
    )

    try:
        config = AndromedaConfig.load_from_config(
            {**config_data, "mcp_servers": servers},
            execution_context=context,
        )
        agent = Agent(config.agents["triage"])
        return await agent.ainvoke(
            [HumanMessage(content="Open an issue for the failed nightly export.")]
        )
    finally:
        await context.mcp_runtime.aclose()


result = asyncio.run(run_request(config_data, "github_pat_tenant_a"))
```

The two entry points treat the execution context differently, which is
easy to get wrong. `AndromedaConfig.load_from_config` expands `${NAME}`
from the context's `env` before falling back to the process environment.
`MCPRuntime.open` performs no such expansion: it only merges the
context's `env` into the environment of a *stdio* child process. A stdio
GitHub container therefore picks up a per-request
`GITHUB_PERSONAL_ACCESS_TOKEN` from the context, while an HTTP
`Authorization` header must be substituted in Python, as above. Loading
afterward reuses the runtime's already-discovered tools rather than
opening a second connection.

`MCPRuntime.open()` initializes every session on a dedicated event-loop
thread. Tool discovery and calls stay bound to that loop. Always close
the runtime in `finally`; otherwise sessions, transports, subprocesses,
and the dispatcher thread can remain allocated.

Use a fresh context and toolkit per request, tenant, or other chosen
isolation unit. Do not reuse a populated toolkit with a different MCP
runtime because it can retain tools bound to the earlier configuration.

## Manually managed sessions

For low-level integrations, `open_mcp_sessions` exposes initialized SDK
sessions and `load_from_sessions` builds tools bound to them. It takes
the same server mapping as everything else, so the configuration can
come from a file:

``` yaml
github:
  transport: http
  url: https://api.githubcopilot.com/mcp/x/issues
  headers:
    Authorization: "Bearer ${GITHUB_MCP_TOKEN}"
  include_tools:
    - issue_write
```

Note that this file holds the server mapping alone, without the
`mcp_servers` key, because these functions take that mapping directly.
Environment placeholders in it are not expanded by these low-level
functions; substitute them yourself before calling.

``` python
import os

from andromeda.tools.mcp_adapter import load_from_sessions, open_mcp_sessions

mcp_config = {
    "github": {
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/x/issues",
        "headers": {
            "Authorization": f"Bearer {os.environ['GITHUB_MCP_TOKEN']}",
        },
        "include_tools": ["issue_write"],
    },
}

async with open_mcp_sessions(mcp_config) as sessions:
    raw_session = sessions["github"]["session"]
    raw_result = await raw_session.call_tool(
        "issue_write",
        {
            "method": "create",
            "owner": "my-org",
            "repo": "mcp-sandbox",
            "title": "Opened through a raw MCP session",
        },
    )

    reusable_tools = await load_from_sessions(sessions)
```

The returned mapping values contain `session` and `config` keys. Objects
must not escape the context manager. This API does not itself register
the returned tools; bind or register them only within the intended
execution scope. Troubleshooting ---------------

### Discovery fails during configuration loading

Check the first nested exception. Confirm the optional extra is
installed, the command or URL is correct, all `${NAME}` values are
exported, and the server can complete MCP initialization and tool
listing from the same runtime identity and network namespace.

### A tool name does not resolve

Compare the advertised short name with `include_tools` and
`exclude_tools`. Then construct the registered name as
`<prefix>_<short_name>`. The default prefix is the top-level server key.
Server upgrades also rename tools: GitHub's issue creation tool is
`issue_write` in current releases and was `create_issue` in earlier
ones, so re-run discovery and print the names instead of trusting a
pinned list.

### The wrong server or credentials are used

Look for process-global registrations from an earlier configuration
load. In a multi-request service, use execution-scoped contexts and
toolkits. Ensure a scoped toolkit is not reused across credentials or
runtimes.

### Calls are slow

Configuration-driven tools open a connection for each call. Use
`MCPRuntime` or manually managed sessions when repeated initialization
is the measured bottleneck, and retain explicit cleanup.

## Further reading

See the [Model Context Protocol
specification](https://modelcontextprotocol.io/specification/) for
protocol semantics, and the [GitHub MCP server
repository](https://github.com/github/github-mcp-server) for the
endpoints, toolsets, headers, token scopes, and tool schemas used in the
examples above. A server's own documentation remains the authority for
its installation, authentication, supported tools, and operational
guarantees.
