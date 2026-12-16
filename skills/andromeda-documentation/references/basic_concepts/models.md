# Models

Every agent ultimately delegates model construction to two helpers:

- `get_chat_model(ModelConfig(...))` returns a LangChain chat model; and
- `get_embedding_model(ModelConfig(...))` returns a LangChain embeddings
  implementation.

The helpers centralize Andromeda's provider-specific behavior, but the
returned objects make network requests and otherwise follow their
LangChain integration's contract. Model availability, tool calling,
structured output, streaming, limits, and billing are provider- and
model-specific.

<div class="important">

<div class="title">

Important

</div>

**Andromeda's adapters are additions to LangChain's providers, not a
replacement for them.** Any `provider` name LangChain supports works
here: unrecognized names fall through to LangChain's own
`init_chat_model` and `init_embeddings`, so `anthropic`, `azure_openai`,
`ollama`, `bedrock`, and the rest need nothing from Andromeda beyond
their LangChain package. Andromeda writes an adapter only where no
usable LangChain class exists — currently GitHub Copilot, ChatGPT/Codex,
and the OpenAI Responses streaming gap — and adds convenience branches
(`databricks`, `litellm`) that configure a stock LangChain class for
you. The table below marks which is which.

</div>

## Install a provider

The base package intentionally does not install every model SDK. Install
only the integration used by the deployment:

