"""
Answer evaluation: ask the running platform every benchmark question.

By default it checks answers against known facts and needs no judge model.
With --ragas it also computes RAGAS scores with a local Ollama judge.

Usage:
    python -m evaluation.run_ragas
    python -m evaluation.run_ragas --ragas --judge-model llama3.1:8b

Prerequisites:
    - The platform is running and the demo manual is loaded (make demo)
    - For --ragas: the judge model is available in Ollama

The judge is separate from LLM_MODEL, which writes the answers. Defaults for it
can be set with RAGAS_JUDGE_MODEL and RAGAS_JUDGE_FALLBACK_MODELS.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import httpx

from evaluation.metrics import (
    build_ragas_evaluator,
    check_answers,
    check_follow_ups,
    format_report,
    load_follow_ups,
    load_samples,
    run_evaluation,
    save_results,
)
from evaluation.pipeline_client import PipelineClient

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

DEFAULT_OUTPUT = Path(__file__).parent / "results" / "answers.json"
DEFAULT_JUDGE_MODEL = "llama3.1:8b"
DEFAULT_JUDGE_FALLBACK_MODELS = "llama3.1:8b-instruct-q4_K_M,qwen2.5:7b"


def resolve_judge_model(ollama_url: str, candidates: list[str]) -> str:
    """Return the first candidate that is installed in Ollama."""
    response = httpx.get(f"{ollama_url}/api/tags", timeout=5.0)
    response.raise_for_status()
    installed = {model["name"] for model in response.json().get("models", [])}
    for name in candidates:
        if name in installed:
            return name
    raise RuntimeError(
        f"No judge model installed. Wanted one of: {', '.join(candidates)}. "
        f"Installed: {', '.join(sorted(installed)) or 'none'}. "
        "Download one with 'ollama pull', or run without --ragas."
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate answers of the running platform.")
    parser.add_argument("--base-url", default="http://localhost:8000", help="API base URL")
    parser.add_argument("--score-threshold", type=float, default=0.5)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--ragas", action="store_true", help="Also compute RAGAS scores")
    parser.add_argument(
        "--ollama-url",
        default=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
        help="Ollama URL for the judge",
    )
    parser.add_argument(
        "--judge-model", default=os.getenv("RAGAS_JUDGE_MODEL", DEFAULT_JUDGE_MODEL)
    )
    parser.add_argument(
        "--judge-fallback-models",
        default=os.getenv("RAGAS_JUDGE_FALLBACK_MODELS", DEFAULT_JUDGE_FALLBACK_MODELS),
        help="Comma-separated, tried in order when the judge model is not installed",
    )
    parser.add_argument("--embedding-model", default="nomic-embed-text")
    parser.add_argument("--ragas-max-workers", type=int, default=1)
    parser.add_argument("--ragas-timeout", type=int, default=300, help="Seconds per judgement")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    client = PipelineClient(base_url=args.base_url, score_threshold=args.score_threshold)
    if not client.health_check():
        print(f"The API does not respond at {args.base_url}. Start it with: make dev")
        return 1

    judge_model = None
    if args.ragas:
        fallbacks = [name.strip() for name in args.judge_fallback_models.split(",") if name.strip()]
        try:
            judge_model = resolve_judge_model(args.ollama_url, [args.judge_model, *fallbacks])
        except (httpx.HTTPError, RuntimeError) as exc:
            print(exc)
            return 1

    samples = load_samples()
    responses = client.query_batch([s["question"] for s in samples])
    follow_ups = load_follow_ups()
    print(f"  Asking {len(follow_ups)} follow-up questions...")
    follow_up_responses = [client.ask_follow_up(q["first"], q["follow_up"]) for q in follow_ups]
    checks = check_answers(responses, samples) | check_follow_ups(follow_up_responses, follow_ups)

    scores = None
    if judge_model:
        print(f"\nJudging answers with {judge_model}...")
        judge, embeddings = build_ragas_evaluator(
            judge_model, args.embedding_model, args.ollama_url
        )
        in_scope = [(r, s) for r, s in zip(responses, samples, strict=True) if s["in_scope"]]
        scores = run_evaluation(
            [r for r, _ in in_scope],
            [s["ground_truth"] for _, s in in_scope],
            judge,
            embeddings,
            max_workers=args.ragas_max_workers,
            timeout=args.ragas_timeout,
        )

    format_report(checks, scores)
    config = {"score_threshold": args.score_threshold, "judge_model": judge_model}
    save_results(checks, scores, config, responses + follow_up_responses, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
