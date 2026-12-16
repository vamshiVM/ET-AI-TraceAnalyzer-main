# Retrievers

Andromeda's retriever subsystem normalizes and chunks documents, indexes
them in a vector backend, optionally maintains an in-process BM25 index
and knowledge graph, and exposes synchronous and asynchronous query
services.

Retrieval is application infrastructure, not an Agent feature that turns
on automatically. The application owns corpus creation, source
authorization, ingestion scheduling, index recovery, relevance
evaluation, and the controlled tool surface through which an Agent can
query a corpus.

## Architecture and lifecycle

The main building blocks are:

`RawDocument` and `DocumentProcessingEngine`  
Normalize source text and create canonical `Document` chunks.

`CorpusConfig` and `RAGRegistry`  
Define corpora and eagerly construct vector, lexical, document-store,
ingestion-state, and graph objects.

`ingest_corpus` / `aingest_corpus`  
Write chunks and optional graph information into those objects.

`RetrievalService` / `AsyncRetrievalService`  
Execute dense, hybrid, reranked, or graph-expanded queries.

`RAGRegistry` builds every configured corpus in its constructor.
Construction may load a local index, connect to a database, and create
state tables. Treat it as application startup work: fail startup if
required credentials or services are not available, and do not construct
a registry per query.

The registry has no top-level `close()` method. Some underlying stores
and indexes expose `close()` or async resource cleanup. Applications
that create long-lived database-backed registries must inventory and
close those resources during shutdown.

## Installation

The base package contains the interfaces, but practical retrieval
requires the common extra, one vector-backend extra, and an embedding
provider integration.

For the first example:

``` bash
python -m pip install "andromeda[retrievers,retrievers-faiss,openai]"
export OPENAI_API_KEY="..."
```

Available retriever extras are:

| Extra                   | Provides                                       | Required separately                                                     |
|-------------------------|------------------------------------------------|-------------------------------------------------------------------------|
| `retrievers`            | Text splitters and `rank-bm25`                 | An embedding provider and vector backend                                |
| `retrievers-faiss`      | Vendored FAISS adapter, `faiss-cpu`, and NumPy | `retrievers` for hybrid BM25                                            |
| `retrievers-chroma`     | Chroma partner package and `chromadb`          | `retrievers` for hybrid BM25                                            |
| `retrievers-postgres`   | PGVector, SQLAlchemy, and psycopg              | A reachable Postgres service                                            |
| `retrievers-azure`      | Azure AI Search partner packages               | Azure endpoint, key, and index                                          |
| `retrievers-mongo`      | MongoDB Atlas vector-search packages           | Atlas collection and vector-search index                                |
| `retrievers-opensearch` | Vendored OpenSearch adapter, client, and NumPy | An OpenSearch vector index                                              |
| `retrievers-nlp`        | spaCy for optional heuristic/NLP extraction    | Install an appropriate spaCy model if its NER/POS features are required |

There is also a singular `retriever` alias for the common dependencies,
but use `retrievers` in new deployment manifests for consistency with
the backend extras. Provider integrations are independent: for example,
use `andromeda[openai]` for OpenAI embeddings. LiteLLM and Ollama
require their LangChain partner packages as described in
`../basic_concepts/models`.

## Minimal end-to-end example

This example keeps vector and lexical state in process. It is suitable
for learning and tests, not for multi-replica persistence.

``` python
from andromeda.config import ModelConfig
from andromeda.retrievers import (
    ChunkingConfig,
    CorpusConfig,
    DocumentProcessingEngine,
    RAGConfig,
    RAGRegistry,
    RawDocument,
    RetrievalService,
    ingest_corpus,
)
from andromeda.utils import get_embedding_model

embeddings = get_embedding_model(
    ModelConfig(name="text-embedding-3-small", provider="openai")
)

rag_config = RAGConfig(
    corpora={
        "knowledge": CorpusConfig(
            name="knowledge",
            backend_type="faiss",
            params={},
            enable_lexical=True,
        )
    }
)

registry = RAGRegistry(
    config=rag_config,
    embedding_model=embeddings,
)

processor = DocumentProcessingEngine(
    chunking=ChunkingConfig(
        strategy="recursive",
        size=800,
        overlap=120,
    )
)

ingest_corpus(
    registry=registry,
    corpus_name="knowledge",
    raw_docs=[
        RawDocument(
            id="andromeda-overview",
            text=(
                "Andromeda coordinates agents, teams, workflows, middleware, "
                "workspace sessions, and retrieval."
            ),
            metadata={
                "tenant_id": "tenant-a",
                "classification": "internal",
            },
        )
    ],
    processor=processor,
)

service = RetrievalService(registry)
chunks = service.retrieve(
    corpus="knowledge",
    query="What does Andromeda coordinate?",
    mode="hybrid",
    k=5,
    metadata_filter={"tenant_id": "tenant-a"},
)

for chunk in chunks:
    print(chunk.doc_id, chunk.text)
```

