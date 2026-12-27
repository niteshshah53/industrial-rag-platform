"""
RAG query pipeline orchestrator.

Two execution paths share retrieval, context assembly, prompts and citations:

  query()        — runs the compiled LangGraph graph and returns the complete
                   QueryResponse. Used by POST /v1/chat/query.

  stream_query() — async generator of SSE events. Used by POST /v1/chat/stream.
                   Retrieval runs in a worker thread; generation uses Ollama's
                   async client so each token is forwarded as it arrives.

SSE event format (one JSON object per data: line, double-newline terminated):
  {"type": "token",  "content": "..."}
  {"type": "done",   "answer": "...", "citations": [...], "retrieval_count": N,
                     "context_chunks_used": N, "latency_ms": N, "request_id": "..."}
  {"type": "error",  "message": "..."}
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

from app.agents.nodes.cite import _build_citations
from app.agents.nodes.generate import LLM_ERRORS
from app.core.exceptions import CollectionNotFoundError, ServiceUnavailableError
from app.core.logging import get_logger
from app.core.metrics import TIME_TO_FIRST_TOKEN, QueryOutcome, query_stats
from app.core.models import QueryRequest, QueryResponse, RetrievedChunk
from app.core.prompts import NO_DOCUMENTS_ANSWER, build_chat_messages, is_declined
from app.rag.assembler import assemble_context

if TYPE_CHECKING:
    import ollama
    from langgraph.graph.state import CompiledStateGraph

    from app.agents.state import RAGState
    from app.core.config import Settings
    from app.db.document_repository import DocumentRepository
    from app.rag.retriever import Retriever

logger = get_logger(__name__)

# None = every document, a string = one document, a list = a collection.
Scope = str | list[str] | None


def _sse(payload: dict[str, Any]) -> str:
    """Format a dict as a single SSE data line."""
    return f"data: {json.dumps(payload)}\n\n"


class QueryService:
    """
    Answers questions from the indexed documents.

    Args:
        settings:         Application settings (defaults, model, prompt limits).
        graph:            Compiled LangGraph StateGraph (built once at startup).
        retriever:        Retriever used by the streaming path.
        async_llm_client: Async Ollama client used by the streaming path.
        doc_repo:         Registry used to resolve collections to documents.
    """

    def __init__(
        self,
        settings: "Settings",
        graph: "CompiledStateGraph",
        retriever: "Retriever",
        async_llm_client: "ollama.AsyncClient",
        doc_repo: "DocumentRepository",
    ) -> None:
        self._settings = settings
        self._graph = graph
        self._retriever = retriever
        self._llm = async_llm_client
        self._doc_repo = doc_repo

    def resolve_scope(self, request: QueryRequest) -> Scope:
        """
        Work out which documents a request may search.

        Raises:
            CollectionNotFoundError: The requested collection does not exist.
        """
        if request.collection_id is None:
            return request.document_id
        collection = self._doc_repo.get_collection(request.collection_id)
        if collection is None:
            raise CollectionNotFoundError(request.collection_id)
        return collection.document_ids

    # ── Blocking path ─────────────────────────────────────────────────────────

    async def query(self, request: QueryRequest, request_id: str | None = None) -> QueryResponse:
        """
        Run the RAG graph and return a grounded answer.

        The synchronous graph runs in a worker thread so it does not block
        other requests.

        Raises:
            CollectionNotFoundError: The requested collection does not exist.
            ServiceUnavailableError: Ollama or Qdrant is unavailable.
        """
        request_id = request_id or str(uuid.uuid4())
        scope = self.resolve_scope(request)
        started = time.monotonic()
        outcome: QueryOutcome = "error"
        try:
            response = await asyncio.to_thread(
                self._query_sync, request, scope, request_id, started
            )
            outcome = _outcome(response.answer)
            return response
        finally:
            self._record("query", outcome, started, request_id)

    def _query_sync(
        self, request: QueryRequest, scope: Scope, request_id: str, started: float
    ) -> QueryResponse:
        """Run the graph and convert its final state to a QueryResponse."""
        initial_state: RAGState = {
            "question": request.question,
            "top_k": self._top_k(request),
            "score_threshold": self._threshold(request),
            "document_id": scope if isinstance(scope, str) else None,
            "document_ids": scope if isinstance(scope, list) else None,
            "request_id": request_id,
            "start_time": started,
            "search_mode": request.search_mode,
            "conversation_history": [t.model_dump() for t in request.conversation_history],
        }
        state: RAGState = self._graph.invoke(initial_state)

        if state.get("error"):
            raise ServiceUnavailableError("ollama")

        retrieved = state.get("retrieved_chunks", [])
        included = state.get("included_chunks", [])
        return QueryResponse(
            answer=state.get("answer", "") if retrieved else NO_DOCUMENTS_ANSWER,
            citations=state.get("citations", []),
            retrieval_count=len(retrieved),
            context_chunks_used=len(included),
            latency_ms=(time.monotonic() - started) * 1000,
            request_id=request_id,
            contexts=[chunk.text for chunk in included] if request.include_contexts else None,
        )

    # ── Streaming path ────────────────────────────────────────────────────────

    async def stream_query(
        self, request: QueryRequest, scope: Scope, request_id: str | None = None
    ) -> AsyncGenerator[str, None]:
        """
        Stream the answer as SSE events.

        `scope` comes from resolve_scope(). The router calls that first, because
        once streaming has started the HTTP status can no longer become a 404.
        """
        request_id = request_id or str(uuid.uuid4())
        started = time.monotonic()
        # If the client disconnects, the generator is closed at a yield and none
        # of the assignments below run, so "cancelled" is the right default.
        outcome: QueryOutcome = "cancelled"

        try:
            try:
                retrieved, included, context = await asyncio.to_thread(
                    self._retrieve_and_assemble, request, scope
                )
            except Exception as exc:
                logger.error("Retrieval failed", extra={"request_id": request_id}, exc_info=exc)
                outcome = "error"
                yield _sse({"type": "error", "message": "Search failed. Please try again."})
                return

            answer = ""
            if retrieved:
                messages = build_chat_messages(
                    question=request.question,
                    context=context,
                    history=[t.model_dump() for t in request.conversation_history],
                    max_history_messages=self._settings.max_history_messages,
                )
                try:
                    stream = await self._llm.chat(
                        model=self._settings.llm_model,
                        messages=messages,
                        options=self._settings.llm_options,
                        stream=True,
                    )
                    async for part in stream:
                        token = part.message.content
                        if not token:
                            continue
                        if not answer:
                            TIME_TO_FIRST_TOKEN.observe(time.monotonic() - started)
                        answer += token
                        yield _sse({"type": "token", "content": token})
                except LLM_ERRORS as exc:
                    logger.warning(
                        "Language model unavailable",
                        extra={"request_id": request_id, "error": str(exc)},
                    )
                    outcome = "error"
                    yield _sse(
                        {
                            "type": "error",
                            "message": "The language model is unavailable. Please try again later.",
                        }
                    )
                    return

            answer = answer.strip() if retrieved else NO_DOCUMENTS_ANSWER
            outcome = _outcome(answer)
            citations = [] if is_declined(answer) else _build_citations(included)
            yield _sse(
                {
                    "type": "done",
                    "answer": answer,
                    "citations": [c.model_dump() for c in citations],
                    "retrieval_count": len(retrieved),
                    "context_chunks_used": len(included),
                    "latency_ms": round((time.monotonic() - started) * 1000, 1),
                    "request_id": request_id,
                }
            )
        finally:
            self._record("stream", outcome, started, request_id)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _retrieve_and_assemble(
        self, request: QueryRequest, scope: Scope
    ) -> tuple[list[RetrievedChunk], list[RetrievedChunk], str]:
        """Return (retrieved_chunks, included_chunks, context_string)."""
        retrieved = self._retriever.retrieve(
            question=request.question,
            top_k=self._top_k(request),
            score_threshold=self._threshold(request),
            document_id_filter=scope,
            search_mode=request.search_mode,
            history=[t.model_dump() for t in request.conversation_history],
        )
        context, included = assemble_context(
            chunks=retrieved, max_chars=self._settings.max_context_chars
        )
        return retrieved, included, context

    def _top_k(self, request: QueryRequest) -> int:
        return self._settings.default_top_k if request.top_k is None else request.top_k

    def _threshold(self, request: QueryRequest) -> float:
        if request.score_threshold is None:
            return self._settings.relevance_score_threshold
        return request.score_threshold

    @staticmethod
    def _record(endpoint: str, outcome: QueryOutcome, started: float, request_id: str) -> None:
        latency_ms = (time.monotonic() - started) * 1000
        query_stats.record(endpoint, outcome, latency_ms)
        logger.info(
            "Query finished",
            extra={
                "request_id": request_id,
                "endpoint": endpoint,
                "outcome": outcome,
                "latency_ms": round(latency_ms, 1),
            },
        )


def _outcome(answer: str) -> QueryOutcome:
    """Classify a completed answer for metrics."""
    if answer == NO_DOCUMENTS_ANSWER:
        return "no_context"
    return "declined" if is_declined(answer) else "answered"
