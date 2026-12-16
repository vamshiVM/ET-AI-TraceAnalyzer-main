Changelog All notable changes to this project will be documented in this
file.

1.1.14 (2026-08-06) Massive documentation update Added automatically
generated/self-healing class diagrams with a workflow to push to Miro
via API

Overall documentation improvement, including new high-level diagrams

Agent Langfuse evaluator support Agents, supervisors, and workspace
agents can now reuse workflow Langfuse evaluators through
AgentConfig.evaluation or Agent.with_evaluators(...). Built-in
evaluators support declarative configuration, use the existing bounded
scheduler and trace correlation, and scope scores by agent name.

One-shot processes can call wait_for_evaluations() before exit to finish
pending evaluator model calls and Langfuse score flushing.

Fix bug Fix bug involving supervisor dying before its spawned async
tasks complete, throwing empty error messages

Python 3.11+ support Added Python 3.13 and 3.14 to the supported
versions and CI test matrix.

Declarative workspace policy and provider settings Runtime agent
YAML/JSON files now accept top-level policy and settings blocks. Nested
WorkspacePolicy, FilePolicy, ShellPolicy, and backend-specific provider
settings support environment interpolation and can be inherited through
recursively merged agent_defaults.

Added ShellPolicy.allow_denied_commands for explicit basename-matched
exemptions from the default command deny-list. Container-engine commands
must use the dedicated provider capability instead, because a policy
exemption does not mount an engine socket.

Replaced the bubblewrap-specific allow_host_docker and
docker_socket_path settings with ContainerEngineSettings. Bubblewrap can
now expose Docker, Podman, or Colima through a validated read-only
Unix-socket bind, set the matching host variable, and permit the
configured CLI command. Host engine access remains disabled by default
and grants host-equivalent control.

Added resolve_agent_payload() for callers that need the resolved
(WorkspaceAgentConfig, policy, settings) tuple before constructing a
WorkspaceAgent. normalize_agent_payload() retains its config-only return
contract.

Concurrent YAML workflow nodes Replaced the synchronous YAML workflow
engine with a native async engine. RuntimeWorkflow now exposes arun and
astream alongside sync compatibility, and AndromedaRuntime.arun/astream
use those native async paths instead of moving an entire workflow to a
background thread.

Nodes with satisfied dependencies are grouped into stages and execute
concurrently. Workflows without explicit edges remain sequential. Each
parallel function receives an isolated state snapshot, then stage
results are folded into shared state in declaration order for
deterministic writes.

Agent nodes use their async streaming path and receive
workflow/node-scoped cached instances, preventing mutable agent state
from leaking between nodes or between workflows that reference the same
agent definition.

Function nodes support sync functions, async def functions, and returned
awaitables. A function module is loaded once per workflow run so its
functions share one module namespace.

Parallel streaming events may interleave by node. Closing an async
stream cancels unfinished stage tasks, and node failures preserve the
original exception with node-name context.

Workflow validation now rejects duplicate node names during build as
well as unknown edge endpoints; circular dependencies remain rejected
during execution planning.

Added the slot keyword to AndromedaRuntime.build_agent for callers that
need a dedicated cached instance while retaining the default shared
cache. This is useful for workflows that use the same agent definition
across multiple nodes.

1.1.13 (2026-07-23) Runtime workflow template rendering Fixed agent-node
workflow inputs being rendered twice. Values containing literal {{...}}
are now preserved after their initial state/input template expansion.

Langfuse v4.0 Langfuse has been upgraded to \>=v4.0. This brings cool
changes such as realtime trace streaming and updated graphs.

1.1.12 (2026-07-23) WorkflowBuilder improvements Added with_retry for
node level retries with backoff, jitter and attempts.

Added timeout for async nodes.

Databricks provider simplification Replaced databricks-langchain with a
thin OpenAI-compatible adapter over ChatOpenAI and OpenAIEmbeddings.

Removed the Databricks extra and its unitycatalog-langchain,
langchain-community, and langgraph-prebuilt constraints. Install the
existing openai extra instead.

