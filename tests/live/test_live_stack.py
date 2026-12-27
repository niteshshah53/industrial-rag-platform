"""
Smoke test against a running stack with the real models.

    docker compose up -d
    RAG_BASE_URL=http://localhost:8000 pytest tests/live

Set RAG_API_KEY as well if the server has one. Skipped when RAG_BASE_URL is unset.
"""

import json
import os
import time

import httpx
import pytest

BASE_URL = os.getenv("RAG_BASE_URL")

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not BASE_URL, reason="RAG_BASE_URL is not set"),
]

MANUAL = (
    "Maintenance manual for the ZX-77 test rig.\n\n"
    "The ZX-77 test rig must not run hotter than 63 degrees Celsius.\n\n"
    "Replace the ZX-77 coolant filter every 420 operating hours."
)


@pytest.fixture(scope="module")
def api():
    key = os.getenv("RAG_API_KEY", "")
    with httpx.Client(base_url=BASE_URL, headers={"X-API-Key": key}, timeout=120) as client:
        yield client


@pytest.fixture(scope="module")
def document_id(api):
    response = api.post("/v1/documents/upload", files={"file": ("zx77.txt", MANUAL.encode())})
    assert response.status_code == 202, response.text
    document_id = response.json()["document_id"]
    try:
        deadline = time.monotonic() + 90
        while (document := api.get(f"/v1/documents/{document_id}").json())["status"] in (
            "PENDING",
            "PROCESSING",
        ):
            assert time.monotonic() < deadline, "ingestion took too long"
            time.sleep(0.5)
        assert document["status"] == "READY", document["error_message"]
        yield document_id
    finally:
        api.delete(f"/v1/documents/{document_id}")


def test_stack_is_ready(api):
    assert api.get("/v1/health/ready").json()["status"] == "ready"


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("What is the maximum temperature of the ZX-77?", "63"),
        ("How often is the ZX-77 coolant filter replaced?", "420"),
    ],
)
def test_answers_come_from_the_document(api, document_id, question, expected):
    answer = api.post(
        "/v1/chat/query", json={"question": question, "document_id": document_id}
    ).json()
    assert expected in answer["answer"]
    assert answer["citations"][0]["document_name"] == "zx77.txt"


def test_streaming_delivers_tokens_then_citations(api, document_id):
    body = {"question": "What is the maximum temperature of the ZX-77?", "document_id": document_id}
    with api.stream("POST", "/v1/chat/stream", json=body) as response:
        events = [json.loads(line[6:]) for line in response.iter_lines() if line]
    assert [e["type"] for e in events[:-1]] == ["token"] * (len(events) - 1)
    assert "63" in events[-1]["answer"]
    assert events[-1]["citations"]
