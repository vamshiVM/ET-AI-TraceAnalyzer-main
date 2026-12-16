# Using Configuration

Prefer one runnable-specific model per configuration file and load it through
`AgentConfig`, `SupervisorConfig`, `WorkspaceAgentConfig`, or
`TeamConfig`. This keeps ownership explicit and avoids a universal
application envelope.

> **Deprecated since 1.2.0**
>
> `AndromedaConfig` is the legacy supervisor-and-agent-catalog bundle. It
> remains available in 1.2 but will be removed in Andromeda 1.3. Constructing
> it emits `DeprecationWarning`. The bundle examples on
> this page are retained only to help existing applications migrate.

The legacy section covers three practical patterns:

- Loading from a YAML file.
- Loading from inline YAML (string in Python).
- Handling common loading errors cleanly.

Workspace-backed teams use the separate canonical `TeamConfig` shape
documented in [Teams](teams.md); do not pass an `AndromedaConfig` to `Team`.
`SupervisorConfig` can load a supervisor-only file directly, and
`WorkspaceAgentConfig` inherits that same normalized loader. The name
`AndromedaConfig` denotes the supervisor-and-agent-catalog bundle described
on this page; it is not a universal wrapper around every runnable config type.

> **Important: This is not the same YAML as `.andromeda` runner definitions**
>
> Both surfaces are YAML, and both describe agents, so it is easy to reach for
> the wrong one. The difference is who runs the result.
>
> `AndromedaConfig` — this page — is **a supervisor bundle your code
> constructs**. You load a file, get validated agent and supervisor configs,
> and pass those objects to `Supervisor(...)`. The file has
> no name of its own, nothing discovers it, and nothing can run it: your
> application decides what to build from it and when.
>
> [YAML and JSON runner workflows](yaml_and_json_runtime_workflows.md) — files under `.andromeda/` — are **named,
> runnable definitions**. `AndromedaRunner.discover()` finds them by
> directory convention, and `await runner.arun("name")` or
> `andromeda run <name>` executes one with no application code in between.
> That surface adds things a config file has no concept of: discovery scopes,
> `validate`, dependency edges between nodes, templates, and declared
> `outputs`.
>
> For new application-owned orchestration, load the runnable-specific config
> models directly. Use `.andromeda` definitions when the workflow is itself
> the deliverable — versioned, reviewable, and runnable by someone who is not
> editing Python.

![Configuration loading flow from trusted YAML or JSON through environment interpolation, tool resolution, optional MCP registration, Pydantic validation, and runtime object construction.](/_static/diagrams/concepts/configuration-flow.svg)

*Loading is an initialization action, not just deserialization: tool
resolution and MCP registration can make executable capabilities available.*

**config.yaml**

``` yaml
agents:
  researcher:
    name: researcher
    model:
      name: llama3.1:8b
      provider: litellm
      other_args:
        base_url: http://localhost:11434
    tools:
      - web_search          # Built-in tools referenced by name
      - news_search
    checkpointer:
      backend: in-memory
supervisor:
  name: supervisor
  model:
    name: llama3.1:8b
    provider: litellm
  enable_planning: true
  allow_async_tasks: false
  checkpointer:
    backend: in-memory
```

**Loading and running**

When loading from YAML, built-in tools are automatically registered.
String tool names in the config are resolved to actual tool instances:

``` python
from andromeda.config import AndromedaConfig
from andromeda import HumanMessage
from andromeda.core.supervisor import Supervisor

cfg = AndromedaConfig.load_from_file("config.yaml")
# Tools specified as strings in YAML are now resolved to BaseTool instances
supervisor = Supervisor(agents=list(cfg.agents.values()), config=cfg.supervisor)
result = supervisor.invoke([
    HumanMessage(content="Summarize the competitive landscape for open-source LLM orchestration tools.")
])
print(result[-1].content)
```

## How loading works internally

`AndromedaConfig.load_from_file(...)` parses YAML/JSON, then normalizes
and validates it. During normalization, Andromeda can:

- Resolve tool names (for example, `web_search`) to real tool instances.
- Interpolate environment variables in strings using `${VAR_NAME}`
  syntax.
- Register MCP servers and expose MCP tools (if `mcp_servers` is
  present).

If validation fails, you get a descriptive `ValueError` that includes
context.

## Checkpointer Configuration

Agents and supervisors can declare LangGraph persistence settings with
`checkpointer`. The default is `in-memory` for backward compatibility.
Use `none` to disable persistence, or `postgres` with a connection
string when persistent checkpoints are required.

