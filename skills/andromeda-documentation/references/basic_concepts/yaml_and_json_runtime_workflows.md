# Workflow Builder

`WorkflowBuilder` is Andromeda's low-level orchestration API for
explicit, state-driven pipelines. Use it when control flow belongs in
code and each step should be observable, retryable, streamable, or
resumable. It does not require an LLM unless one of your step functions
calls a model or agent.

## Choose an Authoring Style

`WorkflowBuilder` supports two distinct styles:

- **Declarative state workflow:** `start` / `then` / `branch` /
  `finish`. Steps receive a state mapping and return state updates.
- **Expression workflow:** plain callables, `conditional`, and
  `parallel` composed with `>>`. Each operation receives one current
  value and returns the next value.

Do not mix the two styles in one builder.

## Declarative State Contract

For declarative workflows:

- Initial state is normally a mapping. `None` becomes an empty mapping,
  and non-mapping input is exposed under `state["value"]`.
- The builder ensures a `messages` list exists in untyped state.
- A mapping returned by a step is merged as an update.
- A non-mapping return value is stored under the current step name.
- `None` means no user-state update.
- A handled failure exposes the exception to its failure handler as
  `state["__error__"]`. Internal routing keys are removed from public
  results.

Keep steps pure where practical: read state and return new top-level
values. Avoid mutating nested values in place, especially when retries
or parallel branches are involved.

## Linear Workflow

``` python
from typing import Any

from andromeda.core.workflow import WorkflowBuilder

def normalize(state: dict[str, Any]) -> dict[str, Any]:
    numbers = [int(value) for value in state.get("numbers", [])]
    return {"numbers": numbers}

def compute_sum(state: dict[str, Any]) -> dict[str, Any]:
    return {"total": sum(state["numbers"])}

def format_result(state: dict[str, Any]) -> dict[str, Any]:
    return {"summary": f"Total = {state['total']}"}

workflow = WorkflowBuilder(name="sum_workflow")
(
    workflow
    .start("normalize").run(normalize)
    .then("sum").run(compute_sum)
    .finish("format").run(format_result)
)

result = workflow.execute(state={"numbers": [1, "2", 3, 4]})
print(result["summary"])
```

## Typed State

Pass a `TypedDict` or Pydantic model as `state_schema` when you want a
documented contract. Fields that are produced later should be optional
in the input shape. For a `TypedDict`, `total=False` is a simple way to
express that.

``` python
from typing import TypedDict

from andromeda.core.workflow import WorkflowBuilder

class OrderState(TypedDict, total=False):
    subtotal: float
    tax_rate: float
    total: float

workflow = WorkflowBuilder(name="order_total", state_schema=OrderState)
(
    workflow
    .start("calculate")
    .run(lambda state: {
        "total": state["subtotal"] * (1 + state["tax_rate"])
    })
)

result = workflow.execute(state={"subtotal": 100.0, "tax_rate": 0.08})
print(result["total"])
```

## Conditional Failure Routing

Attach `if_succeeds` and `if_fails` to the current task. Destinations
refer to logical step names and must exist in the builder. A handled
failure does not raise from `execute`; the destination receives the
exception in `state["__error__"]`.

``` python
from typing import Any

from andromeda.core.workflow import WorkflowBuilder

def load_record(state: dict[str, Any]) -> dict[str, Any]:
    if state.get("record_id") == "missing":
        raise LookupError("record was not found")
    return {"record": {"status": "ready"}}

def handle_failure(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "not_found",
        "error_message": str(state["__error__"]),
    }

workflow = WorkflowBuilder(name="record_lookup")
(
    workflow
    .start("load")
        .run(load_record)
        .if_succeeds().goto("success")
        .if_fails().goto("failure")
    .then("failure")
        .run(handle_failure)
        .if_succeeds().goto("complete")
    .then("success")
        .run(lambda state: {"status": state["record"]["status"]})
    .finish("complete")
        .run(lambda state: {})
)

result = workflow.execute(state={"record_id": "missing"})
print(result["status"], result["error_message"])
```

Without an `if_fails` route, step exceptions are wrapped in
`WorkflowExecutionError` and raised to the caller.

## Retries

`with_retry` retries the current task or every child of the current
parallel branch before failure routing. `attempts` means retries *after*
the initial call: `attempts=2` permits up to three invocations.

