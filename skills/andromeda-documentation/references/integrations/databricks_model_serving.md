# Databricks Model Serving

Andromeda treats **Databricks Model Serving** as an OpenAI-compatible
endpoint. Setting `provider="databricks"` creates a standard
`ChatOpenAI` or `OpenAIEmbeddings` instance with Databricks connection
defaults. There is no Databricks-specific SDK or LangChain package in
this integration.

This works with chat and embedding endpoints that expose Databricks'
compatible serving schema, including foundation, external, custom, and
fine-tuned models.

## Install

Install the existing OpenAI provider extra:

``` bash
pip install "andromeda[openai]"
```

The former `databricks` extra is no longer needed. Removing
`databricks-langchain` also removes its Unity Catalog and LangChain
version constraints from Andromeda's dependency graph.

## Authenticate

Set the standard workspace host and token variables:

``` bash
export DATABRICKS_HOST=https://your-workspace.cloud.databricks.com
export DATABRICKS_TOKEN=dapi...
```

Andromeda maps these values to:

- `base_url="<DATABRICKS_HOST>/serving-endpoints"`
- `api_key="<DATABRICKS_TOKEN>"`

Trailing slashes are normalized. If `DATABRICKS_HOST` already ends in
`/serving-endpoints`, the path is not added twice.

Both settings can be supplied explicitly through
`ModelConfig.other_args` instead. Explicit values always take precedence
over environment defaults. Missing connection settings produce an
actionable error instead of silently falling back to `OPENAI_API_KEY` or
`OPENAI_BASE_URL`.

## Quick start

`ModelConfig.name` is the **Model Serving endpoint name**, not the
vendor's underlying model identifier:

``` python
from andromeda.config import AgentConfig, ModelConfig
from andromeda.core import Agent

agent = Agent(
    AgentConfig(
        name="databricks-agent",
        model=ModelConfig(
            provider="databricks",
            name="databricks-claude-sonnet-4-5",
            temperature=0.3,
        ),
    )
)
reply = agent.chat("Hello!")
print(reply[-1].content)
```

The same configuration in YAML:

``` yaml
model:
  name: databricks-claude-sonnet-4-5
  provider: databricks
  temperature: 0.3
  output_version: v1
```

## Chat models

Use `get_chat_model` directly when you do not need a full agent:

``` python
from andromeda import HumanMessage
from andromeda.config import ModelConfig
from andromeda.utils import get_chat_model

model = get_chat_model(
    ModelConfig(provider="databricks", name="databricks-claude-sonnet-4-5")
)
reply = model.invoke([HumanMessage(content="Explain Andromeda briefly.")])
print(reply.content)
```

The returned object is `langchain_openai.ChatOpenAI`. Tool calling,
structured output, streaming, async execution, and the Responses API
therefore follow the normal `ChatOpenAI` behavior, subject to the
capabilities of the served endpoint.

## Embeddings

Embedding endpoints use the same connection mapping:

``` python
from andromeda.config import ModelConfig
from andromeda.utils import get_embedding_model

embeddings = get_embedding_model(
    ModelConfig(provider="databricks", name="databricks-bge-large-en")
)
vector = embeddings.embed_query("Andromeda makes workflows easy.")
```

The returned object is `langchain_openai.OpenAIEmbeddings` and
`ModelConfig.name` becomes its `model` value.

## Configuration overrides

`ModelConfig.other_args` is forwarded to `ChatOpenAI` or
`OpenAIEmbeddings`. It can override every convenience default:

| Key                                            | Purpose                                                                                  |
|------------------------------------------------|------------------------------------------------------------------------------------------|
| `base_url` / `openai_api_base`                 | Override the URL derived from `DATABRICKS_HOST`.                                         |
| `api_key` / `openai_api_key`                   | Override `DATABRICKS_TOKEN`. A callable token provider is also accepted by `ChatOpenAI`. |
| `model`                                        | Override the endpoint name from `ModelConfig.name`.                                      |
| `temperature`, `output_version`                | Override the corresponding `ModelConfig` chat defaults.                                  |
| `max_tokens`, `stop`, `timeout`, `max_retries` | Standard `ChatOpenAI` generation and transport options.                                  |
| `extra_body`                                   | Endpoint-specific request fields not exposed directly by `ChatOpenAI`.                   |
| `dimensions` (embeddings)                      | Request a supported embedding dimension.                                                 |

``` python
ModelConfig(
    provider="databricks",
    name="default-endpoint",
    other_args={
        "model": "alternate-endpoint",
        "base_url": "https://proxy.example/v1",
        "api_key": token_provider,
        "max_tokens": 512,
        "timeout": 60,
    },
)
```

## Troubleshooting

- **\`\`ModuleNotFoundError: No module named 'langchain_openai'\`\`** —
  install `andromeda[openai]`.
- **Missing \`\`DATABRICKS_HOST\`\` or \`\`DATABRICKS_TOKEN\`\`** — set
  the named variable or supply its `base_url` / `api_key` equivalent in
  `other_args`.
- **404 / endpoint not found** — `name` must be the Model Serving
  endpoint name as it appears in the workspace.
- **Unsupported request field** — pass endpoint-native fields in
  `other_args["extra_body"]` and verify that the served model supports
  them.

## See also

- `../basic_concepts/models` — using model helpers directly.
- `../installation` — optional extras and environment configuration.
