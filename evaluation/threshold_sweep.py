"""
Threshold comparison: how does the minimum similarity score change the answers?

A low threshold sends unrelated text to the language model. A high one declines
questions that the documents could answer. This script asks every benchmark
question at several thresholds and prints both effects.

Usage:
    python -m evaluation.threshold_sweep
    python -m evaluation.threshold_sweep --thresholds 0.3 0.4 0.5 0.6 0.7
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from evaluation.metrics import check_answers, load_samples
from evaluation.pipeline_client import PipelineClient

OUTPUT = Path(__file__).parent / "results" / "threshold_sweep.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare similarity thresholds.")
    parser.add_argument("--base-url", default="http://localhost:8000", help="API base URL")
    parser.add_argument("--thresholds", nargs="+", type=float, default=[0.4, 0.5, 0.6, 0.7])
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    samples = load_samples()
    questions = [s["question"] for s in samples]

    results = []
    print(f"{'threshold':>9}  {'correct':>8}  {'off-topic declined':>18}  {'median ms':>9}")
    for threshold in args.thresholds:
        client = PipelineClient(base_url=args.base_url, score_threshold=threshold)
        checks = check_answers(client.query_batch(questions, verbose=False), samples)
        results.append({"threshold": threshold, **checks})
        correct = f"{checks['in_scope_correct']}/{checks['in_scope_questions']}"
        declined = f"{checks['out_of_scope_declined']}/{checks['out_of_scope_questions']}"
        latency = checks["median_latency_ms"]
        print(f"{threshold:>9.2f}  {correct:>8}  {declined:>18}  {latency:>9}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
