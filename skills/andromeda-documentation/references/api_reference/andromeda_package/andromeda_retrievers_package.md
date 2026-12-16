# andromeda.retrievers package

The retriever package provides the end-to-end retrieval stack: input
document normalization and chunking, incremental ingestion, configurable
vector and lexical backends, optional knowledge-graph expansion,
reranking, metadata filtering, and synchronous/asynchronous query
services.

Start with the package-level `RAGRegistry`, `ingest_corpus` or
`aingest_corpus`, and `RetrievalService` or `AsyncRetrievalService`
APIs. Use backend and storage modules directly only when building a
custom registry or integration. See `../advanced_concepts/retrievers`
for installation, architecture, tuning guidance, and examples.

`MetadataFilter` is the exported mapping type accepted by retrieval
APIs. Its values can express exact matches, membership, containment, and
the documented `$eq`/`$ne`/`$in`/`$nin`/`$contains` operators.

## Optional dependencies

The package itself is importable with the base installation. Individual
vector, storage, and NLP integrations load their optional SDKs when
selected. Install only the extras your deployment uses (for example,
`retrievers-faiss`, `retrievers-opensearch`, or `retrievers-postgres`).

## Public package exports

<div class="automodule" members="" show-inheritance="">

andromeda.retrievers

</div>

## Submodules

## andromeda.retrievers.config module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.config

</div>

## andromeda.retrievers.core module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.core

</div>

## andromeda.retrievers.processing module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.processing

</div>

## andromeda.retrievers.ingest module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.ingest

</div>

## andromeda.retrievers.service module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.service

</div>

## andromeda.retrievers.backends module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.backends

</div>

## andromeda.retrievers.retrievers module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.retrievers

</div>

## andromeda.retrievers.rerankers module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.rerankers

</div>

## andromeda.retrievers.graph module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.graph

</div>

## andromeda.retrievers.docstore module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.docstore

</div>

## andromeda.retrievers.ingestion_index module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.ingestion_index

</div>

## andromeda.retrievers.kg module

<div class="automodule" members="" show-inheritance="" no-index="">

andromeda.retrievers.kg

</div>

## Module contents

The supported convenience imports are listed in [Public package
exports](#public-package-exports).
