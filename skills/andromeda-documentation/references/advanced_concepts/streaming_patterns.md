# Streaming Patterns

Streaming exposes progress before a run completes. It can improve
responsiveness, but it adds lifecycle concerns: consumers can
disconnect, events can be duplicated, and a partial stream is not a
successful final result.

Andromeda streams at two layers:

- `WorkflowBuilder.stream` / `astream` expose LangGraph workflow chunks;
- `Agent.stream` / `astream` expose the agent's outer workflow;
- `Agent.astream_structured_events` translates selected low-level events
  into a smaller frontend-oriented shape.

These are different contracts. Pick one deliberately and pin it in
integration tests rather than switching modes in client code.

<figure>
<img src="/_static/diagrams/concepts/stream-contracts.svg"
class="align-center" style="width:100.0%"
alt="/_static/diagrams/concepts/stream-contracts.svg" />
<figcaption>Stream only the shape a consumer needs and treat disconnect,
interruption, failure, and normal completion as distinct terminal
outcomes.</figcaption>
</figure>

## Stream-mode matrix

| API                       | Accepted modes                                                    | Notes                                                                       |
|---------------------------|-------------------------------------------------------------------|-----------------------------------------------------------------------------|
| `Agent.stream`            | `values`, `updates`, `messages`                                   | Invalid values raise `ValueError` before execution                          |
| `Agent.astream`           | `values`, `updates`, `messages`, `events`, `tasks`, `checkpoints` | `events` uses LangGraph's event stream; the other modes use state streaming |
| `WorkflowBuilder.stream`  | Forwarded to LangGraph                                            | Use `values` or `updates` unless you have tested another LangGraph mode     |
| `WorkflowBuilder.astream` | Forwarded to LangGraph; `events` is handled specially             | Event and task payloads follow the installed LangGraph 1.x version          |

The useful common shapes are:

`values`  
Full public state snapshots. This is the easiest mode for a progress
view but can repeatedly transfer large or sensitive state.

`updates`  
Per-node updates. Consumers must merge them if they need a current
state.

`messages`  
Model message chunks. The Agent wrapper normalizes message content; do
not depend on the exact upstream LangGraph tuple shape or metadata
surviving that normalization.

`events`  
Async-only on `Agent`. Emits lower-level LangChain/LangGraph lifecycle
event dictionaries. Event names and nested payloads are upstream
integration details.

`tasks` and `checkpoints`  
Async Agent modes for LangGraph task/checkpoint information. Their
usefulness depends on graph shape and checkpointer configuration.

## Workflow streaming

This deterministic example does not require a model provider:

``` python
from typing import Any

from andromeda.core.workflow import WorkflowBuilder


def collect(state: dict[str, Any]) -> dict[str, Any]:
    return {"items": [*state.get("items", []), "collected"]}


def summarize(state: dict[str, Any]) -> dict[str, Any]:
    return {"summary": f"processed {len(state['items'])} item(s)"}


workflow = WorkflowBuilder(name="stream_example")
(
    workflow.start("collect").run(collect)
    .finish("summarize").run(summarize)
)

for state in workflow.stream(state={"items": []}, stream_mode="values"):
    print(state)
```

`values` includes the initialized state and subsequent states. Andromeda
strips its internal routing/error keys before yielding public chunks.

The async form uses the same builder:

``` python
import asyncio


async def main() -> None:
    async for state in workflow.astream(
        state={"items": []},
        stream_mode="values",
    ):
        print(state)


asyncio.run(main())
```

Async execution calls `async def` steps natively. Synchronous workflow
steps are offloaded to worker threads so they do not run directly on the
event-loop thread. Thread offload does not make blocking work
cancellable: prefer native async clients for long network operations and
use explicit provider timeouts.

## Resume after an approval checkpoint

A resume must use the same checkpointer state and `thread_id` as the
interrupted run. `WorkflowBuilder.execute` returns only data, so call
`WorkflowBase.run` when you need the generated execution context:

``` python
from andromeda.core.workflow import Command, WorkflowBase, WorkflowBuilder

approval = WorkflowBuilder(name="approval_stream")
(
    approval.start("prepare").run(
        lambda state: {"messages": ["prepared"]}
    )
    .checkpoint("human_review").pause_for_approval("Approve deployment")
    .finish("deploy").run(
        lambda state: {"messages": [*state["messages"], "deployed"]}
    )
)

initial = WorkflowBase.run(approval, state={})
if not initial.interrupts:
    raise RuntimeError("Expected an approval interrupt")

for state in approval.stream(
    resume=Command(goto="deploy"),
    thread_id=initial.context.thread_id,
    stream_mode="values",
):
    print(state)
```

The default checkpointer is in memory and belongs to that workflow
instance. It cannot resume after a process restart or on another
replica. For cross-process resume, configure a Postgres checkpointer,
install `andromeda[checkpointer-postgres]`, use globally unique thread
IDs, and enforce tenant ownership before accepting a resume request.

