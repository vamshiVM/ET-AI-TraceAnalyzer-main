# Skills

Andromeda skills are versioned Markdown instruction packages discovered
by `SkillsMiddleware`. The model first sees each skill's name and
description, then calls `load_skill` to activate the full instructions.
An active skill can also make specifically named, process-registered
tools available.

Skills are included in the base package; no optional dependency is
required.

<figure>
<img src="/_static/diagrams/concepts/skills-disclosure.svg"
class="align-center" style="width:100.0%"
alt="/_static/diagrams/concepts/skills-disclosure.svg" />
<figcaption>Full instructions and supporting resources enter context
only after activation, and activation belongs to the current graph-state
lifecycle.</figcaption>
</figure>

<div class="important">

<div class="title">

Important

</div>

Security boundary

A skill is model-visible instruction content, not passive documentation.
Treat every `SKILL.md` and supporting file as trusted code-adjacent
configuration: require ownership, review, versioning, provenance, and
tests. `allowed-tools` is **not** an authorization boundary and does not
remove tools already configured on an agent.

</div>

## How progressive disclosure works

For each agent execution, the middleware:

1.  scans configured sources when `skills_metadata` is absent or empty;
2.  adds skill names, descriptions, and optional annotations to the
    system message;
3.  injects `load_skill` and `read_skill_file` when at least one skill
    was discovered;
4.  returns the selected `SKILL.md` body, without YAML frontmatter,
    inside `<skill_instructions>` tags when the model calls
    `load_skill`;
5.  records the skill name in `active_skills` for the current LangGraph
    state; and
6.  on later model calls in that thread, resolves the active skill's
    declared `allowed-tools` from Andromeda's default tool registry.

Activation can take effect during the same agent run: a model may call
`load_skill`, receive the instructions, and call an activated tool on
its next model turn. Persistence across separate runs depends on the
agent's thread/checkpointer lifecycle. It is not a cross-process
deployment registry.

When non-empty skill metadata already exists in state, the middleware
does not rescan the filesystem. Start a new state/thread or explicitly
manage checkpoint lifecycle when deploying updated skill content.

## Directory layout

A source can be either a parent directory whose immediate children are
skills:

``` text
skills/
├── create-sales-order/
│   ├── SKILL.md
│   └── references/
│       └── validation.md
└── review-policy/
    └── SKILL.md
```

or the skill directory itself:

``` text
skills/create-sales-order/
└── SKILL.md
```

Discovery is not a recursive search for nested `SKILL.md` files.
Configure a source at the parent or direct-skill level shown above.
Supporting Markdown files under an activated skill are discovered
recursively.

## `SKILL.md` format

Each file must be UTF-8 Markdown beginning with YAML frontmatter:

``` markdown
---
name: create-sales-order
description: Create a validated sales order when a user requests order entry.
license: Internal
compatibility: Requires the approved order service.
metadata:
  owner: sales-platform
  version: "3"
allowed-tools: create_order lookup_customer
---

# Create a sales order

1. Confirm the customer identifier.
2. Validate the amount and currency.
3. Ask for confirmation before calling `create_order`.
```

`name` and `description` are required. Follow these rules for
predictable, portable skill discovery:

- make `name` match the parent directory name;
- use 1--64 lowercase alphanumeric/hyphen characters, without a leading,
  trailing, or repeated hyphen;
- keep `description` at 1--1024 characters and state both what the skill
  does and when to use it;
- keep optional `compatibility` at no more than 500 characters;
- use a mapping for optional `metadata` (keys and values are converted
  to strings); and
- express experimental `allowed-tools` as a space-delimited string, not
  a YAML list.

For backward compatibility, Andromeda currently logs a warning and still
loads some non-conforming names. Company CI should treat those warnings
as failures; future behavior or other Agent Skills consumers may be
stricter. Overlong descriptions and compatibility text are truncated. A
`SKILL.md` larger than 10 MiB is rejected when loaded.

## Filesystem backend

The filesystem backend interprets sources as virtual paths beneath
`repo_root`. A leading slash does not make a source host-absolute:

``` python
from pathlib import Path

from andromeda.core.middleware.skills import SkillsMiddleware

skills_middleware = SkillsMiddleware(
    backend="filesystem",
    repo_root=Path("/srv/andromeda/content"),
    sources=["/skills/team", "/skills/project"],
)
```

This reads from `/srv/andromeda/content/skills/team` and
`/srv/andromeda/content/skills/project`. Sources are processed in order;
when several sources define the same skill name, the later source's
metadata wins.

`repo_root` defaults to the process's current working directory. Set it
explicitly in production so a launch-directory change cannot select a
different skill library. The content backend is not a process or
filesystem sandbox; isolate the workload and expose only an approved,
read-only content tree.

## In-memory backend

The in-memory backend is useful for unit tests and generated skill
packages. Keys use virtual POSIX paths and values must be bytes:

``` python
skills_middleware = SkillsMiddleware(
    backend="in-memory",
    sources=["/skills"],
    in_memory_files={
        "/skills/review-policy/SKILL.md": (
            b"---\n"
            b"name: review-policy\n"
            b"description: Review changes against the internal policy.\n"
            b"---\n\n"
            b"Require an owner and rollback plan.\n"
        ),
    },
)
```