`score` is backend- and mode-specific. FAISS/Chroma values can be
distances, hybrid values are reciprocal-rank-fusion scores, and an
embedding reranker emits cosine similarity. Do not display the raw value
as a universal confidence or compare it across modes, corpora, or
backend types without calibration.

## Retrieval modes

`RetrievalService` supports four exact strings. The configured registry
reranker affects three of them:

| Mode            | Execution                                                                                                   | Requirements                                                 |
|-----------------|-------------------------------------------------------------------------------------------------------------|--------------------------------------------------------------|
| `dense`         | Retrieve `k` vector candidates, then call the configured reranker with `k`                                  | Vector backend                                               |
| `hybrid`        | Retrieve `k` vector and `k` BM25 candidates, fuse with RRF, return `k`; the registry reranker is not called | `enable_lexical=True` and common `retrievers` dependencies   |
| `hybrid+rerank` | Retrieve `3*k` from each path, fuse to `3*k`, then rerank to `k`                                            | Hybrid setup; configure a real reranker for actual reranking |
| `graphrag`      | Graph-expand from a base window of `2*k` with at most `4*k` graph candidates, then rerank to `k`            | `enable_graph=True`, populated graph, and entity extraction  |

The default registry reranker is `NoopReranker`.

### Recommended adoption sequence

1.  Establish a dense baseline and a labeled evaluation set.
2.  Enable hybrid retrieval when exact identifiers, names, or
    terminology matter.
3.  Add a real reranker only if the correct candidates are present but
    poorly ordered.
4.  Add GraphRAG only when relationship expansion improves the
    evaluation set enough to justify its ingestion and operational
    complexity.

## Rerankers

Andromeda ships three reranker implementations:

`NoopReranker`  
Preserves candidate order and truncates to `k`. This is the registry
default.

`EmbeddingCosineReranker`  
Embeds the query and candidate text (truncated to 4,000 characters by
default), replaces each score with cosine similarity, and sorts
descending.

`LLMListwiseReranker`  
Sends a bounded candidate list to a chat model and asks for a structured
list of document IDs. Candidates omitted by the model are appended in
their original order.

Embedding reranker example:

``` python
from andromeda.retrievers.rerankers import EmbeddingCosineReranker

reranker = EmbeddingCosineReranker(
    embedding_model=embeddings,
    max_chars_per_candidate=4000,
)

registry = RAGRegistry(
    config=rag_config,
    embedding_model=embeddings,
    reranker=reranker,
)
```

LLM reranker example:

``` python
from andromeda.config import ModelConfig
from andromeda.retrievers.rerankers import (
    LLMListwiseReranker,
    LLMRerankerConfig,
)

reranker = LLMListwiseReranker(
    LLMRerankerConfig(
        model=ModelConfig(
            name="gpt-4o-mini",
            provider="openai",
            temperature=0,
        ),
        max_candidates=30,
        max_chars_per_candidate=800,
    )
)
```

`LLMRerankerConfig` has only `model`, `max_candidates`, and
`max_chars_per_candidate`; set temperature on `ModelConfig`.

Both non-noop rerankers fail open: embedding/model construction or
invocation errors can return candidates in their prior order rather than
raising. Instrument and test the effective reranker if ranking quality
is a service-level requirement. An LLM reranker also sends candidate
text and metadata-derived fields to the model provider; apply data
residency and classification policy before enabling it.

## Backend configuration

