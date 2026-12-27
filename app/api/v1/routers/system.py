"""
System router — health probes and runtime metrics.

Endpoints:
  GET /v1/health/live   — liveness probe (always 200 if process is running)
  GET /v1/health/ready  — readiness probe (200 if all dependencies reachable)
  GET /v1/metrics       — JSON usage summary
  GET /metrics          — Prometheus metrics

Design:
  Liveness and readiness are intentionally separate probes following the
  Kubernetes probe pattern:
    - Liveness:  "is the process alive?" — restarts on failure
    - Readiness: "can it serve traffic?" — removes from rotation on failure

  A single combined health endpoint would cause Kubernetes to restart the
  pod every time Qdrant is briefly unreachable, creating a restart loop.
  Keep them separate.
"""

import asyncio
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.api.dependencies import get_document_repository
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.metrics import query_stats
from app.core.models import DocumentStatus
from app.core.security import require_api_key
from app.db.document_repository import DocumentRepository

router = APIRouter(tags=["System"])
prometheus_router = APIRouter(tags=["System"])
logger = get_logger(__name__)


@router.get(
    "/health/live",
    summary="Liveness probe",
    description=(
        "Returns 200 if the application process is running. "
        "Never checks external dependencies. "
        "Use as a Kubernetes liveness probe."
    ),
)
async def liveness() -> dict:
    """
    Liveness probe endpoint.

    Always returns 200 as long as the process is alive and the event loop
    is processing requests. Does not check Qdrant or Ollama — those checks
    belong in the readiness probe.
    """
    return {"status": "ok"}


@router.get(
    "/health/ready",
    summary="Readiness probe",
    description=(
        "Returns 200 if all external dependencies are reachable. "
        "Returns 503 if any dependency is unavailable. "
        "Use as a Kubernetes readiness probe."
    ),
)
async def readiness(settings: Annotated[Settings, Depends(get_settings)]) -> JSONResponse:
    """
    Readiness probe endpoint.

    Checks:
      - Ollama is reachable, and both configured models are downloaded
      - Qdrant is reachable

    Returns 200 with status="ready" if all checks pass, otherwise 503 with
    status="degraded". The response shows which check failed.
    """
    async with httpx.AsyncClient(timeout=3.0) as client:
        (ollama_ok, models_ok), qdrant_ok = await asyncio.gather(
            _check_ollama(client, settings), _check_qdrant(client, settings)
        )
    checks = {"ollama": ollama_ok, "models": models_ok, "qdrant": qdrant_ok}
    ready = all(checks.values())
    if not ready:
        failed = [name for name, ok in checks.items() if not ok]
        logger.warning("Readiness check failed", extra={"failed_services": failed})

    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "degraded", "services": checks},
    )


async def _check_ollama(client: httpx.AsyncClient, settings: Settings) -> tuple[bool, bool]:
    """Return (server reachable, both models downloaded)."""
    try:
        response = await client.get(f"{settings.ollama_base_url}/api/tags")
        response.raise_for_status()
        # Ollama lists "nomic-embed-text" as "nomic-embed-text:latest".
        installed = {m["name"].removesuffix(":latest") for m in response.json().get("models", [])}
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Ollama health check failed", extra={"error": str(exc)})
        return False, False
    needed = {m.removesuffix(":latest") for m in (settings.llm_model, settings.embedding_model)}
    return True, needed <= installed


async def _check_qdrant(client: httpx.AsyncClient, settings: Settings) -> bool:
    try:
        response = await client.get(f"{settings.qdrant_url}/healthz")
    except httpx.HTTPError as exc:
        logger.warning("Qdrant health check failed", extra={"error": str(exc)})
        return False
    return response.status_code == 200


@router.get(
    "/metrics",
    summary="Usage summary",
    description="Document counts by status, and query counts and latency since the last restart.",
    dependencies=[Depends(require_api_key)],
)
def metrics(
    doc_repo: Annotated[DocumentRepository, Depends(get_document_repository)],
) -> dict[str, float | int]:
    """Return a small JSON summary. Prometheus should scrape /metrics instead."""
    counts = doc_repo.count_by_status()
    return {
        "documents_total": sum(counts.values()),
        "documents_pending": counts[DocumentStatus.PENDING],
        "documents_processing": counts[DocumentStatus.PROCESSING],
        "documents_ready": counts[DocumentStatus.READY],
        "documents_failed": counts[DocumentStatus.FAILED],
        **query_stats.summary(),
    }


@prometheus_router.get(
    "/metrics",
    summary="Prometheus metrics",
    response_class=Response,
    dependencies=[Depends(require_api_key)],
)
def prometheus_metrics() -> Response:
    """Expose all counters and histograms in the Prometheus text format."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
