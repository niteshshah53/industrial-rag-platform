# Architecture

## Answering a question

The query pipeline is a [LangGraph](https://langchain-ai.github.io/langgraph/) graph with four nodes. It is compiled once at startup.

```mermaid
flowchart LR
    start([question]) --> retrieve
    retrieve -- chunks found --> assemble
    retrieve -- nothing found --> none([No relevant documents found.])
    assemble --> generate
    generate -- answer --> cite
    generate -- model unavailable --> error([HTTP 503])
    cite --> done([answer with sources])
```

| Node | What it does |
|---|---|
| [`retrieve`](../app/agents/nodes/retrieve.py) | Embeds the question and searches Qdrant. In a conversation it also searches with the previous question added. |
| [`assemble`](../app/agents/nodes/assemble.py) | Fills a budget of 8,192 characters with the best chunks, each with its file name and page. |
| [`generate`](../app/agents/nodes/generate.py) | Sends rules, recent history, context and question to the language model. |
| [`cite`](../app/agents/nodes/cite.py) | Returns the pages that were given to the model. A declined answer has no sources. |

`POST /v1/chat/query` runs the graph and returns one response. `POST /v1/chat/stream` runs the same retrieval, assembly, prompt and citation code, but calls the model with Ollama's async client so that each token is sent as it arrives. A [component test](../tests/component/test_rag_flow.py) checks that both give the same answer from the same prompt.

## Adding a document

```mermaid
flowchart LR
    upload([upload]) --> check[check size, type, duplicate] --> accepted([202 Accepted])
    check --> extract --> chunk --> embed --> store[(Qdrant)] --> ready([READY])
    extract & chunk & embed & store -. error .-> failed([FAILED, vectors removed])
```

- The type is checked by content, not only by file extension. Duplicates are found by SHA-256.
- PDF pages keep their real page number. Word and text files have none, so they are split into virtual pages of about 3,000 characters.
- Chunks have 1,024 characters with an overlap of 128. Their IDs are derived from the document and the position, so storing a chunk twice overwrites it.
- At most two documents are processed at a time (`INGESTION_CONCURRENCY`).
- Documents that were being processed when the server stopped are marked `FAILED` at the next start, with a message that asks for a new upload.

## Search

| Step | Detail |
|---|---|
| Dense vectors | `nomic-embed-text`, 768 dimensions, cosine similarity of at least 0.5 |
| Keyword vectors | BM25, with inverse document frequency calculated by Qdrant |
| Fusion | Reciprocal rank fusion of both result lists |
| Document title | Added to each chunk before embedding, for both kinds of vectors |
| Follow-ups | Results for the question alone and for "previous question + question" are interleaved |

Rank-fusion scores only have a meaning within one result list, so the interface shows a percentage only for cosine similarity.

## Storage

| Store | Content |
|---|---|
| Qdrant | Chunk text, page metadata, dense and sparse vectors |
| SQLite (WAL mode) | Documents with status, and collections |
| Browser local storage | Conversations and settings |

## Observability

- `GET /v1/health/live`: the process runs.
- `GET /v1/health/ready`: Qdrant and Ollama respond, and both models are installed.
- `GET /v1/metrics`: a short JSON summary with document counts and latencies.
- `GET /metrics`: Prometheus format, with queries by outcome, query latency, time to first token and ingestion time.
- Logs are JSON in production. Every request has an ID that is returned in `X-Request-ID` and appears in its log lines.
