"""
Answer metrics for the Industrial RAG Platform.

check_answers() needs no judge model: it compares every answer with the facts a
correct answer must contain, so results are cheap and repeatable.

The RAGAS functions add scores from a local Ollama judge (no OpenAI dependency):
Faithfulness, AnswerRelevancy, and ContextRecall. They are only as good as the
judge. Small models such as llama3.2:3b often fail to produce a usable verdict.

RAGAS metric definitions:
  Faithfulness:     Are all claims in the answer supported by the retrieved context?
                    Measures hallucination. Higher = less hallucination.
  AnswerRelevancy:  Is the answer relevant to the question asked?
                    Measures response quality. Higher = more on-topic.
  ContextRecall:    Does the retrieved context contain the information needed
                    to answer the question? Measures retrieval quality.

Target scores:
  Faithfulness    >= 0.80
  ContextRecall   >= 0.75
  AnswerRelevancy >= 0.80
"""

from __future__ import annotations

import json
import logging
import math
import re
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# RAGAS metric targets
TARGETS = {"faithfulness": 0.80, "answer_relevancy": 0.80, "context_recall": 0.75}


DATASETS = Path(__file__).parent / "datasets"
DEMO_MODEL = "HY-850"  # the product in the demo manual


def load_samples() -> list[dict]:
    """Load the benchmark questions."""
    return json.loads((DATASETS / "industrial_qa.json").read_text(encoding="utf-8"))["samples"]


def load_follow_ups() -> list[dict]:
    """Load the two-question conversations, asked about the demo manual."""
    data = json.loads((DATASETS / "followup_queries.json").read_text(encoding="utf-8"))
    return [q | {"first": q["first"].format(model=DEMO_MODEL)} for q in data["queries"]]


def contains_facts(answer: str, required_facts: list[list[str]]) -> bool:
    """Return True if the answer has one accepted spelling of every required fact."""

    def mentions(text: str) -> bool:
        # A number must stand alone: "45" is not found in "1450".
        before = r"(?<![\d.,])" if text[0].isdigit() else ""
        after = r"(?!\d|[.,]\d)" if text[-1].isdigit() else ""
        return re.search(before + re.escape(text) + after, answer, re.IGNORECASE) is not None

    return all(any(mentions(text) for text in spellings) for spellings in required_facts)


def check_follow_ups(responses, follow_ups: list[dict]) -> dict:
    """Score the second answers of the conversations."""
    wrong = [
        r.question
        for r, q in zip(responses, follow_ups, strict=True)
        if not contains_facts(r.answer, q["required_facts"])
    ]
    return {
        "follow_up_questions": len(follow_ups),
        "follow_up_correct": len(follow_ups) - len(wrong),
        "follow_up_missing_facts": wrong,
    }


