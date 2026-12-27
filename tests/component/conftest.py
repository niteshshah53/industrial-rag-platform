"""
Fixtures for component tests.

These run the real application — routing, authentication, SQLite, ingestion,
LangGraph, and an in-memory Qdrant — and replace only the models:
  - embeddings become a bag-of-words hash, so texts sharing words are similar
  - the language model returns a scripted answer and records its prompt

That makes them fast and repeatable enough for CI, with no Docker or GPU.
"""

import re
import zlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from qdrant_client.models import SparseVector

from app.core.config import Settings, get_settings
from app.main import app
from app.services.container import build_services

_DIMENSIONS = 512


def _tokens(text: str) -> list[int]:
    return [zlib.crc32(w.encode()) % _DIMENSIONS for w in re.findall(r"[a-z0-9]{3,}", text.lower())]


class FakeEmbedder:
    """Dense embeddings: one dimension per hashed word."""

    def embed_query(self, text: str) -> list[float]:
        vector = [0.0] * _DIMENSIONS
        for token in _tokens(text):
            vector[token] += 1.0
        return vector

    def embed(self, chunks):
        return [(chunk, self.embed_query(chunk.text)) for chunk in chunks]


class FakeSparseEmbedder:
    """Sparse embeddings over the same hashed words."""

    def embed_query(self, text: str) -> SparseVector:
        indices = sorted(set(_tokens(text)))
        return SparseVector(indices=indices, values=[1.0] * len(indices))

    def embed_chunks(self, chunks) -> list[SparseVector]:
        return [self.embed_query(chunk.text) for chunk in chunks]


@dataclass
class FakeLLM:
    """Stands in for both the blocking and the async Ollama client."""

    tokens: list[str] = field(default_factory=lambda: ["The limit ", "is 85 degrees."])
    error: Exception | None = None
    fail_after: int = 0
    calls: list[dict] = field(default_factory=list)

    def blocking_chat(self, **kwargs) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(message=SimpleNamespace(content="".join(self.tokens)))

    async def async_chat(self, **kwargs) -> AsyncIterator[SimpleNamespace]:
        self.calls.append(kwargs)

        async def parts() -> AsyncIterator[SimpleNamespace]:
            for i, token in enumerate(self.tokens):
                if self.error and i >= self.fail_after:
                    raise self.error
                yield SimpleNamespace(message=SimpleNamespace(content=token))

        return parts()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        log_level="WARNING",
        upload_dir=str(tmp_path),
        embedding_dimensions=_DIMENSIONS,
        max_upload_size_mb=1,
        relevance_score_threshold=0.2,
    )


@pytest.fixture
def make_client(settings: Settings, llm: FakeLLM) -> Iterator:
    """Return a function that starts the app, optionally with changed settings."""
    clients: list[TestClient] = []

    def start(**overrides) -> TestClient:
        active = settings.model_copy(update=overrides)
        app.dependency_overrides[get_settings] = lambda: active
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        app.state.services = build_services(
            active,
            app.state.doc_repo,
            qdrant_client=QdrantClient(":memory:"),
            embedder=FakeEmbedder(),
            sparse_embedder=FakeSparseEmbedder(),
            llm_client=SimpleNamespace(chat=llm.blocking_chat),
            async_llm_client=SimpleNamespace(chat=llm.async_chat),
        )
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)
    app.dependency_overrides.clear()


@pytest.fixture
def api(make_client) -> TestClient:
    return make_client()
