# Command-line interface (CLI)

The `andromeda` command supports two related ways of working with the
framework:

- **Declarative runtime commands** discover and run agents and workflows
  under `.andromeda/`. These are `run`, `list`, `inspect`, and
  `validate`.
- **Python-project helpers** generate and inspect the `AndromedaConfig`
  files used by `Team`, `Supervisor`, and other Python APIs. These
  include `setup`, `generate-config`, `validate-config`, and
  `visualize`.

Keep those configuration surfaces distinct. A generated
`config.example.yaml` is an application configuration loaded with
`AndromedaConfig.load_from_file(...)`; it is not a runtime agent or
workflow definition. See `basic_concepts/configuration` for application
config and `basic_concepts/runtime-workflows` for the declarative
runtime.

## Installation

The CLI dependencies are optional. Install the `cli` extra in the same
environment as Andromeda:

``` bash
python -m pip install "andromeda[cli]"
andromeda --version
andromeda --help
```

The supported entry point is the installed `andromeda` script. The
package does not currently provide a `python -m andromeda.cli` module
entry point. Without the extra, invoking the script prints the missing
dependency names and the installation command.

The root command accepts `--version` and `-v`/`--verbose`. Put a root
option before the subcommand, for example `andromeda --verbose list`.
Every subcommand supports `--help`.

## Command summary

| Command               | Purpose                                                                      |
|-----------------------|------------------------------------------------------------------------------|
| `run`                 | Execute a discovered runtime agent or workflow.                              |
| `list`                | List discovered runtime definitions and their scopes.                        |
| `inspect`             | Show a definition's source metadata and, with JSON output, raw payload.      |
| `validate`            | Validate declarative runtime definitions.                                    |
| `generate-config`     | Write an example `AndromedaConfig` YAML and/or JSON file.                    |
| `validate-config`     | Perform basic structural validation of an application config file.           |
| `setup`               | Interactively scaffold a Python-based Andromeda project.                     |
| `generate-env`        | Write an example environment-variable file.                                  |
| `diagnose`            | Run selected dependency, connectivity, environment, config, and tool checks. |
| `show-config-options` | Print a compact application-config field reference.                          |
| `show-env-vars`       | Print the CLI's environment-variable reference table.                        |
| `show-tools`          | List tools currently registered in the default toolkit.                      |
| `visualize`           | Generate a best-effort Mermaid, text, SVG, or PNG workflow diagram.          |

CLI commands

## Declarative runtime layout

Runtime discovery checks the **exact project root** supplied with
`--root`, or the current working directory when it is omitted. It does
not walk parent directories. Pass the directory that contains
`.andromeda` (in the case below, pass
<span class="title-ref">project/</span>), not the `.andromeda` directory
itself. The CLI will then look for the `.andromeda` directory inside
that project root.

``` text
project/
└── .andromeda/
    ├── andromeda.yaml
    ├── agents/
    │   ├── reviewer.yaml
    │   └── writer.json
    └── workflows/
        ├── triage.yaml
        └── review/
            ├── workflow.yaml
            └── steps.py
```

The project registry accepts:

- `.andromeda/agents/*.yaml`, `*.yml`, and `*.json`;
- direct workflow files with those three extensions; and
- workflow bundles containing `workflow.yaml` or `workflow.yml`.

Unless `--no-global` is used, the same agent and workflow directories
are loaded from `~/.andromeda`. `--global-root` replaces that directory
and must point directly to the alternate global config root. Project and
global `andromeda.yaml`/`andromeda.yml` files can provide
`agent_defaults`, `workflow_defaults`, and `mcp_servers`.

When a name exists in both scopes, the registry exposes names such as
`review--project` and `review--global`. When an agent and a workflow
share an unsuffixed name, use `--kind`. `andromeda list` shows the
effective name, kind, scope, and source path that resolution will use.

### Runtime agent workspace configuration

Agent files accept top-level `policy` and `settings` blocks for the
`WorkspaceAgent` created by the runtime:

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
  shell:
    allowed_commands: [python3, pytest]
settings:
  network_mode: none
```

A declared `policy` is a complete policy override. Omitted values
therefore come from `WorkspacePolicy` itself, including
`enable_shell=False`. Nested fields and environment placeholders are
validated before the agent is built. See
`Declarative runtime agent files <runtime-agent-workspace-config>` for
the full policy, settings, backend, and container-engine contract.

## Runtime commands

### `run`

Execute one discovered agent or workflow:

``` text
andromeda run [OPTIONS] NAME [PROMPT]
```

| Option                    | Behavior                                                                                                                       |
|---------------------------|--------------------------------------------------------------------------------------------------------------------------------|
| `--kind agent|workflow`   | Select a kind when resolution is ambiguous.                                                                                    |
| `--input JSON`            | Supply runtime inputs as a JSON object.                                                                                        |
| `--input-file FILE`       | Read runtime inputs from a JSON object in a file. Mutually exclusive with `--input`.                                           |
| `--state-file FILE`       | For a non-streaming workflow, load public state from a JSON object and write the successful final state back to the same path. |
| `--root DIRECTORY`        | Use this exact project directory for `.andromeda` discovery.                                                                   |
| `--global-root DIRECTORY` | Replace the default `~/.andromeda` global root.                                                                                |
| `--no-global`             | Exclude all global definitions and defaults.                                                                                   |
| `--dry-run`               | Resolve the entry and return its effective input without invoking the agent or building/executing the workflow.                |
| `--json`                  | Emit a normalized JSON result. With `--stream`, emit one JSON event per line.                                                  |
| `--raw`                   | Include state, messages, and the verbose raw payload in `--json` output. It has no effect without `--json`.                    |
| `--stream`                | Stream agent chunks or runtime workflow lifecycle events.                                                                      |

`run` options

Examples:

``` bash
# An agent accepts a positional prompt.
andromeda run reviewer "Review the staged changes"