DATABRICKS_HOST and DATABRICKS_TOKEN now supply the default serving URL
and API key; values in ModelConfig.other_args take precedence.

Bubblewrap workspace hardening Bubblewrap commands now stream bounded
output, terminate process groups on timeout, limit /tmp, keep
environment values out of process argv, redact command metadata, disable
nested user namespaces, and drop command capabilities by default.

Added opt-in delegated cgroup-v2 quotas, compiled-BPF seccomp profiles,
host networking, host Docker access, inherited environment variables,
additional read-only/read-write mounts, read-only shell workspaces, and
pre-command recovery snapshots.

Added provider-backed background process lifecycle tools and
workspace-relative cwd.

WorkspaceAgent now defaults directly to
workspace_backend="bubblewrap_process" and raises actionable
configuration guidance when bubblewrap is unavailable. The auto mode and
unisolated fallback option have been removed; alternative backends must
be explicit.

Expanded unit and opt-in integration coverage for lifecycle cleanup,
resource controls, Docker, curl, toolchain visibility, secret handling,
and snapshot safety.

Oversized bubblewrap foreground and background shell results now spill
to unique workspace files readable in chunks; the inline tool result
identifies the backend-absolute file and shows the last ten lines. Tail
reads remain memory-bounded for newline-free output.

Added view_image to every workspace tool profile, including
backend-visible path aliases and base64-backed binary image records for
Postgres VFS.

Bubblewrap now validates delegated cgroup-v2 parents/controllers, scopes
snapshot retention when no session ID is present, and enforces
background deadlines with an independent watchdog.

v1.1.11 (2026-07-16) Databricks model provider Added a databricks
provider to get_chat_model and get_embedding_model, dispatching to
ChatDatabricks / DatabricksEmbeddings from the Databricks-maintained
databricks-langchain package.

ModelConfig.name is the Model Serving endpoint name — foundation model
APIs, external models proxied through Databricks, and custom/fine-tuned
served models all work. For embeddings, name is mapped onto
DatabricksEmbeddings’ endpoint argument (that class has no model field
and ignores unknown kwargs rather than erroring, so passing model= would
silently leave endpoint unset).

Authentication uses the databricks-sdk default credential chain
(DATABRICKS_HOST/DATABRICKS_TOKEN, a CLI profile, ambient notebook/job
credentials, or a workspace_client passed through other_args) — no
Andromeda-specific auth layer.

Requires the optional extra: pip install 'andromeda\[databricks\]'.

The extra pins the stack a little further back than the default install:
via unitycatalog-langchain, it caps langchain at 1.2.10 and langgraph at
1.0.x, and pins langgraph-prebuilt\<=1.0.8 (1.0.9+ need langgraph\>=1.1
without declaring it). The test suite passes on that combination. These
pins come out once unitycatalog-langchain supports langchain\>1.2.10.

Added unit tests in tests/test_langtils_databricks_provider.py and an
integration guide at docs/source/integrations/databricks.rst.

Ignore-rule matching IgnoreMatcher.is_ignored now memoizes per-directory
results, so an ignored ancestor chain is walked once per directory
instead of once per file beneath it. This mostly shows up in the
workspace snapshot walk added in 1.1.10, which checks every file in a
workspace root against the same handful of ignored directories.

is_ignored also no longer resolves every candidate path up front: paths
already under the matcher’s root are matched as given, with
expanduser()/resolve() kept as a fallback for paths that aren’t.