def check_answers(responses, samples: list[dict]) -> dict:
    """Score answers without a judge model."""
    pairs = list(zip(responses, samples, strict=True))
    in_scope = [(r, s) for r, s in pairs if s["in_scope"]]
    out_of_scope = [r for r, s in pairs if not s["in_scope"]]
    wrong = [r.question for r, s in in_scope if not contains_facts(r.answer, s["required_facts"])]
    latencies = sorted(r.latency_ms for r, _ in in_scope)
    return {
        "in_scope_questions": len(in_scope),
        "in_scope_answered": sum(r.has_answer for r, _ in in_scope),
        "in_scope_correct": len(in_scope) - len(wrong),
        "out_of_scope_questions": len(out_of_scope),
        "out_of_scope_declined": sum(not r.has_answer for r in out_of_scope),
        "median_latency_ms": round(latencies[len(latencies) // 2]) if latencies else None,
        "missing_facts": wrong,
    }


def _ensure_vertexai_compatibility() -> None:
    """
    Provide a module that RAGAS 0.4 imports but langchain-community has removed.

    RAGAS only needs the name ChatVertexAI to exist. It is not used here.
    """
    module_name = "langchain_community.chat_models.vertexai"
    if module_name not in sys.modules:
        module = types.ModuleType(module_name)
        module.ChatVertexAI = type("ChatVertexAI", (), {})
        sys.modules[module_name] = module


def build_ragas_evaluator(
    llm_model: str = "llama3.1:8b",
    embedding_model: str = "nomic-embed-text",
    ollama_base_url: str = "http://localhost:11434",
):
    """
    Build RAGAS LLM and embeddings wrappers backed by Ollama.

    Args:
        llm_model:       Ollama model for LLM evaluation (judge).
        embedding_model: Ollama model for embedding-based metrics.
        ollama_base_url: Ollama service URL.

    Returns:
        Tuple of (evaluator_llm, evaluator_embeddings) ready for evaluate().
    """
    _ensure_vertexai_compatibility()

    from langchain_ollama import ChatOllama, OllamaEmbeddings
    from ragas.embeddings import LangchainEmbeddingsWrapper
    from ragas.llms import LangchainLLMWrapper

    evaluator_llm = LangchainLLMWrapper(
        ChatOllama(
            model=llm_model,
            base_url=ollama_base_url,
            temperature=0,  # Deterministic for reproducibility
        )
    )
    evaluator_embeddings = LangchainEmbeddingsWrapper(
        OllamaEmbeddings(
            model=embedding_model,
            base_url=ollama_base_url,
        )
    )
    return evaluator_llm, evaluator_embeddings


def build_evaluation_dataset(pipeline_responses, ground_truths: list[str]):
    """
    Convert pipeline responses and ground truth strings into a RAGAS EvaluationDataset.

    Declined questions have nothing to judge, so they are left out and named in
    a warning. The run does not silently shrink.

    Args:
        pipeline_responses: List of PipelineResponse from pipeline_client.
        ground_truths:       Corresponding ground truth strings.

    Returns:
        Tuple of (EvaluationDataset, included_count) where included_count is
        the number of samples actually included (after filtering).
    """
    from ragas import EvaluationDataset
    from ragas.dataset_schema import SingleTurnSample

    samples = []
    skipped: list[str] = []
    for resp, truth in zip(pipeline_responses, ground_truths, strict=True):
        if not resp.has_answer or not resp.contexts:
            skipped.append(resp.question[:80])
            continue
        samples.append(
            SingleTurnSample(
                user_input=resp.question,
                response=resp.answer,
                retrieved_contexts=resp.contexts,
                reference=truth,
            )
        )

    if skipped:
        logger.warning("Not judged, no answer or context: %s", "; ".join(skipped))

    return EvaluationDataset(samples=samples), len(samples)


def run_evaluation(
    pipeline_responses,
    ground_truths: list[str],
    evaluator_llm,
    evaluator_embeddings,
    max_workers: int = 1,
    timeout: int = 300,
) -> dict:
    """
    Run RAGAS evaluation and return a scores dictionary.

    Args:
        pipeline_responses:  List of PipelineResponse objects.
        ground_truths:        Ground truth strings matching pipeline_responses.
        evaluator_llm:       RAGAS-wrapped Ollama LLM for metric computation.
        evaluator_embeddings: RAGAS-wrapped Ollama embeddings.
        max_workers:         Maximum concurrent RAGAS jobs.
        timeout:             Per-job timeout in seconds.

    Returns:
        Dict with keys: faithfulness, answer_relevancy, context_recall.
        Scores are floats in [0, 1]; None if the judge gave no usable verdict.
        "judged" counts the samples behind each average.
    """
    from ragas import evaluate
    from ragas.metrics import AnswerRelevancy, ContextRecall, Faithfulness
    from ragas.run_config import RunConfig

    dataset, included = build_evaluation_dataset(pipeline_responses, ground_truths)

    if included == 0:
        logger.warning("No evaluable samples (all returned no relevant documents).")
        return {
            "faithfulness": None,
            "answer_relevancy": None,
            "context_recall": None,
            "evaluated_samples": 0,
        }

    logger.info("Running RAGAS evaluation on %d samples...", included)

    result = evaluate(
        dataset=dataset,
        metrics=[Faithfulness(), AnswerRelevancy(), ContextRecall()],
        llm=evaluator_llm,
        embeddings=evaluator_embeddings,
        run_config=RunConfig(max_workers=max_workers, timeout=timeout),
    )

    scores = result.to_pandas()
    names = ("faithfulness", "answer_relevancy", "context_recall")

    def mean(name: str) -> float | None:
        value = float(scores[name].mean())  # samples without a verdict are NaN and ignored
        return None if math.isnan(value) else value

    return {
        **{name: mean(name) for name in names},
        "evaluated_samples": included,
        "judged": {name: int(scores[name].count()) for name in names},
    }


def format_report(checks: dict, scores: dict | None) -> None:
    """Print the results."""
    print("\nAnswers")
    print(
        f"  Correct:                {checks['in_scope_correct']} / {checks['in_scope_questions']}"
    )
    print(
        f"  Answered:               {checks['in_scope_answered']} / {checks['in_scope_questions']}"
    )
    print(
        f"  Off-topic declined:     {checks['out_of_scope_declined']}"
        f" / {checks['out_of_scope_questions']}"
    )
    print(
        f"  Follow-ups correct:     {checks['follow_up_correct']} / {checks['follow_up_questions']}"
    )
    print(f"  Median latency:         {checks['median_latency_ms']} ms")
    for question in checks["missing_facts"] + checks["follow_up_missing_facts"]:
        print(f"  Missing fact:           {question}")

    if scores is None:
        return
    print(f"\nRAGAS ({scores['evaluated_samples']} answers)")
    for name, target in TARGETS.items():
        value = scores.get(name)
        judged = scores.get("judged", {}).get(name, 0)
        shown = "no verdict" if value is None else f"{value:.3f}"
        print(f"  {name:<22}  {shown:<10}  target {target:.2f}, judged {judged}")


def save_results(checks: dict, scores: dict | None, config: dict, responses, out_path) -> None:
    """Write the summary and every answer to a JSON file."""
    payload = {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": config,
        "answers": checks,
        "ragas": scores,
        "per_question": [
            {
                "question": r.question,
                "answer": r.answer,
                "declined": not r.has_answer,
                "context_chunks_used": r.context_chunks_used,
                "latency_ms": round(r.latency_ms),
            }
            for r in responses
        ],
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
    out_path.write_text(text + "\n", encoding="utf-8")
    print(f"\nSaved to {out_path}")