# An agent can also read the `prompt` key from structured input.
andromeda run reviewer --kind agent --input '{"prompt":"Review auth.py"}'

# A workflow receives a JSON object.
andromeda run review --kind workflow \
  --input '{"prompt":"Review auth.py","severity":"high"}' --json

# Input files avoid shell quoting and are preferable for larger payloads.
andromeda run review --kind workflow --input-file request.json --json

# Emit newline-delimited JSON events for a log collector.
andromeda run review --kind workflow --stream --json \
  --input '{"prompt":"Review auth.py"}'
```

For a workflow, a positional `PROMPT` is folded into `inputs.prompt`. An
explicit `prompt` inside `--input` or `--input-file` wins over the
positional value. For an agent, the positional prompt wins; if it is
omitted, `inputs.prompt` must be a string.

`--dry-run` is an execution preview, not full validation: it does not
build the selected definition, load function modules, or detect workflow
cycles. Run `andromeda validate` separately. `--stream` cannot be
combined with `--state-file` or `--dry-run`.

Without `--json`, the CLI prints the most concise available result.
Workflow `outputs.result` becomes the preferred text result, so use
`--json` when the complete declared output mapping is part of the
contract. JSON output is compact by default; `--raw` adds the full
state/messages/raw payload while still removing reserved `__` state
keys.

### `list`

List the runtime registry:

``` text
andromeda list [--kind agent|workflow] [--json]
               [--root DIRECTORY] [--global-root DIRECTORY] [--no-global]
```

``` bash
andromeda list --root /srv/my-project --no-global
andromeda list --kind workflow --json
```

Use `--no-global` in reproducible builds so a developer's home-directory
definitions cannot change the registry.

### `inspect`

Show resolved source metadata:

``` text
andromeda inspect [OPTIONS] NAME
```

``` bash
andromeda inspect review--global --kind workflow
andromeda inspect reviewer --kind agent --json
```

Text output shows `name`, `kind`, `scope`, and `source`. JSON output
also includes the raw definition under `raw`. Treat that output as
sensitive if configuration files contain inline credentials or internal
prompts.

### `validate`

Validate one runtime definition or everything in scope:

``` text
andromeda validate [OPTIONS] [NAME]
```

``` bash
andromeda validate --root /srv/my-project --no-global
andromeda validate review --kind workflow --json
```

The options are `--kind`, `--json`, `--root`, `--global-root`, and
`--no-global`. Agent validation normalizes typed configuration, tools,
environment placeholders, workspace policy, and supported backend
settings. Workflow validation checks parsing, node shape, duplicate node
names, and edge endpoints. Function modules are not imported, referenced
functions are not checked, and graph cycles are rejected only when
execution or streaming plans the workflow's dependency stages.

<div class="important">

<div class="title">

Important

</div>

The current command reports invalid definitions in its text/JSON payload
but does not set a non-zero process exit code for validation findings.
CI jobs must parse `--json` and fail when `valid` is false; do not rely
on the shell status alone.

</div>

### Workflow execution and trust boundary

Edges define dependency stages. Independent nodes in a stage run
concurrently; an edge-less workflow runs sequentially in declaration
order. Parallel start and chunk events may interleave, while results are
committed to state in node declaration order. See
`basic_concepts/runtime-workflows` for templates, node result shapes,
output folding, async APIs, cancellation, and lifecycle.

Workflow `function` nodes import Python modules from the workflow
directory. Paths cannot be absolute or escape the bundle, but imported
code executes in the CLI process with the CLI user's host permissions.
Workspace agent policies do not sandbox function nodes. Run only
reviewed definitions from trusted project/global roots.

## Application configuration commands

### `generate-config`

Generate a Python API application-config example:

``` text
andromeda generate-config [-f yaml|json|both] [-o DIRECTORY] [-i]
```

The default writes `config.example.yaml` to the current directory. JSON
uses `config.example.json`; `--format both` writes both. `--interactive`
asks questions before generating the mapping. The output directory must
already exist, and an existing file with the same name is replaced.

``` bash
mkdir -p config
andromeda generate-config --format both --output-dir config
andromeda validate-config config/config.example.yaml
```

### `validate-config`

Perform basic structural checks on an `AndromedaConfig` YAML or JSON
file:

``` text
andromeda validate-config [-f yaml|json] [SOURCE]
```

When `SOURCE` is omitted, the command selects the first filename
matching its `*config*.yaml|yml|json` search in the current directory.
Pass an explicit path in automation. This command checks required
top-level sections and basic model fields;
`andromeda diagnose --check-config` additionally attempts a full
`AndromedaConfig.load_from_file(...)` parse and tool resolution.

Like runtime `validate`, `validate-config` currently prints errors
without setting a failing process exit code. It should not be used as a
shell-status-only CI gate.

### `setup`

Run the interactive Python-project wizard:

``` bash
andromeda setup
```

The wizard can scaffold Team, Supervisor, or `WorkflowBuilder` projects.
It may create the selected project directory, common source/test/docs
directories, `config.yaml`, `.env.example`, `requirements.txt`, a
quickstart script, `README.md`, `pyproject.toml`, and `.gitignore`. It
writes directly to the chosen relative project path, so review the
target before accepting prompts and do not point it at an existing
project without a backup.

The wizard does not generate the `.andromeda/agents` and
`.andromeda/workflows` declarative layout described above.

## Environment and inspection commands

### `generate-env`

Write `.env.example` in an existing directory:

``` text
andromeda generate-env [-o DIRECTORY] [-i]
                       [--include-pyeztrace] [--include-optional]
