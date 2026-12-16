# Langfuse Tracing and Evaluation

Andromeda integrates with Langfuse v4 in two related ways:

- workflow tracing records a root observation plus LangChain/LangGraph
  callback activity; and
- workflow evaluators create best-effort scores linked to the trace.

Tracing and scoring are optional. Workflow execution continues when the
Langfuse package, configuration, network, or scoring call is
unavailable.

<figure>
<img src="/_static/diagrams/concepts/langfuse-trace.svg"
class="align-center" style="width:100.0%"
alt="/_static/diagrams/concepts/langfuse-trace.svg" />
<figcaption>The workflow <code>thread_id</code> correlates runtime
context, nested observations, and background scores; it does not replace
application identity or an audit ledger.</figcaption>
</figure>

## Install

Use the Andromeda operations extra so the supported Langfuse major
version is installed with the application:

``` bash
python -m pip install "andromeda[ops]"
```

This resolves `langfuse>=4,<5`. The extra is optional and does not
change installations that do not select it.

## Configure before process startup

All three values are required by Andromeda:

``` bash
export LANGFUSE_PUBLIC_KEY="<public-key>"
export LANGFUSE_SECRET_KEY="<secret-from-your-secret-manager>"
export LANGFUSE_BASE_URL="https://langfuse.example.com"
```

`LANGFUSE_HOST` is accepted as a legacy alternative to
`LANGFUSE_BASE_URL`. Please use `LANGFUSE_BASE_URL` for all new
deployments.

Set these variables **before importing Andromeda workflow modules** and
before the first score attempt. Callback-handler availability is decided
during module import, and a failed first scoring configuration check is
cached for the process. Adding variables later can therefore produce
partial or no instrumentation until the process restarts.

Andromeda does not load `.env` automatically. Keep the secret key out of
source control, workflow state, application metadata, and logs.

## Trace a workflow

No tracing-specific builder call is required. When the package and
environment are configured, `run`/`arun`/`execute`/`aexecute` and
streaming paths create a root observation named
`workflow:<workflow-name>`.

``` python
from dotenv import load_dotenv #must load env before running!
load_dotenv()
from andromeda.core.workflow import WorkflowBuilder

workflow = WorkflowBuilder(name="DocumentationReview")
(
    workflow.start("review")
    .run(lambda state: {"review": f"Reviewed {state['document_id']}"})
)

result = workflow.execute(
    state={"document_id": "doc-123"},
    thread_id="review-request-7f33",
    metadata={
        "deployment": "production",
        "langfuse_attributes": {
            "user_id": "service-account:docs-review",
            "session_id": "change-4821",
            "version": "2.3.0",
            "environment": "production",
            "trace_name": "documentation-review",
            "tags": ["docs", "company-wide"],
            "metadata": {"change_id": "4821"},
        },
    },
)
```

`workflow.execute` returns the workflow data. Use `WorkflowBase.run`
when you also need the returned `WorkflowResult.context` for
diagnostics.

## Trace identity and correlation

Andromeda asks the Langfuse SDK to derive a deterministic trace ID from
the workflow `thread_id`. The ID is stored in execution metadata as
`langfuse_trace_id` and is used by background scoring.

If you, for whatever reason, choose `thread_id` deliberately:

- use a stable cross-service correlation key when several workflow calls
  should contribute to the same logical trace;
- use a unique value per run when traces must remain separate;
- namespace identifiers by tenant or environment to prevent accidental
  cross-tenant correlation; and
- never use a secret as the seed.

If no `thread_id` is supplied, the workflow creates a random one. A
manually provided `metadata["thread_id"]` can also become the seed, but
the explicit argument is easier to audit.

## Root input and output

For non-streaming execution, the root observation is updated with:

- the complete initial state as `input`;
- the complete raw graph result as `output`; or
- `{"error": "..."}` when execution raises.

For streaming execution, `input` is still the initial state, while
`output` is the last public stream chunk, not necessarily a
reconstructed final state. Choose the stream mode accordingly if
downstream trace consumers depend on the output shape.

