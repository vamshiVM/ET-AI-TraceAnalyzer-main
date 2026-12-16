# andromeda.tools package

Use package-level exports for built-in research tools and the most
common tool factories. The submodules also expose MCP lifecycle
management, scoped local and virtual filesystem implementations, shell
process management, image viewing, and an optional Guidewire ClaimCenter
tool factory. See `../basic_concepts/tools` for security boundaries and
examples.

## Submodules

## andromeda.tools.toolkit module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.toolkit

</div>

## andromeda.tools.tools module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.tools

</div>

## andromeda.tools.mcp_adapter module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.mcp_adapter

</div>

## andromeda.tools.filesystem module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.filesystem

</div>

## andromeda.tools.shell module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.shell

</div>

## andromeda.tools.vfs_filesystem module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.vfs_filesystem

</div>

## andromeda.tools.vision module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.tools.vision

</div>

## andromeda.tools.guidewire module

`GuidewireClient` and `make_guidewire_tools` require `pypdf` for PDF
document extraction in addition to Andromeda's normal `tiktoken`
dependency. The declarations are listed explicitly so the base
documentation build does not have to install that runtime-only PDF
dependency.

> Small synchronous client for authenticated Guidewire ClaimCenter REST
> reads.
>
> > Issue an authenticated GET and return decoded JSON/text or a
> > structured error mapping.
>
> > Fetch a claim document and extract text from its base64-encoded PDF.
>
> > Decode a PDF payload and return its extracted text, if available.
>
> > Return bounded line context for case-insensitive regular-expression
> > matches in extracted text.
>
> > Serialize a list of mappings and return `(text, was_truncated)`
> > within the requested token limit.

> Return LangChain tools for claim details, policy details, activities,
> notes, history, exposures, contacts, vehicle incidents, reserves,
> payments, checks, and claim-document search.

## Package exports

Package-level imports refer to the canonical tool and factory objects
above and are not repeated. LangChain's imported `BaseTool` and `tool`
objects are upstream APIs rather than Andromeda-owned reference targets.
