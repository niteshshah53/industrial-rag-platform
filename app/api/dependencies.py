"""
FastAPI dependency providers.

The objects themselves are built once in the application lifespan (see
app/services/container.py) and stored on app.state. These functions only hand
them to the routers, which keeps them easy to replace in tests:

    app.dependency_overrides[get_query_service] = lambda: mock_service
"""

from typing import TYPE_CHECKING

from fastapi import Request

from app.core.exceptions import ServiceUnavailableError
from app.db.document_repository import DocumentRepository
from app.services.ingestion_service import IngestionService
from app.services.query_service import QueryService

if TYPE_CHECKING:
    from app.services.container import Services


def get_document_repository(request: Request) -> DocumentRepository:
    """Return the shared SQLite document registry."""
    return request.app.state.doc_repo


def _services(request: Request) -> "Services":
    services = getattr(request.app.state, "services", None)
    if services is None:
        raise ServiceUnavailableError("application")
    return services


def get_ingestion_service(request: Request) -> IngestionService:
    """Return the shared ingestion service."""
    return _services(request).ingestion


def get_query_service(request: Request) -> QueryService:
    """Return the shared query service."""
    return _services(request).query
