# Debugging Workflows

Effective debugging starts with a reproducible input, a correlation ID,
and an understanding of which layer failed. Andromeda provides local
log/tracing switches, workflow context, streaming inspection, CLI
diagnostics, and optional Langfuse telemetry. These mechanisms expose
different information and should not be treated as interchangeable debug
levels.

## Agent debug levels

`AgentConfig.debug` is an integer. Use only the documented values:

| Value | Agent behavior                                             | Workflow behavior                                                                                                                                                            |
|-------|------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `0`   | No Andromeda debug I/O or method tracing                   | Normal compiled-graph caching                                                                                                                                                |
| `1`   | Logs model input and last output through `log_agent`       | `invoke`/`ainvoke` enable workflow `monitor`; streamed runs do not forward that flag                                                                                         |
| `2`   | Wraps Agent entry points with PyEZTrace                    | `invoke`/`ainvoke` enable workflow `monitor`; the PyEZTrace wrapper also covers streaming entry points                                                                       |
| `3`   | Does **not** enable the PyEZTrace wrappers used by level 2 | `invoke`/`ainvoke` pass `debug=True` to LangGraph, add a `debug` tag, and recompile the outer workflow graph; `stream`/`astream` do not forward Agent debug or monitor flags |

Level 1 catches logging errors so logging does not fail the run. That
also means a misconfigured logger can appear silent. Debug behavior is
attached when the Agent is constructed; changing `agent.debug` later
does not add or remove the level-2 method wrappers.

These workflow effects describe Agent entry points. Calling a workflow
directly uses the explicit `debug` and `monitor` arguments supplied to
that workflow call. In particular, do not assume that
`Agent(debug=3).stream(...)` enables LangGraph debug output.

``` python
from andromeda import HumanMessage
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core.agent import Agent

agent = Agent(
    AgentConfig(
        name="diagnostic_agent",
        model=ModelConfig(name="gpt-4o-mini", provider="openai"),
        debug=1,
    )
)

messages = agent.invoke(
    [HumanMessage(content="Return the current request correlation ID.")],
    thread_id="request-7f3b",
    metadata={"request_id": "7f3b", "environment": "staging"},
)
```

Pass `thread_id` and `metadata` on each invocation. They are copied into
the execution context and LangGraph runnable metadata. Do not put
credentials or raw personal data in metadata; callbacks and
observability integrations may export it.

## Workflow `debug` and `monitor`

The flags on `execute`, `aexecute`, `stream`, and `astream` have narrow,
specific effects:

`debug=True`  
Adds a `debug` tag to runnable config, passes LangGraph's debug flag
during non-stream execution, and bypasses Andromeda's compiled-graph
cache for that run. It is not a step profiler.

`monitor=True`  
Logs workflow success or failure and logs retry attempts. It does not
record a duration for every step and does not create a durable audit
trail.

For deterministic step diagnostics, accept `context` in a workflow
callable and log selected, redacted fields explicitly:

``` python
from time import perf_counter
from typing import Any

from andromeda.core.workflow import ExecutionContext, WorkflowBuilder
from andromeda.utils.logger import log_agent


def transform(
    state: dict[str, Any],
    context: ExecutionContext,
) -> dict[str, Any]:
    started = perf_counter()
    try:
        return {"normalized": str(state.get("input", "")).strip()}
    finally:
        elapsed_ms = (perf_counter() - started) * 1_000
        log_agent(
            "transform",
            f"execution_id={context.execution_id} elapsed_ms={elapsed_ms:.1f}",
        )


workflow = WorkflowBuilder(name="diagnostic_workflow")
workflow.start("transform").run(transform)

result = workflow.execute(
    state={"input": " example "},
    debug=True,
    monitor=True,
    thread_id="request-7f3b",
    metadata={"request_id": "7f3b"},
)
```

The callable receives mutable workflow state. Avoid logging the whole
state by default; whitelist fields that are safe for the destination.

## Inspect a run without losing context

`WorkflowBuilder.execute` returns only the public result data. Use
`WorkflowBase.run` when diagnostics need the accompanying
`~andromeda.core.workflow.base.ExecutionContext` or interrupt
information:

``` python
from andromeda.core.workflow import WorkflowBase

execution = WorkflowBase.run(
    workflow,
    state={"input": "example"},
    monitor=True,
    thread_id="request-7f3b",
)

print(execution.data)
print(execution.context.execution_id)
print(execution.context.thread_id)
print(execution.interrupts)
```

Use `streaming-patterns` to inspect state transitions. A streamed chunk
is partial progress; the consumer must still detect errors and normal
completion.

## Retries, failure routes, and timeouts

Retries occur before a configured failure route. Failed retry attempts
work on a copy of top-level state so their top-level writes are not
committed. With `debug=True` or `monitor=True`, each retry logs its
attempt number, exception class, and next delay.

``` python
from typing import Any

from andromeda.core.workflow import WorkflowBuilder
from langgraph.graph import END


class TransientDependencyError(RuntimeError):
    pass


attempts = 0


def call_dependency(state: dict[str, Any]) -> dict[str, Any]:
    global attempts
    attempts += 1
    if attempts < 3:
        raise TransientDependencyError("dependency unavailable")
    return {"dependency_result": "ok"}


def fallback(state: dict[str, Any]) -> dict[str, Any]:
    error = state["__error__"]
    return {
        "degraded": True,
        "error_type": type(error).__name__,
    }


guarded = WorkflowBuilder(name="retry_diagnostics")
(
    guarded.start("dependency").run(call_dependency)
    .with_retry(
        attempts=2,
        backoff="exponential",
        initial_interval=0.1,
        max_interval=1.0,
        retry_on=TransientDependencyError,
    )
    .if_succeeds().goto(END)
    .if_fails().goto("fallback")
    .finish("fallback").run(fallback)
)

result = guarded.execute(state={}, monitor=True)
```

