"""Unit tests for SparseEmbedder. The BM25 model is replaced, so nothing is downloaded."""

from types import SimpleNamespace

import numpy as np

from app.core.models import DocumentChunk
from app.rag.sparse_embedder import SparseEmbedder


class FakeBM25:
    def embed(self, texts, batch_size):
        self.embedded = texts
        return (self._vector(0.5) for _ in texts)

    def query_embed(self, text):
        yield self._vector(1.0)

    @staticmethod
    def _vector(weight: float) -> SimpleNamespace:
        return SimpleNamespace(indices=np.array([3, 9]), values=np.array([weight, weight]))


def make_embedder() -> tuple[SparseEmbedder, FakeBM25]:
    embedder, model = SparseEmbedder(), FakeBM25()
    embedder.__dict__["_model"] = model  # fills the cached property
    return embedder, model


def test_chunks_are_embedded_with_their_document_title():
    embedder, model = make_embedder()
    chunk = DocumentChunk(
        chunk_id="c-0",
        document_id="d",
        filename="HY-850_manual.pdf",
        page_number=1,
        chunk_index=0,
        text="Bolts 45 Nm",
        char_count=11,
    )
    vectors = embedder.embed_chunks([chunk])
    assert model.embedded == ["HY-850 manual\nBolts 45 Nm"]
    assert vectors[0].indices == [3, 9]


def test_questions_use_query_weights():
    embedder, _ = make_embedder()
    assert embedder.embed_query("torque").values == [1.0, 1.0]
