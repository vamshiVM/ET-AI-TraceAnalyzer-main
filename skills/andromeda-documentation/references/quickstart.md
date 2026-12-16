# Quickstart

This guide takes you from installation to a single model call, a
deterministic workflow, an agent, and a multi-agent team. The supported
interpreters are Python 3.11+.

<div class="note">

<div class="title">

Note

</div>

This can also be done in YAML. See `/basic_concepts/runtime-workflows`
for further information.

</div>

## 1. Install Andromeda and a Model Provider

Andromeda's base package intentionally does not install every provider
SDK. If necessary, choose the extra for the provider your application
uses. The examples below use OpenAI:

``` bash
# For OpenAI API models (GPT 5 Sol, etc.)
python -m pip install "andromeda[openai,cli]"

export OPENAI_API_KEY="your-api-key"
andromeda --version
```

Use your organization's secret manager in deployed environments; do not
commit keys to a repository or YAML file.

ValueMomentum users must obtain the one-hour CodeArtifact token from the
Developer portal before the released-package command. Follow
`installation`.

If your company exposes an OpenAI-compatible gateway, keep
`provider="openai"` and set its endpoint through the environment:

``` bash
export OPENAI_BASE_URL="https://llm-gateway.example.com/v1"
export OPENAI_API_KEY="your-gateway-key"
```

Replace `gpt-4.1-mini` in the examples with a model name served by the
selected endpoint.

<div class="note">

<div class="title">

Note

</div>

`provider="openai"` builds either the Chat Completions client or
Andromeda's Responses adapter, depending on `other_args`. See
`responses-api-selection`.

</div>

## 2. Call a Chat Model

`get_chat_model` returns a LangChain `BaseChatModel`. This is the
smallest way to verify provider configuration before introducing
orchestration.

``` python
from andromeda import HumanMessage
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(name="gpt-4.1-mini", provider="openai")
)
response = model.invoke([
    HumanMessage(content="Describe Andromeda in one sentence.")
])
print(response.content)
```

If this fails, resolve the provider package, endpoint, credential, and
model name before continuing.

## 3. Build a Deterministic Workflow

Use `WorkflowBuilder` when application code should control the order of
operations. Steps receive the current state and return state updates.
This example does not call an LLM.

``` python
from typing import TypedDict

from andromeda.core.workflow import WorkflowBuilder

class SummaryState(TypedDict, total=False):
    query: str
    records: list[str]
    summary: str

def load_records(state: SummaryState) -> SummaryState:
    query = state.get("query", "")
    return {"records": [f"record for {query}"]}

def summarize(state: SummaryState) -> SummaryState:
    return {"summary": " | ".join(state.get("records", []))}

workflow = WorkflowBuilder(
    name="quick_workflow",
    state_schema=SummaryState,
)
(
    workflow
    .start("load").run(load_records)
    .finish("summarize").run(summarize)
)

result = workflow.execute(state={"query": "Andromeda"})
print(result["summary"])
```

See `basic_concepts/workflow-builder` for routing, retries, async
timeouts, parallel branches, checkpoints, and streaming.

## 4. Create an Agent

`Agent` combines a model, prompt, tools, middleware, and state schema.
For an ordinary unstructured invocation, it returns a message list.

``` python
from andromeda import HumanMessage
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core.agent import Agent

agent = Agent(
    AgentConfig(
        name="assistant",
        model=ModelConfig(name="gpt-4.1-mini", provider="openai"),
        prompt="You are a concise internal engineering assistant.",
    )
)

messages = agent.invoke([
    HumanMessage(content="When should I use a deterministic workflow?")
])
print(messages[-1].content)
```

Add concrete `BaseTool` instances through `AgentConfig.tools`. Do not
grant a tool broader network, filesystem, or data permissions than the
task needs. See `basic_concepts/agents` for tools, async calls,
structured output, memory, and streaming.

## 5. Choose the Next Guide

- `basic_concepts/models` — providers, embeddings, and compatible
  endpoints.
- `basic_concepts/tools` — built-in and custom tools.
- `basic_concepts/configuration` — complete YAML configuration.
- `basic_concepts/supervisors` — direct multi-agent routing.
- `basic_concepts/workspace-agents` — long-horizon work in policy-bound
  workspace sessions.
- `basic_concepts/runtime-workflows` — discoverable YAML agents and
  workflows for application runtimes.
- `integrations/langfuse` — production tracing and workflow scoring.
- `examples` — larger end-to-end examples.