`attempts` means retries *after* the initial call. The internal
`__error__` key is available to a failure-route step and is removed from
public final state. Without a failure route, `execute`/`aexecute` wrap
an unhandled failure in `WorkflowExecutionError`. Streaming methods
re-raise the execution error they receive rather than applying that
wrapper.

`timeout(...)` is supported only by `aexecute` and `astream` and only
for `async def` steps. A timeout requests coroutine cancellation; it
cannot terminate uncooperative remote work. Log a provider request ID
and set provider-side timeouts as well as workflow timeouts.

## PyEZTrace and local log helpers

PyEZTrace is a base dependency. `debug=2` wraps these Agent methods at
construction: `invoke`, `ainvoke`, `stream`, `astream`, `chat`, `achat`,
`task`, `atask`, `research`, `aresearch`, and
`astream_structured_events`.

Generate the supported environment-variable template with:

``` bash
andromeda generate-env --include-pyeztrace
```

The generated options include `EZTRACE_LOG_LEVEL`, `EZTRACE_LOG_FORMAT`,
`EZTRACE_LOG_FILE`, rotation settings, and optional OpenTelemetry/cloud
exporter settings. Validate those options against the installed
PyEZTrace version and your organization's telemetry policy before
enabling an exporter.

Andromeda's convenience log functions route through PyEZTrace's
`Logging` class:

``` python
from andromeda.utils.logger import (
    log_agent,
    log_error,
    log_input,
    log_output,
    log_supervisor,
    log_tool,
    log_warning,
)

log_supervisor("workflow selected")
log_agent("classifier", "classification complete")
log_tool("policy_lookup", "tool completed")
log_warning("using degraded dependency")
log_error("dependency failed")
```

`log_input` and `log_output` are easy ways to leak sensitive content.
Prefer counts, stable IDs, durations, and redacted error classes. Color
is a terminal presentation aid, not structured severity or a
machine-readable event contract.

## Langfuse tracing

Install the optional integration and set all three required values
before importing the workflow module in the application process:

``` bash
python -m pip install "andromeda[ops]"
export LANGFUSE_PUBLIC_KEY="..."
export LANGFUSE_SECRET_KEY="..."
export LANGFUSE_BASE_URL="https://langfuse.example.com"
```

`LANGFUSE_HOST` is accepted as a legacy base-URL name. Andromeda checks
the environment when the workflow module is imported, so changing the
variables in an already-running process does not activate the callback
setup; restart the process.

Workflow execution creates a trace ID derived from `thread_id` and
records the full input and output state on the root observation.
Request-scoped attributes can be supplied through metadata:

``` python
metadata = {
    "langfuse_attributes": {
        "trace_name": "claims-assistant",
        "user_id": "user-42",
        "session_id": "session-7f3b",
        "environment": "staging",
        "version": "2.3.0",
        "tags": ["retrieval", "internal"],
        "metadata": {"tenant": "tenant-a"},
        "public": False,
    }
}

result = workflow.execute(
    state={"input": "redacted example"},
    thread_id="session-7f3b",
    metadata=metadata,
)
```

Tracing is best-effort: several SDK/export failures are logged or
suppressed rather than failing the workflow. Monitor telemetry delivery
separately. Because full workflow state is exported, perform a privacy
and retention review before enabling Langfuse and never set
`public=True` without an explicit disclosure policy.

## CLI diagnostics

The CLI is optional:

``` bash
python -m pip install "andromeda[cli]"
```

Run all diagnostic groups or select one:

``` bash
andromeda diagnose
andromeda diagnose --check-deps
andromeda diagnose --test-connections
andromeda diagnose --check-env
andromeda diagnose --check-config
andromeda diagnose --check-tools
```

The current checks are development aids, not a deployment health check:

- dependency diagnostics check Python, `pip`, `git`, and a short fixed
  package list; they print discovered versions but do not enforce all
  `pyproject.toml` ranges or optional extras;
- connection diagnostics probe fixed Ollama and Tavily endpoints, not
  every provider or MCP server in the application configuration;
- environment diagnostics currently inspect `.env`/`.env.example`
  presence but do not require provider keys, and Andromeda does not
  automatically load a `.env` file;
- config diagnostics discover local config files and validate parsable
  framework configuration;
- tool diagnostics inspect the process-local registry and names
  referenced by discovered configuration.

`DEBUG=1` is only consulted by the workflow visualization command's
error handler. It is not a global switch for `andromeda run` tracebacks.
Use Agent/workflow debug settings and your application's exception
logging instead.

## Reproducible triage checklist

1.  Record Andromeda, Python, LangChain, LangGraph, provider-wrapper,
    and model versions.

2.  Reproduce with a fixed, sanitized input and a fresh Agent/workflow
    instance.

3.  Pass a unique `thread_id` and application request ID; retain neither
    across unrelated tenants.

4.  Disable retries while identifying the first failure, then test retry
    behavior separately.

5.  Replace provider and tool calls with deterministic fakes to isolate
    orchestration.

6.  Inspect `values` or `updates` streams without logging entire
    sensitive state.

7.  Test the failure route, cancellation path, timeout, and checkpoint
    resume—not only the success path.

8.  Run focused tests before the full suite, for example:

    ``` bash
    python -m pytest tests/test_workflows_streaming.py
    python -m pytest tests/test_workflows_retry.py tests/test_workflows_timeout_routing.py
    python -m pytest tests/test_agent_streaming.py
    ```

9.  Treat a successful diagnostic or trace export as evidence about that
    run only, not proof of correctness, isolation, or compliance.