``` yaml
checkpointer: in-memory

# Equivalent object form:
checkpointer:
  backend: postgres
  connection_string: ${DATABASE_URL}
  setup: false
```

Postgres support is optional; install the `checkpointer-postgres` extra
before using `backend: postgres`. This is separate from Andromeda
workflow `.checkpoint(...)` nodes, which are human-interrupt points in a
workflow.

## Inline YAML (In-Memory Config)

Use inline YAML when you want dynamic configuration without creating a
file first, for example in tests, notebooks, or generated workflows.

``` python
from andromeda.config import AndromedaConfig
from andromeda.config.yaml_utils import yaml_load

inline_yaml = """
agents:
  researcher:
    name: researcher
    model:
      name: qwen3:8b
      provider: litellm
    tools:
      - web_search
supervisor:
  name: supervisor
  model:
    name: qwen3:8b
    provider: litellm
"""

data = yaml_load(inline_yaml)
cfg = AndromedaConfig.load_from_config(data)
print(type(cfg).__name__)  # AndromedaConfig
```

### Advanced inline mode (normalize only)

If you want normalized data without full top-level validation, use
`strict=False`:

``` python
from andromeda.config import AndromedaConfig
from andromeda.config.yaml_utils import yaml_load

partial_yaml = """
supervisor:
  name: supervisor
  model:
    name: qwen3:8b
    provider: litellm
"""

data = yaml_load(partial_yaml)
normalized = AndromedaConfig.load_from_config(data, strict=False)
print(type(normalized))  # dict
print(normalized.keys())
```

## Environment Variable Interpolation

Andromeda supports `${VAR_NAME}` interpolation while loading config.

``` yaml
agents:
  researcher:
    name: researcher
    model:
      name: qwen3:8b
      provider: openai
      other_args:
        api_key: ${OPENAI_API_KEY}
        base_url: ${OPENAI_BASE_URL}
```

If a referenced variable is missing, loading raises a clear error with:

- The source file or config origin.
- The missing variable name.
- The location in the config tree.
- The exact expression (for example, `${OPENAI_API_KEY}`).

## Error Handling Patterns

Production code should catch and surface config errors early at startup.

Common failure cases:

- File not found (`FileNotFoundError`).
- Unsupported extension (must be `.json`, `.yml`, or `.yaml`).
- Unknown tool names in `tools` list.
- Missing required sections/fields in strict mode.
- Missing environment variables used in `${VAR}` placeholders.

### Recommended startup loader

``` python
from andromeda.config import AndromedaConfig

def load_config_or_exit(path: str) -> AndromedaConfig:
    try:
        return AndromedaConfig.load_from_file(path)
    except FileNotFoundError as exc:
        raise SystemExit(f"Config file missing: {exc}")
    except ValueError as exc:
        # Covers schema validation, unknown tools, bad extensions,
        # and missing env vars during interpolation.
        raise SystemExit(f"Invalid config: {exc}")
```

### Unknown tool example

If YAML references a tool that is not registered, loading fails with a
clear message that includes the tool name and owning agent.

``` yaml
agents:
  researcher:
    name: researcher
    model:
      name: fake-model
      provider: litellm
    tools:
      - this_tool_does_not_exist_123
```

``` python
from andromeda.config import AndromedaConfig

try:
    AndromedaConfig.load_from_file("config_invalid_tools.yaml")
except ValueError as exc:
    print(exc)
    # Message includes unknown tool id and agent context.
```

## Best Practices

- Keep one canonical file per independently loaded runnable configuration.
- Use inline YAML for tests and generated configs.
- Fail fast on startup by loading and validating once.
- Prefer explicit tool registration for custom tools before loading.
- Use `strict=False` only when intentionally working with partial
  configs.
- Do not introduce new `AndromedaConfig` bundles; migrate existing bundles
  before upgrading to Andromeda 1.3.

**Using custom tools in YAML:**

If you have custom tools, register them before loading the config:

``` python
from andromeda.tools import tool
from andromeda.tools.toolkit import register_tool
from andromeda.config import AndromedaConfig

@tool
def my_custom_tool(query: str) -> str:
    """Custom tool for specific processing."""
    return f"Custom processing: {query}"

# Register before loading config
register_tool(my_custom_tool)

# Now use it in config.yaml:
# tools:
#   - my_custom_tool

cfg = AndromedaConfig.load_from_file("config.yaml")

# If not using config.yaml, this step is not needed
```
