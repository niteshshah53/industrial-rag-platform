"""
Retrieval benchmark: does the search find the right page of the right manual?

Industrial archives are full of near-identical manuals for sibling products, so
the benchmark indexes three of them and asks every question about each model.
Finding the right section in the wrong manual counts as a miss.

Groups of questions:
  single           a question on its own
  follow_up        a second question that only makes sense after the first
  follow_up_alone  the same, searched without the conversation, for comparison
  topic_change     a complete question after an unrelated one

It needs only Ollama with the embedding model. Qdrant runs in memory, no language
model is involved, and results are repeatable.

Usage:
    python -m evaluation.retrieval_eval
    python -m evaluation.retrieval_eval --ollama-url http://localhost:11434
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
from pathlib import Path

from qdrant_client import QdrantClient

from app.core.config import Settings
from app.db.qdrant_repository import QdrantRepository
from app.rag.chunker import DocumentChunker
from app.rag.embedder import OllamaEmbedder
from app.rag.extractor import get_extractor
from app.rag.retriever import Retriever
from app.rag.sparse_embedder import SparseEmbedder
from scripts.seed_demo_data import MANUAL_SECTIONS, sections_to_pdf

DATASETS = Path(__file__).parent / "datasets"
OUTPUT = Path(__file__).parent / "results" / "retrieval.json"

# Sibling products share the manual text but have other specifications.
MODELS = {
    "HY-850": {},
    "HY-620": {"85 ": "78 ", "250 bar": "210 bar", "120 litres": "80 litres", "45 Nm": "38 Nm"},
    "HY-430": {"85 ": "70 ", "250 bar": "160 bar", "120 litres": "45 litres", "45 Nm": "25 Nm"},
}
DEPTH = 10


def manual_filename(model: str) -> str:
    return f"{model}_maintenance_manual.pdf"


def build_manual(model: str) -> bytes:
    """Return the demo manual rewritten for another product model."""
    changes = {"HY-850": model, **MODELS[model]}
    pattern = re.compile("|".join(map(re.escape, changes)))
    return sections_to_pdf(
        [pattern.sub(lambda m: changes[m.group()], text) for text in MANUAL_SECTIONS]
    )


def index_manuals(settings: Settings, embedder: OllamaEmbedder, sparse: SparseEmbedder):
    """Run the production ingestion steps into an in-memory Qdrant."""
    repo = QdrantRepository(QdrantClient(":memory:"), "benchmark", settings.embedding_dimensions)
    repo.ensure_collection_exists()
    chunker = DocumentChunker(settings.chunk_size_chars, settings.chunk_overlap_chars)
    for model in MODELS:
        name, content = manual_filename(model), build_manual(model)
        pages = get_extractor(content, name).extract(content, name)
        chunks = chunker.chunk(pages, document_id=model, filename=name)
        vectors = [vector for _, vector in embedder.embed(chunks)]
        repo.upsert_chunks(chunks, vectors, sparse.embed_chunks(chunks))
    return Retriever(embedder=embedder, qdrant_repo=repo, sparse_embedder=sparse)


Case = tuple[list[dict], str, tuple[str, int]]  # history, question, expected (file, page)


def build_cases() -> dict[str, list[Case]]:
    """Return the questions of each group, asked about every product."""

    def load(name: str) -> list[dict]:
        return json.loads((DATASETS / name).read_text(encoding="utf-8"))["queries"]

    def asked(question: str) -> list[dict]:
        return [{"role": "user", "content": question}]

    single, follow_up = load("retrieval_queries.json"), load("followup_queries.json")
    groups = ("single", "follow_up", "follow_up_alone", "topic_change")
    cases: dict[str, list[Case]] = {group: [] for group in groups}
    products = list(MODELS)
    for i, product in enumerate(products):
        manual = manual_filename(product)
        for query in single:
            question = query["question"].format(model=product)
            cases["single"].append(([], question, (manual, query["page"])))
        for query in follow_up:
            history = asked(query["first"].format(model=product))
            expected = (manual, query["page"])
            cases["follow_up"].append((history, query["follow_up"], expected))
            cases["follow_up_alone"].append(([], query["follow_up"], expected))
        # Before each question, one about another page of another product.
        other_product = products[i - 1]
        for j, query in enumerate(single):
            other = next(q for q in single[j:] + single[:j] if q["page"] != query["page"])
            history = asked(other["question"].format(model=other_product))
            question = query["question"].format(model=product)
            cases["topic_change"].append((history, question, (manual, query["page"])))
    return cases


def evaluate(retriever: Retriever, cases: list[Case], mode: str) -> dict:
    """Return hit rates and mean reciprocal rank for one group and search mode."""
    ranks: list[int | None] = []
    misses = []
    for history, question, expected in cases:
        chunks = retriever.retrieve(
            question, DEPTH, score_threshold=0.0, search_mode=mode, history=history
        )
        found = [(c.filename, c.page_number) for c in chunks]
        rank = found.index(expected) + 1 if expected in found else None
        ranks.append(rank)
        if rank is None or rank > 5:
            misses.append(f"{question} -> {expected[0]}, page {expected[1]}")

    def hit_rate(k: int) -> float:
        return round(sum(r is not None and r <= k for r in ranks) / len(ranks), 3)

    return {
        "hit@1": hit_rate(1),
        "hit@3": hit_rate(3),
        "hit@5": hit_rate(5),
        f"mrr@{DEPTH}": round(sum(1 / r for r in ranks if r) / len(ranks), 3),
        "questions": len(ranks),
        "not_in_top_5": misses,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument(
        "--ollama-url", default=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    )
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    settings = Settings(_env_file=None, ollama_base_url=args.ollama_url)
    embedder = OllamaEmbedder(settings.ollama_base_url, settings.embedding_model)
    # The same question is searched in several modes; embed it once.
    embedder.embed_query = functools.cache(embedder.embed_query)
    retriever = index_manuals(
        settings,
        embedder,
        SparseEmbedder(settings.sparse_embedding_model),
    )
    results = {
        group: {mode: evaluate(retriever, cases, mode) for mode in ("dense", "hybrid")}
        for group, cases in build_cases().items()
    }

    metrics = ["hit@1", "hit@3", "hit@5", f"mrr@{DEPTH}"]
    print(f"{'':24}" + "".join(f"{m:>9}" for m in metrics) + "  questions")
    for group, modes in results.items():
        for mode, scores in modes.items():
            numbers = "".join(f"{scores[m]:9.3f}" for m in metrics)
            print(f"{group:16} {mode:7}{numbers}  {scores['questions']:9}")

    report = {
        "embedding_model": settings.embedding_model,
        "chunk_size_chars": settings.chunk_size_chars,
        "results": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
