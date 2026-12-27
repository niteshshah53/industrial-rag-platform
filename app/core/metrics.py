"""
Runtime metrics.

Two views of the same events:
  - Prometheus counters and histograms, exposed at GET /metrics
  - A small JSON summary, exposed at GET /v1/metrics

Values are kept in process memory: they reset on restart, and each worker
process has its own. The document counts in the JSON summary come from the
database instead, so those survive restarts.
"""

import math
import threading
from collections import deque
from typing import Literal

from prometheus_client import Counter, Histogram

QueryOutcome = Literal["answered", "declined", "no_context", "error", "cancelled"]

_LATENCY_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)

QUERIES = Counter(
    "rag_queries_total",
    "Questions processed, by endpoint and outcome.",
    ["endpoint", "outcome"],
)
QUERY_LATENCY = Histogram(
    "rag_query_duration_seconds",
    "Time from receiving a question to the complete answer.",
    ["endpoint"],
    buckets=_LATENCY_BUCKETS,
)
TIME_TO_FIRST_TOKEN = Histogram(
    "rag_time_to_first_token_seconds",
    "Time from receiving a question to the first streamed token.",
    buckets=_LATENCY_BUCKETS,
)
INGESTIONS = Counter(
    "rag_ingestions_total",
    "Documents processed by the ingestion pipeline, by outcome.",
    ["outcome"],
)
INGESTION_DURATION = Histogram(
    "rag_ingestion_duration_seconds",
    "Time to extract, chunk, embed and store one document.",
    buckets=(1, 2, 5, 10, 30, 60, 120, 300, 600),
)


class QueryStats:
    """Thread-safe query counters for the JSON summary, over the last N queries."""

    def __init__(self, window: int = 1000) -> None:
        self._lock = threading.Lock()
        self._latencies: deque[float] = deque(maxlen=window)
        self._total = 0
        self._errors = 0

    def record(self, endpoint: str, outcome: QueryOutcome, latency_ms: float) -> None:
        """Record one finished query here and in Prometheus."""
        QUERIES.labels(endpoint=endpoint, outcome=outcome).inc()
        with self._lock:
            self._total += 1
            if outcome == "error":
                self._errors += 1
            # Failed and cancelled queries stop early and would drag latency down.
            elif outcome != "cancelled":
                self._latencies.append(latency_ms)
                QUERY_LATENCY.labels(endpoint=endpoint).observe(latency_ms / 1000)

    def summary(self) -> dict[str, float | int]:
        """Return totals plus average, p50 and p95 latency of the recent window."""
        with self._lock:
            latencies = sorted(self._latencies)
            total, errors = self._total, self._errors
        return {
            "queries_total": total,
            "queries_failed": errors,
            "queries_avg_latency_ms": (
                round(sum(latencies) / len(latencies), 1) if latencies else 0.0
            ),
            "queries_p50_latency_ms": _percentile(latencies, 0.50),
            "queries_p95_latency_ms": _percentile(latencies, 0.95),
        }

    def reset(self) -> None:
        """Clear the summary. Used by tests."""
        with self._lock:
            self._latencies.clear()
            self._total = 0
            self._errors = 0


def _percentile(ordered: list[float], quantile: float) -> float:
    """Nearest-rank percentile of an already sorted list."""
    if not ordered:
        return 0.0
    rank = max(1, math.ceil(quantile * len(ordered)))
    return round(ordered[rank - 1], 1)


query_stats = QueryStats()
