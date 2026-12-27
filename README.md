# Industrial Document Intelligence Platform

[![CI](https://github.com/niteshshah53/industrial-rag-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/niteshshah53/industrial-rag-platform/actions/workflows/ci.yml)

Ask questions about technical manuals and get short answers with the page they come from. All models run locally, so no document leaves your own server.

![Two questions about a hydraulic manual, answered with page references](docs/images/chat.jpg)

**What it does:** you upload PDF, Word or text files. The system splits them into passages, indexes them by meaning and by keyword, and answers questions with a local language model that is told to use only those passages. If nothing fits, it says so instead of guessing.

**Built with:** Python, FastAPI, LangGraph, Qdrant, Ollama (Llama 3.2 3B, nomic-embed-text), React, TypeScript, Docker, GitHub Actions

## At a glance

| Area | What is in this repository |
|---|---|
| Retrieval (RAG) | Hybrid search (BM25 and embeddings), collections of documents, follow-up questions, source pages |
| Evaluation | Two benchmarks with committed results: [search](evaluation/results/retrieval.json) and [answers](evaluation/results/answers.json) |
| Backend | Typed FastAPI service with token streaming, background processing and clear error responses |
| Operations | API key, rate limits, non-root read-only container, health checks, Prometheus metrics, JSON logs |
| Quality | 325 automated tests, 96% line coverage of the backend, linting and image builds in CI |
| Interface | React app with streaming chat, uploads, collections, dark mode |

## Results

### Does the search find the right page?

Industrial archives contain near-identical manuals for sibling products, so this benchmark indexes three of them. A result counts only if it is the right page **of the right manual**.

| Questions | Search | Right page is first | Right page in top 3 | Right page in top 5 |
|---|---|---|---|---|
| 117 single questions | Embeddings only | 91.5% | 94.9% | 97.4% |
| 117 single questions | **Hybrid** | **96.6%** | **99.1%** | **100%** |
| 42 follow-up questions | Hybrid, without the conversation | 21.4% | 71.4% | 81.0% |
| 42 follow-up questions | **Hybrid, with the conversation** | 21.4% | **95.2%** | **100%** |

### Are the answers correct?

Asked on the running system with the 3B model. An answer is correct if it contains the required facts, for example "45 Nm".

| Check | Result |
|---|---|
| Single questions answered correctly | 19 of 20 |
| Follow-up questions answered correctly | 12 of 14 |
| Off-topic questions declined | 3 of 3 |
| Median time for a complete answer | 0.33 s on a laptop GPU (RTX 4070) |

**How to read these numbers:** the manuals are synthetic and short, and the test set is small. The results show that the parts work and which design is better. They do not predict accuracy on your documents.

## What I learned from measuring

1. **Naming the document in every chunk mattered most.** Sections of sibling manuals look the same once they are cut out of their document. Adding the title, taken from the file name, before indexing raised the share of right pages in first place from 32.5% to 96.6%. This only helps if file names identify the product.
2. **Rewriting follow-up questions with the language model made things worse.** It is the usual advice, but the 3B model changed questions that were already complete. In a test with 34 questions, correct answers fell from 32 to 25–27. Searching twice, with and without the previous question, needs no extra model call and handles changes of topic as well.
3. **Good search is not yet a good answer.** For "How often should it be replaced?" the right page was found, but the model quoted the interval of another part. The answer benchmark therefore tests follow-ups too. That question still fails and is listed in the results.

## Architecture

```mermaid
flowchart LR
    browser[Browser] --> nginx[nginx<br/>React app, rate limits, API key]
    nginx --> api[FastAPI]
    api --> ingest[Ingestion<br/>extract, chunk, embed]
    api --> rag[LangGraph<br/>retrieve, assemble, generate, cite]
    ingest --> qdrant[(Qdrant)]
    rag --> qdrant
    api --> sqlite[(SQLite)]
    ingest --> ollama[Ollama<br/>local models]
    rag --> ollama
```

More detail: [docs/architecture.md](docs/architecture.md)

## Try it

You need Docker with about 6 GB of free memory. The first start downloads about 2.3 GB of models.

```bash
git clone https://github.com/niteshshah53/industrial-rag-platform.git
cd industrial-rag-platform
cp .env.example .env
docker compose up -d --build
docker compose exec app python scripts/seed_demo_data.py   # loads the demo manual
```

Open <http://localhost:3000>, select the manual and ask *"What pressure is the relief valve set to?"* The API documentation is at <http://localhost:8000/docs>.

With an NVIDIA GPU, start it with `docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build`. On a CPU, expect around 10 seconds per answer instead of less than one.

<details>
<summary>Use the API directly</summary>

```bash
curl -F "file=@manual.pdf" http://localhost:8000/v1/documents/upload

curl http://localhost:8000/v1/chat/query \
  -H "Content-Type: application/json" \
  -d '{"question": "What is the torque for the filter housing bolts?"}'
```

| Endpoint | Purpose |
|---|---|
| `POST /v1/documents/upload` | Upload a file. Returns 202 and processes it in the background |
| `GET /v1/documents`, `GET` or `DELETE /v1/documents/{id}` | List, inspect, delete |
| `POST /v1/chat/query` | Complete answer as JSON |
| `POST /v1/chat/stream` | Answer as server-sent events, token by token |
| `/v1/collections` | Group documents and search only within the group |
| `GET /v1/health/live`, `/v1/health/ready` | Health checks |
| `GET /v1/metrics`, `GET /metrics` | JSON summary, Prometheus metrics |

</details>

## Deployment

[`docker-compose.prod.yml`](docker-compose.prod.yml) is a separate setup for a single server:

```bash
# Set API_KEY in .env first (at least 16 characters; without it the stack does not start).
docker compose -f docker-compose.prod.yml up -d --build
```

- Only nginx is reachable from outside. The API, the database and the models stay on the internal network.
- The app runs as a non-root user with a read-only file system and no Linux capabilities.
- Uploads are limited in size while they are read. Chat requests are limited to 20 per minute and visitor.
- nginx adds the API key, so it never reaches the browser. This also means that everyone who can open the site can use it. Put TLS and a login (VPN or SSO proxy) in front.

## Tests and benchmarks

```bash
uv sync --all-extras
uv run pytest                                # unit and component tests, no Docker needed
RAG_BASE_URL=http://localhost:8000 uv run pytest tests/live   # against the running stack

docker compose exec app python -m evaluation.retrieval_eval   # search benchmark
docker compose exec app python -m evaluation.run_ragas        # answer benchmark
```

Component tests run the real application with an in-memory Qdrant and replace only the models. This keeps them fast and repeatable in CI. [`tests/live`](tests/live) covers the real models.

`run_ragas --ragas` adds [RAGAS](https://docs.ragas.io) scores (faithfulness, answer relevancy, context recall) from a local judge model. No RAGAS scores are reported here, because they need a stronger judge than the 3B model.

## Known limits

- **One server, one process.** Documents are processed inside the API process and the registry is SQLite. More load needs a job queue and PostgreSQL.
- **No user accounts.** One API key protects everything, and all users see the same documents.
- **No OCR.** Scanned PDFs without a text layer are rejected with a clear message.
- **A small model makes mistakes.** Check the cited page before relying on a value. `LLM_MODEL` selects a larger model.
- **Prompt injection is reduced, not solved.** The model is told to treat documents as reference material. Upload only files you trust.

## Repository

```
app/          FastAPI service: api, agents (LangGraph), rag, services, db, core
frontend/     React and TypeScript interface, nginx configuration
evaluation/   Benchmarks, question sets, committed results
tests/        unit, component (fake models), live (real models)
docs/         Architecture
```

---

Built by [Nitesh Kumar Shah](https://github.com/niteshshah53)
