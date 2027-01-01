"""Offline tests for the benchmarks' LLM rerank on the OpenAI-compatible branch."""

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

_BENCH_DIR = Path(__file__).parents[1] / "benchmarks"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_rerank_test", _BENCH_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


longmemeval_bench = _load("longmemeval_bench")
locomo_bench = _load("locomo_bench")


class _Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub_reply(monkeypatch, message, finish_reason):
    body = json.dumps({"choices": [{"message": message, "finish_reason": finish_reason}]})
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, timeout=None: _Reply(body.encode("utf-8"))
    )


def _rerank_longmemeval():
    corpus = [f"session {i}" for i in range(10)]
    return longmemeval_bench.llm_rerank(
        "q", list(range(10)), corpus, [str(i) for i in range(10)], "", backend="ollama"
    )


def _rerank_locomo():
    ids = [f"s{i}" for i in range(10)]
    return locomo_bench.llm_rerank_locomo(
        "q", ids, [f"doc {i}" for i in range(10)], "", backend="ollama"
    ), ids


@pytest.mark.parametrize(
    "message",
    [
        {"content": "", "reasoning": "Candidates 1 through 10... maybe 7"},
        {"content": "Passage 7 looks rele"},
    ],
)
def test_cut_off_reply_leaves_ranking_unchanged(monkeypatch, message):
    _stub_reply(monkeypatch, message, "length")

    assert _rerank_longmemeval() == list(range(10))
    reranked, ids = _rerank_locomo()
    assert reranked == ids


def test_complete_reply_still_promotes_pick(monkeypatch):
    _stub_reply(monkeypatch, {"content": "", "reasoning": "The answer is 7"}, "stop")

    assert _rerank_longmemeval()[0] == 6
    reranked, _ids = _rerank_locomo()
    assert reranked[0] == "s6"