## Attach middleware to an agent

<div class="warning">

<div class="title">

Warning

</div>

**Registration is only needed for tools referenced by name.** A skill's
`allowed-tools` field is a name-based lookup against the process-wide
default `Toolkit`, so every name it lists must be registered — exactly
like a tool named in YAML/JSON or string configuration.

</div>

Register any dynamically activated tools before creating/loading the
agent, then attach `SkillsMiddleware` through `MiddlewareConfig`:

``` python
from pathlib import Path

from langchain_core.messages import HumanMessage

from andromeda.config import AgentConfig, MiddlewareConfig, ModelConfig
from andromeda.core import Agent
from andromeda.core.middleware.skills import SkillsMiddleware
from andromeda.tools import register_tools, tool

@tool
def create_order(customer_id: str, amount: float) -> str:
    """Create an order after application-level authorization."""
    return f"created order for {customer_id}: {amount:.2f}"

# The default Toolkit is process-wide. Register deterministic, reviewed
# names once during startup.
register_tools([create_order])

skills = SkillsMiddleware(
    backend="filesystem",
    repo_root=Path("/srv/andromeda/content"),
    sources=["/skills"],
)

agent = Agent(
    AgentConfig(
        name="order-agent",
        model=ModelConfig(provider="openai", name="<approved-model>"),
        prompt=(
            "Load an applicable skill before acting. "
            "Never bypass application authorization or confirmation."
        ),
        middleware=MiddlewareConfig(enabled=True, custom=[skills]),
    )
)

messages = agent.invoke(
    [
        HumanMessage(
            content=(
                "Use the create-sales-order skill, then create an order "
                "for customer C-100 for 249.99."
            )
        )
    ],
    thread_id="order-request-4821",
)
print(messages[-1].content)
```

The application must still enforce identity, authorization, validation,
confirmation, idempotency, and audit rules inside or in front of
`create_order`. A model instruction is not an access-control decision.

## Workspace agents and YAML

`WorkspaceAgentConfig.skill_sources` automatically adds
`SkillsMiddleware`. In runtime YAML, the aliases are:

``` yaml
workspace:
  backend: bubblewrap_process

skills:
  backend: filesystem
  sources:
    - /skills/company
    - /skills/project
```

For a workspace agent, the active workspace path becomes `repo_root`.
Seed the approved skill tree into that workspace before the agent runs.
Choose the workspace backend and policy independently; enabling skills
does not strengthen workspace isolation.

## Dynamic tool behavior

`allowed-tools` controls only tool discovery from Andromeda's
process-wide default `Toolkit` after the skill is active:

- a listed name that is not registered is skipped with a warning;
- registration itself does not make the tool available until an
  applicable skill is active;
- tools supplied directly in `AgentConfig.tools` remain available
  whether or not a skill lists them; and
- tool names are process-global by default, so multi-tenant services
  must avoid using the global registry as a tenant authorization
  mechanism.

Use separate processes or explicitly scoped toolkits/policies where
trust domains differ. Put authorization in the tool implementation and
validate it again at the downstream service.

## Supporting Markdown

When `load_skill` activates a skill, its result lists supporting `.md`
files. The model can then call:

``` text
read_skill_file(
    skill_name="create-sales-order",
    relative_path="references/validation.md",
    start_line=0,
    end_line=100,
)
```

The skill must already be active. Paths are relative to the skill
directory, must not contain `..`, and must end in `.md`. Line indexes
are zero-based and `end_line` is exclusive.

`read_skill_file` does not expose scripts, binaries, or arbitrary files.
Skill scripts are not executed automatically; running one requires a
separate filesystem/shell tool and the permissions of that tool and
workspace. Review such files even though the built-in skill reader
cannot open them.

## Testing and governance

At minimum, test each production skill for:

- valid, unique metadata and deterministic source precedence;
- correct activation from realistic user requests;
- refusal or clarification for ambiguous and out-of-scope requests;
- exact tool availability before and after activation;
- downstream authorization and confirmation on every side-effecting
  tool;
- prompt-injection attempts inside user input, retrieved content, and
  skill references;
- checkpoint behavior after a skill is updated or removed; and
- token/cost impact of metadata, instructions, and supporting
  references.

Maintain an owner, version, approval record, rollback procedure, and
review date for each company skill. Do not store credentials or personal
data in skill content. Treat source additions and source-order changes
as production policy changes.

## Troubleshooting

No skills are listed  
Confirm `repo_root` and the virtual `sources` mapping, the immediate
directory layout, UTF-8 encoding, and valid frontmatter. Discovery
problems are logged as warnings.

`load_skill` is not available  
The built-in tools are injected only after at least one skill is
discovered. Fix discovery before adding the tool manually.

An allowed tool is missing  
Register the exact tool name in the default Toolkit before agent/config
construction, activate the skill, and check startup warnings.

Updated instructions are not visible  
Non-empty metadata in thread/checkpoint state prevents a rescan. Use a
new lifecycle state or an application-managed migration for existing
threads.

## See also

- `../advanced_concepts/middleware`
- `../basic_concepts/tools`
- `../basic_concepts/workspace-agents`
