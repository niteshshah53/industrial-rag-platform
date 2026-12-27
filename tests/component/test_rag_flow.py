"""End-to-end behaviour of the API with fake models. See conftest.py."""

import json

import httpx
import ollama
import pytest
from fastapi.testclient import TestClient

from app.core.prompts import INSUFFICIENT_CONTEXT_ANSWER, NO_DOCUMENTS_ANSWER
from app.main import app

PUMP = "The hydraulic pump must not exceed a temperature of 85 degrees Celsius."
CONVEYOR = "The conveyor belt tension is adjusted with the tensioning screw every month."


def _upload(api: TestClient, text: str, name: str = "manual.txt") -> str:
    # TestClient runs background tasks before returning, so ingestion is done.
    response = api.post("/v1/documents/upload", files={"file": (name, text.encode())})
    assert response.status_code == 202, response.text
    return response.json()["document_id"]


def _stream(api: TestClient, **body) -> list[dict]:
    response = api.post("/v1/chat/stream", json=body)
    assert response.status_code == 200, response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line]


# ── Ingestion ─────────────────────────────────────────────────────────────────


def test_uploaded_pdf_becomes_searchable(api, sample_pdf_bytes):
    response = api.post(
        "/v1/documents/upload", files={"file": ("manual.pdf", bytes(sample_pdf_bytes))}
    )
    document = api.get(f"/v1/documents/{response.json()['document_id']}").json()
    assert document["status"] == "READY"
    assert document["chunk_count"] >= 3

    answer = api.post(
        "/v1/chat/query", json={"question": "When should filter elements be inspected?"}
    ).json()
    assert answer["citations"][0]["page_number"] == 2


def test_same_content_is_rejected_even_under_another_name(api):
    document_id = _upload(api, PUMP, "a.txt")
    response = api.post("/v1/documents/upload", files={"file": ("b.txt", PUMP.encode())})
    assert response.status_code == 409
    assert document_id in response.json()["detail"]["message"]


def test_oversized_upload_is_rejected(api):
    response = api.post("/v1/documents/upload", files={"file": ("big.txt", b"x" * (2 << 20))})
    assert response.status_code == 413
    assert api.get("/v1/documents").json()["total"] == 0


def test_upload_filename_loses_its_path(api):
    document_id = _upload(api, PUMP, "..\\..\\etc/notes.txt")
    assert api.get(f"/v1/documents/{document_id}").json()["filename"] == "notes.txt"


def test_failed_ingestion_hides_internals_and_can_be_retried(api, monkeypatch):
    embedder = app.state.services.ingestion._embedder

    def crash(_chunks):
        raise RuntimeError("secret internal path /srv/app")

    monkeypatch.setattr(embedder, "embed", crash)
    document = api.get(f"/v1/documents/{_upload(api, PUMP)}").json()
    assert document["status"] == "FAILED"
    assert "secret" not in document["error_message"]

    monkeypatch.undo()
    assert api.get(f"/v1/documents/{_upload(api, PUMP)}").json()["status"] == "READY"


def test_document_deleted_during_ingestion_leaves_no_vectors(api, monkeypatch):
    ingestion = app.state.services.ingestion
    original = ingestion._embedder.embed

    def embed_while_user_deletes(chunks):
        app.state.doc_repo.delete(chunks[0].document_id)
        return original(chunks)

    monkeypatch.setattr(ingestion._embedder, "embed", embed_while_user_deletes)
    _upload(api, PUMP)

    answer = api.post("/v1/chat/query", json={"question": "pump temperature"}).json()
    assert answer["retrieval_count"] == 0


def test_all_requests_share_one_ingestion_limit(api):
    from app.api.dependencies import get_ingestion_service

    class Request:
        app = api.app

    assert get_ingestion_service(Request()) is get_ingestion_service(Request())


# ── Answers ───────────────────────────────────────────────────────────────────