| `provider`                     | Install                                                                                                                                    | Chat construction                                                                         | Embeddings                                           |
|--------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------|------------------------------------------------------|
| `openai`                       | `andromeda[openai]`                                                                                                                        | OpenAI/LangChain; Andromeda's Responses adapter when selected (`responses-api-selection`) | Yes                                                  |
| `anthropic`                    | `langchain-anthropic`                                                                                                                      | LangChain `init_chat_model`                                                               | Depends on the LangChain integration                 |
| `azure_openai`                 | `andromeda[openai]`                                                                                                                        | LangChain `init_chat_model`                                                               | Depends on the LangChain integration                 |
| `ollama`                       | `langchain-ollama`                                                                                                                         | LangChain `init_chat_model`                                                               | Yes, when supported by that integration              |
| `litellm`                      | `langchain-litellm`                                                                                                                        | Explicit `ChatLiteLLM` branch                                                             | Explicit `LiteLLMEmbeddings` branch                  |
| `databricks`                   | `andromeda[openai]`                                                                                                                        | `ChatOpenAI` against Model Serving                                                        | `OpenAIEmbeddings` against Model Serving             |
| `github_copilot`               | `andromeda[github-copilot]`                                                                                                                | Andromeda Copilot adapter                                                                 | Adapter available; verify subscription/model support |
| `openai_codex`                 | `andromeda[openai-codex]`                                                                                                                  | Andromeda ChatGPT OAuth adapter                                                           | Not supported                                        |
| Other LangChain provider names | Corresponding LangChain provider package; see [LangChain chat model integrations](https://docs.langchain.com/oss/python/integrations/chat) | LangChain `init_chat_model`                                                               | LangChain `init_embeddings`                          |

For example:

``` bash
python -m pip install "andromeda[openai]"
export OPENAI_API_KEY="..."
```

Use the organization's approved package index and credential injection
mechanism in deployed environments. Andromeda does not load `.env`
files.

## `ModelConfig` contract

`ModelConfig` has five fields:

| Field            | Default  | Meaning                                                                                                                                                                                  |
|------------------|----------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `name`           | Required | Provider model identifier. For Databricks, this is the serving endpoint name.                                                                                                            |
| `provider`       | Required | Andromeda branch or LangChain provider identifier.                                                                                                                                       |
| `output_version` | `"v1"`   | Message output format passed to chat-model construction. `"v1"` is Andromeda's standardized output; `"v0"` is the older LangChain output standard. Provider support varies.              |
| `temperature`    | `1.0`    | Passed to most chat providers. It is not used by embeddings and is not forwarded by the `openai_codex` branch. **Set to be deprecated** in favor of `other_args`; see the warning below. |
| `other_args`     | `{}`     | Provider-constructor keyword arguments such as `api_key`, `base_url`, timeouts, retries, or provider-specific response settings.                                                         |

Unknown `other_args` are not validated by `ModelConfig`; failure
normally occurs when the provider object is constructed. Keep secrets in
environment or secret-manager injection rather than committed YAML.
Confirm the precise constructor names in the installed LangChain
integration version.

<div class="warning">

<div class="title">

Warning

</div>

`temperature` is set to be deprecated in a future release in favor of
`other_args`. Please pass `other_args={"temperature": ...}` instead
wherever possible.

</div>

## Basic chat use

``` python
from andromeda import HumanMessage
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(
        name="gpt-4.1-mini",
        provider="openai",
        other_args={"temperature": 0.2, "timeout": 30, "max_retries": 2},
    )
)

response = model.invoke(
    [HumanMessage(content="Explain Andromeda in one sentence.")]
)
print(response.content)
```

Use the native asynchronous method inside an event loop:

``` python
import asyncio

from andromeda import HumanMessage
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model


async def main() -> None:
    model = get_chat_model(
        ModelConfig(name="gpt-4.1-mini", provider="openai")
    )
    response = await model.ainvoke(
        [HumanMessage(content="List three appropriate uses for agents.")]
    )
    print(response.content)


asyncio.run(main())
```

Do not call synchronous `invoke` from an asynchronous request handler;
even when a provider internally uses async I/O, the synchronous
interface can block the event-loop thread.

## OpenAI-compatible endpoints

Use `provider="openai"` with a `base_url` for an endpoint that
implements the OpenAI API closely enough for `langchain-openai`. This is
distinct from `provider="litellm"`, which constructs `ChatLiteLLM`.

``` python
import os

from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(
        name="approved-model",
        provider="openai",
        other_args={
            "base_url": os.environ["OPENAI_COMPATIBLE_BASE_URL"],
            "api_key": os.environ["OPENAI_COMPATIBLE_API_KEY"],
            "timeout": 30,
        },
    )
)
```

Compatibility is an endpoint property, not an Andromeda guarantee. Test
ordinary messages, streaming, tool calls, structured output, error
responses, and usage metadata against the exact gateway/model
combination before rollout.

## Responses API selection

The Responses API is the recommended way to interact with OpenAI models
and models provided from OpenAI-compatible endpoints.

For `provider="openai"`, Andromeda selects its Responses-compatible
adapter when either of these conditions is true:

- `other_args["use_responses_api"]` is `True`
- one of `context_management`, `include`, `reasoning`, `truncation`, or
  `use_previous_response_id` is present and non-null in `other_args`.

An explicit `use_responses_api=False` takes precedence over the
automatic checks.

``` python
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(
        name="gpt-4.1-mini",
        provider="openai",
        other_args={
            "use_responses_api": True,
            "max_retries": 2,
            "timeout": 30,
        },
    )
)
```

Use parameter names supported by both the installed `langchain-openai`
version and the target endpoint. Chat Completions and Responses use
different names for some concepts, and compatible gateways commonly
implement only a subset. Avoid copying a large provider parameter set
into a shared default; start with the minimum and add fields covered by
integration tests.

## LiteLLM wrapper

The `litellm` branch imports `langchain_litellm`. It is not included in
an Andromeda extra:

``` bash
python -m pip install langchain-litellm
```

``` python
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(
        name="openai/approved-model",
        provider="litellm",
        other_args={"base_url": "http://gateway.internal/v1"},
    )
)
```

If the model name contains no slash, Andromeda prefixes it with
`openai/` for the LiteLLM wrapper. Supply a fully qualified LiteLLM
model identifier when a different route is intended.

## Databricks

The Databricks branch uses the OpenAI-compatible clients from
`langchain-openai`. `DATABRICKS_HOST` is normalized to end in
`/serving-endpoints` and `DATABRICKS_TOKEN` becomes the API key.
Explicit `base_url`/`openai_api_base` and `api_key`/`openai_api_key`
values in `other_args` take precedence.

``` bash
python -m pip install "andromeda[openai]"
export DATABRICKS_HOST="https://workspace.example.databricks.com"
export DATABRICKS_TOKEN="..."
```

``` python
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(name="company-chat-endpoint", provider="databricks")
)
```

See `../integrations/databricks` for the full contract.

## Embeddings

Embeddings support retrieval and similarity workflows. The model must be
an embedding endpoint; a working chat configuration does not imply an
embedding configuration exists.

``` python
from andromeda.config import ModelConfig
from andromeda.utils import get_embedding_model

embeddings = get_embedding_model(
    ModelConfig(name="text-embedding-3-small", provider="openai")
)

query_vector = embeddings.embed_query("How does runtime discovery work?")
document_vectors = embeddings.embed_documents(
    [
        "Runtime agents live under .andromeda/agents.",
        "Runtime workflows live under .andromeda/workflows.",
    ]
)

assert len(document_vectors) == 2
assert len(query_vector) == len(document_vectors[0])
```

Async methods are part of LangChain's embeddings interface:

``` python
query_vector = await embeddings.aembed_query("How are tools resolved?")
document_vectors = await embeddings.aembed_documents(documents)
```

Whether these perform native asynchronous I/O or wrap synchronous work
depends on the provider implementation.

## Operational contract

For a company deployment:

- maintain an allowlist of provider/model combinations and required
  extras;
- create models during startup so missing packages and bad constructor
  arguments fail before traffic is accepted;
- inject credentials per workload identity and prevent them entering
  config dumps, prompts, or traces;
- set provider timeouts and intentional retry limits in `other_args`;
- enforce request, token, and cost budgets outside `ModelConfig`;
- test tool calling and structured output separately for every approved
  model;
- treat provider content blocks and metadata as versioned integration
  data;
- preserve cancellation through `ainvoke`/`astream` paths; and
- monitor latency, throttling, provider errors, token usage, and
  model-version changes.

Andromeda does not perform model fallback, credential rotation, rate
limiting, or cost enforcement in these helpers. Implement those controls
in the model gateway, application service, or workflow layer.
