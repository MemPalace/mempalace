"""Tests for the opt-in local ONNX cross-encoder reranker."""

from __future__ import annotations

import json
import math
import sys
import types
from dataclasses import dataclass

import numpy as np
import pytest

from mempalace import embedding, hub_client, rerank, searcher
from mempalace.config import (
    DEFAULT_RERANK_ENABLED,
    DEFAULT_RERANK_MAX_LENGTH,
    DEFAULT_RERANK_MODEL,
    DEFAULT_RERANK_POOL,
    MempalaceConfig,
)


@dataclass
class _FakeEncoding:
    ids: list[int]
    attention_mask: list[int]
    type_ids: list[int]


class _FakeTokenizer:
    def __init__(self, path: str):
        self.path = path
        self.truncation_max_length: int | None = None
        self.padding_enabled = False
        self.calls: list[list[tuple[str, str]]] = []

    @classmethod
    def from_file(cls, path: str) -> _FakeTokenizer:
        return cls(path)

    def enable_truncation(self, *, max_length: int) -> None:
        self.truncation_max_length = max_length

    def enable_padding(self) -> None:
        self.padding_enabled = True

    def encode_batch(self, pairs: list[tuple[str, str]]) -> list[_FakeEncoding]:
        self.calls.append(list(pairs))
        out = []
        for q, d in pairs:
            # Encode document length into ids so fake sessions can inspect batch items.
            token_val = len(d) + len(q)
            out.append(
                _FakeEncoding(
                    ids=[101, token_val, 102], attention_mask=[1, 1, 1], type_ids=[0, 1, 1]
                )
            )
        return out


class _FakeInput:
    def __init__(self, name: str):
        self.name = name


class _FakeSessionOptions:
    def __init__(self):
        self.log_severity_level = None
        self.graph_optimization_level = None
        self.enable_cpu_mem_arena = True
        self.intra_op_num_threads = 0


class _FakeGraphOpt:
    ORT_ENABLE_ALL = 99


def _install_fake_onnx_stack(
    monkeypatch,
    *,
    score_fn=None,
    include_token_type_ids: bool = True,
    download_fn=None,
    output_cols: int = 1,
):
    """Stub ``onnxruntime``, ``tokenizers``, and ``huggingface_hub`` offline."""
    created_sessions = []
    downloads = []

    class _FakeSession:
        def __init__(self, model_path, *, sess_options=None, providers=None):
            self.model_path = model_path
            self.sess_options = sess_options
            self.providers = list(providers or [])
            self.run_calls = []
            created_sessions.append(self)

        def get_inputs(self):
            names = ["input_ids", "attention_mask"]
            if include_token_type_ids:
                names.append("token_type_ids")
            return [_FakeInput(n) for n in names]

        def run(self, _output_names, feeds):
            self.run_calls.append(feeds)
            batch_len = int(feeds["input_ids"].shape[0])
            if score_fn is not None:
                vals = score_fn(feeds)
            else:
                vals = [float(i + 1) for i in range(batch_len)]
            arr = np.asarray(vals, dtype=np.float32)
            if output_cols == 2:
                arr = np.stack([-arr, arr], axis=1)
            else:
                arr = arr.reshape(batch_len, 1)
            return [arr]

    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.SessionOptions = _FakeSessionOptions
    fake_ort.GraphOptimizationLevel = _FakeGraphOpt
    fake_ort.InferenceSession = _FakeSession
    fake_ort.get_available_providers = lambda: ["CPUExecutionProvider"]

    fake_tok = types.ModuleType("tokenizers")
    fake_tok.Tokenizer = _FakeTokenizer

    def _default_download(repo, filename, **kwargs):
        downloads.append((repo, filename, kwargs))
        return f"/fake-cache/{repo}/{filename}"

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.hf_hub_download = download_fn or _default_download

    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(sys.modules, "tokenizers", fake_tok)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)
    return created_sessions, downloads


# ── Model resolution ──────────────────────────────────────────────────────────