def test_blocking_and_streaming_give_the_same_answer_and_prompt(api, llm):
    _upload(api, PUMP)
    question = {"question": "What is the maximum pump temperature?"}

    blocking = api.post("/v1/chat/query", json=question).json()
    *tokens, done = _stream(api, **question)

    assert "".join(t["content"] for t in tokens) == blocking["answer"] == done["answer"]
    assert blocking["citations"] == done["citations"]
    assert blocking["citations"][0]["document_name"] == "manual.txt"
    assert llm.calls[0]["messages"] == llm.calls[1]["messages"]
    assert PUMP in llm.calls[0]["messages"][-1]["content"]
    assert llm.calls[0]["options"] == {"temperature": 0.0, "num_ctx": 8192}


def test_model_is_not_called_when_nothing_is_found(api, llm):
    answer = api.post("/v1/chat/query", json={"question": "anything at all"}).json()
    [done] = _stream(api, question="anything at all")
    assert answer["answer"] == done["answer"] == NO_DOCUMENTS_ANSWER
    assert llm.calls == []


def test_declined_answer_shows_no_sources(api, llm):
    _upload(api, PUMP)
    llm.tokens = [INSUFFICIENT_CONTEXT_ANSWER]
    question = "Who invented the hydraulic pump?"
    assert api.post("/v1/chat/query", json={"question": question}).json()["citations"] == []
    assert _stream(api, question=question)[-1]["citations"] == []


@pytest.mark.parametrize(("mode", "score_type"), [("dense", "cosine"), ("hybrid", "rrf")])
def test_citations_say_what_their_score_means(api, mode, score_type):
    _upload(api, PUMP)
    answer = api.post(
        "/v1/chat/query", json={"question": "pump temperature", "search_mode": mode}
    ).json()
    assert {c["score_type"] for c in answer["citations"]} == {score_type}


def test_history_is_trimmed_to_the_latest_messages(make_client, llm):
    api = make_client(max_history_messages=2)
    _upload(api, PUMP)
    history = [{"role": "user", "content": f"message {i}"} for i in range(5)]
    api.post(
        "/v1/chat/query", json={"question": "pump temperature", "conversation_history": history}
    )
    sent = [m["content"] for m in llm.calls[0]["messages"][1:-1]]
    assert sent == ["message 3", "message 4"]
    assert "[PREVIOUS QUESTION]\nmessage 4\n" in llm.calls[0]["messages"][-1]["content"]


@pytest.mark.parametrize("path", ["query", "stream"])
def test_follow_up_is_searched_together_with_the_previous_question(api, path):
    _upload(api, PUMP)
    follow_up = {"question": "Why so low?"}  # shares no word with the document
    history = [{"role": "user", "content": "hydraulic pump temperature"}]

    def retrieved(**body) -> int:
        if path == "stream":
            return _stream(api, **body)[-1]["retrieval_count"]
        return api.post("/v1/chat/query", json=body).json()["retrieval_count"]

    assert retrieved(**follow_up) == 0
    assert retrieved(**follow_up, conversation_history=history) == 1


def test_server_defaults_apply_when_request_omits_them(make_client):
    api = make_client(default_top_k=1)
    _upload(api, PUMP)
    _upload(api, PUMP + " Check it daily.", "other.txt")
    question = {"question": "pump temperature"}
    assert api.post("/v1/chat/query", json=question).json()["retrieval_count"] == 1
    assert api.post("/v1/chat/query", json=question | {"top_k": 5}).json()["retrieval_count"] == 2


# ── Scope ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["dense", "hybrid"])
def test_collection_limits_the_search(api, mode):
    pump, conveyor = _upload(api, PUMP), _upload(api, CONVEYOR, "conveyor.txt")

    def found(document_ids: list[str]) -> set[str]:
        collection = api.post(
            "/v1/collections", json={"name": "c", "document_ids": document_ids}
        ).json()
        answer = api.post(
            "/v1/chat/query",
            json={
                "question": "pump temperature and conveyor belt tension",
                "collection_id": collection["collection_id"],
                "search_mode": mode,
            },
        ).json()
        return {c["document_name"] for c in answer["citations"]}

    assert found([pump]) == {"manual.txt"}
    assert found([pump, conveyor]) == {"manual.txt", "conveyor.txt"}
    # An empty collection must not fall back to searching every document.
    assert found([]) == set()


