"""Unit tests for the evaluation checks that need no judge model."""

import json

import pytest

from app.core.prompts import INSUFFICIENT_CONTEXT_ANSWER, NO_DOCUMENTS_ANSWER
from evaluation.metrics import (
    check_answers,
    contains_facts,
    load_follow_ups,
    load_samples,
    save_results,
)
from evaluation.pipeline_client import PipelineResponse
from scripts.seed_demo_data import MANUAL_SECTIONS


def make_response(answer: str, question: str = "Q?") -> PipelineResponse:
    return PipelineResponse(
        question=question,
        answer=answer,
        contexts=["chunk"],
        citations=[],
        retrieval_count=1,
        context_chunks_used=1,
        latency_ms=12.3,
        request_id="req-1",
    )


@pytest.mark.parametrize("answer", [NO_DOCUMENTS_ANSWER, INSUFFICIENT_CONTEXT_ANSWER, "  "])
def test_declined_or_empty_answer_is_not_an_answer(answer):
    assert make_response(answer).has_answer is False


@pytest.mark.parametrize(
    ("answer", "facts", "expected"),
    [
        ("The torque is 45 Nm.", [["45"]], True),
        ("The torque is 45.", [["45"]], True),
        ("It runs at 1450 RPM.", [["45"]], False),
        ("Set it to 2,500 bar.", [["500"]], False),
        ("Every 2,000 hours or annually.", [["2000", "2,000"], ["annual"]], True),
        ("Every 2000 hours.", [["2000", "2,000"], ["annual"]], False),
        ("Use iso vg 46 oil.", [["VG 46"]], True),
    ],
)
def test_contains_facts(answer, facts, expected):
    assert contains_facts(answer, facts) is expected


def test_check_answers_counts_each_outcome():
    samples = [
        {"in_scope": True, "required_facts": [["120"]]},
        {"in_scope": True, "required_facts": [["120"]]},
        {"in_scope": True, "required_facts": [["120"]]},
        {"in_scope": False},
        {"in_scope": False},
    ]
    responses = [
        make_response("120 litres."),
        make_response("80 litres.", question="wrong value"),
        make_response(NO_DOCUMENTS_ANSWER, question="declined"),
        make_response(NO_DOCUMENTS_ANSWER),
        make_response("Paris."),
    ]

    checks = check_answers(responses, samples)

    assert checks["in_scope_answered"] == 2
    assert checks["in_scope_correct"] == 1
    assert checks["missing_facts"] == ["wrong value", "declined"]
    assert checks["out_of_scope_declined"] == 1


def test_reference_answers_contain_their_own_facts():
    """The benchmark itself must be consistent."""
    for sample in load_samples():
        if sample["in_scope"]:
            assert contains_facts(sample["ground_truth"], sample["required_facts"]), sample


def test_follow_up_facts_are_in_the_demo_manual():
    """Each expected fact must be on the page that the benchmark names."""
    for query in load_follow_ups():
        page = MANUAL_SECTIONS[query["page"] - 1]
        assert contains_facts(page, query["required_facts"]), query


def test_results_are_valid_json(tmp_path):
    samples = [{"in_scope": True, "required_facts": [["45"]]}]
    responses = [make_response("45 Nm")]
    out = tmp_path / "results" / "answers.json"

    save_results(check_answers(responses, samples), None, {}, responses, out)

    assert json.loads(out.read_text(encoding="utf-8"))["answers"]["in_scope_correct"] == 1