def test_resolve_rerank_model_presets_and_canonical_repos():
    for preset, expected in rerank.RERANK_MODEL_PRESETS.items():
        repo, rev, onnx_file = rerank.resolve_rerank_model(preset)
        assert (repo, rev, onnx_file) == expected
        assert len(rev) == 40
        assert rerank.resolve_rerank_model(preset.upper()) == expected
        assert rerank.resolve_rerank_model(repo) == expected


def test_resolve_rerank_model_custom_repo_and_errors():
    assert rerank.resolve_rerank_model("acme/custom-reranker") == (
        "acme/custom-reranker",
        None,
        None,
    )
    for bad in ("", "   ", "unknown-preset", "a/b/c", "/only-name", "only-org/"):
        with pytest.raises(ValueError):
            rerank.resolve_rerank_model(bad)


# ── Config & hub fingerprint ──────────────────────────────────────────────────


def test_rerank_config_defaults_and_precedence(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg = MempalaceConfig(config_dir=str(cfg_dir))
    assert cfg.rerank_enabled is DEFAULT_RERANK_ENABLED is False
    assert cfg.rerank_model == DEFAULT_RERANK_MODEL == "minilm-l6"
    assert cfg.rerank_pool == DEFAULT_RERANK_POOL == 40
    assert cfg.rerank_max_length == DEFAULT_RERANK_MAX_LENGTH == 256

    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "rerank_enabled": True,
                "rerank_model": "minilm-l2",
                "rerank_pool": 60,
                "rerank_max_length": 384,
            }
        ),
        encoding="utf-8",
    )
    cfg_file = MempalaceConfig(config_dir=str(cfg_dir))
    assert cfg_file.rerank_enabled is True
    assert cfg_file.rerank_model == "minilm-l2"
    assert cfg_file.rerank_pool == 60
    assert cfg_file.rerank_max_length == 384

    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "0")
    monkeypatch.setenv("MEMPALACE_RERANK_MODEL", "acme/other")
    monkeypatch.setenv("MEMPALACE_RERANK_POOL", "25")
    monkeypatch.setenv("MEMPALACE_RERANK_MAX_LENGTH", "128")
    cfg_env = MempalaceConfig(config_dir=str(cfg_dir))
    assert cfg_env.rerank_enabled is False
    assert cfg_env.rerank_model == "acme/other"
    assert cfg_env.rerank_pool == 25
    assert cfg_env.rerank_max_length == 128


def test_rerank_config_clamps_and_tolerates_bad_values(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "rerank_enabled": "maybe",
                "rerank_pool": -5,
                "rerank_max_length": "not-an-int",
            }
        ),
        encoding="utf-8",
    )
    cfg = MempalaceConfig(config_dir=str(cfg_dir))
    assert cfg.rerank_enabled is False
    assert cfg.rerank_pool == DEFAULT_RERANK_POOL
    assert cfg.rerank_max_length == DEFAULT_RERANK_MAX_LENGTH

    monkeypatch.setenv("MEMPALACE_RERANK_POOL", "9999")
    monkeypatch.setenv("MEMPALACE_RERANK_MAX_LENGTH", "4")
    clamped = MempalaceConfig(config_dir=str(cfg_dir))
    assert clamped.rerank_pool == 500
    assert clamped.rerank_max_length == 32

    monkeypatch.setenv("MEMPALACE_RERANK_MAX_LENGTH", "4096")
    assert MempalaceConfig(config_dir=str(cfg_dir)).rerank_max_length == 512


