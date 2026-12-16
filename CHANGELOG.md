# Changelog

All notable changes to ET-AI-TraceAnalyzer. Each version is one merge to `main`; versioning
starts at 1.0.0 with the first merge of `last-fixes` (#124). Earlier work (the episode pipeline,
multi-provider sources, the PostgreSQL knowledge base, the AgentCore runtime) is the 1.0.0
baseline.

## [Unreleased]

### Changed
- Follow-ups ("still occurring", regression) only touch issues in the issue repository. When
  that differs from the source repository (STLC), the source team's issues are never
  commented on; before, a regression there got a comment.

## [1.4.0] - 2026-12-02 (#140)

### Added
- **ET-AI-STLC project** (`stlc`): reads STLC's Langfuse project (`STLC_LANGFUSE_PUBLIC_KEY`,
  `STLC_LANGFUSE_SECRET_KEY`), investigates `ET-AI-STLC`, and files issues and its run log in
  `ET-TraceAnalyzer-Issues` while it is being tested.
- **Soft errors**: tool failures that only appear as tool text ("post_pr_review error: 502",
  "Error applying patch") are triaged like ERROR spans. Microsoft-Decision-1.1 judges each
  shortlisted result as `tool_failed`, `command_failed` or `content`; only `tool_failed` counts.
- **Andromeda ownership**: a failing tool the app repository does not define belongs to
  Andromeda. The issue gets the `owner:andromeda` label and a ready-to-paste ET-Andromeda
  draft, and the run log lists it under "Belongs in Andromeda".
- **Severity explanation**: issues and the run log show the level, its confidence, and why:
  the model's top two levels, the rule baseline's reasons, and any recurrence raise.
- The run log flags (⚠️) an issue filed for an episode whose final outcome was not to file one.

### Changed
- Agents run on `gpt-6-luna` (was `qwen3.6:27b`).
- Severity scoring uses Microsoft-Decision-1.1 through the agents' own gateway
  (`<LAMBDA_API_BASE>/systemone`, `LAMBDA_API_KEY`); no separate severity secrets.
- The supervisor chooses its outcome before any write; an expected-behavior page or a
  deferral never files an issue.

### Removed
- The old Typesafe severity client and all `TYPESAFE_*` and `AZURE_DECISION_*` settings.
  A secret bundle that still holds `TYPESAFE_*` keys is now rejected at startup.

### Fixed
- Issue titles no longer get the project tag twice (`[github-agent] [github-agent] ...`, #178)
  when the model includes it in its own title.

## [1.3.0] - 2026-11-30 (#138)

### Added
- **Root-cause chains**: each failure is traced back through its trace to the step that caused
  it (a value it was handed, or a silent empty write by a tool of the same family). Cause and
  knock-on errors merge into one issue with a `### Root-cause chain` section and a link to the
  decisive step, and the supervisor and code investigator start from that step.
- **Error cost**: each pattern is costed by the agent's recovery model calls (tokens, model
  time, runs it ended), shown in the issue header; the run log is sorted by it.
- `python -m src.preview`: read-only preview of what the next run would see, most costly first.
- `python -m src.replay`: replays last week's recorded tool calls against the tools in a
  checkout, to show which production failures a change fixes or breaks.
- `python -m src.tool_descriptions`: proves a tool-description fix on the production moments the
  model called the tool wrong, and writes the evidence as a PR description.

## [1.2.0] - 2026-11-12 (#136)

### Added
- `exclude_environments` (default `langfuse-llm-as-a-judge`, `sdk-experiment`; production
  also `eval`) skips traces that are not the agent's production work.
- `run_log_repository` keeps the run-log issue in a different repository from filed issues.

### Changed
- github-agent issues are filed in `ET-AI-GithubAgent` itself, where the GithubAgent triages
  them; the run log stays in `ET-TraceAnalyzer-Issues`.
- Variable text (long quoted arguments, module-qualified exception names, per-run agent names)
  is collapsed before signing, so one failure no longer splits into many signatures. KB pages
  written under the old normalization still match.

### Fixed
- Expected or by-design behavior is never filed: `github_create_issue` refuses such drafts and
  the supervisor records a `wontfix` KB page with issue number 0.
- A second lane no longer re-files a failure already filed from the same trace.
- A deferral is reported in the run log once, not on every run.

## [1.1.1] - 2026-10-14 (#128)

### Changed
- Production reads a 7-day window (`window_minutes = 10080`, was 6 hours), still every 6 hours.

## [1.1.0] - 2026-10-13 (#126)

### Changed
- The AgentCore runtime's VPC network (subnets, security groups) is read from SSM
  (`AGENTCORE_NETWORK_SSM_PREFIX`, default `/vamet-prod/agentcore`).
- `ECR_REPO_TRACE_ANALYZER` is required; every deploy builds the dispatcher image.
- `docker/build-push-action` is pinned.
- README documents the deployment architecture.

## [1.0.0] - 2026-10-06 (#124)

### Added
- Dispatcher image (`runtime` target) for an ECS scheduled task that submits one run to
  AgentCore per hour bucket and waits for its result.
- VPC mode for the AgentCore runtime, needed to reach the private knowledge-base database.
- Error text is scrubbed of credentials (GitHub, Langfuse, OpenAI-style and AWS keys, bearer
  tokens, private keys) before it reaches a model, the KB or GitHub.

### Changed
- Windows end on the hour, at least `settling_seconds` (now 900) in the past, so scheduled runs
  tile exactly despite start jitter.
- Request and run IDs are replaced with `<ID>` in signatures, and one exception re-reported at
  every span level it propagates through is counted once.
- Andromeda's email, SSN and phone guardrail patterns are disabled: they matched `git@` URLs,
  addresses in error text and timestamps. Card numbers are still screened.

### Fixed
- A knowledge-base workspace failure fails only that lane's episodes, not the whole run.
- A failed Langfuse evidence batch drops only its own records.
- Discovery skips the triage's own traces.
- Priority is never raised on another project's issue.
- A similar-issue block no longer prevents documenting the failure in the KB.
