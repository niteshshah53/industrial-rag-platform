"""
Text embedding via the Ollama Python client.

Responsibilities:
  - Embed a list of DocumentChunk objects in configurable batches
  - Return (chunk, vector) pairs ready for Qdrant upsert
  - Raise ServiceUnavailableError if Ollama is unreachable

Design decisions:
  - Batched requests: each batch is one HTTP call to Ollama's /api/embed, so a
    large document needs far fewer round trips than one call per chunk.
  - Synchronous Ollama client: the ollama library is sync-only. Callers
    must invoke this in run_in_executor (which IngestionService does).
  - Failed requests are retried briefly. Ollama restarts its model process
    after a crash, and without a retry one such hiccup would fail a whole
    document. A missing model is not retried, because waiting will not help.

Usage:
    embedder = OllamaEmbedder(base_url="http://localhost:11434",
                              model="nomic-embed-text",
                              batch_size=32)
    pairs = embedder.embed(chunks)
    # pairs: list of (DocumentChunk, list[float])
"""

import time

import httpx
import ollama

from app.core.exceptions import ServiceUnavailableError
from app.core.logging import get_logger
from app.core.models import DocumentChunk

logger = get_logger(__name__)

_RETRY_DELAYS_SECONDS = (1.0, 3.0)


class OllamaEmbedder:
    """
    Embeds DocumentChunk objects using a locally running Ollama model.

    Args:
        base_url: Base URL of the Ollama HTTP server.
        model: Name of the embedding model (e.g. "nomic-embed-text").
        batch_size: Number of chunks sent to Ollama per request.
        timeout: Seconds to wait for one request.
    """

    def __init__(
        self, base_url: str, model: str, batch_size: int = 32, timeout: float = 120.0
    ) -> None:
        self._model = model
        self._batch_size = batch_size
        # The ollama library uses the OLLAMA_HOST env var or accepts a host kwarg.
        self._client = ollama.Client(host=base_url, timeout=timeout)

    def embed(self, chunks: list[DocumentChunk]) -> list[tuple[DocumentChunk, list[float]]]:
        """
        Embed a list of chunks, returning (chunk, vector) pairs.

        Args:
            chunks: DocumentChunk objects to embed.

        Returns:
            List of (DocumentChunk, embedding_vector) pairs in input order.

        Raises:
            ServiceUnavailableError: If Ollama cannot be reached.
        """
        if not chunks:
            return []

        results: list[tuple[DocumentChunk, list[float]]] = []
        total = len(chunks)

        for batch_start in range(0, total, self._batch_size):
            batch = chunks[batch_start : batch_start + self._batch_size]
            batch_end = min(batch_start + self._batch_size, total)

            logger.debug(
                "Embedding batch",
                extra={
                    "model": self._model,
                    "batch_start": batch_start,
                    "batch_end": batch_end,
                    "total": total,
                },
            )

            vectors = self._embed_texts([chunk.embedding_text for chunk in batch])
            results.extend(zip(batch, vectors, strict=True))

        logger.debug(
            "Embedding complete",
            extra={"model": self._model, "chunk_count": total},
        )

        return results

    def embed_query(self, text: str) -> list[float]:
        """
        Embed a single query string (e.g. a user question).

        Args:
            text: The question or search string to embed.

        Returns:
            Embedding vector as a list of floats.

        Raises:
            ServiceUnavailableError: If the Ollama server is unreachable.
        """
        return self._embed_texts([text])[0]

    def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        """
        Embed several texts in one request.

        Raises:
            ServiceUnavailableError: If the Ollama server is unreachable, times
                out, or has not finished downloading the model.
        """
        for delay in (*_RETRY_DELAYS_SECONDS, None):
            try:
                response = self._client.embed(model=self._model, input=texts)
                return [list(vector) for vector in response["embeddings"]]
            except (ConnectionError, httpx.TransportError, ollama.ResponseError) as exc:
                model_missing = getattr(exc, "status_code", None) == 404
                logger.warning(
                    "Embedding request failed",
                    extra={
                        "error": str(exc)[:300],
                        "will_retry": bool(delay and not model_missing),
                    },
                )
                if delay is None or model_missing:
                    raise ServiceUnavailableError("ollama") from exc
                time.sleep(delay)
        raise AssertionError("unreachable")