def test_rerank_settings_affect_hub_fingerprint_and_local_gate(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    palace_dir = tmp_path / "palace"

    base = MempalaceConfig(
        config_dir=str(cfg_dir), palace_path=str(palace_dir)
    ).search_config_fingerprint

    for env_name, val in (
        ("MEMPALACE_RERANK_ENABLED", "1"),
        ("MEMPALACE_RERANK_MODEL", "minilm-l2"),
        ("MEMPALACE_RERANK_POOL", "80"),
        ("MEMPALACE_RERANK_MAX_LENGTH", "192"),
    ):
        monkeypatch.setenv(env_name, val)
        assert hub_client.search_settings_overridden() is True
        fp = MempalaceConfig(
            config_dir=str(cfg_dir), palace_path=str(palace_dir)
        ).search_config_fingerprint
        assert fp != base
        monkeypatch.delenv(env_name)


# ── CrossEncoderReranker unit behavior ────────────────────────────────────────


def test_cross_encoder_lazy_loads_and_sets_session_options(monkeypatch):
    sessions, downloads = _install_fake_onnx_stack(monkeypatch)
    r = rerank.CrossEncoderReranker(model="minilm-l2", max_length=192, num_threads=2)
    assert sessions == []
    assert downloads == []
    assert r.score("q", []) == []
    assert sessions == []

    section_entered = []

    class _HookCtx:
        def __enter__(self):
            section_entered.append("enter")

        def __exit__(self, *args):
            section_entered.append("exit")

    embedding.set_embedding_section_hook(_HookCtx)
    try:
        scores = r.score("hello", ["doc a", "doc b"])
    finally:
        embedding.set_embedding_section_hook(None)

    assert scores == [1.0, 2.0]
    assert section_entered == ["enter", "exit"]
    assert len(sessions) == 1
    sess = sessions[0]
    assert sess.sess_options.enable_cpu_mem_arena is False
    assert sess.sess_options.intra_op_num_threads == 2
    assert "token_type_ids" in sess.run_calls[0]
    assert downloads[0][0] == "cross-encoder/ms-marco-MiniLM-L-2-v2"
    assert downloads[0][1] == "onnx/model.onnx"
    assert downloads[0][2]["revision"] == rerank.RERANK_MODEL_PRESETS["minilm-l2"][1]


def test_cross_encoder_custom_repo_fallback_and_missing_error(monkeypatch):
    def _fallback_download(repo, filename, **kwargs):
        if filename == "onnx/model.onnx":
            raise FileNotFoundError("no onnx subdir")
        return f"/cache/{repo}/{filename}"

    sessions, _ = _install_fake_onnx_stack(
        monkeypatch,
        include_token_type_ids=False,
        download_fn=_fallback_download,
        output_cols=2,
    )
    r = rerank.CrossEncoderReranker(model="acme/custom-ce", batch_size=2)
    scores = r.score("query", ["d1", "d2", "d3"])
    # Binary logits use relevant-minus-irrelevant; batch_size=2 gives two runs.
    assert scores == [2.0, 4.0, 2.0]
    assert len(sessions[0].run_calls) == 2
    assert "token_type_ids" not in sessions[0].run_calls[0]

    def _always_fail(repo, filename, **kwargs):
        raise FileNotFoundError(filename)

    _install_fake_onnx_stack(monkeypatch, download_fn=_always_fail)
    r_bad = rerank.CrossEncoderReranker(model="acme/missing-ce")
    with pytest.raises(RuntimeError, match="Could not locate an ONNX model file"):
        r_bad.score("query", ["doc"])


def test_cross_encoder_rerank_orders_breaks_ties_and_handles_nan(monkeypatch):
    def _score_fn(_feeds):
        return [0.5, float("nan"), 2.0, 0.5]

    _install_fake_onnx_stack(monkeypatch, score_fn=_score_fn)
    r = rerank.CrossEncoderReranker(model="minilm-l2")

    candidates = [
        {"id": "first_tie", "text": "a"},
        {"id": "nan_doc", "text": "b"},
        {"id": "best", "text": "c"},
        {"id": "second_tie", "text": "d"},
    ]
    out = r.rerank("query", candidates, top_k=4)
    assert [c["id"] for c in out] == ["best", "first_tie", "second_tie", "nan_doc"]
    assert out[0]["rerank_score"] == 2.0
    assert out[1]["rerank_score"] == 0.5
    assert "rerank_score" not in out[3]
    assert r.rerank("query", candidates, top_k=0) == []
    assert r.rerank("query", [], top_k=5) == []


def test_get_reranker_respects_enabled_flag_and_caches_by_key(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    assert rerank.get_reranker(MempalaceConfig(config_dir=str(cfg_dir))) is None

    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "1")
    r1 = rerank.get_reranker(MempalaceConfig(config_dir=str(cfg_dir)))
    r2 = rerank.get_reranker(MempalaceConfig(config_dir=str(cfg_dir)))
    assert r1 is not None
    assert r1 is r2

    monkeypatch.setenv("MEMPALACE_RERANK_MODEL", "minilm-l2")
    r3 = rerank.get_reranker(MempalaceConfig(config_dir=str(cfg_dir)))
    assert r3 is not r1
    assert r3.repo == "cross-encoder/ms-marco-MiniLM-L-2-v2"


# ── Searcher integration (search_memories & CLI search) ───────────────────────


class _FakeReranker:
    def __init__(self, target_substring: str):
        self.target_substring = target_substring
        self.calls: list[tuple[str, int, int]] = []

    def rerank(self, query, candidates, top_k, text_key="text"):
        self.calls.append((query, len(candidates), top_k))
        scored = []
        for idx, c in enumerate(candidates):
            text = c.get(text_key) or ""
            score = 9.5 if self.target_substring in text else -1.0 - idx * 0.1
            c["rerank_score"] = round(score, 4)
            scored.append((score, -idx, c))
        scored.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        return [c for _, _, c in scored[:top_k]]


class _FakeCollection:
    def __init__(self, docs: list[str], dists: list[float]):
        self._docs = docs
        self._dists = dists
        self.last_n_results: int | None = None

    def query(self, *, query_texts, n_results, include, where=None):
        self.last_n_results = n_results
        k = min(n_results, len(self._docs))
        return {
            "ids": [[f"d{i}" for i in range(k)]],
            "documents": [self._docs[:k]],
            "metadatas": [
                [{"wing": "proj", "room": "notes", "source_file": f"f{i}.md"} for i in range(k)]
            ],
            "distances": [self._dists[:k]],
        }


def test_candidate_pool_limits_widens_only_when_rerank_enabled(monkeypatch):
    monkeypatch.delenv("MEMPALACE_RERANK_ENABLED", raising=False)
    assert searcher._candidate_pool_limits("vector", 5, False) == (20, 20)
    assert searcher._candidate_pool_limits("union", 5, False) == (15, 5)

    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "1")
    monkeypatch.setenv("MEMPALACE_RERANK_POOL", "45")
    assert searcher._candidate_pool_limits("vector", 5, False) == (45, 45)
    assert searcher._candidate_pool_limits("union", 5, False) == (45, 45)