def test_collection_lifecycle(api):
    document_id = _upload(api, PUMP)
    collection = api.post("/v1/collections", json={"name": "Pumps"}).json()
    url = f"/v1/collections/{collection['collection_id']}"

    assert api.post(f"{url}/documents/{document_id}").status_code == 204
    assert api.get(url).json()["document_ids"] == [document_id]
    assert api.get("/v1/collections").json()["total"] == 1

    assert api.delete(f"{url}/documents/{document_id}").status_code == 204
    assert api.get(url).json()["document_ids"] == []

    assert api.delete(url).status_code == 204
    assert api.get(url).status_code == 404
    assert api.get(f"/v1/documents/{document_id}").status_code == 200  # the document stays


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/nope"),
        ("DELETE", "/nope"),
        ("POST", "/nope/documents/d"),
        ("DELETE", "/nope/documents/d"),
    ],
)
def test_unknown_collection_cannot_be_changed(api, method, path):
    assert api.request(method, f"/v1/collections{path}").status_code == 404


@pytest.mark.parametrize("endpoint", ["query", "stream"])
def test_unknown_collection_is_404(api, endpoint):
    response = api.post(f"/v1/chat/{endpoint}", json={"question": "x", "collection_id": "nope"})
    assert response.status_code == 404


def test_deleted_document_is_no_longer_found(api):
    document_id = _upload(api, PUMP)
    assert api.delete(f"/v1/documents/{document_id}").status_code == 204
    answer = api.post("/v1/chat/query", json={"question": "pump temperature"}).json()
    assert answer["answer"] == NO_DOCUMENTS_ANSWER


# ── Failures ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("refused"),
        httpx.ReadTimeout("slow"),
        ollama.ResponseError("model not found", 404),
    ],
)
def test_model_outage_is_reported_cleanly(api, llm, error):
    _upload(api, PUMP)
    llm.error = error

    blocking = api.post("/v1/chat/query", json={"question": "pump temperature"})
    assert blocking.status_code == 503
    assert blocking.json()["detail"]["code"] == "SERVICE_UNAVAILABLE"
    assert _stream(api, question="pump temperature")[-1]["type"] == "error"


def test_model_failing_mid_answer_ends_the_stream_with_an_error(api, llm):
    _upload(api, PUMP)
    llm.error, llm.fail_after = httpx.ReadError("dropped"), 1
    events = _stream(api, question="pump temperature")
    assert [e["type"] for e in events] == ["token", "error"]


# ── Access and metrics ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"X-API-Key": "wrong"}, 401),
        ({"X-API-Key": "test-key"}, 200),
        ({"Authorization": "Bearer test-key"}, 200),
        ({"Authorization": "Basic test-key"}, 401),
    ],
)
@pytest.mark.parametrize("path", ["/v1/documents", "/v1/collections", "/v1/metrics", "/metrics"])
def test_api_key_protects_data_endpoints(make_client, path, headers, status):
    api = make_client(api_key="test-key")
    assert api.get(path, headers=headers).status_code == status


def test_health_probe_needs_no_key(make_client):
    assert make_client(api_key="test-key").get("/v1/health/live").status_code == 200


def test_metrics_count_what_happened(api, llm):
    _upload(api, PUMP)
    api.post("/v1/chat/query", json={"question": "pump temperature"})
    _stream(api, question="pump temperature")
    llm.error = ConnectionError("refused")
    api.post("/v1/chat/query", json={"question": "pump temperature"})

    summary = api.get("/v1/metrics").json()
    assert summary["documents_total"] == summary["documents_ready"] == 1
    assert summary["queries_total"] == 3
    assert summary["queries_failed"] == 1
    assert summary["queries_p95_latency_ms"] > 0
    assert 'rag_queries_total{endpoint="stream",outcome="answered"}' in api.get("/metrics").text
