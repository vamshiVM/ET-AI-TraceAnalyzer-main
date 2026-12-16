# andromeda.workspace package

Workspace sessions bind filesystem and shell tools to a backend, policy,
seed, and lifecycle. `BubblewrapProcessSettings.container_engine`
accepts `ContainerEngineSettings` for explicit Docker, Podman, or Colima
socket access. See `Workspace sessions <workspace-sessions>` for usage
and
`Container-engine access from bubblewrap <bubblewrap-container-engine>`
for the security contract.

Import the re-exported policies, settings, providers, seeds,
availability checks, and session types directly from
`andromeda.workspace`. Provider modules are included below for custom
control-plane and backend integrations.

## Submodules

## andromeda.workspace.policy module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.policy

</div>

## andromeda.workspace.provider_settings module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.provider_settings

</div>

## andromeda.workspace.session module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.session

</div>

## andromeda.workspace.seeds module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.seeds

</div>

## andromeda.workspace.backends module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.backends

</div>

## andromeda.workspace.availability module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.availability

</div>

## andromeda.workspace.providers module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.providers

</div>

## andromeda.workspace.sandbox_providers module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.workspace.sandbox_providers

</div>

## Package exports

`andromeda.workspace` re-exports the supported policies, settings,
seeds, providers, availability checks, and session objects documented at
their canonical module paths above. They are intentionally not rendered
twice.