## Agent streaming

Install and configure the chosen model provider. This OpenAI example
uses the `openai` extra:

<div class="note">

<div class="title">

Note

</div>

`provider="openai"` builds either the Chat Completions client or
Andromeda's Responses adapter, depending on `output_version` and
`other_args`; streamed chunk shapes follow whichever is selected. See
`responses-api-selection`.

</div>

``` python
from andromeda import HumanMessage
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core.agent import Agent

agent = Agent(
    AgentConfig(
        name="streamer",
        model=ModelConfig(name="gpt-4o-mini", provider="openai"),
    )
)
messages = [HumanMessage(content="Explain event streaming briefly.")]

for state in agent.stream(
    messages,
    stream_mode="values",
    remember="none",
    thread_id="request-7f3b",
):
    print(state)
```

Use the async path in an async server:

``` python
async def send_states() -> None:
    async for state in agent.astream(
        messages,
        stream_mode="updates",
        remember="none",
        thread_id="request-7f3b",
    ):
        await send_to_client(state)
```

`send_to_client` is application code. Keep it bounded and await it so
the consumer applies backpressure instead of buffering an unbounded
stream.

## Raw event streaming

Use async `events` when a backend needs the original model/tool
lifecycle events:

``` python
async def consume_raw_events() -> None:
    async for event in agent.astream(
        messages,
        stream_mode="events",
        remember="none",
    ):
        event_type = event.get("event")
        data = event.get("data", {})

        if event_type == "on_chat_model_stream":
            model_chunk = data.get("chunk")
        elif event_type == "on_tool_start":
            tool_name = event.get("name")
        elif event_type == "on_tool_end":
            tool_output = data.get("output")
```

Raw event dictionaries can contain prompts, tool arguments, results,
metadata, and provider payloads. Do not send them directly to an
untrusted client or log them without redaction. Treat event names and
nesting as versioned upstream contracts and cover the handlers with
contract tests.

## Structured frontend events

`astream_structured_events` translates selected raw events into these
event types:

| Type              | Important fields                                                                                               |
|-------------------|----------------------------------------------------------------------------------------------------------------|
| `reasoning_chunk` | `content` and `agent`; emitted only when the provider exposes reasoning text and `output_standard="andromeda"` |
| `response_chunk`  | `content` and `agent`                                                                                          |
| `tool_call`       | `content` plus `raw.name` and `raw.input`                                                                      |
| `tool_result`     | `content` plus `raw.name` and a text-normalized `raw.output`                                                   |
| `response_end`    | `content` from a chat-model end event                                                                          |
| `end`             | Terminal marker emitted after normal iteration completes                                                       |

``` python
async def send_structured_events() -> None:
    async for event in agent.astream_structured_events(
        messages,
        thread_id="request-7f3b",
        metadata={"request_id": "7f3b"},
    ):
        if event["type"] == "response_chunk":
            await send_text(event["content"])
        elif event["type"] == "tool_call":
            await send_status(f"Running {event['raw']['name']}")
        elif event["type"] == "end":
            await send_status("complete")
```

This helper is a convenience translation, not a stable wire protocol.
Version and validate your own external event envelope. In particular:

- tool input and output may contain secrets or regulated data;
- `reasoning_chunk` can expose provider-supplied reasoning and should
  normally be kept out of end-user interfaces;
- tool loops may produce multiple model end events;
- a disconnect or exception prevents the normal terminal marker;
- after normal completion, the helper appends one accumulated AI message
  to the Agent's in-process memory and does not expose a `remember`
  option.

## Memory semantics

`Agent.stream` and `Agent.astream` accept:

`remember="all"`  
Extend `agent.memory` with the last complete message list observed in
the stream. Because that list commonly includes input/history, repeated
calls can duplicate messages.

`remember="last"`  
Append only the last message from that observed list.

`remember="none"`  
Do not update `agent.memory`.

Memory is a mutable list on the Agent instance. It is not a durable,
tenant-aware conversation store. For web services, prefer
`remember="none"`, reconstruct input history from an authorized
application store, and do not share a memory-mutating Agent instance
across concurrent users.

## Cancellation, errors, and completion

- A yielded chunk means progress, not success. Commit business state
  only after a recognized terminal condition.
- Workflow streaming re-raises execution errors directly; unlike
  `WorkflowBuilder.execute`, it does not wrap them in
  `WorkflowExecutionError`.
- Close the sync iterator or async generator when a client disconnects.
  The async workflow implementation cancels its producer when the
  consumer exits.
- Cancellation cannot forcibly stop arbitrary synchronous work already
  running in a worker thread or a remote operation that ignores
  cancellation.
- Use an explicit `thread_id` for correlation and resume. Do not expose
  predictable thread IDs across tenants.
- A reconnect may require replay. Add sequence numbers and idempotency
  in the application's external event protocol; Andromeda does not
  provide a durable event log for client delivery.
