# andromeda.utils package

The supported package-level utilities construct chat/embedding models
and provide encrypted in-memory token storage. Provider-specific modules
expose authentication and model-discovery helpers when their optional
extras are installed.

## Submodules

## andromeda.utils.logger module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.utils.logger

</div>

## andromeda.utils.langtils module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.utils.langtils

</div>

## andromeda.utils.secure_store module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.utils.secure_store

</div>

## andromeda.utils.ignore_rules module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.utils.ignore_rules

</div>

## andromeda.utils.github_copilot module

Requires the `github-copilot` extra. See
`../integrations/github-copilot` for setup and support constraints. The
public declarations are listed explicitly so the base documentation
build does not install `langchain-openai`.

> Default base URL for Copilot's OpenAI-compatible API.

> LangChain chat model for Copilot's OpenAI-compatible chat endpoint.
> Normal callers should construct it through `get_chat_model`.

> LangChain embeddings implementation for Copilot's OpenAI-compatible
> embeddings endpoint. Normal callers should use `get_embedding_model`.

> Resolve an exchangeable GitHub token from an explicit value, supported
> environment variables, editor auth files, or Andromeda's cache.

> Return `(copilot_token, github_oauth_token)` after applying the
> provider's authentication and optional interactive-login fallbacks.

> Exchange a GitHub OAuth/PAT token for a short-lived Copilot token.

> Asynchronously exchange a GitHub OAuth/PAT token for a short-lived
> Copilot token.

> Return the complete token-exchange response, including plan/quota
> metadata.

> Return a normalized summary of the current Copilot plan and quota.

> Return Copilot's model catalog, optionally probing actual account
> access.

> Format model metadata as a grouped, readable table.

> Print the model table; the default performs live access probes.

> Run GitHub's interactive device flow and cache the resulting Copilot
> token.

## andromeda.utils.openai_codex module

Requires the `openai-codex` extra. See `../integrations/openai-codex`
for authentication and backend constraints. These declarations are also
listed without importing the optional provider.

> Codex backend base URL provided by the installed `langchain-openai`
> integration.

> Default path for the refresh-aware ChatGPT OAuth token bundle.

> LangChain chat model authenticated through a ChatGPT subscription.
> Normal callers should construct it through `get_chat_model` with
> provider `"openai_codex"`.

> Run the browser-based OAuth Authorization Code + PKCE flow and persist
> the refresh-aware token bundle.

> Return whether a token bundle exists at the configured store path.

> Return a non-throwing diagnostic summary of the stored account and
> token.

> Return raw Codex model metadata for the signed-in ChatGPT account.

> Print a readable Codex model/plan table.

## andromeda.utils.prompts module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.utils.prompts

</div>

## andromeda.utils.schemas module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.utils.schemas

</div>

## Package exports

The package-level model and secure-store helpers resolve to objects
documented at their canonical module paths above and are not repeated.
