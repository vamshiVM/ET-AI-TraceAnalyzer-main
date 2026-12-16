# Installation

## Prerequisites

- Python 3.11+.
- `pip` (or an organization-approved compatible installer).
- Access to the internal package index or source repository.
- Provider credentials and system dependencies only for the integrations
  you select.

Create a virtual environment for each application. Pin Andromeda and its
provider integrations in an application lock file or constraints file,
as Andromeda updates frequently and may introduce breaking changes as it
releases.

## Install a released package

ValueMomentum.studio CodeArtifact is the company-default package source:

1.  Sign in to the [ValueMomentum Developer
    portal](https://www.valuemomentum.studio/developer).
2.  Under the **Developer** tab, see **Temporary CodeArtifact token**.
    Select **pip / PyPI** and choose **Generate token**.
3.  Click **Copy setup commands**.
4.  Install Andromeda from the internal index by replacing
    <span class="title-ref">...simple/PACKAGE_NAME</span> with
    <span class="title-ref">.../simple/Andromeda</span>

<div class="note">

<div class="title">

Note

</div>

A `401` response normally means the one-hour token expired; generate a
new one.

A `403` normally indicates that the developer or package is not
authorized, please check your command. If you have any issues, reach out
to the AI & Emerging Tech team for assistance.

</div>

<div class="warning">

<div class="title">

Warning

</div>

Use CodeArtifact as the only index for this install.

Never commit the token or an authenticated index URL to requirements
files, `pyproject.toml`, persistent pip configuration, Dockerfiles,
build arguments, static CI variables, logs, or screenshots.

</div>

## Optional dependency groups

Install only the integrations used by the application. See
`responses-api-selection` for OpenAI models.

| Extra                   | Adds                                        | Typical use                                                                                                                                                                                        |
|-------------------------|---------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `cli`                   | `click`, `rich`, `questionary`              | The `andromeda` command.                                                                                                                                                                           |
| `openai`                | `langchain-openai`                          | OpenAI, OpenAI-compatible endpoints, and Databricks Model Serving. See `responses-api-selection` for when `provider="openai"` builds the Responses adapter instead of the Chat Completions client. |
| `github-copilot`        | Compatible `langchain-openai`               | `provider="github_copilot"`. Uses a GitHub Copilot subscription for model inference.                                                                                                               |
| `openai-codex`          | `langchain-openai>=1.3.1`                   | `provider="openai_codex"`. Uses ChatGPT OAuth for model inference.                                                                                                                                 |
| `mcp`                   | The pinned MCP Python SDK                   | MCP server configuration and tool registration.                                                                                                                                                    |
| `guidewire`             | `pypdf>=6,<7`                               | Guidewire ClaimCenter tools, including PDF text extraction.                                                                                                                                        |
| `ops`                   | Langfuse v4                                 | Workflow tracing and evaluation score ingestion.                                                                                                                                                   |
| `retrievers`            | Text splitting and BM25 support             | Core retrieval, chunking, and lexical search.                                                                                                                                                      |
| `retriever`             | Same packages as `retrievers`               | Compatibility alias; prefer `retrievers` in new installs.                                                                                                                                          |
| `retrievers-faiss`      | FAISS and NumPy                             | Local dense vector search.                                                                                                                                                                         |
| `retrievers-opensearch` | OpenSearch client and NumPy                 | OpenSearch lexical/vector backends.                                                                                                                                                                |
| `retrievers-chroma`     | Chroma integration and database             | Chroma vector search.                                                                                                                                                                              |
| `retrievers-postgres`   | SQLAlchemy, LangChain Postgres, Psycopg     | PostgreSQL retrieval backends.                                                                                                                                                                     |
| `retrievers-azure`      | Azure AI Search integrations                | Azure-hosted retrieval.                                                                                                                                                                            |
| `retrievers-mongo`      | MongoDB integrations                        | MongoDB vector search.                                                                                                                                                                             |
| `retrievers-nlp`        | spaCy                                       | NLP-assisted retrieval processing.                                                                                                                                                                 |
| `checkpointer-postgres` | LangGraph Postgres checkpointer and Psycopg | Persistent agent/supervisor checkpoints.                                                                                                                                                           |

Examples:

``` bash
python -m pip install "andromeda[retrievers,retrievers-faiss]"
python -m pip install "andromeda[mcp,ops]"
python -m pip install "andromeda[checkpointer-postgres]"
```

## Other model providers

For providers handled by LangChain's generic initialization, install the
provider's LangChain package in the application environment. The
provider name alone does not install an SDK.

| `ModelConfig.provider`    | Additional package                  | Notes                                                                                                                                                                  |
|---------------------------|-------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `litellm`                 | `langchain-litellm`                 | Uses Andromeda's dedicated LiteLLM branch.                                                                                                                             |
| `ollama`                  | `langchain-ollama`                  | Requires a reachable Ollama service and pulled model.                                                                                                                  |
| `anthropic`               | `langchain-anthropic`               | Credentials follow the integration package.                                                                                                                            |
| Other LangChain providers | Provider-specific LangChain package | Verify the provider identifier and supported model options upstream; see [LangChain chat model integrations](https://docs.langchain.com/oss/python/integrations/chat). |

## Environment and secrets

Set only the variables used by the selected integrations. Common
examples are:

``` bash
# OpenAI or an OpenAI-compatible gateway
export OPENAI_API_KEY="..."
export OPENAI_BASE_URL="https://gateway.example/v1"  # optional

# Tavily-backed built-in web search
export TAVILY_API_KEY="..."

# Databricks Model Serving
export DATABRICKS_HOST="https://workspace.example"
export DATABRICKS_TOKEN="..."

# Langfuse (only with the ops extra)
export LANGFUSE_PUBLIC_KEY="..."
export LANGFUSE_SECRET_KEY="..."
export LANGFUSE_BASE_URL="https://langfuse.example"

# Reversible middleware tokenization
export ANDROMEDA_ENCRYPTION_KEY="..."
```

Andromeda interpolates `${VARIABLE}` expressions while loading supported
YAML/JSON configuration, but it does **not** load a `.env` file
automatically. Export variables in the process environment or load them
in application startup using an approved configuration library. Keep
`.env` out of version control.

The CLI can generate a template, not a populated secret file:

``` bash
andromeda generate-env --output-dir .
```

Verification for CLI (optional) ------------

After installing the `cli` extra:

``` bash
andromeda --version
andromeda --help
andromeda show-tools
andromeda diagnose --check-deps
```

For a project containing `.andromeda` definitions, validate only the
project scope in CI unless global definitions are intentionally part of
the deployment:

``` bash
andromeda validate --no-global
```
