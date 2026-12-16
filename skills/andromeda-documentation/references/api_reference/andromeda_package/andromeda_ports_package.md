# andromeda.ports package

`andromeda.ports` contains Andromeda-maintained,
`langchain-community`-free implementations of the lexical/vector
primitives used by retriever backends. Application code should normally
configure them through `andromeda.retrievers.RAGRegistry`. Import these
classes directly only when a custom retriever or vector-store
integration needs the lower-level LangChain interfaces.

Each implementation retains its native optional dependency boundary:

- `BM25Retriever` needs the `retrievers` extra when an index is created.
- `FAISS` needs `retrievers-faiss`.
- `OpenSearchVectorSearch` needs `retrievers-opensearch`.

The package is vendored source maintained with Andromeda; it is not a
promise of drop-in compatibility with every version of the original
upstream modules.

## Submodules

## andromeda.ports.bm25 module

<div class="automodule" members="" show-inheritance="">

andromeda.ports.bm25

</div>

## andromeda.ports.faiss module

The declarations are listed explicitly so a base documentation build
does not need to install NumPy and FAISS.

> Abstract document lookup/delete interface used by `FAISS`.

> Abstract interface for document stores that accept additions.

> Dictionary-backed implementation of `Docstore` and `AddableMixin`.

> Import the appropriate FAISS module, honoring `FAISS_NO_AVX2` when no
> explicit choice is provided.

> LangChain `VectorStore` implementation backed by a FAISS index. It
> supports synchronous/asynchronous add and similarity/MMR search,
> deletion, merging, local save/load, byte serialization, and ID lookup.

## andromeda.ports.opensearch module

The declarations are listed explicitly so a base documentation build
does not need to install NumPy and the OpenSearch SDK.

> LangChain `VectorStore` implementation for OpenSearch. It supports
> synchronous/asynchronous ingestion and construction, index and
> search-pipeline management, similarity/MMR search, metadata filtering,
> and Amazon OpenSearch Serverless authentication passed through
> `kwargs`.

## Package exports

Use the canonical module paths above; the package currently has no
separate documented convenience API.