`CorpusConfig.params` is backend-specific. Missing keys generally
surface as a `KeyError` while the registry is constructed.

| `backend_type` | Required parameters                                                                                  | Operational notes                                                      |
|----------------|------------------------------------------------------------------------------------------------------|------------------------------------------------------------------------|
| `faiss`        | None for a new in-memory index; optional existing `index_path` and `allow_dangerous_deserialization` | Local mutable process state unless a trusted saved index is loaded     |
| `chroma`       | `collection_name`, `persist_dir`                                                                     | Local persistence; validate multi-process usage with Chroma            |
| `azure`        | `endpoint`, `key`, `index_name`                                                                      | Current adapter uses key authentication                                |
| `mongo`        | `connection_string`, `db_name`, `collection_name`, `index_name`                                      | Atlas index must be provisioned with compatible dimensions             |
| `pgvector`     | `connection_string`, `table_name`                                                                    | Uses the table name as the PGVector collection name                    |
| `opensearch`   | `url`, `index_name`, `username`, `password`                                                          | Current adapter constructs HTTP basic authentication from these fields |

### FAISS trust boundary

If `index_path` is set, `RAGRegistry` immediately calls `load_local`.
The path must already contain a saved `index.faiss` and `index.pkl`.
Loading requires `allow_dangerous_deserialization=True` because the
document-store file uses pickle, which can execute malicious code. Never
enable it for an index artifact that is user supplied, downloaded
without integrity verification, or writable by a less trusted principal.
With no `index_path`, the adapter creates its index on first ingest but
does not persist it.

For new durable deployments, prefer a backend with an explicit supported
persistence model or build a signed, access-controlled FAISS artifact
promotion process.

## Corpus state configuration

Vector data, full chunk text, ingestion hashes, and graph facts are
separate state planes. The relevant `CorpusConfig` fields are:

| Field                                       | Behavior                                                                                                                                    |
|---------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------|
| `enable_lexical`                            | Creates an in-process BM25 index and hybrid retriever; defaults to `True`                                                                   |
| `enable_graph`                              | Creates graph retrievers and a graph backend; defaults to `False`                                                                           |
| `docstore_path`                             | Creates a SQLite full-text document store and a SQLite ingestion index                                                                      |
| `docstore_table`                            | SQLite document-store table name; defaults to `documents`                                                                                   |
| `ingestion_index_path`                      | Overrides the SQLite ingest-index path, but only when `docstore_path` is also set                                                           |
| `state_backend_type="postgres"`             | Creates Postgres sync/async document stores and ingestion indexes; requires `state_backend_params.connection_string`                        |
| `state_backend_type="sqlite"` or `"memory"` | Does not independently choose a store in the current constructor; `docstore_path` still selects SQLite, otherwise the docstore is in memory |
| `graph_backend_type`                        | `memory` or `postgres`; defaults to Postgres when the state backend is Postgres and to memory otherwise                                     |
| `graph_backend_params`                      | Postgres graph `connection_string` plus optional `namespace` and `table`; state backend params are the fallback                             |
| `graph_hops`                                | Traversal depth, default `2`                                                                                                                |
| `graph_max_neighbors`                       | Neighborhood result cap per seed, default `50`                                                                                              |
| `graph_max_query_entities`                  | Unique query/base-result entity seed cap, default `12`                                                                                      |

Without a persistent document store and ingestion index, BM25 state
cannot be restored after restart and delta ingestion is unavailable.
Postgres namespaces must be unique per logical corpus and environment to
prevent state mixing.

## Chunking and document identity

`DocumentProcessingEngine` applies control-character cleanup and
whitespace normalization, then chunks text. `ChunkingConfig` defaults
are `recursive`, size `800`, overlap `120`, and minimum length `40`.

Available strategies are:

| Strategy          | Unit/behavior                                                   | Important caveat                                                        |
|-------------------|-----------------------------------------------------------------|-------------------------------------------------------------------------|
| `recursive`       | Character-oriented LangChain recursive splitter when installed  | Falls back to Andromeda's simpler splitter on import/construction error |
| `sentence`        | Regex sentence grouping by target characters                    | `overlap` is character text copied from the prior sentence              |
| `sentence_window` | Regex sentence windows bounded by characters                    | Uses `sentence_overlap` rather than `overlap`                           |
| `markdown`        | Splits at heading lines, then recursively splits large sections | Not a full Markdown parser                                              |
| `tokens`          | `cl100k_base` tokens through `tiktoken`                         | The tokenizer may not match the selected embedding/chat model           |
| `fixed`           | Space-separated fallback chunks                                 | Character target with word-boundary behavior, not a byte-exact slice    |

`min_length`, `max_chunks`, `merge_shorter_than`, custom `separators`,
and `sentence_overlap` provide additional controls. Validate them at
application configuration time: `ChunkingConfig` is a dataclass and does
not enforce positive or mutually consistent values.

Chunk IDs have the form `<RawDocument.id>::chunk-<index>`. The engine
preserves input metadata and overwrites/adds `source_id`, `chunk_index`,
`mime_type`, `source`, and `chunk_strategy`. Deduplication is scoped to
one `process` call; identical chunk text in the same batch is emitted
once even if it came from different documents. Changing normalization,
chunk configuration, or source IDs changes the index identity and must
be managed as a migration.

## Ingestion semantics and recovery

`ingest_corpus` requires at least one practical chunking path: pass
`processor` or the legacy/custom `chunker`. If both are supplied,
`processor` wins; if neither is supplied, ingestion raises `ValueError`.

When an ingestion index exists, ingestion compares hashes per source and
processes new or changed chunks. `prune_missing_sources=True` deletes
indexed sources absent from the incoming batch, but it has no effect
without an ingestion index. Therefore only use it for an authoritative
full snapshot—not for a page or event batch.

Writes across vector storage, BM25, document storage, graph storage, and
ingestion state are not one transaction. Several delete, restore, and
document-store operations are best-effort and suppress backend
exceptions. A failed run can leave planes out of sync. Production
ingestion should therefore provide:

- one writer (or external serialization) per corpus;
- an immutable source manifest and repeatable rebuild procedure;
- metrics for source/chunk counts in every state plane;
- reconciliation and canary queries after each ingest;
- staged index promotion instead of mutating the only serving index;
- backups and a tested restore procedure.

Do not ingest into the in-process BM25/FAISS objects concurrently with
queries unless the application's concurrency tests establish safe
behavior. BM25 protects search rebuilds with a lock, but the whole
multi-store ingest operation is not atomic or globally locked.

## GraphRAG setup

GraphRAG begins with dense or hybrid retrieval, extracts entity seeds
from the query and base-result metadata, traverses the graph, and adds
chunks reached through incoming `mentions` edges. It uses full text from
the document store when available; otherwise it can use a graph-fact
snippet.

A minimal mentions-based configuration is:

``` python
from andromeda.retrievers.kg import simple_entity_extractor

graph_registry = RAGRegistry(
    config=RAGConfig(
        corpora={
            "systems": CorpusConfig(
                name="systems",
                backend_type="faiss",
                params={},
                enable_lexical=True,
                enable_graph=True,
                docstore_path="./systems-documents.sqlite",
                graph_backend_type="memory",
                graph_hops=1,
                graph_max_neighbors=25,
                graph_max_query_entities=8,
            )
        }
    ),
    embedding_model=embeddings,
    entity_extractor=simple_entity_extractor,
)

ingest_corpus(
    registry=graph_registry,
    corpus_name="systems",
    raw_docs=raw_documents,
    processor=processor,
)

graph_service = RetrievalService(graph_registry)
results = graph_service.retrieve(
    corpus="systems",
    query="How does Alpha connect to Policy API?",
    mode="graphrag",
    k=6,
)
```

The built-in `simple_entity_extractor` is a capitalization-based
heuristic. Use a domain extractor and a labeled graph-retrieval
evaluation set for production. To store relationship triples in addition
to mentions, pass `kg_extractor` or `kg_bundle_extractor` during
ingestion. Those two arguments are mutually exclusive.
`kg_chunks_per_doc` defaults to `3` and limits triple extraction;
`kg_parallelism` controls extractor concurrency.

