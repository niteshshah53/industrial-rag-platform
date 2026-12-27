"""
Service wiring.

Builds every long-lived object once at startup. Sharing them matters:
  - The ingestion concurrency limit only works if all requests use the same
    IngestionService, because the service owns the semaphore.
  - Qdrant and Ollama connections are reused instead of reopened per request.

Tests call build_services() with an in-memory Qdrant and fake models, so they
exercise the same wiring as production.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import ollama

from app.agents.rag_graph import build_rag_graph
from app.db.qdrant_client import get_qdrant_client
from app.db.qdrant_repository import QdrantRepository
from app.rag.embedder import OllamaEmbedder
from app.rag.retriever import Retriever
from app.rag.sparse_embedder import SparseEmbedder
from app.services.ingestion_service import IngestionService
from app.services.query_service import QueryService

if TYPE_CHECKING:
    from qdrant_client import QdrantClient

    from app.core.config import Settings
    from app.db.document_repository import DocumentRepository


@dataclass(frozen=True)
class Services:
    """The application's shared services."""

    ingestion: IngestionService
    query: QueryService
    qdrant_client: "QdrantClient"


def build_services(
    settings: "Settings",
    doc_repo: "DocumentRepository",
    qdrant_client: "QdrantClient | None" = None,
    embedder: OllamaEmbedder | None = None,
    sparse_embedder: SparseEmbedder | None = None,
    llm_client: ollama.Client | None = None,
    async_llm_client: ollama.AsyncClient | None = None,
) -> Services:
    """
    Connect to Qdrant and Ollama and wire the services together.

    Every client can be replaced for tests; by default it is built from settings.

    Raises:
        ServiceUnavailableError: Qdrant is not reachable.
        CollectionDimensionMismatchError: The collection has other dimensions.
    """
    timeout = settings.ollama_timeout_seconds
    qdrant_client = qdrant_client or get_qdrant_client(settings)
    embedder = embedder or OllamaEmbedder(
        base_url=settings.ollama_base_url,
        model=settings.embedding_model,
        batch_size=settings.embedding_batch_size,
        timeout=timeout,
    )
    sparse_embedder = sparse_embedder or SparseEmbedder(settings.sparse_embedding_model)
    llm_client = llm_client or ollama.Client(host=settings.ollama_base_url, timeout=timeout)
    async_llm_client = async_llm_client or ollama.AsyncClient(
        host=settings.ollama_base_url, timeout=timeout
    )

    qdrant_repo = QdrantRepository(
        client=qdrant_client,
        collection_name=settings.qdrant_collection_name,
        vector_size=settings.embedding_dimensions,
    )
    qdrant_repo.ensure_collection_exists()

    return Services(
        ingestion=IngestionService(
            settings=settings,
            doc_repo=doc_repo,
            qdrant_repo=qdrant_repo,
            embedder=embedder,
            sparse_embedder=sparse_embedder,
        ),
        query=QueryService(
            settings=settings,
            graph=build_rag_graph(
                embedder=embedder,
                qdrant_repo=qdrant_repo,
                llm_client=llm_client,
                settings=settings,
                sparse_embedder=sparse_embedder,
            ),
            retriever=Retriever(
                embedder=embedder, qdrant_repo=qdrant_repo, sparse_embedder=sparse_embedder
            ),
            async_llm_client=async_llm_client,
            doc_repo=doc_repo,
        ),
        qdrant_client=qdrant_client,
    )