```

The current defaults include both the PyEzTrace and optional
provider/template variables. The two `--include-*` switches are retained
compatibility switches and are already enabled by default; there is
currently no `--no-include-*` form. `--interactive` adds explanatory
comment lines. An existing `.env.example` is replaced.

Generated values are placeholders. Copy only the variables your
application uses, keep real secrets out of version control, and prefer
your company's managed secret store for deployed environments.

### `show-config-options` and `show-env-vars`

These commands print concise tables maintained by the CLI:

``` bash
andromeda show-config-options
andromeda show-env-vars
```

They are discovery aids, not exhaustive provider or backend references.
Use `installation`, `basic_concepts/configuration`, and the relevant
integration page for the authoritative configuration contract.

### `show-tools`

Import the built-in tool module and list tools registered in the
process's default `Toolkit`:

``` bash
andromeda show-tools
```

Custom tools registered only by your application will not appear in a
separate CLI process unless its startup imports and registers them there
as well.

## Diagnostics

`diagnose` accepts these independent checks:

| Option               | Check                                                                                        |
|----------------------|----------------------------------------------------------------------------------------------|
| `--check-deps`       | Python, selected packages, and the `pip` and `git` executables.                              |
| `--test-connections` | Network reachability for the configured built-in probes (currently local Ollama and Tavily). |
| `--check-env`        | Presence of `.env`/`.env.example` and the CLI's required-variable set.                       |
| `--check-config`     | Candidate config structure plus `AndromedaConfig` parsing.                                   |
| `--check-tools`      | Default tool registry and string tool references in candidate configs.                       |

`diagnose` options

With no options, all checks run, including outbound connectivity probes:

``` bash
andromeda diagnose
andromeda diagnose --check-config --check-tools
```

Diagnostics summarize observations but do not currently turn every
failed check into a non-zero process exit. Treat the output as
troubleshooting data, not a compliance or readiness attestation.

## Visualization

`visualize` generates a best-effort view of Team, Supervisor, or Python
`WorkflowBuilder` structure:

``` text
andromeda visualize [SOURCE] [-t auto|team|supervisor|workflow]
                     [-f mermaid|svg|png|text] [-o PATH]
```

`SOURCE` can be an `AndromedaConfig` YAML/JSON file, a Python
entrypoint, or a project directory. Without it, discovery prefers a
config-like filename in the current directory and then `main.py`.
Auto-detection and custom workflow extraction use source-text
heuristics, so always compare the diagram with the code before using it
for design or control review.

``` bash
andromeda visualize config.yaml --type team --output team.mmd
andromeda visualize main.py --type workflow --format text --output workflow.txt
andromeda visualize config.yaml --type supervisor --output supervisor.svg
```

Mermaid and text output need no external renderer. SVG/PNG output
invokes the `mmdc` executable; if it is unavailable or rendering fails,
the command saves a `.mmd` fallback instead.

## Production and CI guidance

For repeatable company-wide usage:

- Pin `--root` and use `--no-global` in CI and services unless centrally
  managed global definitions are explicitly part of the deployment.
- Run `andromeda validate --json` and inspect its `valid` field before
  deployment. Validation does not execute function imports or prove a
  workflow is safe.
- Code-review `.andromeda` changes. Function nodes are trusted host
  Python, and agent files can provision workspace and shell
  capabilities.
- Prefer `--input-file` over shell-embedded JSON for complex or
  sensitive payloads. Protect state files because they can contain
  prompts and model output.
- Avoid `--raw` and `inspect --json` in broadly visible logs unless
  their contents have been reviewed for secrets and regulated data.
- Use `--stream --json` for machine consumers; non-JSON streamed
  mappings may span multiple display lines.
- Close programmatically created runtimes after use. CLI runtime
  commands do this automatically, including on streaming errors and
  interrupts.
