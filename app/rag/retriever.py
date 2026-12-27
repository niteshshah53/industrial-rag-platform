"""
Semantic retrieval from the Qdrant vector store.

Supports two search modes:
  - "dense":  cosine vector similarity only (original behavior)
  - "hybrid": BM25 sparse + dense, fused via Qdrant RRF (default)

When search_mode="hybrid" and a SparseEmbedder is available, the question is
embedded with both OllamaEmbedder (dense) and SparseEmbedder (BM25). Qdrant
fuses both result sets using Reciprocal Rank Fusion, improving recall for
queries containing exact keywords (part numbers, error codes, model names).

Falls back to dense-only search when SparseEmbedder is not provided or when
the caller explicitly sets search_mode="dense".
"""

from itertools import zip_longest
from typing import TYPE_CHECKING

from app.core.logging import get_logger
from app.core.models import RetrievedChunk
from app.core.prompts import previous_question
from app.db.qdrant_repository import QdrantRepository
from app.rag.embedder import OllamaEmbedder

if TYPE_CHECKING:
    from app.rag.sparse_embedder import SparseEmbedder

logger = get_logger(__name__)


class Retriever:
    """
    Embeds a question and retrieves the most relevant chunks from Qdrant.

    Args:
        embedder: OllamaEmbedder instance for dense question embedding.
        qdrant_repo: QdrantRepository instance for vector search.
        sparse_embedder: Optional SparseEmbedder for BM25 hybrid search.
    """

    def __init__(
        self,
        embedder: OllamaEmbedder,
        qdrant_repo: QdrantRepository,
        sparse_embedder: "SparseEmbedder | None" = None,
    ) -> None:
        self._embedder = embedder
        self._qdrant_repo = qdrant_repo
        self._sparse_embedder = sparse_embedder

    def retrieve(
        self,
        question: str,
        top_k: int,
        score_threshold: float,
        document_id_filter: str | list[str] | None = None,
        search_mode: str = "hybrid",
        history: list[dict[str, str]] | None = None,
    ) -> list[RetrievedChunk]:
        """
        Embed the question and return the best chunks above the score threshold.

        A follow-up such as "How often should it be replaced?" does not name its
        subject. When there is history, a second search adds the previous question,
        and the results of both are interleaved. Neither search alone is enough:
        the first misses follow-ups, the second misses changes of topic. See
        evaluation/retrieval_eval.py for the measurements.

        Args:
            question: Natural-language question to embed and search.
            top_k: Maximum number of chunks to return.
            score_threshold: Minimum cosine similarity [0, 1].
            document_id_filter: Restrict the search to one document or a list.
            search_mode: "hybrid" (BM25 + dense RRF) or "dense" (cosine only).
            history: Earlier messages of the conversation, oldest first.

        Returns:
            Chunks, best first. Empty when none meets the threshold.

        Raises:
            ServiceUnavailableError: If Ollama or Qdrant are unreachable.
        """
        use_hybrid = search_mode == "hybrid" and self._sparse_embedder is not None

        def search(text: str) -> list[RetrievedChunk]:
            dense_vector = self._embedder.embed_query(text)
            if use_hybrid:
                return self._qdrant_repo.hybrid_search(
                    dense_vector=dense_vector,
                    sparse_vector=self._sparse_embedder.embed_query(text),  # type: ignore[union-attr]
                    top_k=top_k,
                    score_threshold=score_threshold,
                    document_id_filter=document_id_filter,
                )
            return self._qdrant_repo.search(
                vector=dense_vector,
                top_k=top_k,
                score_threshold=score_threshold,
                document_id_filter=document_id_filter,
            )

        chunks = search(question)
        previous = previous_question(history)
        if previous:
            chunks = _interleave(chunks, search(f"{previous} {question}"))[:top_k]

        logger.debug(
            "Retrieval complete",
            extra={
                "search_mode": "hybrid" if use_hybrid else "dense",
                "question_length": len(question),
                "used_previous_question": bool(previous),
                "top_k": top_k,
                "score_threshold": score_threshold,
                "retrieved_count": len(chunks),
                "top_score": chunks[0].score if chunks else None,
            },
        )

        return chunks


def _interleave(first: list[RetrievedChunk], second: list[RetrievedChunk]) -> list[RetrievedChunk]:
    """Alternate between two ranked lists, keeping each chunk once."""
    merged: dict[str, RetrievedChunk] = {}
    for pair in zip_longest(first, second):
        for chunk in pair:
            if chunk is not None:
                merged.setdefault(chunk.chunk_id, chunk)
    return list(merged.values())
