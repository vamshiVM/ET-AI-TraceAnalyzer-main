# ET-AI-TraceAnalyzer

Scheduled trace-triage service that turns production agent failures into tracked work:
- **Failure discovery** (reads recent error spans from Langfuse, Databricks, Snowflake, Tempo, LangSmith, or Splunk, plus "soft" tool failures that only appear as tool text)
- **Episode building** (deterministic grouping of related failures, root-cause chains, error cost, and app vs. Andromeda ownership; no model involved)
- **Agent triage** (knowledge-base and GitHub lookups, source-code investigation, and a supervisor that files issues and KB pages)
- **Severity scoring** (Microsoft-Decision-1.1 rating with confidence and reasons, raised automatically for failures that keep recurring)

The job is a one-shot batch run on a schedule. It uses the **Andromeda** agent framework for orchestration and portable job execution (private package; see Setup below), **LiteLLM** against the internal OpenAI-compatible model gateway (agents run on `gpt-6-luna`), and **PostgreSQL** (Andromeda's virtual filesystem) for the knowledge base.

Release history: [CHANGELOG.md](CHANGELOG.md).

## Workflow Overview

```text
scheduler (cron, EventBridge, CronJob)
        |
        v
python -m src.main  ──>  run_dispatch_job (local or AWS AgentCore)
        |
        v
+----------------------------------------------------------------+
| Langfuse | Databricks | Snowflake | Tempo | LangSmith | Splunk |   one TraceSource adapter per project
+----------------------------------------------------------------+
        |  canonical TraceRecord
        v
discover failures (+ soft errors) -> load affected traces -> cluster by signature
-> group similar patterns -> hydrate representative evidence
-> root-cause chains, error cost, owner (app or Andromeda)
        |  one episode task per similarity group
        v
episode workflows (1-4 parallel lanes)
  KB lookup || GitHub lookup -> code investigation -> severity -> supervisor
        |
        v
GitHub issue + KB page writes, run artifact, report comment on created issues
```

The telemetry providers stay the source of truth for traces. PostgreSQL holds only the
knowledge base (one `kb:<project>` namespace per project); it does not copy observations or
track run state.

## Projects

`deploy/production.toml` configures the monitored agents:

| Project | Traces (Langfuse) | Source repository | Issues filed in | Run log |
|---|---|---|---|---|
| `github-agent` | GithubAgent project | `ET-AI-GithubAgent` | `ET-AI-GithubAgent` | `ET-TraceAnalyzer-Issues` |
| `stlc` | `agentops.valuemomentum.studio` STLC project | `ET-AI-STLC` | `ET-TraceAnalyzer-Issues` (testing; moves to `ET-AI-STLC` once the team is ready) | `ET-TraceAnalyzer-Issues` |

Each project has its own source credentials (`GITHUB_AGENT_LANGFUSE_*`, `STLC_LANGFUSE_*`), its
own knowledge-base namespace, and its own run log. `--project KEY` runs one of them.

## Supported Sources

| Config `type` | Retrieval path |
|---|---|
| `langfuse` | Langfuse observations API with cursor pagination |
| `databricks_otel_v2` | Parameterized SQL over Databricks OTEL span tables |
| `snowflake_event_table` | Parameterized SQL over Snowflake event tables |
| `tempo` | TraceQL error search, then OTLP protobuf trace-by-ID reads |
| `langsmith` | LangSmith SDK cursor queries over runs |
| `splunk_platform` | Splunk Cloud Platform / Enterprise search jobs over OTEL HEC spans |

- Tempo search has no pagination: the adapter recursively splits saturated time windows and
  fails rather than silently dropping traces if a one-second window is still saturated.
- LangSmith uses explicit field selection; inputs and outputs are fetched only for
  representative evidence.
- Splunk reads span JSON from the official OpenTelemetry
  [`splunk_hec` exporter](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/exporter/splunkhecexporter)
  through the [search-job API](https://help.splunk.com/en/splunk-cloud-platform/leverage-rest-apis/rest-api-reference/10.0.2503/search-endpoints/search-endpoint-descriptions)
  (blocking jobs, paged v2 results, explicit job deletion). Splunk Cloud needs management REST
  API access enabled for the caller.
- Only the Langfuse client is installed by default; see `src/requirements.txt` for the
  packages each other source needs.

Retrieval guarantees:
- Failure filtering happens at the provider whenever its API supports it.
- Provider pagination and bounded SQL batches are consumed completely.
- `failure_hardcap` and `trace_hardcap` stop an unexpectedly large window or a pathological
  trace from exhausting memory.
- Only affected traces are loaded, and full inputs, outputs, exceptions and metadata are
  fetched only for each pattern's representative record.
- The triage's own Andromeda traces (tagged `lta-internal` / `triage.internal`) are skipped.

## Episode Workflow

Each similarity group runs through one Andromeda workflow (`src/agents/workflow.py`):

- **KB lookup and GitHub lookup** (in parallel)
  - Exact matches (by signature, alias, or hidden `trace-signature-sha256` issue marker) are
    resolved without a model; the specialist agent only classifies the remaining
    application-supplied candidates.
- **Code investigation**
  - Runs only for signatures both lookups confidently missed, and only when a source revision
    could be resolved. The revision comes from the trace's git metadata when present,
    otherwise the configured `source_ref`.
  - A read-only `WorkspaceAgent` over a fresh `GitSeed` clone (`bubblewrap_process` locally,
    `local_fs` on AgentCore), with the bundled Andromeda docs skill for framework failures.
- **Severity scoring** (optional, see below)
- **Supervisor**
  - A plain Andromeda `Agent` with three write tools: `github_create_issue`, `kb_add_page`,
    `kb_update_page`.
  - The workflow computes `required_evidence` blockers: a failed lookup, KB and GitHub
    disagreeing on the same repository-qualified issue, or both lookups missing with no
    confirmed code evidence. Write tools refuse blocked signatures, and the decision for them
    is forced to `defer`.
  - At most one issue per episode. Issue creation and its KB page must be separate turns, and
    a live KB write must use the issue number the tool actually returned (`0` is only valid in
    dry runs). Issue creation is deduplicated by hidden signature markers and a similarity
    check against the write repository.

Supervisor outcomes:

| Outcome | When |
|---|---|
| `no_action` | Documented with a linked open issue, or expected behavior |
| `create_issue` | Documented, but no valid linked or matching issue |
| `add_kb_page` | Not documented, but a matching source issue exists |
| `update_kb_page` | Documented with a linked issue whose status changed |
| `create_issue_and_add_kb` | New failure with source-grounded code evidence |
| `defer` | Failed, missing, or conflicting evidence; no writes |

Issues are searched in the project's `github_repository` and written to
`issue_organization/issue_repository` when set (a shared central repository), titled with a
`[<project>]` prefix and an "Affected repository" header. KB statuses are `open`, `fixed`,
`wontfix`, and `duplicate`.

Expected or by-design behavior (a guardrail working as intended, a deliberate test failure)
is never filed: `github_create_issue` refuses drafts that say so, and the supervisor records a
`wontfix` KB page with issue number 0 instead, so later runs treat the failure as known.
Within one run, an issue another lane already filed from the same trace blocks a similar one.
The supervisor must choose its outcome before any write; an issue filed for an episode whose
final outcome is not `create_issue`/`create_issue_and_add_kb` is flagged with ⚠️ in the run log
for review, since a filed issue cannot be taken back.

## Failure Enrichment

These run in the trace pipeline before any agent and need no model, except soft-error judging.

- **Soft errors** (`src/data/soft_errors.py`). Tools often catch their own exception and return
  it as text ("post_pr_review error: 502 ...", "Error applying patch: ..."), so Langfuse records
  a successful step. A tool result counts as a failure when LangChain flagged it, or when its
  opening mentions a failure word and Microsoft-Decision-1.1 judges that the call itself failed
  (`tool_failed`) rather than ran a shell command that exited non-zero or returned content that
  merely mentions errors. Without the decision model only LangChain's flag is used.
- **Root-cause chains** (`src/data/attribution.py`). The step that crashes is often not the step
  that went wrong. The failing call's argument values are traced back through the same trace to
  the step that produced them; when that step failed or returned an empty result, it is the
  decisive step. Groups sharing a decisive step merge into one issue, and the issue gets a
  `### Root-cause chain` section with a link to that step.
- **Error cost** (`src/data/error_cost.py`). Each pattern is costed by the agent's recovery
  model calls: tokens, model time, and runs it ended. The cost is in the issue header and the
  run log ranks episodes by it.
- **Ownership** (`src/data/ownership.py`). A failing tool the app repository does not define
  (found with `git grep` over a shallow clone) comes from Andromeda. Those issues get the
  `owner:andromeda` label and a ready-to-paste ET-Andromeda draft; nothing is posted to the
  Andromeda repository, and the run log lists them under "Belongs in Andromeda".

## Severity and Recurrence

- Each episode is rated by **Microsoft-Decision-1.1** through the `systemone` API of the
  same LiteLLM gateway the agents use (`POST <LAMBDA_API_BASE>/systemone`, `LAMBDA_API_KEY`).
  It answers one multiple-choice question over `low`, `medium`, `high`, `critical` and returns a
  probability per level, so confidence is a measured probability, not generated text.
- A rule baseline from the episode's own signals (occurrence and trace counts, self-recovery,
  failing at the root of the run) caps the model's confidence when the two disagree.
- Recurring failures are escalated: every completed live episode records its newest
  occurrence on each signature's KB page (`seen_in_runs`, `last_seen_at` in the frontmatter).
  A page is counted only when the run found occurrences newer than its `last_seen_at`, so
  re-running or overlapping the same window never counts twice, and a page counts once however
  many aliases it has. Once a page has been counted in 3 runs (`RECURRENCE_ESCALATION_RUNS` in
  `src/data/severity.py`), severity is raised one level after scoring. Dry runs and failed
  episodes are not counted, and signatures without a KB page are not counted.
- The result is stored in `specialist_reports.severity`, passed to the supervisor as context,
  and shown in the run log and as a `**Severity:**` line in created issues with its confidence
  and why: the model's top two levels, the rule baseline's reasons, and any recurrence raise,
  e.g. `high (confidence 0.60): model 89% high, 7% medium; rules say medium: the agent recovered
  right after (likely transient); 35 failures, up to 11 traces (repeating or widespread)`. A
  confidence of 0.60 or 0.40 means the model and the rules disagreed. It gates
  nothing yet: this is shadow scoring until it has been measured against human labels.
- Created issues are labeled by fixed rules (`ISSUE_LABELS` and `issue_labels` in
  `src/tools/tool.py`): a priority from the final severity (critical `p0`, high `p1`, medium
  `p2`, low `p3`; none when scoring is off), plus `fix`, `auto-triage`, `project:<key>`, and
  `area:model`, `area:tool` or `area:orchestration` from the failing span type. `p0`-`p3` and
  `fix` reuse ET-AI-GithubAgent's names and colors. Missing labels are created on first use; the
  token needs push access to the issue repository or GitHub silently drops them.

## Setup

### Python deps

Create a virtualenv and install requirements. `andromeda` is a private package served by the
company CodeArtifact repository, so first point pip at that index (requires the AWS CLI and
credentials with `codeartifact:GetAuthorizationToken`):

```bash
python -m venv .venv
source .venv/bin/activate
aws codeartifact login --tool pip \
  --domain vm-emerging-tech \
  --domain-owner 061051228043 \
  --repository AI-Emerging-Tech
python -m pip install -r src/requirements.txt
```

The remaining requirements come from PyPI through the CodeArtifact upstream. The Andromeda
dependency stays on the compatible 1.2.x line (`andromeda[litellm,ops,runtime-aws]~=1.2.5`).
Everything runs from the repository root as the `src` package.

### Configuration

`deploy/production.toml` is the one committed runtime TOML, used both locally and on AgentCore
(override with `--config` or `TRIAGE_CONFIG`). `triage.example.toml` documents every option and
provider. The TOML holds the scheduler, durability, agent, observability, source, and project settings. Secrets are
referenced by environment-variable name, never stored in the file, and unknown fields fail at
startup.

```toml
schema_version = 5

[scheduler]
window_minutes = 360

[durability]
database_url_env = "TRIAGE_DATABASE_URL"   # PostgreSQL holding the knowledge base

[[sources]]
type = "langfuse"
instance_id = "production-traces"
host = "https://cloud.langfuse.com"
project_id = "replace-me"
public_key_env = "TRIAGE_LANGFUSE_PUBLIC_KEY"
secret_key_env = "TRIAGE_LANGFUSE_SECRET_KEY"
environment = "production"

[[projects]]
key = "application"
github_organization = "example"
github_repository = "application"
issue_organization = "example"
issue_repository = "central-triage-issues"
trace_source_id = "production-traces"
```

- The example file has blocks for all six sources; keep only the ones the deployment uses.
  Source IDs must be unique, and one source may be assigned to only one project.
- Omit `issue_organization`/`issue_repository` to search and write in the same repository.
  Production files github-agent issues in `ET-AI-GithubAgent` itself, where the GithubAgent
  triages each new one like any other issue. Issues filed in the source repository get no
  per-issue run report; the report is on the run log.
- `run_log_repository` (same organization as the issues) keeps the "Trace triage run log"
  heartbeat issue elsewhere; production keeps it in `ET-TraceAnalyzer-Issues`.
- `settling_seconds` keeps the query edge behind the provider's clock so incomplete traces are
  less likely to be analyzed.
- `exclude_environments` (default `["langfuse-llm-as-a-judge", "sdk-experiment"]`) skips
  traces that are not the agent's production work, such as Langfuse evaluator and experiment
  runs. Production also excludes the agent's own `eval` environment.
- Agent models and middleware are configured per role in `src/config/config.yaml`.
- Upgrading an older `triage.toml`: remove `source_path` from every `[[projects]]` entry (it
  is rejected). `knowledge_base_root` is ignored with a startup warning; remove it too.

### Environment

Create `src/.env` (not committed) based on `src/.env.example`.

Required:
- `TRIAGE_DATABASE_URL` — PostgreSQL database holding the knowledge base.
- `GITHUB_TOKEN` (or the variable named by `github_token_env`) — issue search and write
  access; must also read the source repository when it is private.
- `LAMBDA_API_BASE`, `LAMBDA_API_KEY` — the OpenAI-compatible model gateway used by
  `src/config/config.yaml`.
- The credentials named by the project's source block, for example
  `TRIAGE_LANGFUSE_PUBLIC_KEY` / `TRIAGE_LANGFUSE_SECRET_KEY`.

Optional:
- Severity scoring and soft-error judging need no extra settings: they use Microsoft-Decision-1.1
  on the agents' gateway (`LAMBDA_API_BASE`, `LAMBDA_API_KEY`). Without `LAMBDA_API_BASE`,
  severity (and the priority label) comes from the rule baseline.
- `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` — detailed Andromeda agent
  traces, when `[observability.andromeda_langfuse]` is enabled. This destination is never
  used as an analysis source.
- `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL` — pipeline spans and metrics,
  when `[observability].otlp_enabled = true`.
- `EZTRACE_*` — Andromeda logging.
- `ET_TRIAGE_RUNTIME_PROVIDER` — Andromeda runtime provider: `local` (default) or `aws`.
- `AWS_REGION`, `AWS_AGENTCORE_RUNTIME_ARN` — required when the provider is `aws`.
- `TRIAGE_CONFIG` — optional path of the TOML inside the AgentCore container; defaults to
  the committed `deploy/production.toml`.

Managed containers obtain credentials through workload identity instead of deployment
environment values. Set `ET_TRIAGE_AWS_SECRET_ID` to an AWS Secrets Manager secret holding a
JSON object; the job loads it once per process before the batch runs and never overrides
variables that are already set. Accepted keys are `GITHUB_TOKEN`, `LAMBDA_API_BASE`,
`LAMBDA_API_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`,
`TRIAGE_DATABASE_URL`, `TRIAGE_LANGFUSE_PUBLIC_KEY`, `TRIAGE_LANGFUSE_SECRET_KEY`,
`GITHUB_AGENT_LANGFUSE_PUBLIC_KEY`, `GITHUB_AGENT_LANGFUSE_SECRET_KEY`,
and `STLC_LANGFUSE_PUBLIC_KEY`, `STLC_LANGFUSE_SECRET_KEY` (`RUNTIME_SECRET_ENV_NAMES` in `src/runtime_secrets.py`). Grant
only the selected secret to the runtime identity.

## Run locally

```bash
source .venv/bin/activate
python -m src.main --check-config   # validate deploy/production.toml and referenced secrets
python -m src.main --dry-run        # full run, no GitHub/KB writes
python -m src.main                  # live run
```

Other flags: `--project KEY` (repeatable), `--window-minutes N`, `--max-workflows 1-4`,
`--max-active-projects N`, `--verbose`, and `--submit KEY` (see below).

Each run reads the last `window_minutes` of failures, ending at the latest hour boundary at
least `settling_seconds` (900 in production) in the past. Schedule runs on that grid, e.g. at
00:20, 06:20, 12:20, 18:20 UTC for `window_minutes = 360`, and consecutive windows tile exactly
even with a few minutes of start jitter. Production reads 7 days (`window_minutes = 10080`)
every 6 hours, so windows overlap: occurrence counts are per window, not new since the last
run, and the KB sighting timestamps keep recurrence counting from double-counting. Nothing is persisted between runs except the knowledge
base. A window whose run crashed is not re-read: its run log says so; re-run once with a wider
`--window-minutes` to cover it.

## Run reports

- `runs/<project>/triage_<run_id>.json` stores each episode's validated
  `supervisor_decision` and `specialist_reports`, stage metrics, and source trace links.
- A human-readable report (summary, findings grouped by outcome with their page and issue
  links, per-stage throughput and latency, model calls by role, and source provenance
  caveats) is posted as a comment on every GitHub issue the run created.
- Artifact paths refer to the executing filesystem; AgentCore does not copy them back to the
  invoker.

## After every live run

Dry runs skip all of this. None of it uses a model, and a GitHub error here is logged
(`issue_follow_up_failed`, `triage_run_log_failed`) without failing the run.

- **Run log.** One issue per project in the issue repository, `Trace triage run log: <key>`
  (label `triage-run-log`), created on first use. Its description is replaced after every run
  with the latest status: window, counts, new issues, deferrals, failures and follow-ups.
  Editing sends no notifications, so it works as a heartbeat. A comment is added only when a
  run needs a human: new issues, regressions, deferred or failed episodes, trace load
  failures, or a failed follow-up. A deferral already reported in the last 30 days is left
  out, so one unresolved conflict does not post on every run.
- **Known issues.** An episode whose KB sighting moved (occurrences newer than the page had
  seen) updates the issue its KB page links to, at most once per issue per run:
  - open: a "still occurring" comment with the window's occurrences and runs seen; in the issue
    repository, a higher `p` label when the escalated severity outranks the current one
    (priority is never lowered);
  - closed, with occurrences after it was closed: a regression. In the issue repository it is
    reopened, labeled `regression`, and its KB page set back to `open`;
  - closed, with only older occurrences: nothing.

  Only issues in the issue repository are touched. When it differs from the source repository
  (STLC today), issues in the source repository are never commented on.

**Alarms (CloudWatch, on the AgentCore log group).** A crashed run cannot post, so add two
log metric filters and alarms:

- failure: `triage_project_failed` or `triage_run_log_failed`, alarm on any occurrence;
- staleness: `triage_project_completed`, alarm when fewer than 1 in the last 7 hours
  (treat missing data as breaching). This also catches the schedule itself stopping.

**Missed windows.** Runs have no checkpoint, so a crashed run's window is not re-read. After a
failure alarm, re-run once with a wider window, e.g. `--window-minutes 720`. Overlap is safe:
KB exact matches, issue markers, and timestamp-based sightings make re-reading idempotent.

## Managed runtime deployment

### Deployment architecture

```text
 push to main ──> GitHub Actions (deploy.yml, OIDC)
                   ├─ build `runtime` target ──────────> ECR  ECR_REPO_TRACE_ANALYZER   (dispatcher image)
                   ├─ build `managed_runtime` (arm64) ─> ECR  andromeda-runtime         (trace-triage-<sha>-<attempt>)
                   ├─ read subnets + security groups <── SSM  /vamet-prod/agentcore/*
                   └─ python -m src.deploy_runtime ────> AgentCore runtime `trace_triage` (create/update, VPC mode)

 every 6h at :20 UTC
 ECS scheduled task (dispatcher image)
   python -m src.main --submit <hour-key>
        |  bedrock-agentcore:InvokeAgentRuntime, then polls until done
        v
 +------------ VPC (private subnets, NAT) ------------+
 | AgentCore runtime: andromeda-runtime-server :8080  |
 |   job src.main:run_dispatch_job, production.toml   |
 +-----|----------------------------------------------+
       ├─ secrets ────────> Secrets Manager (ET_TRIAGE_AWS_SECRET_ID)
       ├─ knowledge base ─> RDS PostgreSQL (private, same VPC)
       ├─ traces ─────────> Langfuse
       ├─ models ─────────> LiteLLM gateway (LAMBDA_API_BASE): agents + Decision-1.1 severity
       └─ issues ─────────> GitHub (search, code, issues, run-log comment)
```

The dispatcher is a thin client: it only submits the job and reports its exit code, so the ECS
task's success or failure is the run's. All triage work, secrets, and writes happen inside the
AgentCore runtime. Nothing here is exposed over HTTP; a caller other than the schedule (for
example API Gateway → Lambda) would invoke the same runtime with the same payload.

The CLI always runs the importable `src.main:run_dispatch_job` job through Andromeda's
`ManagedRuntime`, so local and cloud runs share one handler and payload. As in
ET-AI-GithubAgent, the handler and the runtime wiring (`_build_dispatch_runtime`) live in
`src/main.py`. Every invocation
creates fresh project runners and agents.

```bash
ET_TRIAGE_RUNTIME_PROVIDER=aws AWS_REGION=us-east-1 \
  AWS_AGENTCORE_RUNTIME_ARN="<deployed-runtime-arn>" python -m src.main
ET_TRIAGE_RUNTIME_PROVIDER=aws ... python -m src.main --submit "$(date -u +%Y%m%dT%H%M)"
```

`--submit KEY` queues the job, prints `[dispatch] accepted` with the full `run_ref` (keep it,
since a run ID alone cannot reattach to the provider session), then observes the run the way
ET-AI-GithubAgent's webhook does: it waits for the result and prints `[dispatch] completed ...
exit_code=N` or `[dispatch] FAILED ...` with the traceback, and exits with that code. Job records live in
Andromeda's in-memory store within the runtime session, so a scheduler (for example
EventBridge → Lambda) should derive the key from its time bucket. The AWS client uses a
60-second read timeout with automatic retries disabled (that timeout does not limit job
duration), and job status is polled every 5 seconds.

`Dockerfile` has two deployable targets: `managed_runtime`, which starts
`andromeda-runtime-server` on port 8080 (fixed by the SDK), and `runtime`, the dispatcher,
whose default command submits one run keyed by the current UTC hour. The builder installs
`src/requirements.txt` from CodeArtifact with the token passed as a BuildKit secret; the
runtime stage runs as a non-root `appuser`. Local secrets, any local `triage*.toml`, and run
artifacts are excluded from the build context. The image instead ships the committed
`deploy/production.toml` (github-agent and stlc, no secrets), which the job reads on AWS unless
`TRIAGE_CONFIG` points elsewhere. AgentCore builds `linux/arm64` and requires versioned image tags.

The deploy workflow (`.github/workflows/deploy.yml`) runs on every push to `main` when
`AWS_AGENTCORE_ROLE_ARN` is configured. It publishes the ARM64 image to the shared
`andromeda-runtime` ECR repository as `trace-triage-<sha>-<attempt>` (the attempt suffix keeps
retries compatible with immutable tags), then runs `python -m src.deploy_runtime
--provider aws`, which finds the `trace_triage` runtime by name (creating it on the first
deployment) and deploys the new image with non-secret environment. Configure these GitHub
Actions variables:

- `AWS_ROLE_ARN`, `AWS_REGION`, and the optional CodeArtifact domain/owner/repository
  overrides.
- `AWS_AGENTCORE_ROLE_ARN`: the AgentCore execution role passed by the deployer.
- Optional `AWS_AGENTCORE_RUNTIME_ID` to select an existing runtime explicitly.
- `ET_TRIAGE_AWS_SECRET_ID`: required; names the Secrets Manager JSON bundle.
- `LAMBDA_API_BASE`, `LANGFUSE_BASE_URL`, and optional `TRIAGE_CONFIG`: copied as non-secret
  runtime configuration. Severity scoring uses the same gateway, so it needs nothing extra.
- Optional `ET_AGENTCORE_ECR_REPOSITORY` overrides the shared repository.
- Optional `AGENTCORE_NETWORK_SSM_PREFIX` (default `/vamet-prod/agentcore`): the deploy reads
  `<prefix>/subnets` and `<prefix>/security-groups` from SSM and deploys the runtime in VPC mode,
  required to reach the private knowledge-base database. The deployer role needs
  `ssm:GetParameter` on them, and the subnets need NAT (or endpoints) for Secrets Manager,
  GitHub, Langfuse and the model API.
- `ECR_REPO_TRACE_ANALYZER`: required; every deploy builds the `runtime` target into it as the dispatcher image
  (`dispatcher-<sha>-<attempt>` and `latest`, so the repository must allow tag updates). Run it
  as an ECS scheduled task with `AWS_AGENTCORE_RUNTIME_ARN` and `AWS_REGION` set; its default
  command submits one run to AgentCore and waits for the result.

The deployer role needs ECR push, AgentCore list/create/update/get, and `iam:PassRole` limited
to the execution role. The invoking identity needs `bedrock-agentcore:InvokeAgentRuntime`. The
execution role needs image pull, telemetry, the selected Secrets Manager secret, and network
egress to PostgreSQL, GitHub, the telemetry source, and the model gateway. This repository does
not provision AWS infrastructure.

To build the image locally, mint a token and pass it the same way CI does:

```bash
aws codeartifact get-authorization-token --domain vm-emerging-tech --domain-owner 061051228043 \
  --query authorizationToken --output text > /tmp/codeartifact_token
docker buildx build --platform linux/arm64 --target managed_runtime \
  --secret id=codeartifact_token,src=/tmp/codeartifact_token \
  --tag "$IMAGE_URI" --push .
```

## Python usage

The same job can be invoked from Python for either provider:

```python
from src.main import TriageRequest, _build_dispatch_runtime

runtime, application, client = _build_dispatch_runtime()
try:
    result = application.invoke(TriageRequest(dry_run=True))
    print(result["exit_code"], result["result_path"])
finally:
    runtime.close()
    if client is not None:
        client.close()
```

Keep the runtime open at process or service scope and close it on shutdown.

## Read-only tools

None of these write to GitHub or the knowledge base.

| Command | What it does |
|---|---|
| `python -m src.preview --project github-agent --days 7` | Runs only the trace pipeline and prints every episode most costly first: error cost, soft or not, root-cause chain and Andromeda draft, as they would appear in the issue. `--only-root-causes` filters. |
| `python -m src.replay --project github-agent --days 7 --out replay.md` | Replays last week's recorded tool calls against the tools in this checkout: which production failures a change fixes and which calls it breaks. `--fail-on-regression` for CI. No model. |
| `python -m src.tool_descriptions --project github-agent --tool read_file` | Proves a tool-description fix: replays the production moments the model called the tool wrong, with the current and a candidate description, and writes the evidence as a PR description. Needs `OPENAI_BASE_URL`/`OPENAI_API_KEY`. |

## Tests

```bash
python -m pytest -q
TEST_DATABASE_URL=postgresql://... python -m pytest -q   # also runs the PostgreSQL-backed KB tests
```

The suite covers configuration validation, source mapping for all six providers, cursor and
SQL batch retrieval, Tempo saturation handling, Splunk search-job paging and cleanup, episode
building, soft errors, root-cause chains, error cost, ownership, replay, agent routing and
write gates, severity scoring and recurrence counting, the managed runtime dispatch, and the
AgentCore deploy plan. `LIVE_DECISION_TEST=1` also scores one real episode on the gateway.
#   E T - A I - T r a c e A n a l y z e r - m a i n  
 