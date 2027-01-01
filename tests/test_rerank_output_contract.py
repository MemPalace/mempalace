"""Classifier output boundaries, through the actual reranking/fallback path."""

from copy import deepcopy

import numpy as np
import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace

from mempalace import rerank, searcher
from mempalace.embedding import _prepare_tokenizer


def _runner(outputs, batch_size=32):
    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "q": 1, "doc": 2}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer = _prepare_tokenizer(tokenizer, max_length=512)
    model = rerank.CrossEncoderReranker("test/classifier", batch_size=batch_size)
    model._tokenizer = tokenizer

    class Session:
        def __init__(self):
            self.outputs = iter(outputs)
            self.calls = 0

        def run(self, names, feeds):
            self.calls += 1
            return [np.asarray(next(self.outputs), dtype=np.float32)]

    model._session = Session()
    return model


def _hits(count=2):
    return [
        {
            "id": str(i),
            "text": f"doc {i}\nExact original words — including qualification.",
            "source_file": f"source-{i}.md",
            "wing": "history",
            "room": "corrections",
            "also_in": [{"source_file": f"copy-{i}.md"}],
        }
        for i in range(count)
    ]


def _apply(monkeypatch, model, hits, n_results=2):
    monkeypatch.setattr(searcher, "_resolve_rerank_settings", lambda: (True, 40))
    monkeypatch.setattr(rerank, "get_reranker", lambda: model)
    stats = {}
    result = searcher._apply_cross_encoder_rerank(hits, "q", n_results, stats=stats)
    return result, stats


def test_binary_logits_rank_class_preference_not_positive_column():
    model = _runner([[[100, 99], [0, 1]]])
    hits = _hits()
    before = deepcopy(hits)
    result = model.rerank("q", hits, 2)
    assert [h["id"] for h in result] == ["1", "0"]
    assert [h["rerank_score"] for h in result] == [1, -1]
    assert [{k: v for k, v in h.items() if k != "rerank_score"} for h in result] == before[::-1]


def test_binary_scores_are_invariant_to_each_rows_shared_offset():
    # Adding the same constant to both classes leaves softmax unchanged.
    rng = np.random.default_rng(3132)
    logits = rng.normal(size=(100, 2))
    shifted = logits + rng.uniform(-1000, 1000, size=(100, 1))
    original = rerank._extract_relevance_logits(logits, 100)
    actual = rerank._extract_relevance_logits(shifted, 100)
    assert actual == pytest.approx(original)
    assert np.argsort(actual).tolist() == np.argsort(logits[:, 1] - logits[:, 0]).tolist()


@pytest.mark.parametrize("count", [1, 2, 32, 33])
@pytest.mark.parametrize("shape", ["vector", "single", "binary"])
def test_supported_classifier_shapes_keep_one_score_per_candidate(count, shape):
    margins = np.arange(count, dtype=float) - 2
    if shape == "vector":
        output = margins
    elif shape == "single":
        output = margins[:, None]
    else:
        output = np.column_stack([np.full(count, 100), 100 + margins])
    assert rerank._extract_relevance_logits(output, count) == margins.tolist()


@pytest.mark.parametrize(
    "shape",
    [(), (1,), (3,), (1, 2), (4, 1), (2, 0), (2, 3), (2, 2, 2), (2, 1, 1)],
)
def test_malformed_output_falls_back_without_changing_sources(monkeypatch, shape):
    output = (
        np.arange(max(1, int(np.prod(shape)))).reshape(shape) if 0 not in shape else np.empty(shape)
    )
    model = _runner([output])
    hits = _hits()
    before = deepcopy(hits)
    result, stats = _apply(monkeypatch, model, hits)
    assert stats == {"rerank_fallback": "ValueError"}
    assert result == before
    assert hits == before


def test_bad_later_batch_does_not_publish_partial_scores(monkeypatch):
    model = _runner([[[20], [10]], [[[1, 2]], [[3, 4]]]], batch_size=2)
    hits = _hits(4)
    before = deepcopy(hits)
    result, stats = _apply(monkeypatch, model, hits)
    assert model._session.calls == 2
    assert stats == {"rerank_fallback": "ValueError"}
    assert result == before[:2]
    assert hits == before


@pytest.mark.parametrize("scores", [[1], [1, 2, 3]])
def test_wrong_score_count_cannot_drop_candidates_or_mutate_them(monkeypatch, scores):
    model = _runner([])
    monkeypatch.setattr(model, "score", lambda *args: scores)
    hits = _hits()
    before = deepcopy(hits)
    result, stats = _apply(monkeypatch, model, hits)
    assert stats == {"rerank_fallback": "ValueError"}
    assert result == before
    assert hits == before


def test_binary_ties_preserve_incoming_order():
    model = _runner([[[-10, -9], [100, 101]]])
    assert [h["id"] for h in model.rerank("q", _hits(), 2)] == ["0", "1"]


def test_partial_last_batch_keeps_all_candidates_and_global_score_order():
    model = _runner([[[100, 101], [0, 3]], [[-10, -8]]], batch_size=2)
    result = model.rerank("q", _hits(3), 3)
    assert [h["id"] for h in result] == ["1", "2", "0"]
    assert model._session.calls == 2