def test_search_memories_promotes_hit_when_rerank_enabled(monkeypatch):
    docs = [f"generic chatter number {i}" for i in range(10)]
    docs[7] = "exact architectural decision about database failover"
    dists = [0.10 + i * 0.05 for i in range(10)]
    col = _FakeCollection(docs, dists)

    monkeypatch.setattr(searcher, "_open_search_collection", lambda *_, **__: (col, None))
    monkeypatch.setattr(
        searcher,
        "get_closets_collection",
        lambda *_, **__: (_ for _ in ()).throw(RuntimeError("no closets")),
    )
    monkeypatch.setattr(searcher, "_metric_for_collection", lambda _c: "cosine")

    # Disabled: original vector order, no rerank_score.
    res_off = searcher.search_memories("database failover", "/fake/palace", n_results=3)
    assert "rerank_score" not in res_off["results"][0]
    assert col.last_n_results == 12  # 3 * 4

    # Enabled: pool widened to rerank_pool and buried doc promoted to #1.
    fake = _FakeReranker("architectural decision")
    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "1")
    monkeypatch.setenv("MEMPALACE_RERANK_POOL", "30")
    monkeypatch.setattr(rerank, "get_reranker", lambda config=None: fake)

    res_on = searcher.search_memories("database failover", "/fake/palace", n_results=3)
    assert col.last_n_results == 30
    assert len(res_on["results"]) == 3
    assert "architectural decision" in res_on["results"][0]["text"]
    assert res_on["results"][0]["rerank_score"] == 9.5
    assert math.isfinite(res_on["results"][0]["rerank_score"])
    assert fake.calls == [("database failover", 10, 3)]