Serialization is best effort. Messages and common Pydantic-like values
are converted recursively; unsupported objects can become strings. Trace
payloads are therefore useful for diagnosis but are not a lossless state
archive or an audit ledger.

## Trace attributes

The optional `metadata["langfuse_attributes"]` mapping supports:

| Field                  | Behavior                                                                                            |
|------------------------|-----------------------------------------------------------------------------------------------------|
| `user_id`              | Propagated as a string. Use a pseudonymous, organization-approved identifier where possible.        |
| `session_id`           | Propagated as a string for session grouping.                                                        |
| `version`              | Propagated as a string, commonly the application or prompt version.                                 |
| `environment`          | Propagated on clients that support the v4 field. Early v4 clients fall back without this one field. |
| `trace_name` or `name` | Sets the propagated trace name; `trace_name` takes precedence.                                      |
| `metadata`             | Mapping whose keys and values are stringified.                                                      |
| `tags`                 | List or tuple whose entries are stringified.                                                        |
| `public`               | When exactly `true`, calls `set_trace_as_public` on the root observation when supported.            |

Do not set `public: true` for company data unless public trace access is
an intentional, reviewed publishing decision. Other top-level execution
metadata is also attached to the root observation, so sanitize the
complete metadata mapping rather than only `langfuse_attributes`.

## Model and tool observations

Andromeda adds one Langfuse LangChain callback handler per workflow
execution unless an inherited runnable configuration already contains
one. The callback captures LangChain/LangGraph activity under the
current trace. Exact child observation names and granularity are
determined by the installed LangChain, LangGraph, and Langfuse versions;
do not build operational policy around a fixed per-node span name.

## Evaluation scores

Attach evaluators to the current declarative `WorkflowBuilder` node with
`with_evaluators`. Evaluation runs on a bounded background scheduler and
does not block workflow control flow.

``` python
from andromeda.config import ModelConfig
from andromeda.core.workflow import (
    WorkflowBuilder,
    correctness,
    relevance,
    tool_usage,
)
from andromeda.utils import get_chat_model

evaluation_model = get_chat_model(
    ModelConfig(provider="openai", name="<approved-evaluation-model>")
)

workflow = WorkflowBuilder(name="ScoredReview")
(
    workflow.start("review")
    .run(lambda state: {"answer": "Review complete"})
    .with_evaluators(
        [
            correctness(sample_rate=0.10),
            relevance(sample_rate=0.10),
            tool_usage(sample_rate=1.0),
        ],
        scheduler={"max_workers": 2, "max_pending": 64},
        model=evaluation_model,
    )
)

workflow.execute(
    state={"messages": []},
    thread_id="scored-review-123",
)
```

`correctness`, `hallucination`, and `relevance` invoke an evaluation
model and expect a structured score. `tool_usage` is a local heuristic
and does not need a model. Passing a constructed model instance, as
above, ensures that Andromeda-specific provider setup is already
applied. A config mapping is also accepted and resolves through
Andromeda's model provider factory.

Built-in evaluator input defaults to the workflow trajectory. Configure
a custom evaluator when a state-specific contract is required.

## Agent evaluators

Agents execute through an internal single-node workflow, so they use the
same evaluator contract, scheduler, trace correlation, and Langfuse
score ingestion as `WorkflowBuilder`. This applies to sync, async, and
streaming agent calls.

``` python
from andromeda import HumanMessage
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core import Agent
from andromeda.core.workflow import correctness, relevance, wait_for_evaluations

agent = Agent(
    AgentConfig(
        name="support",
        model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
    )
).with_evaluators(
    [correctness(), relevance(sample_rate=0.5)],
    scheduler={"max_workers": 2, "max_pending": 128},
    model={"name": "gpt-4.1-mini", "provider": "openai", "temperature": 0.0},
)

messages = agent.invoke(
    [HumanMessage(content="How do I reset my password?")],
    thread_id="request-123",
)

# Required for short-lived scripts; services can leave scoring in the background.
wait_for_evaluations()
```

