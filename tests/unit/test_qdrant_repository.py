"""Unit tests for QdrantRepository with an in-memory Qdrant."""

import logging

import grpc
import pytest
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException
from qdrant_client.models import Distance, SparseVector, VectorParams

from app.core.exceptions import CollectionDimensionMismatchError, ServiceUnavailableError
from app.core.models import DocumentChunk
from app.db.qdrant_repository import QdrantRepository

VECTOR = [1.0, 0.0, 0.0]
SPARSE = SparseVector(indices=[7], values=[1.0])


@pytest.fixture
def client() -> QdrantClient:
    return QdrantClient(":memory:")


@pytest.fixture
def repo(client) -> QdrantRepository:
    return QdrantRepository(client, "documents", vector_size=3)


def make_chunk() -> DocumentChunk:
    return DocumentChunk(
        chunk_id="00000000-0000-0000-0000-000000000001",
        document_id="doc-1",
        filename="manual.pdf",
        page_number=1,
        chunk_index=0,
        text="Bolts 45 Nm",
        char_count=11,
    )


def test_ensure_collection_can_run_twice(repo, client):
    repo.ensure_collection_exists()
    repo.ensure_collection_exists()
    assert [c.name for c in client.get_collections().collections] == ["documents"]


def test_collection_for_another_embedding_model_is_rejected(repo, client):
    repo.ensure_collection_exists()
    with pytest.raises(CollectionDimensionMismatchError):
        QdrantRepository(client, "documents", vector_size=768).ensure_collection_exists()


def test_old_collection_without_keyword_vectors_uses_dense_search(repo, client, caplog):
    client.create_collection("documents", VectorParams(size=3, distance=Distance.COSINE))
    with caplog.at_level(logging.WARNING):
        repo.ensure_collection_exists()
    assert "Sparse vector field missing" in caplog.text

    repo.upsert_chunks([make_chunk()], [VECTOR])
    found = repo.hybrid_search(VECTOR, SPARSE, top_k=3, score_threshold=0.5)
    assert [c.score_type for c in found] == ["cosine"]


class Unavailable(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE


class BadRequest(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.INVALID_ARGUMENT


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (ResponseHandlingException(OSError("refused")), ServiceUnavailableError),
        (Unavailable(), ServiceUnavailableError),
        (BadRequest(), BadRequest),  # a bug on our side must not look like an outage
    ],
)
@pytest.mark.parametrize("mode", ["dense", "hybrid"])
def test_only_connection_errors_become_unavailable(
    repo, client, monkeypatch, raised, expected, mode
):
    repo.ensure_collection_exists()

    def fail(*args, **kwargs):
        raise raised

    monkeypatch.setattr(client, "query_points", fail)
    with pytest.raises(expected):
        if mode == "dense":
            repo.search(VECTOR, top_k=3, score_threshold=0.5)
        else:
            repo.hybrid_search(VECTOR, SPARSE, top_k=3, score_threshold=0.5)
