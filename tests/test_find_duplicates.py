"""Tests for read-only near-duplicate cluster discovery."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from chromadb.api.types import validate_where


class FakeDuplicateCollection:
    """Small backend-like fake with filtered get/query and deterministic distances."""

    def __init__(self, rows, neighbors=None):
        self.rows = {row["id"]: row for row in rows}
        self.vectors = {row_id: [float(i)] for i, row_id in enumerate(self.rows)}
        self.neighbors = neighbors or {}
        self.query_calls = []
        self.get_calls = []
        self.delete = MagicMock()

    def count(self):
        return len(self.rows)

    def get(
        self, *, ids=None, where=None, include=None, limit=None, offset=None, where_document=None
    ):
        if where is not None:
            validate_where(where)
        self.get_calls.append(
            {
                "ids": ids,
                "where": where,
                "include": include,
                "limit": limit,
                "offset": offset,
                "where_document": where_document,
            }
        )
        rows = [self.rows[row_id] for row_id in ids] if ids else list(self.rows.values())
        rows = [row for row in rows if self._matches(row, where)]
        if offset is not None:
            rows = rows[offset:]
        if limit is not None:
            rows = rows[:limit]
        return {
            "ids": [row["id"] for row in rows],
            "documents": [row.get("document") for row in rows],
            "metadatas": [row.get("metadata", {}) for row in rows],
            "embeddings": (
                [self.vectors.get(row["id"]) for row in rows]
                if "embeddings" in (include or [])
                else None
            ),
        }

    def query(self, *, query_embeddings, n_results=10, where=None, include=None):
        if where is not None:
            validate_where(where)
        query_id = next(
            row_id for row_id, vector in self.vectors.items() if vector == query_embeddings[0]
        )
        self.query_calls.append(
            {"query_id": query_id, "n_results": n_results, "where": where, "include": include}
        )
        scoped_ids = {row_id for row_id, row in self.rows.items() if self._matches(row, where)}
        ids = []
        distances = []
        metadatas = []
        for neighbor_id, distance in self.neighbors.get(query_id, []):
            if neighbor_id not in scoped_ids:
                continue
            ids.append(neighbor_id)
            distances.append(distance)
            metadatas.append(self.rows[neighbor_id].get("metadata", {}))
        return {
            "ids": [ids[:n_results]],
            "distances": [distances[:n_results]],
            "metadatas": [metadatas[:n_results]],
        }

    @staticmethod
    def _matches(row, where):
        if not where:
            return True
        if "$and" in where:
            return all(FakeDuplicateCollection._matches(row, clause) for clause in where["$and"])
        metadata = row.get("metadata", {}) or {}
        return all(
            metadata.get(key) in value["$in"]
            if isinstance(value, dict)
            else metadata.get(key) == value
            for key, value in where.items()
        )


def row(row_id, document=None, wing="w", room="r", parent=None, chunk_index=0):
    metadata = {"wing": wing, "room": room, "chunk_index": chunk_index}
    if parent is not None:
        metadata["parent_drawer_id"] = parent
    return {"id": row_id, "document": document or f"document for {row_id}", "metadata": metadata}


def assert_cluster_ids(result, expected):
    actual = [set(cluster["drawer_ids"]) for cluster in result["clusters"]]
    assert set(map(frozenset, actual)) == set(map(frozenset, expected))


def test_find_duplicate_clusters_groups_near_identical_drawers():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b")],
        {"a": [("a", 0.0), ("b", 0.01)], "b": [("b", 0.0), ("a", 0.01)]},
    )

    result = find_duplicate_clusters(col, threshold=0.15)

    assert_cluster_ids(result, [{"a", "b"}])
    assert result["clusters"][0]["pairs"] == [{"a": "a", "b": "b", "distance": 0.01}]
    col.delete.assert_not_called()


def test_find_duplicate_clusters_ignores_dissimilar_drawers():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b")],
        {"a": [("a", 0.0), ("b", 0.6)], "b": [("b", 0.0), ("a", 0.6)]},
    )

    result = find_duplicate_clusters(col, threshold=0.15)

    assert result["clusters"] == []


def test_find_duplicate_clusters_uses_strict_threshold_boundary():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b"), row("c")],
        {
            "a": [("a", 0.0), ("b", 0.149), ("c", 0.15)],
            "b": [("b", 0.0), ("a", 0.149)],
            "c": [("c", 0.0), ("a", 0.15)],
        },
    )

    result = find_duplicate_clusters(col, threshold=0.15)

    assert_cluster_ids(result, [{"a", "b"}])
    assert all("c" not in cluster["drawer_ids"] for cluster in result["clusters"])


def test_find_duplicate_clusters_applies_wing_and_room_scope_to_get_and_query():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [
            row("a", wing="w", room="r"),
            row("b", wing="w", room="r"),
            row("other", wing="w", room="x"),
        ],
        {"a": [("a", 0.0), ("b", 0.01), ("other", 0.01)], "b": [("b", 0.0), ("a", 0.01)]},
    )

    result = find_duplicate_clusters(col, wing="w", room="r", threshold=0.15)

    assert_cluster_ids(result, [{"a", "b"}])
    expected_where = {"$and": [{"wing": {"$in": ["w", "wing_w"]}}, {"room": "r"}]}
    assert col.get_calls[0]["where"] == expected_where
    assert all(call["where"] == expected_where for call in col.query_calls)


@pytest.mark.parametrize(
    ("scope", "expected_ids"),
    [
        ({"wing": "project", "room": "backend"}, {"a", "b"}),
        ({"wing": "project"}, {"a", "b", "other-room"}),
        ({"room": "backend"}, {"a", "b", "other-wing"}),
        ({}, {"a", "b", "other-room", "other-wing"}),
    ],
    ids=["wing-and-room", "wing-only", "room-only", "unscoped"],
)
def test_find_duplicate_clusters_scopes_real_chroma_without_mutating_drawers(
    collection, scope, expected_ids
):
    from mempalace.duplicate_clusters import find_duplicate_clusters

    collection.add(
        ids=["a", "b", "other-room", "other-wing"],
        documents=["alpha beta", "alpha beta gamma", "alpha beta", "alpha beta gamma"],
        metadatas=[
            {"wing": "project", "room": "backend"},
            {"wing": "project", "room": "backend"},
            {"wing": "project", "room": "frontend"},
            {"wing": "personal", "room": "backend"},
        ],
    )
    before = collection.get(include=["documents", "metadatas"])

    result = find_duplicate_clusters(collection, **scope, threshold=0.25)

    assert_cluster_ids(result, [expected_ids])
    pair = next(
        pair for pair in result["clusters"][0]["pairs"] if (pair["a"], pair["b"]) == ("a", "b")
    )
    assert pair["distance"] == pytest.approx(0.1835034, abs=1e-6)
    assert collection.get(include=["documents", "metadatas"]) == before
    serialized = json.dumps(result)
    assert "alpha beta" not in serialized
    assert "documents" not in serialized
    assert "embeddings" not in serialized


def test_find_duplicate_clusters_excludes_self_matches():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection([row("a")], {"a": [("a", 0.0)]})

    result = find_duplicate_clusters(col, threshold=0.15)

    assert result["clusters"] == []


@pytest.mark.parametrize("metric", ["cosine", "l2"])
def test_find_duplicate_clusters_uses_cosine_distances_through_backend_wrapper(tmp_path, metric):
    import chromadb

    from mempalace.backends.chroma import ChromaCollection
    from mempalace.backends.embedding_wrapper import EmbeddingCollection
    from mempalace.duplicate_clusters import find_duplicate_clusters

    client = chromadb.PersistentClient(path=str(tmp_path / "palace"))
    try:
        raw = client.create_collection("duplicates", metadata={"hnsw:space": metric})
        col = EmbeddingCollection(ChromaCollection(raw))
        col.add(ids=["a", "b"], documents=["alpha beta", "alpha beta gamma"])
        before = col.get(include=["documents", "metadatas"])

        result = find_duplicate_clusters(col, threshold=0.25)

        assert_cluster_ids(result, [{"a", "b"}])
        assert result["clusters"][0]["pairs"][0]["distance"] == pytest.approx(0.1835034, abs=1e-6)
        assert col.get(include=["documents", "metadatas"]) == before
        serialized = json.dumps(result)
        assert "alpha beta" not in serialized
        assert "embeddings" not in serialized
    finally:
        client.close()


def test_find_duplicate_clusters_connects_bridge_components_without_inventing_pairs():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b"), row("c")],
        {
            "a": [("a", 0.0), ("b", 0.01), ("c", 0.4)],
            "b": [("b", 0.0), ("a", 0.01), ("c", 0.02)],
            "c": [("c", 0.0), ("b", 0.02), ("a", 0.4)],
        },
    )

    result = find_duplicate_clusters(col, threshold=0.15)

    assert_cluster_ids(result, [{"a", "b", "c"}])
    assert {tuple(pair[key] for key in ("a", "b")) for pair in result["clusters"][0]["pairs"]} == {
        ("a", "b"),
        ("b", "c"),
    }


def test_find_duplicate_clusters_does_not_self_cluster_chunks_of_one_logical_drawer():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [
            row("chunk-0", parent="drawer-parent", chunk_index=0),
            row("chunk-1", parent="drawer-parent", chunk_index=1),
        ],
        {
            "chunk-0": [("chunk-0", 0.0), ("chunk-1", 0.01)],
            "chunk-1": [("chunk-1", 0.0), ("chunk-0", 0.01)],
        },
    )

    result = find_duplicate_clusters(col, threshold=0.15)

    assert result["clusters"] == []


@pytest.mark.parametrize(
    "first_metadata",
    [
        {"parent_entry_id": "diary"},
        {"parent_drawer_id": "diary"},
        {"parent_drawer_id": "diary", "parent_entry_id": "other-diary"},
        {"parent_drawer_id": "", "parent_entry_id": "diary"},
        {"parent_drawer_id": " \t ", "parent_entry_id": "diary"},
        {"parent_drawer_id": 42, "parent_entry_id": "diary"},
    ],
    ids=[
        "legacy",
        "mixed",
        "current-precedence",
        "blank-current",
        "whitespace-current",
        "invalid-current",
    ],
)
def test_find_duplicate_clusters_does_not_self_cluster_legacy_diary(collection, first_metadata):
    from mempalace.duplicate_clusters import find_duplicate_clusters

    collection.add(
        ids=["chunk-0", "chunk-1"],
        documents=["alpha", "alpha"],
        metadatas=[first_metadata, {"parent_entry_id": "diary"}],
    )

    result = find_duplicate_clusters(collection)

    assert result["clusters"] == []


@pytest.mark.parametrize(
    ("metadata", "expected_id"),
    [
        ({"parent_entry_id": "diary"}, "diary"),
        ({"parent_drawer_id": "drawer", "parent_entry_id": "diary"}, "drawer"),
        ({"parent_drawer_id": "", "parent_entry_id": "diary"}, "diary"),
        ({"parent_drawer_id": " \t ", "parent_entry_id": "diary"}, "diary"),
        ({"parent_drawer_id": 42, "parent_entry_id": "diary"}, "diary"),
        ({"parent_drawer_id": "", "parent_entry_id": ""}, "chunk"),
        ({"parent_drawer_id": 42, "parent_entry_id": 43}, "chunk"),
    ],
    ids=[
        "legacy",
        "current-precedence",
        "blank-current",
        "whitespace-current",
        "invalid-current",
        "blank-parents",
        "invalid-parents",
    ],
)
def test_find_duplicate_clusters_returns_valid_logical_ids_for_legacy_and_regular_drawers(
    collection, metadata, expected_id
):
    from mempalace.duplicate_clusters import find_duplicate_clusters

    collection.add(
        ids=["chunk", "regular"],
        documents=["alpha", "alpha"],
        metadatas=[metadata, {"wing": "project"}],
    )

    result = find_duplicate_clusters(collection)

    assert_cluster_ids(result, [{expected_id, "regular"}])
    assert result["clusters"][0]["pairs"] == [{"a": expected_id, "b": "regular", "distance": 0.0}]


def test_find_duplicate_clusters_collapses_mixed_legacy_chunks_between_distinct_drawers(
    collection,
):
    from mempalace.duplicate_clusters import find_duplicate_clusters

    collection.add(
        ids=["diary-0", "diary-1", "drawer-0", "drawer-1"],
        documents=["alpha", "alpha", "alpha", "alpha"],
        metadatas=[
            {"parent_entry_id": "diary"},
            {"parent_drawer_id": "diary"},
            {"parent_drawer_id": "drawer"},
            {"parent_entry_id": "drawer"},
        ],
    )
    before = collection.get(include=["documents", "metadatas"])

    result = find_duplicate_clusters(collection)

    assert_cluster_ids(result, [{"diary", "drawer"}])
    assert result["clusters"][0]["pairs"] == [{"a": "diary", "b": "drawer", "distance": 0.0}]
    assert collection.get(include=["documents", "metadatas"]) == before


def test_find_duplicate_clusters_returns_logical_parent_ids_for_chunked_drawers():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a-chunk", parent="drawer-a"), row("b-chunk", parent="drawer-b")],
        {
            "a-chunk": [("a-chunk", 0.0), ("b-chunk", 0.01)],
            "b-chunk": [("b-chunk", 0.0), ("a-chunk", 0.01)],
        },
    )

    result = find_duplicate_clusters(col, threshold=0.15)

    assert_cluster_ids(result, [{"drawer-a", "drawer-b"}])
    assert result["clusters"][0]["pairs"] == [{"a": "drawer-a", "b": "drawer-b", "distance": 0.01}]


def test_find_duplicate_clusters_respects_max_clusters():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b"), row("c"), row("d")],
        {
            "a": [("a", 0.0), ("b", 0.01)],
            "b": [("b", 0.0), ("a", 0.01)],
            "c": [("c", 0.0), ("d", 0.02)],
            "d": [("d", 0.0), ("c", 0.02)],
        },
    )

    result = find_duplicate_clusters(col, threshold=0.15, max_clusters=1)

    assert len(result["clusters"]) == 1
    assert result["truncated"] is True
    assert result["truncation_reasons"] == ["max_clusters"]


def test_find_duplicates_excludes_bookkeeping_without_shrinking_physical_k():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    registry = row("_reg_conversation")
    sentinel = row("miner-tracker")
    sentinel["metadata"]["is_sentinel"] = True
    neighbors = [("a", 0.0), ("_reg_conversation", 0.0), ("miner-tracker", 0.0), ("b", 0.01)]
    col = FakeDuplicateCollection([row("a"), registry, sentinel, row("b")], {"a": neighbors})

    result = find_duplicate_clusters(col, initial_k=2)

    assert_cluster_ids(result, [{"a", "b"}])
    assert result["params"]["neighbor_bound"] == 4
    assert {call["query_id"] for call in col.query_calls} == {"a", "b"}


@pytest.mark.parametrize("overflow", [False, True])
def test_find_duplicates_bounds_scan_by_physical_rows_even_without_many_drawers(overflow):
    from mempalace.duplicate_clusters import find_duplicate_clusters

    rows = [row("a", "the longest chunk of this example drawer"), row("b")]
    rows += [row(f"chunk-{i}", parent="a") for i in range(263)]
    rows += [row(f"_reg_{i}") for i in range(235)]
    if overflow:
        rows.append(row("outside-budget"))
    col = FakeDuplicateCollection(rows, {"a": [("a", 0.0), ("b", 0.01)]})

    result = find_duplicate_clusters(col)

    assert result["params"]["physical_rows_scanned"] == 500
    assert result.get("truncation_reasons", []) == (["scan_limit"] if overflow else [])
    assert result["params"]["neighbor_bound"] == 500
    if overflow:
        assert result["clusters"] == []
        assert not col.query_calls
    else:
        assert_cluster_ids(result, [{"a", "b"}])
        assert {call["query_id"] for call in col.query_calls} == {"a", "b"}


def test_find_duplicates_reports_neighbor_limit_separately():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b"), row("c")], {"a": [("a", 0.0), ("b", 0.01), ("c", 0.02)]}
    )

    result = find_duplicate_clusters(col, max_neighbors=2)

    assert_cluster_ids(result, [{"a", "b"}])
    assert result["truncation_reasons"] == ["neighbor_limit"]


def test_find_duplicates_uses_scoped_wing_aliases(collection):
    from mempalace.duplicate_clusters import find_duplicate_clusters

    collection.add(
        ids=["a", "b", "c", "wrong-room", "wrong-wing"],
        documents=["alpha"] * 5,
        metadatas=[
            {"wing": "my-proj", "room": "r"},
            {"wing": "my_proj", "room": "r"},
            {"wing": "wing_my_proj", "room": "r"},
            {"wing": "my-proj", "room": "other"},
            {"wing": "other", "room": "r"},
        ],
    )

    assert_cluster_ids(
        find_duplicate_clusters(collection, wing="my_proj", room="r"), [{"a", "b", "c"}]
    )


@pytest.mark.parametrize("extra_count", [0, 65], ids=["matching", "batching"])
def test_find_duplicates_fetches_only_representative_vectors(tmp_path, monkeypatch, extra_count):
    import chromadb

    from mempalace.backends import embedding_wrapper
    from mempalace.backends.chroma import ChromaCollection
    from mempalace.duplicate_clusters import find_duplicate_clusters

    client = chromadb.PersistentClient(path=str(tmp_path / "palace"))
    try:
        raw = client.create_collection("duplicates", metadata={"hnsw:space": "cosine"})
        col = embedding_wrapper.EmbeddingCollection(ChromaCollection(raw))
        extra_ids = [f"extra-{i}" for i in range(extra_count)]
        col.add(
            ids=["representative", "short", "other", *extra_ids],
            documents=["longest chunk", "short", "dissimilar text", *extra_ids],
            metadatas=[{"parent_drawer_id": "a"}, {"parent_drawer_id": "a"}, None]
            + [None] * len(extra_ids),
            embeddings=[[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]] + [[-1.0, 0.0]] * len(extra_ids),
        )
        get = col.get
        vector_batches = []

        def record_get(**kwargs):
            if "embeddings" in kwargs["include"]:
                vector_batches.append(kwargs["ids"])
            return get(**kwargs)

        def forbid_text_embedding(*_args, **_kwargs):
            pytest.fail("duplicate discovery re-embedded text instead of using stored vectors")

        monkeypatch.setattr(col, "get", record_get)
        monkeypatch.setattr(embedding_wrapper, "_embed_texts", forbid_text_embedding)

        result = find_duplicate_clusters(col)

        if not extra_ids:
            assert_cluster_ids(result, [{"a", "other"}])
        else:
            # The larger case checks batching, not approximate index recall.
            assert len(vector_batches) >= 2
        assert all(0 < len(ids) <= 64 for ids in vector_batches)
        assert sorted(row_id for ids in vector_batches for row_id in ids) == sorted(
            ["representative", "other", *extra_ids]
        )
    finally:
        client.close()


@pytest.mark.parametrize("problem", ["capabilities", "missing-vector"])
def test_tool_find_duplicates_reports_unavailable_stored_vectors(monkeypatch, problem):
    from mempalace import mcp_server

    col = FakeDuplicateCollection([row("a"), row("b")])
    if problem == "capabilities":
        col._backend = SimpleNamespace(capabilities=frozenset())
    else:
        del col.vectors["b"]

    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", False)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda: col)

    result = mcp_server.tool_find_duplicates()

    assert "stored vectors" in result["error"]
    assert not col.query_calls
    if problem == "capabilities":
        assert not col.get_calls


def test_find_duplicates_rejects_nan_at_tool_and_helper():
    from mempalace import mcp_server
    from mempalace.duplicate_clusters import find_duplicate_clusters

    assert mcp_server.tool_find_duplicates(threshold=float("nan")) == {
        "error": "threshold must be between 0 and 2"
    }
    with pytest.raises(ValueError, match="threshold"):
        find_duplicate_clusters(FakeDuplicateCollection([]), threshold=float("nan"))


def test_find_duplicate_clusters_handles_empty_and_single_drawer():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    assert find_duplicate_clusters(FakeDuplicateCollection([]), threshold=0.15)["clusters"] == []
    assert (
        find_duplicate_clusters(FakeDuplicateCollection([row("only")]), threshold=0.15)["clusters"]
        == []
    )


def test_find_duplicate_clusters_adapts_k_while_boundary_neighbor_is_below_threshold():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    rows = [row("a"), row("b"), row("c")]
    col = FakeDuplicateCollection(rows, {"a": [("a", 0.0), ("b", 0.01), ("c", 0.02)]})

    result = find_duplicate_clusters(col, threshold=0.15, initial_k=2, max_neighbors=3)

    assert_cluster_ids(result, [{"a", "b", "c"}])
    assert [call["n_results"] for call in col.query_calls if call["query_id"] == "a"] == [2, 3]
    assert result["params"]["neighbor_bound"] == 3


def test_find_duplicate_clusters_expands_l2_neighbors_on_cosine_boundary():
    from mempalace.duplicate_clusters import find_duplicate_clusters

    col = FakeDuplicateCollection(
        [row("a"), row("b"), row("c")],
        {"a": [("a", 0.0), ("b", 0.2), ("c", 0.24)]},
    )
    col.distance_metric = "l2"

    result = find_duplicate_clusters(col, threshold=0.15, initial_k=2, max_neighbors=3)

    assert_cluster_ids(result, [{"a", "b", "c"}])
    assert result["clusters"][0]["pairs"] == [
        {"a": "a", "b": "b", "distance": 0.1},
        {"a": "a", "b": "c", "distance": 0.12},
    ]
    assert [call["n_results"] for call in col.query_calls if call["query_id"] == "a"] == [2, 3]


def test_tool_find_duplicates_returns_vector_disabled_response(monkeypatch):
    from mempalace import mcp_server

    monkeypatch.setattr(
        mcp_server,
        "hnsw_capacity_status",
        lambda *_args, **_kwargs: {"diverged": True, "message": "capacity mismatch"},
    )
    monkeypatch.setattr(
        mcp_server,
        "_get_collection",
        lambda: (_ for _ in ()).throw(AssertionError("collection should not be opened")),
    )

    result = mcp_server.tool_find_duplicates()

    assert result["clusters"] == []
    assert result["vector_disabled"] is True
    assert result["vector_disabled_reason"] == "capacity mismatch"


def test_tool_find_duplicates_sanitizes_scope_and_shapes_response(monkeypatch):
    from mempalace import mcp_server

    col = FakeDuplicateCollection(
        [row("a", wing="project", room="backend"), row("b", wing="project", room="backend")],
        {"a": [("a", 0.0), ("b", 0.01)], "b": [("b", 0.0), ("a", 0.01)]},
    )
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", False)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda: col)

    result = mcp_server.tool_find_duplicates(
        wing="project", room="backend", threshold=0.15, max_clusters=5
    )

    assert_cluster_ids(result, [{"a", "b"}])
    assert result["params"]["wing"] == "project"
    assert result["params"]["room"] == "backend"
    assert "documents" not in result
    assert "embeddings" not in result


def test_tool_find_duplicates_rejects_invalid_scope(monkeypatch):
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    result = mcp_server.tool_find_duplicates(wing="../bad")

    assert "error" in result


def test_find_duplicates_is_registered_as_read_tool():
    from mempalace import mcp_server, service

    assert "mempalace_find_duplicates" in mcp_server.TOOLS
    assert service.classify_tool("mempalace_find_duplicates") == "read"
    assert "mempalace_find_duplicates" not in mcp_server._MUTATING_TOOLS
    assert "mempalace_find_duplicates" not in mcp_server._SQLITE_INTEGRITY_ALLOWED_TOOLS
