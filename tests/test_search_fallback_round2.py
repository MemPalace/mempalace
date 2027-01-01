"""Scoped fallback contracts, adapting the recovery proposal in PR2462.

All failures here are injected. These tests do not reproduce native index
corruption or establish its cause or repair persistent corruption.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mempalace import searcher


def test_real_query_neighbor_context_respects_wing_and_room(config, palace_path):
    from mempalace.palace import get_closets_collection, get_collection

    drawers = get_collection(palace_path, create=True)
    closets = get_closets_collection(palace_path, create=True)
    texts = ["decision alpha", "decision matched", "private wing neighbor", "private room neighbor"]
    metadata = [
        {"wing": "keep", "room": "notes", "source_file": "shared.txt", "chunk_index": 0},
        {"wing": "keep", "room": "notes", "source_file": "shared.txt", "chunk_index": 1},
        {"wing": "other", "room": "notes", "source_file": "shared.txt", "chunk_index": 2},
        {"wing": "keep", "room": "secret", "source_file": "shared.txt", "chunk_index": 3},
    ]
    drawers.add(ids=["a", "b", "c", "d"], documents=texts, metadatas=metadata)
    closets.add(
        ids=["summary"],
        documents=["decision matched"],
        metadatas=[{"wing": "keep", "room": "notes", "source_file": "shared.txt"}],
    )
    result = searcher.search_memories(
        "decision matched",
        palace_path,
        wing="keep",
        room="notes",
        n_results=2,
        max_distance=2.0,
        collection_name=config.collection_name,
    )
    assert "error" not in result
    assert {hit["drawer_id"] for hit in result["results"]} == {"a", "b"}
    assert any(hit.get("context") for hit in result["results"])
    for hit in result["results"]:
        assert hit["wing"] == "keep" and hit["room"] == "notes"
        assert "private" not in hit.get("context", "")


def _rows(*wings):
    return {
        "ids": [[f"d{i}" for i in range(len(wings))]],
        "documents": [[f"decision note {i}" for i in range(len(wings))]],
        "metadatas": [
            [
                {"wing": wing, "room": "notes", "source_file": "source.txt", "chunk_index": i}
                for i, wing in enumerate(wings)
            ]
        ],
        "distances": [[0.1] * len(wings)],
    }


def _call(col, *, n=5, **kwargs):
    return searcher._query_drawers_with_filter_fallback(
        col,
        {
            "query_texts": ["decision"],
            "n_results": 50,
            "where": {"wing": "keep"},
            "include": ["documents", "metadatas", "distances"],
        },
        "decision",
        n,
        "keep",
        "notes",
        "source.txt",
        **kwargs,
    )


def test_narrow_recovery_keeps_scope_and_id_alignment():
    col = MagicMock()
    payload = _rows("drop", "keep", "keep", "keep")
    payload["metadatas"][0][2]["room"] = "elsewhere"
    payload["metadatas"][0][3]["source_file"] = "other.txt"
    col.query.side_effect = [
        RuntimeError("Error finding id"),
        RuntimeError("Error finding id"),
        payload,
    ]
    assert _call(col)["ids"] == [["d1"]]
    calls = col.query.call_args_list
    assert "where" not in calls[1].kwargs
    assert calls[2].kwargs["where"] == {"wing": "keep"}
    assert calls[2].kwargs["n_results"] == 5


def test_wide_success_with_no_survivors_surfaces_original_error():
    """The initial MCP gate must surface the error before a narrow retry."""
    col = MagicMock()
    col.query.side_effect = [RuntimeError("Error finding id"), _rows("drop")]
    with pytest.raises(RuntimeError, match="Error finding id"):
        _call(col, allow_narrow=False)
    assert col.query.call_count == 2


@pytest.mark.parametrize("wide_wings", [(), ("drop",)])
def test_empty_wide_recovery_tries_permitted_scoped_narrow(wide_wings):
    col = MagicMock()
    col.query.side_effect = [
        RuntimeError("Error finding id"),
        _rows(*wide_wings),
        _rows("drop", "keep"),
    ]
    result = _call(col)
    assert result["ids"] == [["d1"]]
    assert result["_filter_fallback"] is True
    calls = col.query.call_args_list
    assert len(calls) == 3
    assert "where" not in calls[1].kwargs
    assert calls[2].kwargs["n_results"] == 5
    assert calls[2].kwargs["where"] == calls[0].kwargs["where"]


@pytest.mark.parametrize("wide_wings", [(), ("drop",)])
def test_exhausted_empty_recovery_preserves_original_error(wide_wings):
    col = MagicMock()
    error = RuntimeError("Error finding id")
    col.query.side_effect = [error, _rows(*wide_wings), _rows("drop")]
    with pytest.raises(RuntimeError, match="Error finding id") as caught:
        _call(col)
    assert caught.value is error
    assert col.query.call_count == 3


def test_empty_wide_then_failed_narrow_preserves_last_error():
    col = MagicMock()
    error = RuntimeError("narrow query failed")
    col.query.side_effect = [RuntimeError("Error finding id"), _rows("drop"), error]
    with pytest.raises(RuntimeError, match="narrow query failed") as caught:
        _call(col)
    assert caught.value is error
    assert col.query.call_count == 3


def test_initial_mcp_gate_does_not_use_narrow_survivor():
    col = MagicMock()
    col.query.side_effect = [
        RuntimeError("Error finding id"),
        RuntimeError("Error finding id"),
        _rows("keep"),
    ]
    with pytest.raises(RuntimeError, match="Error finding id"):
        _call(col, allow_narrow=False)
    assert col.query.call_count == 2


@pytest.mark.parametrize("n", [1, 500, 600])
def test_wide_retry_stays_unfiltered_even_when_width_equals_request(n):
    col = MagicMock()
    col.query.side_effect = [RuntimeError("Error finding id"), _rows("keep")]
    assert _call(col, n=n, allow_narrow=False)["ids"] == [["d0"]]
    retry = col.query.call_args_list[1].kwargs
    assert "where" not in retry
    assert retry["n_results"] >= max(n, 50)


def test_all_attempts_failing_preserves_last_error():
    col = MagicMock()
    col.query.side_effect = [RuntimeError("first"), RuntimeError("wide"), RuntimeError("last")]
    with pytest.raises(RuntimeError, match="last"):
        _call(col)


@pytest.mark.parametrize("stage", [0, 1, 2])
def test_model_refusal_is_never_retried_as_an_index_error(stage):
    from mempalace.embedding import UnknownEmbeddingModelError

    col = MagicMock()
    refusal = UnknownEmbeddingModelError("synthetic unsupported model")
    col.query.side_effect = [RuntimeError("Error finding id")] * stage + [refusal]
    with pytest.raises(UnknownEmbeddingModelError) as caught:
        _call(col)
    assert caught.value is refusal
    assert col.query.call_count == stage + 1


@pytest.mark.parametrize("recovered", [True, False])
def test_mcp_initial_error_resets_before_accepting_partial_narrow_hit(
    monkeypatch, config, kg, recovered
):
    from _mcp_server_helpers import _patch_mcp_server

    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    reset = []
    calls = []
    col = MagicMock()

    def query(**kwargs):
        calls.append((bool(reset), kwargs))
        if reset and recovered:
            return _rows("keep", "keep", "keep")
        if kwargs["n_results"] > 3:
            raise RuntimeError("Error finding id")
        return _rows("keep")

    col.query.side_effect = query
    closets = MagicMock()
    closets.query.return_value = _rows()
    monkeypatch.setattr(searcher, "get_collection", lambda *a, **kw: col)
    monkeypatch.setattr(searcher, "get_closets_collection", lambda *a, **kw: closets)
    monkeypatch.setattr(mcp_server, "search_memories", searcher.search_memories)
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", False)
    monkeypatch.setattr(mcp_server, "_force_chroma_cache_reset", lambda: reset.append(True))
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _: None)
    out = mcp_server.tool_search(query="decision", wing="keep", limit=3)
    assert len(reset) == 1
    assert all(kwargs["n_results"] > 3 for after, kwargs in calls if not after)
    assert len(out["results"]) == (3 if recovered else 1)
    assert (out.get("index_recovered") is True) is recovered
    assert bool(out.get("filter_fallback_used")) is (not recovered)


def test_pool_widening_preserves_initial_mcp_recovery_gate(monkeypatch):
    col = MagicMock()
    calls = []
    text = "A repeated generated passage whose identical content is folded across files. " * 3

    def query(**kwargs):
        calls.append(kwargs)
        if kwargs["n_results"] != 50:
            raise RuntimeError("Error finding id")
        return {
            "ids": [[f"d{i}" for i in range(50)]],
            "documents": [[text] * 50],
            "metadatas": [[{"source_file": f"file{i}.md", "wing": "keep"} for i in range(50)]],
            "distances": [[0.1] * 50],
        }

    col.query.side_effect = query
    closets = MagicMock()
    closets.query.return_value = _rows()
    monkeypatch.setattr(searcher, "get_collection", lambda *a, **kw: col)
    monkeypatch.setattr(searcher, "get_closets_collection", lambda *a, **kw: closets)
    out = searcher.search_memories(
        "decision", "/synthetic", wing="keep", n_results=5, allow_narrow=False
    )
    assert "error" in out
    assert [x["n_results"] for x in calls] == [50, 200, 200]


@pytest.mark.parametrize("documents", [None, [None, "name-bearing drawer", None]])
def test_existing_hydration_none_guards_preserve_verbatim_match(documents):
    col = MagicMock()
    col.get.return_value = SimpleNamespace(
        documents=documents, metadatas=[{"chunk_index": i} for i in range(3)]
    )
    hit = {
        "text": "name-bearing drawer",
        "matched_via": "drawer+closet",
        "_source_file_full": "source.txt",
        "_chunk_index": 1,
    }
    result = searcher._enrich_closet_hits([hit], col)
    assert result[0]["text"] == "name-bearing drawer"
    assert not result[0].get("context")


@pytest.mark.parametrize(
    "retry,disabled,strategy,recovered",
    [
        ({"results": []}, False, "vector", True),
        (
            {"results": [], "filter_fallback_used": True, "distinct_results_truncated": True},
            False,
            "vector",
            False,
        ),
        (
            {"error": "Search error: collection identity changed or is unavailable"},
            False,
            "vector",
            False,
        ),
        ({"results": [], "fallback": "bm25_only_via_sqlite"}, True, "vector", False),
        ({"results": [], "strategy": "lexical"}, False, "lexical", False),
        ({}, False, "vector", False),
    ],
)
def test_mcp_retry_recovery_requires_a_normal_vector_result(
    monkeypatch, config, kg, retry, disabled, strategy, recovered
):
    from _mcp_server_helpers import _patch_mcp_server

    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    resets = []
    outputs = iter([{"error": "Search error: Error finding id"}, dict(retry)])
    monkeypatch.setattr(mcp_server, "search_memories", lambda *a, **kw: next(outputs))
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", disabled)
    monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "synthetic")
    monkeypatch.setattr(mcp_server, "_force_chroma_cache_reset", lambda: resets.append(True))
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _: None)
    result = mcp_server.tool_search(query="decision", candidate_strategy=strategy)
    assert resets == [True]
    assert (result.get("index_recovered") is True) is recovered
    for key, value in retry.items():
        assert result[key] == value


@pytest.mark.parametrize("healthy_after_reset", [True, False])
def test_real_chroma_mcp_recovery_reports_only_healthy_query_as_recovered(
    monkeypatch, config, kg, palace_path, healthy_after_reset
):
    """Real persisted retrieval with injected query faults, not native corruption.

    The initial narrow result must not bypass MCP recovery. After the real
    cache reset, either the normal query succeeds or a degraded narrow query
    succeeds; only the former is labelled index_recovered.
    """
    from _mcp_server_helpers import _patch_mcp_server
    from chromadb.api.models.Collection import Collection

    from mempalace import mcp_server
    from mempalace.palace import get_collection

    _patch_mcp_server(monkeypatch, config, kg)
    col = get_collection(palace_path, create=True)
    col.add(
        ids=["keep-a", "keep-b", "keep-c", "other"],
        documents=[
            "decision alpha for orchard deployment",
            "decision beta for harbor routing",
            "decision gamma for mountain storage",
            "decision unrelated in another wing",
        ],
        metadatas=[
            {"wing": "keep", "room": "notes", "source_file": "source.txt", "chunk_index": i}
            for i in range(3)
        ]
        + [{"wing": "other", "room": "notes", "source_file": "source.txt"}],
    )
    control = col.query(query_texts=["decision"], n_results=3, where={"wing": "keep"})
    assert set(control["ids"][0]) == {"keep-a", "keep-b", "keep-c"}
    original_query = Collection.query
    original_reset = mcp_server._force_chroma_cache_reset
    resets, calls = [], []

    def reset():
        original_reset()
        resets.append(True)

    def faulted(self, *args, **kwargs):
        if self.name == config.collection_name:
            calls.append((bool(resets), kwargs["n_results"], kwargs.get("where")))
            if not resets or not healthy_after_reset:
                if kwargs["n_results"] > 3:
                    raise RuntimeError("Error finding id")
                # A real one-row scoped retrieval represents degraded recall.
                kwargs = dict(kwargs, n_results=1)
        return original_query(self, *args, **kwargs)

    monkeypatch.setattr(Collection, "query", faulted)
    monkeypatch.setattr(mcp_server, "_force_chroma_cache_reset", reset)
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", False)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _: None)
    out = mcp_server.tool_search(
        query="decision",
        wing="keep",
        room="notes",
        source_file="source.txt",
        limit=3,
        max_distance=2.0,
    )
    assert resets == [True]
    assert [width for after, width, _ in calls if not after] == [50, 50]
    assert all(hit["wing"] == "keep" and hit["room"] == "notes" for hit in out["results"])
    assert {hit["drawer_id"] for hit in out["results"]} <= {"keep-a", "keep-b", "keep-c"}
    assert len(out["results"]) == (3 if healthy_after_reset else 1)
    assert (out.get("index_recovered") is True) is healthy_after_reset
    assert bool(out.get("filter_fallback_used")) is (not healthy_after_reset)
    if not healthy_after_reset:
        assert out["distinct_results_truncated"] is True
        assert calls[-1][1] == 3 and calls[-1][2] is not None


def _seed_dominant_other_scope(col, scope):
    """Controlled real retrieval, not an ANN recall or native-corruption test."""
    from chromadb.api.types import DefaultEmbeddingFunction

    # The suite supplies this deterministic EF. Keep all 63 distinct vectors
    # on one connected arc: 60 outsiders rank ahead of all three scoped rows.
    # Identical-vector plateaus do not guarantee exact approximate-search recall.
    query_axis, other_axis = DefaultEmbeddingFunction()(input=["decision", "orchard"])
    assert sum(a * b for a, b in zip(query_axis, other_axis)) == 0
    ratios = [(i + 1) / 100 for i in range(60)] + [0.8, 0.9, 1.0]
    vectors = [
        [(a + ratio * b) / (1 + ratio * ratio) ** 0.5 for a, b in zip(query_axis, other_axis)]
        for ratio in ratios
    ]
    selected = {"wing": "keep", "room": "notes", "source_file": "source.txt"}
    other = dict(selected)
    other[scope] = "other"
    outside_ids = [f"outside-{i}" for i in range(60)]
    selected_ids = ["keep-a", "keep-b", "keep-c"]
    col.add(
        ids=outside_ids + selected_ids,
        documents=["decision"] * 60 + ["decision orchard", "decision harbor", "decision mountain"],
        metadatas=[dict(other, chunk_index=i) for i in range(60)]
        + [dict(selected, chunk_index=i) for i in range(3)],
        embeddings=vectors,
    )
    wide = col.query(query_texts=["decision"], n_results=50)
    assert len(wide["ids"][0]) == 50
    assert set(wide["ids"][0]) <= set(outside_ids)
    where = {scope: selected[scope]}
    narrow = col.query(query_texts=["decision"], n_results=3, where=where)
    assert set(narrow["ids"][0]) == set(selected_ids)
    return where, set(selected_ids)


@pytest.mark.parametrize("scope", ["wing", "room", "source_file"])
def test_real_chroma_empty_wide_pool_recovers_with_scoped_narrow(
    monkeypatch, collection, scope, caplog
):
    where, expected = _seed_dominant_other_scope(collection, scope)
    original_query = collection.query
    calls = []

    def faulted(**kwargs):
        calls.append((kwargs["n_results"], kwargs.get("where")))
        if kwargs.get("where") is not None and kwargs["n_results"] > 3:
            raise RuntimeError("Error finding id")
        return original_query(**kwargs)

    monkeypatch.setattr(collection, "query", faulted)
    result = searcher._query_drawers_with_filter_fallback(
        collection,
        {
            "query_texts": ["decision"],
            "n_results": 50,
            "where": where,
            "include": ["documents", "metadatas", "distances"],
        },
        "decision",
        3,
        "keep",
        "notes",
        "source.txt",
        allow_narrow=True,
    )
    assert set(result["ids"][0]) == expected
    assert result["_filter_fallback"] is True
    assert calls == [(50, where), (50, None), (3, where)]
    assert all(
        meta["wing"] == "keep" and meta["room"] == "notes" and meta["source_file"] == "source.txt"
        for meta in result["metadatas"][0]
    )
    messages = [record.getMessage() for record in caplog.records]
    assert any("width=50" in message and "0 row(s) survived" in message for message in messages)
    assert any("width=3" in message and "3 row(s) survived" in message for message in messages)


@pytest.mark.parametrize("healthy_after_reset", [True, False])
def test_real_chroma_mcp_empty_wide_pool_resets_before_narrow_recovery(
    monkeypatch, config, kg, palace_path, healthy_after_reset
):
    from _mcp_server_helpers import _patch_mcp_server
    from chromadb.api.models.Collection import Collection

    from mempalace import mcp_server
    from mempalace.palace import get_collection

    _patch_mcp_server(monkeypatch, config, kg)
    col = get_collection(palace_path, create=True)
    _, expected = _seed_dominant_other_scope(col, "wing")
    original_query = Collection.query
    original_reset = mcp_server._force_chroma_cache_reset
    resets, calls = [], []

    def reset():
        original_reset()
        resets.append(True)

    def faulted(self, *args, **kwargs):
        if self.name == config.collection_name:
            calls.append((bool(resets), kwargs["n_results"], kwargs.get("where")))
            if not resets or not healthy_after_reset:
                if kwargs.get("where") is not None and kwargs["n_results"] > 3:
                    raise RuntimeError("Error finding id")
        return original_query(self, *args, **kwargs)

    monkeypatch.setattr(Collection, "query", faulted)
    monkeypatch.setattr(mcp_server, "_force_chroma_cache_reset", reset)
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", False)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _: None)
    out = mcp_server.tool_search(
        query="decision",
        wing="keep",
        room="notes",
        source_file="source.txt",
        limit=3,
        max_distance=2.0,
    )
    assert resets == [True]
    assert [(width, where is not None) for after, width, where in calls if not after] == [
        (50, True),
        (50, False),
    ]
    assert set(hit["drawer_id"] for hit in out["results"]) == expected
    assert all(hit["wing"] == "keep" and hit["room"] == "notes" for hit in out["results"])
    assert (out.get("index_recovered") is True) is healthy_after_reset
    assert bool(out.get("filter_fallback_used")) is (not healthy_after_reset)
    after_calls = [(width, where is not None) for after, width, where in calls if after]
    assert after_calls == (
        [(50, True)] if healthy_after_reset else [(50, True), (50, False), (3, True)]
    )