``` python
from andromeda.core.workflow import WorkflowBuilder

class TemporaryServiceError(Exception):
    pass

attempts = 0

def call_service(state):
    global attempts
    attempts += 1
    if attempts < 3:
        raise TemporaryServiceError("try again")
    return {"service_result": "ready"}

workflow = WorkflowBuilder(name="retry_example")
(
    workflow
    .start("call_service")
        .run(call_service)
        .with_retry(
            attempts=2,
            backoff="exponential",
            initial_interval=0.1,
            max_interval=1.0,
            jitter=True,
            retry_on=TemporaryServiceError,
        )
        .if_succeeds().goto("complete")
        .if_fails().goto("fallback")
    .then("fallback")
        .run(lambda state: {"service_result": "unavailable"})
        .if_succeeds().goto("complete")
    .finish("complete")
        .run(lambda state: {})
)

result = workflow.execute(state={})
print(result["service_result"])
```

`backoff` accepts `fixed` or `exponential`. `retry_on` accepts one
exception type, a sequence of exception types, or a predicate. If
omitted, LangGraph's default retry predicate handles common transient
connection and server failures but not common programming errors such as
`ValueError`, `TypeError`, and `RuntimeError`.

Retries can repeat external side effects. Make retried steps idempotent
or use an idempotency key. Failed attempts do not commit top-level
returned state, but the workflow cannot undo network, database, or
filesystem effects performed by the callable.

## Async Timeouts

`timeout(seconds)` is supported only for `async def` callables executed
via `aexecute` or `astream`. It applies to each retry attempt and, on a
parallel branch, independently to each child.

``` python
import asyncio

from andromeda.core.workflow import WorkflowBuilder

async def call_service(state):
    await asyncio.sleep(0.01)
    return {"service_result": "ready"}

def on_failure(state):
    return {
        "service_result": "unavailable",
        "error_type": type(state["__error__"]).__name__,
    }

workflow = WorkflowBuilder(name="timeout_example")
(
    workflow
    .start("call_service")
        .run(call_service)
        .timeout(10)
        .if_succeeds().goto("complete")
        .if_fails().goto("fallback")
    .then("fallback")
        .run(on_failure)
        .if_succeeds().goto("complete")
    .finish("complete")
        .run(lambda state: {})
)

result = asyncio.run(workflow.aexecute(state={}))
print(result["service_result"])
```

A deadline raises `TimeoutError` inside the route. Include
`TimeoutError` in `retry_on` if timeout retries are desired. Use
client-level deadlines as well for external calls, and keep timed
operations cancellation-safe.

<div class="note">

<div class="title">

Note

</div>

A retry may repeat external side effects. Retried steps should be
idempotent where possible and should return state updates instead of
mutating nested workflow state in place. Top-level state writes from
failed attempts are not committed.

</div>

## Parallel Branches

`branch(...).parallel(...)` fans out from one shared state snapshot and
joins after every child completes. Children should return distinct
top-level keys unless the typed state defines an appropriate LangGraph
reducer.

``` python
from typing import Any
from andromeda.core.workflow import WorkflowBuilder

def compute_sum(state: dict[str, Any]) -> dict[str, Any]:
    return {"sum": sum(state["numbers"])}

def compute_count(state: dict[str, Any]) -> dict[str, Any]:
    return {"count": len(state["numbers"])}

workflow = WorkflowBuilder(name="parallel_analytics")
(
    workflow
    .start("prepare")
        .run(lambda state: {"numbers": [1, 2, 3, 4, 5]})
    .branch("analytics")
        .parallel([
            ("sum", compute_sum),
            ("count", compute_count),
        ])
    .finish("format")
        .run(lambda state: {
            "summary": f"sum={state['sum']}, count={state['count']}"
        })
)

result = workflow.execute(state={})
print(result["summary"])
```

`merge_results()` remains as a backwards-compatible no-op hint. Mapping
results from branch children already merge into shared state. If any
child raises and the branch has no failure route, the workflow raises.
With branch routes, any child failure selects `if_fails` after all
children finish.

## Expression DSL

Expression workflows transform one value rather than a state mapping.

``` python
from andromeda.core.workflow import WorkflowBuilder, conditional

def add_one(value: int) -> int:
    return value + 1

def multiply_two(value: int) -> int:
    return value * 2

flow = add_one >> (
    multiply_two
    >> conditional(
        true_branch=lambda value: f"large:{value}",
        false_branch=lambda value: f"small:{value}",
        condition=lambda value: value >= 10,
    )
)

workflow = WorkflowBuilder.from_expression(flow, name="expression_example")
print(workflow.execute(state=5))  # large:12
```

<div class="note">

<div class="title">