Config-driven agents, including runtime `WorkspaceAgent` definitions,
can instead set the `evaluation` block:

``` yaml
name: support
model:
  name: gpt-4.1-mini
  provider: openai
evaluation:
  evaluators:
    - name: correctness
    - name: relevance
      sample_rate: 0.5
    - name: tool_usage
  scheduler:
    max_workers: 2
    max_pending: 128
  model:
    name: gpt-4.1-mini
    provider: openai
    temperature: 0.0
```

Declarative entries support `correctness`, `hallucination`, `relevance`,
and `tool_usage`; custom `LangfuseEvaluator` objects can be passed
through `AgentConfig.evaluation.evaluators` in Python. Agent score names
are scoped by agent name, for example `support:correctness`. Configure
evaluators before starting concurrent calls on the same mutable agent
instance.

Because evaluation is non-blocking, short-lived scripts should call
`wait_for_evaluations()` before process exit so pending model calls and
Langfuse score flushing can finish. Long-running services do not
normally need this call.

## Custom evaluators

A custom evaluator receives `WorkflowEvaluationInput` and may return:

- `None` to skip;
- a numeric, categorical string, or boolean value;
- `(value, comment)`;
- `LangfuseScore`; or
- a sequence of `LangfuseScore` objects.

``` python
from andromeda.core.workflow import LangfuseEvaluator

def has_approved_summary(inp):
    summary = (inp.output or {}).get("summary")
    passed = isinstance(summary, str) and bool(summary.strip())
    return passed, "summary present" if passed else "summary missing"

evaluator = LangfuseEvaluator(
    name="has_approved_summary",
    eval_fn=has_approved_summary,
    data_type="BOOLEAN",
    input_preset="raw_payload",
    output_preset="raw_payload",
    sample_rate=1.0,
)
```

The input object contains `step_name`, complete `before` and `after`
snapshots, selected `input` and `output`, `trajectory`, execution
`context`, and the optional evaluation `model` and `prompt`.

Available selection presets are:

- `raw_payload`;
- `first_message`;
- `last_message`;
- `all_messages`;
- `tools_called`;
- `tool_results`; and
- `trajectory`.

Plain evaluator results are assigned the evaluator name. That name is
scoped as `<step-name>:<evaluator-name>`. If an evaluator returns a
`LangfuseScore` with a different explicit score name, Andromeda
preserves that name rather than automatically prefixing it.

## Operational controls

- Set explicit trace retention and deletion rules in Langfuse.
- Restrict project and trace access; keep public traces disabled by
  default.
- Apply masking before data enters workflow state where practical.
  Confirm the trace actually contains the masked representation.
- Monitor evaluation scheduler drops and Langfuse warnings in
  application logs.
- Test shutdown behavior for workers that depend on score delivery.
- Separate development and production Langfuse projects, keys, and base
  URLs.
- Include Langfuse unavailability in failure-mode testing; workflow
  execution should continue, but observability coverage will be
  incomplete.

## Troubleshooting

No traces appear  
Confirm all three environment values were set before process startup and
that `andromeda[ops]` is installed. Restart after changing
configuration.

Root trace exists but model/tool detail is missing  
The callback handler may have been disabled at import time, or an
inherited callback configuration may already own Langfuse
instrumentation. Inspect process startup order and installed integration
versions.

Scores do not appear  
Confirm the workflow has a stable trace ID, the evaluator ran, scheduler
capacity was available, and the process stayed alive long enough for the
background task. LLM-based built-ins also require a working evaluation
model.

Sensitive data appears in a trace  
Treat it as an incident under your data-handling policy. Restrict/delete
the trace, rotate any exposed credential, and move masking/minimization
earlier in the workflow before re-enabling export.

## See also

- `../advanced_concepts/middleware`
- `../basic_concepts/workflow-builder`
