"""Long source passages must not be silently reranked from incomplete pairs."""

import json
from copy import deepcopy

import numpy as np
import pytest
from tokenizers import Tokenizer

from mempalace import rerank, searcher


def _runner(max_length=16, batch_size=32):
    vocab = {
        w: i for i, w in enumerate(["[PAD]", "[UNK]", "[CLS]", "[SEP]", "q", "doc", "yes", "no"])
    }
    # Built from tokenizer.json, the format tokenizers 0.x and 1.x both load:
    # 1.0 changed the TemplateProcessing constructor.
    cls, sep = ({"SpecialToken": {"id": t, "type_id": 0}} for t in ("[CLS]", "[SEP]"))
    first, second = ({"Sequence": {"id": s, "type_id": i}} for i, s in enumerate("AB"))
    tokenizer = Tokenizer.from_str(
        json.dumps(
            {
                "version": "1.0",
                "truncation": None,
                "padding": None,
                "added_tokens": [],
                "normalizer": None,
                "pre_tokenizer": {"type": "Whitespace"},
                "post_processor": {
                    "type": "TemplateProcessing",
                    "single": [cls, first, sep],
                    "pair": [
                        cls,
                        first,
                        sep,
                        second,
                        {"SpecialToken": {"id": "[SEP]", "type_id": 1}},
                    ],
                    "special_tokens": {
                        t: {"id": t, "ids": [vocab[t]], "tokens": [t]} for t in ("[CLS]", "[SEP]")
                    },
                },
                "decoder": None,
                "model": {"type": "WordLevel", "vocab": vocab, "unk_token": "[UNK]"},
            }
        )
    )
    model = rerank.CrossEncoderReranker(
        "test/classifier", max_length=max_length, batch_size=batch_size
    )
    model._tokenizer = rerank._prepare_pair_tokenizer(tokenizer, max_length)

    class Session:
        calls = 0

        def run(self, names, feeds):
            self.calls += 1
            count = len(feeds["input_ids"])
            return [np.arange(count, dtype=np.float32).reshape(count, 1)]

    model._session = Session()
    return model


def _apply(monkeypatch, model, query, hits):
    monkeypatch.setattr(searcher, "_resolve_rerank_settings", lambda: (True, 40))
    monkeypatch.setattr(rerank, "get_reranker", lambda: model)
    stats = {}
    result = searcher._apply_cross_encoder_rerank(hits, query, len(hits), stats=stats)
    return result, stats


@pytest.mark.parametrize("max_length", [16, 32, 256, 512])
def test_opposite_late_decisions_cannot_be_scored_as_identical_prefixes(monkeypatch, max_length):
    model = _runner(max_length)
    prefix = "doc " * (max_length + 5)
    hits = [{"id": "accepted", "text": prefix + "yes"}, {"id": "rejected", "text": prefix + "no"}]
    before = deepcopy(hits)
    encodings = model._tokenizer.encode_batch([("q", h["text"]) for h in hits])
    assert encodings[0].ids == encodings[1].ids
    assert all(len(e.ids) > max_length for e in encodings)
    result, stats = _apply(monkeypatch, model, "q", hits)
    assert stats == {"rerank_fallback": "RerankInputTruncatedError"}
    assert result == before
    assert hits == before
    assert model._session.calls == 0


@pytest.mark.parametrize("extra_tokens", [0, 1])
def test_exact_pair_budget_boundary(monkeypatch, extra_tokens):
    model = _runner(16)
    # Three special tokens + one query token leave exactly twelve document tokens.
    hits = [{"id": "a", "text": "doc " * (12 + extra_tokens)}]
    result, stats = _apply(monkeypatch, model, "q", hits)
    if extra_tokens:
        assert stats == {"rerank_fallback": "RerankInputTruncatedError"}
        assert model._session.calls == 0
        assert "rerank_score" not in result[0]
    else:
        assert stats == {}
        assert model._session.calls == 1
        assert result[0]["rerank_score"] == 0


def test_long_query_also_refuses_incomplete_pair(monkeypatch):
    model = _runner()
    hits = [{"text": "doc"}]
    result, stats = _apply(monkeypatch, model, "q " * 20, hits)
    assert stats == {"rerank_fallback": "RerankInputTruncatedError"}
    assert result == [{"text": "doc"}]
    assert model._session.calls == 0


def test_overflow_in_later_batch_preserves_all_candidates(monkeypatch):
    model = _runner(batch_size=2)
    hits = [{"id": str(i), "text": "doc"} for i in range(3)]
    hits[-1]["text"] = "doc " * 25
    before = deepcopy(hits)
    result, stats = _apply(monkeypatch, model, "q", hits)
    assert stats == {"rerank_fallback": "RerankInputTruncatedError"}
    assert model._session.calls == 1
    assert result == before
    assert hits == before


def test_short_inputs_still_rerank(monkeypatch):
    model = _runner()
    hits = [{"id": "a", "text": "doc yes"}, {"id": "b", "text": "doc no"}]
    result, stats = _apply(monkeypatch, model, "q", hits)
    assert stats == {}
    assert [h["id"] for h in result] == ["b", "a"]
    assert model._session.calls == 1


def test_truncation_warning_does_not_log_private_content(monkeypatch, caplog):
    model = _runner()
    secret = "PRIVATE-MARKER-DO-NOT-LOG"
    hits = [{"text": secret + " doc" * 25}]
    _apply(monkeypatch, model, "q", hits)
    assert "RerankInputTruncatedError" in caplog.text
    assert secret not in caplog.text


def test_truncation_warning_names_the_setting_not_a_broken_install(monkeypatch, caplog):
    model = _runner()
    _apply(monkeypatch, model, "q", [{"text": "doc " * 25}])
    assert "rerank_max_length" in caplog.text
    assert "unavailable" not in caplog.text
