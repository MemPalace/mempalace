"""Offline tests for the LongMemEval benchmark's retrieval metrics."""

import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).parents[1] / "benchmarks" / "longmemeval_bench.py"
_SPEC = importlib.util.spec_from_file_location("longmemeval_benchmark_metrics", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
longmemeval_bench = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = longmemeval_bench
_SPEC.loader.exec_module(longmemeval_bench)

_CORPUS_IDS = ["answer-a", "unrelated", "answer-b", "answer-c"]
_CORRECT_IDS = {"answer-a", "answer-b", "answer-c"}


@pytest.mark.parametrize("rankings", [[0, 1], [0], [0, 1, 2, 3]])
def test_ndcg_penalizes_unretrieved_evidence(rankings):
    # Three relevant documents exist, so an ideal top-2 contains two of them.
    expected = 1.0 / (1.0 + 1.0 / math.log2(3))

    assert longmemeval_bench.ndcg(rankings, _CORRECT_IDS, _CORPUS_IDS, 2) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("rankings", "k", "expected"),
    [
        ([2, 0, 3, 1], 3, 1.0),
        ([2, 0, 1, 3], 2, 1.0),
        ([0, 2, 3, 1], 10, 1.0),
        ([1, 0, 2, 3], 1, 0.0),
        (
            [1, 0, 2, 3],
            3,
            (1.0 / math.log2(3) + 0.5) / (1.0 + 1.0 / math.log2(3) + 0.5),
        ),
        ([1], 2, 0.0),
        ([], 2, 0.0),
        ([0, 2, 3, 1], 0, 0.0),
    ],
)
def test_ndcg_rank_discounts_and_cutoffs(rankings, k, expected):
    assert longmemeval_bench.ndcg(rankings, _CORRECT_IDS, _CORPUS_IDS, k) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("correct_ids", "expected"),
    [
        ({"answer-a", "absent"}, 1.0),
        ({"absent"}, 0.0),
        (set(), 0.0),
    ],
)
def test_ndcg_ideal_only_counts_relevant_documents_in_corpus(correct_ids, expected):
    assert longmemeval_bench.ndcg([0, 1], correct_ids, _CORPUS_IDS, 2) == expected


def test_ndcg_empty_corpus():
    assert longmemeval_bench.ndcg([], {"absent"}, [], 2) == 0.0


def test_evaluate_retrieval_propagates_corrected_ndcg():
    recall_any, recall_all, ndcg = longmemeval_bench.evaluate_retrieval(
        [0, 1], _CORRECT_IDS, _CORPUS_IDS, 2
    )

    assert recall_any == 1.0
    assert recall_all == 0.0
    assert ndcg == pytest.approx(1.0 / (1.0 + 1.0 / math.log2(3)))


def test_missing_turn_targets_do_not_count_as_complete_retrieval():
    # A session without indexed turns leaves the turn-level target set empty.
    assert longmemeval_bench.evaluate_retrieval([0], set(), _CORPUS_IDS, 5) == (0.0, 0.0, 0.0)


@pytest.fixture
def run_with_partial_hit(monkeypatch, tmp_path):
    # Only one of the two required sessions makes it into the ranking.
    def retrieve(entry, granularity):
        return [0, 1], [""] * 4, _CORPUS_IDS, [""] * 4

    monkeypatch.setattr(longmemeval_bench, "build_palace_and_retrieve", retrieve)
    question = {
        "question_id": "q1",
        "question_type": "multi-session",
        "question": "Which two books were discussed?",
        "answer": "Book A and book B",
        "answer_session_ids": ["answer-a", "answer-b"],
    }
    abstention = {**question, "question_id": "q2_abs", "answer_session_ids": ["answer-a"]}
    data = tmp_path / "questions.json"
    data.write_text(json.dumps([question, abstention]))
    log = tmp_path / "results.jsonl"

    def run(**kwargs):
        longmemeval_bench.run_benchmark(data, out_file=log, **kwargs)
        return [json.loads(line) for line in log.read_text().splitlines()]

    return run


def test_retrieval_summary_and_log_distinguish_partial_hits(run_with_partial_hit, capsys):
    rows = run_with_partial_hit()
    assert [r["question_id"] for r in rows] == ["q1", "q2_abs"]

    # LongMemEval's print_retrieval_metrics.py reads these keys from the JSONL.
    for level, cutoffs in (("session", (5, 10)), ("turn", (5, 10, 50))):
        metrics = rows[0]["retrieval_results"]["metrics"][level]
        for k in cutoffs:
            assert metrics[f"recall_any@{k}"] == 1.0
            assert metrics[f"recall_all@{k}"] == 0.0
            assert metrics[f"ndcg_any@{k}"] == pytest.approx(1 / (1 + 1 / math.log2(3)))

    # The abstention would have full recall, but must not affect either breakdown.
    assert rows[1]["retrieval_results"]["metrics"]["session"]["recall_all@5"] == 1.0
    output = " ".join(capsys.readouterr().out.split())
    assert "q1 R@5=0 R@10=0 Hit@5=1" in output
    assert output.count("Recall@ 5: 0.000 Hit@ 5: 1.000 NDCG@ 5: 0.613") == 2
    assert "multi-session R@10=0.000 Hit@10=1.000 (n=1)" in output


def test_all_abstention_slice_still_writes_log(run_with_partial_hit, capsys):
    rows = run_with_partial_hit(skip=1)
    assert [r["question_id"] for r in rows] == ["q2_abs"]
    output = capsys.readouterr().out
    assert "No questions to score" in output
    assert "Recall@" not in output
