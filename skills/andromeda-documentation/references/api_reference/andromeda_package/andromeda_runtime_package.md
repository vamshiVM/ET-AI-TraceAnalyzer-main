# andromeda.runtime package

The runtime is the config-driven entry point for applications that
discover agents and workflows from `.andromeda/` directories. The
package-level `AndromedaRuntime` and `RunResult` APIs cover normal
usage; the submodules below expose definition resolution, registry,
validation, serialization, and workflow extension points.

`AndromedaRuntime` discovers YAML/JSON definitions and exposes matching
`run`/`arun` and `stream`/`astream` APIs. YAML workflow edges are
executed as concurrent dependency stages by `RuntimeWorkflow`. See
`../basic_concepts/runtime-workflows` for the execution, state, event,
and agent-isolation contracts.

`AndromedaRuntime.build_agent(name)` returns the normal shared cached
agent. Passing `slot="label"` requests a dedicated cached instance for
callers that need to isolate mutable agent state; runtime workflows
assign workflow- and node-qualified slots automatically.

Runtime agent files can declare `policy` and `settings` mappings. Use
`andromeda.runtime.agents.resolve_agent_payload` when custom
construction needs all three resolved objects -- `WorkspaceAgentConfig`,
optional `WorkspacePolicy`, and optional provider settings. The
compatibility helper `normalize_agent_payload` continues to return only
the config object. See
`Declarative runtime agent files <runtime-agent-workspace-config>` for
the backend-to-settings mapping and merge behavior.

## Submodules

## andromeda.runtime.agents module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.runtime.agents

</div>

## andromeda.runtime.context module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.runtime.context

</div>

## andromeda.runtime.registry module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.runtime.registry

</div>

## andromeda.runtime.validation module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.runtime.validation

</div>

## andromeda.runtime.workflows module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.runtime.workflows

</div>

## andromeda.runtime.json_utils module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.runtime.json_utils

</div>

## Package API

<div class="autoclass" members="">

andromeda.runtime.AndromedaRuntime

</div>

<div class="autoclass">

andromeda.runtime.RunResult

</div>
