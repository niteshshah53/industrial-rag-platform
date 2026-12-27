"""
Unit tests for system router endpoints.

Tests liveness, readiness (mocked), and metrics endpoints.
No Docker required — external service calls are mocked.
"""

from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

_MODELS = ["llama3.2:3b", "nomic-embed-text:latest"]


class TestLiveness:
    """GET /v1/health/live always returns 200."""

    def test_returns_200(self, client: TestClient):
        response = client.get("/v1/health/live")
        assert response.status_code == 200

    def test_response_body(self, client: TestClient):
        response = client.get("/v1/health/live")
        assert response.json() == {"status": "ok"}

    def test_does_not_call_external_services(self, client: TestClient):
        """Liveness must never check Ollama or Qdrant — no external I/O."""
        with patch("httpx.AsyncClient") as mock_client:
            client.get("/v1/health/live")
            mock_client.assert_not_called()


def _http_client(ollama_models: list[str] | None, qdrant_up: bool = True):
    """Patch the readiness probe's HTTP client. None means Ollama is down."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            if ollama_models is None:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(200, json={"models": [{"name": m} for m in ollama_models]})
        if not qdrant_up:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200)

    fake = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return patch("app.api.v1.routers.system.httpx.AsyncClient", return_value=fake)


class TestReadiness:
    """GET /v1/health/ready checks external services."""

    @pytest.mark.parametrize(
        ("models", "qdrant_up", "expected"),
        [
            (_MODELS, True, {"ollama": True, "models": True, "qdrant": True}),
            (None, True, {"ollama": False, "models": False, "qdrant": True}),
            (["llama3.2:3b"], True, {"ollama": True, "models": False, "qdrant": True}),
            (_MODELS, False, {"ollama": True, "models": True, "qdrant": False}),
        ],
        ids=["all-up", "ollama-down", "model-still-downloading", "qdrant-down"],
    )
    def test_reports_each_dependency(self, client: TestClient, models, qdrant_up, expected):
        with _http_client(models, qdrant_up):
            response = client.get("/v1/health/ready")

        ready = all(expected.values())
        assert response.status_code == (200 if ready else 503)
        assert response.json() == {
            "status": "ready" if ready else "degraded",
            "services": expected,
        }


class TestMetrics:
    """GET /v1/metrics returns counter structure."""

    def test_returns_200(self, client: TestClient):
        response = client.get("/v1/metrics")
        assert response.status_code == 200

    def test_response_contains_expected_fields(self, client: TestClient):
        data = client.get("/v1/metrics").json()
        expected_fields = {
            "documents_total",
            "documents_pending",
            "documents_processing",
            "documents_ready",
            "documents_failed",
            "queries_total",
            "queries_avg_latency_ms",
            "queries_p95_latency_ms",
        }
        assert expected_fields.issubset(data.keys())

    def test_initial_counters_are_zero(self, client: TestClient):
        data = client.get("/v1/metrics").json()
        assert data["documents_total"] == 0
        assert data["queries_total"] == 0


class TestRequestId:
    """X-Request-ID header is propagated through requests."""

    def test_generates_request_id_when_not_provided(self, client: TestClient):
        response = client.get("/v1/health/live")
        assert "X-Request-ID" in response.headers
        assert len(response.headers["X-Request-ID"]) > 0

    def test_echoes_provided_request_id(self, client: TestClient):
        custom_id = "my-test-request-id-123"
        response = client.get("/v1/health/live", headers={"X-Request-ID": custom_id})
        assert response.headers["X-Request-ID"] == custom_id

    @pytest.mark.parametrize("bad_id", ["has spaces", "x" * 200, '{"json": 1}'])
    def test_replaces_unsafe_request_id(self, client: TestClient, bad_id: str):
        response = client.get("/v1/health/live", headers={"X-Request-ID": bad_id})
        assert response.headers["X-Request-ID"] != bad_id