Note

</div>

Group the chain so that at least one side of every `>>` is already an
expression. `>>` is left-associative, so writing
`add_one >> multiply_two >> conditional(...)` groups as
`(add_one >> multiply_two) >> conditional(...)` and raises `TypeError`
on that first pair: neither operand is an Andromeda type yet, so
implicit wrapping never gets the chance to run. Parenthesize to the
right, as above, or begin the chain with something that is already an
expression such as `conditional` or `parallel`.

</div>

`parallel(first, second, ...)` in an expression runs every callable
against the same current value and replaces it with a list of results in
declaration order.

## Checkpoint and Resume (Human-in-the-loop)

`checkpoint(...).pause_for_approval(...)` uses LangGraph interrupts and
the configured checkpointer. Use `WorkflowBase.run` when the caller
needs both the returned data and the generated execution context, then
resume with the same `thread_id`.

Resume with `Command(resume=<value>)`. The checkpointer node merges a
mapping resume value into workflow state, which is how a reviewer's
decision and feedback become state the following steps can read. Route
on that state with the ordinary `if_succeeds`/`if_fails` destinations to
build an approve/deny loop:

``` python
from andromeda.core.workflow import Command, WorkflowBase, WorkflowBuilder


def draft(state):
    revision = state.get("revision", 0) + 1
    feedback = state.get("reviewer_note") or ""
    return {
        "revision": revision,
        "plan": f"Deployment plan v{revision}. {feedback}".strip(),
    }


def apply_decision(state):
    # A denial is a routed failure, so it reaches the `if_fails` destination.
    if not state.get("approved"):
        raise PermissionError(state.get("reviewer_note") or "rejected")
    return {"status": "approved"}


workflow = WorkflowBuilder(name="approval_loop")
(
    workflow
    .start("draft")
        .run(draft)
    .checkpoint("human_review")
        .pause_for_approval("Approve this deployment plan?")
    .then("decision")
        .run(apply_decision)
        .if_succeeds().goto("deploy")
        .if_fails().goto("draft")      # Deny: revise and pause again.
    .finish("deploy")
        .run(lambda state: {"status": "deployed"})
)

first = WorkflowBase.run(workflow, state={})
print(first.interrupts[0].value)
# {'checkpoint': 'human_review', 'message': 'Approve this deployment plan?'}
thread_id = first.context.thread_id

# Deny with feedback. The mapping becomes workflow state, so `draft` reruns
# with the reviewer's note and the workflow pauses at the checkpoint again.
denied = WorkflowBase.run(
    workflow,
    resume=Command(
        resume={"approved": False, "reviewer_note": "Add a rollback step."}
    ),
    thread_id=thread_id,
)
print(denied.data["revision"], denied.data["plan"])
# 2 Deployment plan v2. Add a rollback step.

# Approve the revision.
result = workflow.execute(
    resume=Command(resume={"approved": True, "reviewer_note": ""}),
    thread_id=thread_id,
)
print(result["status"])  # deployed
```

The default in-memory checkpointer is process-local. For resume across
process restarts, configure a Postgres checkpointer and install
`andromeda[checkpointer-postgres]`. Treat approval payloads and state as
sensitive persisted data.

## Streaming

`stream` and `astream` expose LangGraph stream modes. `values` yields
successive state snapshots; `updates` yields node updates. Async
streaming also supports event-oriented modes provided by LangGraph.

``` python
import asyncio
from andromeda.core.workflow import WorkflowBuilder

workflow = WorkflowBuilder(name="streaming_example")
(
    workflow
    .start("one").run(lambda state: {"one": 1})
    .finish("two").run(lambda state: {"two": state["one"] + 1})
)

for state in workflow.stream(state={}, stream_mode="values"):
    print("sync:", state)

async def main() -> None:
    async for update in workflow.astream(state={}, stream_mode="updates"):
        print("async:", update)

asyncio.run(main())
```

## Execution Context

Pass a stable `thread_id` for checkpoint identity and optional metadata
for tracing. Step functions can request the execution context by
declaring a `context` parameter.

``` python
from andromeda.core.workflow import ExecutionContext, WorkflowBuilder

def audit_step(state, context: ExecutionContext):
    return {"execution_id": context.execution_id}

workflow = WorkflowBuilder(name="context_example")
workflow.start("audit").run(audit_step)

result = workflow.execute(
    state={},
    thread_id="workflow-42",
    metadata={"request_id": "req-1001"},
)
```

Do not place credentials or sensitive user data in metadata.