def test_search_memories_falls_back_gracefully_on_rerank_error(monkeypatch, caplog):
    docs = ["first hit", "second hit", "third hit"]
    dists = [0.1, 0.2, 0.3]
    col = _FakeCollection(docs, dists)

    monkeypatch.setattr(searcher, "_open_search_collection", lambda *_, **__: (col, None))
    monkeypatch.setattr(
        searcher,
        "get_closets_collection",
        lambda *_, **__: (_ for _ in ()).throw(RuntimeError("no closets")),
    )
    monkeypatch.setattr(searcher, "_metric_for_collection", lambda _c: "cosine")
    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "1")
    monkeypatch.setattr(
        rerank,
        "get_reranker",
        lambda config=None: (_ for _ in ()).throw(OSError("offline")),
    )

    with caplog.at_level("WARNING"):
        res = searcher.search_memories("hit", "/fake/palace", n_results=2)

    assert len(res["results"]) == 2
    assert res["results"][0]["text"] == "first hit"
    assert res["rerank_fallback"] == "OSError"
    assert any("falling back to hybrid ranking" in rec.message for rec in caplog.records)


def test_cli_search_applies_reranker_and_prints_score(monkeypatch, capsys):
    docs = ["distractor one", "distractor two", "buried exact answer"]
    dists = [0.1, 0.2, 0.4]
    col = _FakeCollection(docs, dists)

    monkeypatch.setattr(searcher, "_warn_if_legacy_metric", lambda _c: None)
    monkeypatch.setattr(searcher, "_metric_for_collection", lambda _c: "cosine")
    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "1")
    monkeypatch.setenv("MEMPALACE_RERANK_POOL", "25")
    monkeypatch.setattr(rerank, "get_reranker", lambda config=None: _FakeReranker("buried exact"))

    searcher.search("exact answer", "/fake/palace", n_results=2, collection=col)
    out = capsys.readouterr().out
    assert col.last_n_results == 25
    assert "rerank=9.5" in out
    assert out.index("buried exact answer") < out.index("distractor one")


def test_lexical_only_search_never_invokes_reranker(monkeypatch):
    class _LexHit:
        def __init__(self, doc_id: str, doc: str):
            self.id = doc_id
            self.document = doc
            self.metadata = {"wing": "proj", "room": "notes", "source_file": "a.md"}
            self.score = 1.5

    class _LexResult:
        hits = [_LexHit("d1", "matching lexical drawer")]

    class _LexCollection:
        def lexical_search(self, **kwargs):
            return _LexResult()

    monkeypatch.setattr(
        searcher, "_open_search_collection", lambda *_, **__: (_LexCollection(), None)
    )
    monkeypatch.setenv("MEMPALACE_RERANK_ENABLED", "1")
    monkeypatch.setattr(
        rerank,
        "get_reranker",
        lambda config=None: (_ for _ in ()).throw(AssertionError("reranker must not be called")),
    )

    res = searcher.search_memories(
        "lexical", "/fake/palace", n_results=3, candidate_strategy="lexical"
    )
    assert len(res["results"]) == 1
    assert "rerank_score" not in res["results"][0]


def test_lazy_load_truncates_one_token_past_the_budget(monkeypatch):
    _install_fake_onnx_stack(monkeypatch)
    reranker = rerank.CrossEncoderReranker("minilm-l6", max_length=64)
    reranker.score("q", ["doc"])
    assert reranker._tokenizer.truncation_max_length == 65
    assert reranker._tokenizer.padding_enabled
