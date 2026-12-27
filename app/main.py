"""
FastAPI application factory.

Entry point for the Industrial RAG Platform HTTP API.

Structure:
  create_app()    — builds and configures the FastAPI instance
  lifespan()      — handles startup and shutdown side effects
  app             — module-level instance used by uvicorn

To run locally (outside Docker):
    uvicorn app.main:app --reload --port 8000
"""

import os
import re
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.v1.routers import chat, collections, documents, system
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging, get_logger
from app.core.security import require_api_key
from app.db.document_repository import DocumentRepository
from app.services.container import build_services

logger = get_logger(__name__)

__version__ = "1.0.0"

# Client-supplied request IDs are written to logs and echoed in a header, so
# accept only short, harmless values.
_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}")


# ── Lifespan ──────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Build shared services at startup and release them at shutdown.

    Everything created here lives on app.state for the lifetime of the process.
    """
    # Resolve settings via DI overrides so tests can inject test settings.
    # app.dependency_overrides[get_settings] is set in conftest.py for tests.
    settings_factory = app.dependency_overrides.get(get_settings, get_settings)
    settings = settings_factory()
    configure_logging(settings)

    logger.info(
        "Starting Industrial RAG Platform",
        extra={
            "env": settings.app_env,
            "llm_model": settings.llm_model,
            "embedding_model": settings.embedding_model,
            "qdrant_collection": settings.qdrant_collection_name,
        },
    )

    os.makedirs(settings.upload_dir, exist_ok=True)
    doc_repo = DocumentRepository(db_path=os.path.join(settings.upload_dir, "documents.db"))
    doc_repo.create_tables()
    interrupted = doc_repo.fail_interrupted()
    if interrupted:
        logger.warning("Marked interrupted ingestions as failed", extra={"count": interrupted})
    app.state.doc_repo = doc_repo

    # Tests supply their own services, so nothing here needs Qdrant or Ollama.
    app.state.services = None if settings.app_env == "test" else build_services(settings, doc_repo)

    yield  # Application is running; handle requests

    logger.info("Shutting down Industrial RAG Platform")
    if app.state.services is not None:
        app.state.services.qdrant_client.close()
    doc_repo.close()


# ── Application Factory ───────────────────────────────────────────────────────


def create_app() -> FastAPI:
    """
    Build and configure the FastAPI application.

    Separated from the module-level `app` variable so the factory can be
    called in tests with different settings without affecting the global state.
    """
    settings = get_settings()

    app = FastAPI(
        title="Industrial Document Intelligence Platform",
        description=(
            "Semantic search and retrieval-augmented generation over "
            "industrial technical documents. Upload PDF, DOCX or TXT files, ask questions, "
            "receive grounded answers with source citations."
        ),
        version=__version__,
        lifespan=lifespan,
        # OpenAPI / Swagger UI
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    # ── Middleware ────────────────────────────────────────────────────────────

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
    )

    # Request ID — generate or propagate a correlation ID for every request.
    # The ID is available as request.state.request_id in all handlers and
    # is echoed back in the X-Request-ID response header.
    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        supplied = request.headers.get("X-Request-ID", "")
        request_id = supplied if _REQUEST_ID_PATTERN.fullmatch(supplied) else str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    # ── Exception Handlers ────────────────────────────────────────────────────

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        """
        Convert AppError subclasses into a consistent JSON error response.

        All domain errors (DocumentNotFoundError, FileTooLargeError, etc.)
        inherit from AppError and are handled here. Unhandled exceptions
        fall through to FastAPI's default 500 handler.
        """
        request_id = getattr(request.state, "request_id", None)

        logger.warning(
            "Application error",
            extra={
                "error_code": exc.code,
                "error_message": exc.message,
                "status_code": exc.status_code,
                "request_id": request_id,
                "path": request.url.path,
            },
        )

        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": {
                    "code": exc.code,
                    "message": exc.message,
                    "request_id": request_id,
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        """Catch-all for unexpected exceptions — log and return 500."""
        request_id = getattr(request.state, "request_id", None)

        logger.error(
            "Unhandled exception",
            extra={"request_id": request_id, "path": request.url.path},
            exc_info=exc,
        )

        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected error occurred. Please try again.",
                    "request_id": request_id,
                }
            },
        )

    # ── Routers ───────────────────────────────────────────────────────────────

    # Health probes stay open so orchestrators can call them without a key.
    app.include_router(system.router, prefix="/v1")
    app.include_router(system.prometheus_router)
    for router in (documents.router, collections.router, chat.router):
        app.include_router(router, prefix="/v1", dependencies=[Depends(require_api_key)])

    return app


# ── Module-level instance (used by uvicorn) ───────────────────────────────────

app = create_app()
