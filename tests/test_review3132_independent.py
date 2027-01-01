"""Independent PR3132 regression probes: no downloaded models or hosted calls."""

from copy import deepcopy
from unittest.mock import patch

import numpy as np

from mempalace import rerank, searcher
from mempalace.embedding import _prepare_tokenizer


def _reranker_with_logits(logits):
    """Use the real score/rerank path with a deterministic classifier output."""
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "q": 1, "a": 2, "b": 3}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer = _prepare_tokenizer(tokenizer, max_length=512)
    r = rerank.CrossEncoderReranker("review/custom-binary", batch_size=32)
    r._tokenizer = tokenizer

    class Session:
        def run(self, names, feeds):
            assert feeds["input_ids"].shape[0] == len(logits)
            return [np.asarray(logits, dtype=np.float32)]

    r._session = Session()
    return r


def test_binary_classifier_ranks_relevance_probability_not_raw_positive_logit():
    # A votes more strongly for irrelevant; B votes more strongly for relevant.
    r = _reranker_with_logits([[100.0, 99.0], [0.0, 1.0]])
    hits = [{"id": "irrelevant", "text": "a"}, {"id": "relevant", "text": "b"}]
    ranked = r.rerank("q", hits, top_k=2)
    assert [h["id"] for h in ranked] == ["relevant", "irrelevant"]


def test_hidden_state_output_refuses_and_preserves_hybrid_fallback(monkeypatch):
    # A base transformer emits [batch, tokens, hidden], not classifier logits.
    r = _reranker_with_logits([[[1.0, 2.0], [3.0, 4.0]], [[9.0, 8.0], [7.0, 6.0]]])
    monkeypatch.setattr(searcher, "_resolve_rerank_settings", lambda: (True, 40))
    monkeypatch.setattr(rerank, "get_reranker", lambda: r)
    hits = [{"id": "original-first", "text": "a"}, {"id": "original-second", "text": "b"}]
    before = deepcopy(hits)
    stats = {}
    result = searcher._apply_cross_encoder_rerank(hits, "q", 2, stats=stats)
    assert "rerank_fallback" in stats, (result, stats)
    assert result == before


def test_inference_failure_preserves_source_fields_and_order(monkeypatch):
    r = _reranker_with_logits([[1.0], [2.0]])
    monkeypatch.setattr(r._session, "run", lambda *a: (_ for _ in ()).throw(RuntimeError("probe")))
    monkeypatch.setattr(searcher, "_resolve_rerank_settings", lambda: (True, 40))
    monkeypatch.setattr(rerank, "get_reranker", lambda: r)
    hits = [
        {"id": "a", "text": "a\nexact", "source_path": "/a", "also_in": [{"source_path": "/b"}]},
        {"id": "b", "text": "b", "source_path": "/c"},
    ]
    before = deepcopy(hits)
    stats = {}
    assert searcher._apply_cross_encoder_rerank(hits, "q", 2, stats=stats) == before
    assert stats == {"rerank_fallback": "RuntimeError"}


def test_single_logit_path_keeps_content_and_correct_order(monkeypatch):
    r = _reranker_with_logits([[1.0], [2.0]])
    hits = [
        {"id": "a", "text": "a", "source_path": "/a"},
        {"id": "b", "text": "b", "source_path": "/b"},
    ]
    original = deepcopy(hits)
    ranked = r.rerank("q", hits, 2)
    assert [h["id"] for h in ranked] == ["b", "a"]
    assert [{k: v for k, v in h.items() if k != "rerank_score"} for h in ranked] == original[::-1]


def test_disabled_path_never_constructs_model(monkeypatch):
    monkeypatch.setattr(searcher, "_resolve_rerank_settings", lambda: (False, 40))
    with patch.object(rerank, "get_reranker", side_effect=AssertionError("must not load")):
        hits = [{"text": "untouched", "id": "a"}]
        assert searcher._apply_cross_encoder_rerank(hits, "q", 1) == hits