Added IgnoreMatcher.invalidate_cache() and
VFSIgnoreMatcher.invalidate_cache(), which clear the cached ignore rules
and directory results so a long-lived matcher picks up edits to
.gitignore/.andromedaignore on disk (#127).

v1.1.10 (2026-07-13) Runtime workspace snapshotting
AndromedaRuntime.run/arun now snapshot every workspace-backed agent’s
files before and after a (non-dry-run) invocation and diff them, so
RunResult.artifacts reflects the files a run actually touched instead of
staying permanently empty (#123).

Added RunResult.artifact_changes: per-file diff metadata alongside
artifacts — path, status (added/modified/removed), and
lines_added/lines_removed computed git-stat style. Line counts are 0
when a file’s content couldn’t be captured (binary or over the 1MB diff
cap); the file is still detected as changed via mtime.

The snapshot walk honors each workspace root’s
.gitignore/.andromedaignore via IgnoreMatcher, pruning ignored
directories rather than descending into them, and always skips .git.

Added AndromedaRuntime.workspace_roots() and workspace_root_for(name) to
resolve the local filesystem root(s) of workspace-backed agents built so
far.

CLI optional dependencies click, rich, and questionary moved out of core
dependencies into an optional andromeda\[cli\] extra (#117). pip install
andromeda no longer pulls in CLI-only packages; running andromeda
\<command\> without them now prints a friendly pip install
'andromeda\[cli\]' hint instead of failing on import.

Fixed andromeda.cli being unimportable (and from andromeda.cli import
cli breaking) when CLI deps are missing, by moving cli/commands behind a
module-level \_\_getattr\_\_ that builds and caches them lazily on first
access (#119).

CI now installs the cli extra alongside retrievers/retrievers-faiss so
the full CLI test suite runs.

Coworker names Reworked COWORKER_NAMES in andromeda.core.workspace from
human names to an Andromeda-themed roster of 50 constellation, star, and
deep-sky-object names from the Andromeda (M31) neighborhood (#120).

Auto-spawned coworkers are now named from a shuffled copy of the roster
(\_coworker_name), so naming order varies between runs instead of always
starting from the same name (#122).

v1.1.9 (2026-07-07) ChatGPT/Codex model provider Added an openai_codex
provider to get_chat_model, backed by ChatOpenAICodex — OpenAI models
over the Codex backend (<https://chatgpt.com/backend-api/codex>)
authenticated with a ChatGPT subscription (OAuth 2.0 + PKCE) instead of
an OPENAI_API_KEY. Builds on langchain_openai’s experimental
\_ChatOpenAICodex/chatgpt_oauth support (langchain-openai ≥ 1.3.1).

Because it is a real ChatOpenAI (Responses API) subclass, native tool
calling, with_structured_output, streaming, and async all work unchanged
with Andromeda’s orchestration.

Sign-in is automatic via andromeda.utils.openai_codex.login_device()
(browser-based OAuth Authorization Code + PKCE flow: opens your system
browser to the OpenAI sign-in page, URL also printed as a fallback);
tokens are stored at ~/.langchain/chatgpt-auth.json (deliberately
separate from the Codex CLI’s ~/.codex/auth.json) and auto-refreshed.
logged_in() / auth_status() helpers for diagnostics. (The headless
device-code flow login_chatgpt_device also ships in langchain-openai,
but as of this writing it no longer matches OpenAI’s real auth API. The
device endpoint now requires a JSON body and returns different response
fields than upstream’s client expects, so it fails, meaning we must use
the browser flow instead.)

Automatic sign-in: with no token on disk, ChatOpenAICodex runs
login_device() for you instead of raising. Resolution mirrors the
github_copilot provider’s auto_login: explicit other_args={"auto_login":
True/False} \> the ANDROMEDA_CODEX_AUTO_LOGIN env var \>
interactive-terminal autodetect (on only when stdin/stdout are a TTY, so
it never blocks CI/daemons/tests). A caller-supplied token_provider opts
out entirely.

Added list_models() / print_models() — query the Codex backend’s /models
endpoint for the model catalog (slug, context window, reasoning efforts,
per-plan availability).

Config-friendly token_store_path in ModelConfig.other_args for alternate
token stores; originator telemetry header defaults to "andromeda".

SystemMessage turns are lifted into the Responses-API instructions field
automatically (the Codex backend rejects system-role messages); a
default can be set via other_args={"instructions": ...}.

Requires the optional extra: pip install 'andromeda\[openai-codex\]'.

Added unit tests in tests/test_langtils_codex_provider.py.

GitHub Copilot model provider update print_models() /
list_models(check_access=True) now filter GitHub Copilot’s model catalog
down to the models your subscription can actually invoke, instead of
listing every model GitHub advertises regardless of plan. Accessibility
is verified with one lightweight live probe per candidate model
(parallelized, and skipped for models GitHub already reports as
policy-disabled). print_models() prints the account’s Copilot plan/sku
above the table. list_models() still defaults to check_access=False (the
raw, unfiltered catalog) so existing callers are unaffected.

CLI Runtime Fixed a positional prompt being silently dropped when
streaming a workflow (as opposed to running it); the prompt is now
folded into inputs\['prompt'\] on both the run/stream paths.

Added AndromedaRuntime.arun and AndromedaRuntime.astream async variants
mirroring run/stream, so workflows and agents can be driven from async
callers. RuntimeWorkflow.stream() still executes synchronously under the
hood, so workflow calls are bridged onto a background thread rather than
blocking the event loop.

Fixed a race condition in AndromedaRuntime’s agent/workflow build caches
by guarding build_agent, build_workflow, and close with a shared lock.

Deduplicated prompt-folding and agent-result-mapping logic that was
repeated across the sync and async entry points into shared helpers
(\_fold_prompt_into_inputs, \_agent_result_from_output).

v1.1.8 (2026-07-01) Workspace Agent and Supervisor Fixed conflicting
prompts between WorkspaceAgent and Supervisor (#105).

v1.1.7 (2026-06-29) CLI New runtime implementation for yaml based agents
and workflows.

v1.1.6 (2026-06-29) Workspace Agent and Session Added a WorkspaceAgent
class based on Supervisor for running workspace session driven agents.

Added a WorkspaceSession class for managing workspace sessions. This
includes filesystem and shell tools along with policies, seeding and
provider settings.

Introduced providers: local_fs, ephemeral_fs, postgres_vfs, s3_snapshot,
bubblewrap_process, gvisor_container, microvm. MicroVM is currently
untested due to OS limitations and should be considered experimental.

v1.1.5 (2026-06-17) GitHub Copilot model provider Added a github_copilot
provider to get_chat_model, backed by ChatGithubCopilot (a ChatOpenAI
subclass pointed at Copilot’s OpenAI-compatible /chat/completions API).
Works with existing orchestration, tools, memory, callbacks, and
streaming with no caller changes.

Automatic authentication from the environment: discovers an existing
Copilot subscription (env vars, the editor’s ~/.config/github-copilot
auth files, or a cached token), exchanges it for a short-lived Copilot
token, and refreshes it proactively/reactively. Overrides available via
ModelConfig.other_args (github_token, copilot_token, base_url,
editor_version, default_headers, auto_login).

Automatic one-time device-flow login when no auth can be discovered,
instead of erroring out: on by default in an interactive terminal, off
otherwise. Force it either way with other_args={"auto_login":
True/False} or the ANDROMEDA_COPILOT_AUTO_LOGIN env var.

Added a github_copilot embeddings provider to get_embedding_model,
backed by GithubCopilotEmbeddings (an OpenAIEmbeddings subclass over
Copilot’s /embeddings API, e.g. text-embedding-3-small). Shares the same
automatic auth and token-refresh as the chat model.

Added helpers device_login() (one-time device-flow auth for
headless/remote use), list_models() / print_models() (raw list vs. a
readable grouped table), and get_copilot_limits().

The Editor-Version header auto-resolves from
GITHUB_COPILOT_EDITOR_VERSION or a VSCode terminal, falling back to a
pinned default.

Requires the optional extra: pip install 'andromeda\[github-copilot\]'.

Added unit tests in tests/test_github_copilot.py.

Streaming & reasoning Fixed spurious newlines being injected between
streamed reasoning fragments. Reasoning models emit chain-of-thought as
many delta fragments; langtils was re-joining them with n (in both the
message-normalization and observability paths), adding a stray newline
at every fragment boundary. Fragments are now concatenated verbatim,
matching how the litellm/OpenAI client accumulates them.

v1.1.4 (2026-05-15) Skills middleware Fixes Stabilized concurrent skill
state and regressions surfaced during repeated skill-loading and
middleware testing (#66).

Fixed discovery being skipped when the graph or checkpoint seeded
skills_metadata to an empty list; before_agent / abefore_agent now
rescan filesystem sources whenever metadata is missing or empty until a
non-empty list is populated.

Unified synchronous and asynchronous skill directory scanning
(\_list_skills / \_alist_skills) via \_collect_skill_dirs, including
configured sources whose root directory contains SKILL.md directly.

Introduced skill-scoped read_skill_file (with built-in tooling next to
load_skill and prompt updates) so models can read supporting markdown
under an activated skill without widening generic filesystem sandbox
paths.

v1.1.3 (2026-05-14) Retrievers & streaming Retriever enhancements
(including async retriever interfaces), multi-hop retrieval tests, and
broader LangGraph graph compatibility (#63).

Streaming and inference fixes: LiteLLM reasoning parsing, flushing of
streamed chunks, removal of non-standard reasoning blocks that broke
downstream inference, and corrected skills usage with reasoning-capable
models and tools (#63).

Skills & tools Iterated skills middleware (loading reliability,
concurrent updates) and landed initial apply_patch implementation;
coordinated tracing plus filesystem tooling fixes.

v1.1.2 (2026-05-01) Supervisor & async Supervisor async_tasks support
and related async retriever/tooling surface fixes.

Streaming & resilience Langfuse/streaming observability corrections,
chunked flush behavior adjustments, LiteLLM reasoning-stream handling,
skills tool invocation fixes, and tool-call error-handling improvements.

v1.1.1 (2026-04-07) Retrievers, tools & platform Retrievers
implementation, crawler tool, MCP isolation primitives for low-level
usage, Guidewire-focused tool additions (#55), and LiteLLM support with
AWS CodeArtifact release workflow (#61).

Documentation Sphinx documentation reorganized into logical groups
(#54), retriever docs, and output version support metadata for docs.

v1.1.0 (2026-02-17) LangChain/LangGraph v1 Migration Completed a
comprehensive migration of the codebase to fully utilize LangChain and
LangGraph v1.x APIs.

Integrated enhanced middleware architecture: introduced a flexible
middleware pipeline to support pre/post-processing, error handling,
input/output masking, guardrails, and tracing capabilities across agent
workflows.

Implemented custom middleware support, allowing users to register and
chain their own middleware components.

v1.0.5 (2026-01-27) Expanded support for rich streaming metadata.

Integrated Langfuse evaluators for automated agent output evaluation and
scoring.

Basic setup for prebuilt agents and connectors.

v1.0.4 (2025-11-26) Added MCP adapter for remote MCP server

v1.0.3 (2025-11-24) Deleted the monolithic cli.py file and refactored
the CLI into a modular structure: added new files for commands,
configuration generation, environment variable handling, diagnostics,
and output display functions.

Introduced a more interactive setup wizard and new CLI features for
diagnostics and workflow visualization.

Updated documentation to reflect changes in tool imports: replaced prior
internet_search and news_articles_search with web_search and
news_search; added details on new tool registry implementation.

Introduced a global tool registry for better management and referencing
of built-in tools by name in configuration files.

v1.0.2 (2025-11-21) Removed the legacy events subsystem

Fixed parallel node execution

Decoupled writer/reporter responsibilities from being mandatory in a
Team

Reworked configuration to require explicit model definitions, optional
validation/citation knobs, planner metadata, and CLI support for the new
schema

v1.0.1 (2025-11-04) Removed the bundled Tavily developer key, made the
client optional when the TAVILY_API_KEY env var is missing, and fail
fast if search is invoked without credentials

v1.0.0 (2025-11-04) Initial release of Andromeda with the CLI entry
point, workflow builder/orchestration primitives, and packaging metadata

Extracted the Agentify multi-agent runtime into the andromeda package,
providing supervisor, team, planner, writer, reporting, tools, prompts,
schemas, and utilities plus an installation script

Added streaming and structured-output improvements, Langfuse
integration, langtils helpers, logging updates, docs, sample workflows,
GitHub Actions tests
