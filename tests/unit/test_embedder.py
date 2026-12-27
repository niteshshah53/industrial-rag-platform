"""
Unit tests for OllamaEmbedder.

All Ollama calls are mocked — no live Ollama instance required.
Tests verify batching logic, error mapping, and output shape.
"""

from unittest.mock import MagicMock, patch

import httpx
import ollama
import pytest

from app.core.exceptions import ServiceUnavailableError
from app.core.models import DocumentChunk
from app.rag.embedder import OllamaEmbedder


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr("app.rag.embedder.time.sleep", lambda _seconds: None)


# ── Fixtures ───────────────────────────────────────────────────────────────────


def _make_chunk(chunk_index: int = 0, text: str | None = None) -> DocumentChunk:
    text = "x" * (chunk_index + 1) if text is None else text
    return DocumentChunk(
        chunk_id=f"chunk-{chunk_index:04d}",
        document_id="doc-123",
        filename="manual.pdf",
        text=text,
        page_number=1,
        chunk_index=chunk_index,
        char_count=len(text),
    )


def _make_embedder(batch_size: int = 4) -> OllamaEmbedder:
    return OllamaEmbedder(
        base_url="http://localhost:11434",
        model="nomic-embed-text",
        batch_size=batch_size,
    )


def _embedder_with_fake_client(batch_size: int = 4) -> tuple[OllamaEmbedder, MagicMock]:
    """Embedder whose client returns a one-number vector: the length of each text."""
    client = MagicMock()
    client.embed.side_effect = lambda model, input: {"embeddings": [[len(t)] for t in input]}
    with patch("app.rag.embedder.ollama.Client", return_value=client):
        return _make_embedder(batch_size), client


# ── Tests ──────────────────────────────────────────────────────────────────────


class TestOllamaEmbedderEmptyInput:
    def test_empty_list_returns_empty(self):
        embedder = _make_embedder()
        result = embedder.embed([])
        assert result == []


class TestOllamaEmbedderNormalPath:
    def test_pairs_each_chunk_with_its_own_vector(self):
        chunks = [_make_chunk(i) for i in range(5)]
        embedder, _ = _embedder_with_fake_client(batch_size=2)

        pairs = embedder.embed(chunks)

        assert [chunk for chunk, _ in pairs] == chunks
        # The fake returns [length of text], so a mix-up would be visible.
        assert [vector for _, vector in pairs] == [[len(c.embedding_text)] for c in chunks]

    def test_document_title_is_embedded_with_the_text(self):
        embedder, client = _embedder_with_fake_client()
        chunk = _make_chunk(text="Replace the filter.").model_copy(
            update={"filename": "HY-850_service_manual.pdf"}
        )
        embedder.embed([chunk])
        assert client.embed.call_args.kwargs["input"] == [
            "HY-850 service manual\nReplace the filter."
        ]

    def test_embed_query_returns_one_vector(self):
        embedder, _ = _embedder_with_fake_client()
        assert embedder.embed_query("four") == [4]


class TestOllamaEmbedderBatching:
    def test_sends_one_request_per_batch(self):
        """7 chunks with batch_size=3 need 3 requests, not 7."""
        embedder, client = _embedder_with_fake_client(batch_size=3)

        pairs = embedder.embed([_make_chunk(i) for i in range(7)])

        assert len(pairs) == 7
        assert [len(call.kwargs["input"]) for call in client.embed.call_args_list] == [3, 3, 1]


class TestOllamaEmbedderErrorHandling:
    @pytest.mark.parametrize(
        "error",
        [
            ConnectionError("Connection refused"),
            httpx.ReadTimeout("timed out"),
            ollama.ResponseError("model 'nomic-embed-text' not found", 404),
        ],
    )
    def test_unavailable_model_raises_service_unavailable(self, error: Exception):
        embedder, client = _embedder_with_fake_client()
        client.embed.side_effect = error

        with pytest.raises(ServiceUnavailableError) as exc_info:
            embedder.embed([_make_chunk(0)])

        assert exc_info.value.service == "ollama"

    def test_recovers_from_a_temporary_failure(self):
        embedder, client = _embedder_with_fake_client()
        client.embed.side_effect = [
            ollama.ResponseError("EOF", 400),
            {"embeddings": [[0.5]]},
        ]
        assert embedder.embed_query("x") == [0.5]

    def test_missing_model_is_not_retried(self):
        embedder, client = _embedder_with_fake_client()
        client.embed.side_effect = ollama.ResponseError("not found", 404)
        with pytest.raises(ServiceUnavailableError):
            embedder.embed_query("x")
        assert client.embed.call_count == 1

    def test_unexpected_error_propagates(self):
        """Programming errors must not be disguised as an outage."""
        embedder, client = _embedder_with_fake_client()
        client.embed.side_effect = ValueError("bad input")

        with pytest.raises(ValueError, match="bad input"):
            embedder.embed([_make_chunk(0)])