An in-memory graph is not shared between replicas. With a SQLite
document store, Andromeda can best-effort rebuild mention edges from
stored `entity_ids` at startup, but arbitrary relationship triples
remain an in-memory concern. Use the Postgres graph backend when
relationship state must be shared and persistent.

Graph expansion can increase information exposure. Apply authorization
metadata to both chunks and graph facts, keep traversal narrow, and test
that expanded results cannot cross tenant or classification boundaries.

## Metadata filtering and tenancy

All service retrieval methods accept `metadata_filter`. The service
passes the filter to dense search and in-process BM25; GraphRAG also
checks expanded document or snippet metadata.

``` python
results = service.retrieve(
    corpus="claims",
    query="What is the deductible?",
    mode="hybrid+rerank",
    k=8,
    metadata_filter={
        "tenant_id": "tenant-a",
        "classification": {"$in": ["public", "internal"]},
    },
)
```

The built-in metadata matcher supports equality, sequence membership,
and these operator keys: `$eq`, `$ne`, `$in`, `$nin`, and `$contains`.
Dense backends receive the same dictionary through their vector-store
`filter` argument; provider support and operator syntax can differ. Use
a portable, tested subset for queries that must behave consistently
across dense and lexical paths.

Metadata filters are query constraints, not identity or authorization
middleware. Derive tenant and classification filters from authenticated
server-side context. Never let the model or user choose, omit, or
broaden the enforcement filter, and deny the query if the backend cannot
enforce it. For high-assurance isolation, separate indexes or database
policies may be preferable to metadata-only tenancy.

## Asynchronous APIs

Use `aingest_corpus` and `AsyncRetrievalService` in async applications:

``` python
from andromeda.retrievers import AsyncRetrievalService, aingest_corpus

async def ingest_and_query():
    await aingest_corpus(
        registry=registry,
        corpus_name="knowledge",
        raw_docs=raw_documents,
        processor=processor,
    )

    async_service = AsyncRetrievalService(registry)
    return await async_service.retrieve(
        corpus="knowledge",
        query="How is middleware configured?",
        mode="hybrid",
        k=5,
    )
```

PGVector and Postgres state have dedicated async adapters. Other
synchronous backends and extractors are generally run through worker
threads. This keeps the event loop responsive but does not make those
operations natively cancellable or transactional. Configure backend
timeouts and bound `kg_parallelism`.

## Using retrieval from an Agent

Retrievers are not registered as Agent tools automatically. Wrap the
service in a narrow tool whose authorization filter comes from trusted
application context:

``` python
from andromeda.tools import tool


def make_retrieval_tool(service: RetrievalService, tenant_id: str):
    @tool
    def retrieve_internal_docs(query: str) -> list[dict]:
        """Search authorized internal documentation for relevant passages."""
        chunks = service.retrieve(
            corpus="knowledge",
            query=query,
            mode="hybrid+rerank",
            k=5,
            metadata_filter={"tenant_id": tenant_id},
        )
        return [
            {
                "doc_id": chunk.doc_id,
                "text": chunk.text,
                "metadata": chunk.metadata,
            }
            for chunk in chunks
        ]

    return retrieve_internal_docs
```

Create the tool in a request/tenant-scoped composition layer or use
another trusted context-injection mechanism. Do not capture one tenant
in a global tool and then reuse it for another tenant. Limit returned
metadata and text to what the Agent needs.

## Diagnostics and evaluation

`retrieve_with_debug` (and its async counterpart) returns
`(results, debug)`. For GraphRAG, debug data includes seed entities,
candidate sets, expansion samples, paths, and graph neighborhoods. This
is useful for offline evaluation but can contain full chunk text and
sensitive relationship metadata; redact it before logging.

A production retrieval evaluation should measure at least:

- recall at candidate depth before reranking;
- precision or answer-support rate at final `k`;
- tenant/classification filter escape tests;
- unchanged, updated, deleted, and failed re-ingestion cases;
- restart and multi-replica consistency;
- p50/p95/p99 latency and embedding/reranker cost;
- empty corpus, empty result, provider timeout, and partial-write
  behavior;
- quality by document type, language, and access class.

Do not tune only on examples used to develop chunking or entity
extraction. Preserve a held-out set, record corpus/config/model versions
with each evaluation, and require measured improvement before adopting a
more complex mode.
