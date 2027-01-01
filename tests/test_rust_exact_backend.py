import os

import pytest

from mempalace.backends import available_backends, get_backend
from mempalace.backends.base import PalaceRef
from mempalace.backends.rust_exact import RustExactBackend, RustExactCollection


def test_registry_exposes_rust_exact():
    assert "rust_exact" in available_backends()
    backend = get_backend("rust_exact")
    assert isinstance(backend, RustExactBackend)
    assert backend.name == "rust_exact"


def test_rust_exact_same_sqlite_database_interchangeable(tmp_path):
    """Data written by sqlite_exact must be readable by rust_exact and vice versa."""
    palace = PalaceRef(id="interchangeable", local_path=str(tmp_path))

    # 1. Write via sqlite_exact
    sqlite_backend = get_backend("sqlite_exact")
    col_sqlite = sqlite_backend.get_collection(
        palace=palace, collection_name="test_col", create=True
    )
    col_sqlite.add(
        ids=["doc1", "doc2"],
        documents=["hello world", "rust native speed"],
        metadatas=[{"wing": "wingA", "room": "room1"}, {"wing": "wingB", "room": "room2"}],
        embeddings=[[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]],
    )
    assert col_sqlite.count() == 2

    # 2. Read and query via rust_exact
    rust_backend = get_backend("rust_exact")
    col_rust = rust_backend.get_collection(palace=palace, collection_name="test_col")
    assert isinstance(col_rust, RustExactCollection)
    assert col_rust.count() == 2

    # Query doc1
    res = col_rust.query(query_embeddings=[[1.0, 0.0, 0.0, 0.0]], n_results=1)
    assert res.ids[0][0] == "doc1"
    assert abs(res.distances[0][0] - 0.0) < 1e-5

    # Query with wing filter
    res_filtered = col_rust.query(
        query_embeddings=[[1.0, 0.0, 0.0, 0.0]],
        n_results=2,
        where={"wing": "wingB"},
    )
    assert res_filtered.ids[0] == ["doc2"]

    # 3. Add via rust_exact, read via sqlite_exact
    col_rust.add(
        ids=["doc3"],
        documents=["third entry"],
        metadatas=[{"wing": "wingA", "room": "room3"}],
        embeddings=[[0.0, 0.0, 1.0, 0.0]],
    )
    assert col_sqlite.count() == 3


def test_rust_exact_complex_filter_fallback(tmp_path):
    """Filters not directly handled by native index fall back gracefully to base."""
    palace = PalaceRef(id="fallback_test", local_path=str(tmp_path))
    rust_backend = get_backend("rust_exact")
    col = rust_backend.get_collection(palace=palace, collection_name="col", create=True)

    col.add(
        ids=["a", "b", "c"],
        documents=["alpha", "beta", "gamma"],
        metadatas=[{"score": 10}, {"score": 20}, {"score": 30}],
        embeddings=[[1.0, 0.0], [0.5, 0.5], [0.0, 1.0]],
    )

    # Complex filter using $in
    res = col.query(
        query_embeddings=[[1.0, 0.0]],
        n_results=5,
        where={"score": {"$in": [10, 30]}},
    )
    assert "b" not in res.ids[0]
    assert set(res.ids[0]) == {"a", "c"}


@pytest.fixture
def native_backend(tmp_path):
    from mempalace.backends.rust_exact import _NativeVectorIndex

    if _NativeVectorIndex is None:
        if os.environ.get("MEMPALACE_REQUIRE_NATIVE") == "1":
            pytest.fail("CI requires the installed native extension")
        pytest.skip("native extension not installed")
    backend = RustExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        yield backend, palace
    finally:
        backend.close()


def test_native_stream_checks_count_order_layout_and_cursor(native_backend):
    from mempalace.backends.rust_exact import _NativeVectorIndex

    def row(i):
        return (i, str(i), bytes(8), None, 1, "source")

    load = _NativeVectorIndex.load_from_rows
    index = load(iter([row(1), row(2)]), 2, 2, ("e", 2, 1, 2))
    assert index.watermark() == ("e", 2, 1, 2)
    assert index.base_len() == 2
    with pytest.raises(ValueError, match="fewer"):
        load([row(1)], 2, 2)
    with pytest.raises(ValueError, match="more"):
        load([row(1)], 0, 2)
    with pytest.raises(ValueError, match="ascending"):
        load([row(2), row(1)], 2, 2)
    with pytest.raises(ValueError, match="length"):
        load([row(1)], 1, 3)
    with pytest.raises(ValueError, match="bounds"):
        load([row(1)], 1, 2, ("e", 1, 1, 3))


def test_native_mutations_invalidate_all_wrappers(native_backend):
    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    sibling = backend.get_collection(palace=palace, collection_name="test")
    col.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    assert col.query(query_embeddings=[[1.0, 0.0]]).ids == [["a"]]
    sibling.add(ids=["b"], documents=["beta"], embeddings=[[0.0, 1.0]])
    assert col.query(query_embeddings=[[0.0, 1.0]], n_results=1).ids == [["b"]]
    sibling.update(ids=["b"], embeddings=[[-1.0, 0.0]])
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=1).ids == [["a"]]
    sibling.upsert(ids=["b"], documents=["new beta"], embeddings=[[1.0, 0.0]])
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=2).ids == [["a", "b"]]
    sibling.delete(ids=["a"])
    result = col.query(query_embeddings=[[1.0, 0.0]])
    assert result.ids == [["b"]]
    assert result.documents == [["new beta"]]
    assert col._native_index is not None


def test_native_wings_takes_one_wing_or_a_wing_set():
    from mempalace.backends.rust_exact import _native_wings

    assert _native_wings(None) == ()
    assert _native_wings({"wing": "a"}) == ("a",)
    assert _native_wings({"wing": {"$in": ["a", "wing_a", "a"]}}) == ("a", "wing_a")
    assert _native_wings({"wing": {"$in": []}}) is None
    assert _native_wings({"wing": "a", "room": "r"}) is None
    assert _native_wings({"room": "r"}) is None


def test_native_wing_set_merges_each_wings_hits(tmp_path, monkeypatch):
    import mempalace.backends.rust_exact as rust_module

    hits_by_wing = {"my_app": [("a", 0.0)], "wing_my_app": [("c", 0.02)], "my-app": [("d", 1.0)]}
    calls = []

    class FakeIndex:
        @staticmethod
        def load_from_rows(*_args):
            return FakeIndex()

        def is_empty(self):
            return False

        def query_parallel(self, _vector, n, wing):
            calls.append(wing)
            return hits_by_wing.get(wing, [])[:n]

    monkeypatch.setattr(rust_module, "_NativeVectorIndex", FakeIndex)
    backend = RustExactBackend()
    try:
        palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
        col = backend.get_collection(palace=palace, collection_name="test", create=True)
        col.add(
            ids=["a", "c", "d"],
            documents=["a", "c", "d"],
            metadatas=[{"wing": "my_app"}, {"wing": "wing_my_app"}, {"wing": "my-app"}],
            embeddings=[[1.0, 0.0], [0.8, 0.2], [0.0, 1.0]],
        )
        where = {"wing": {"$in": ["my-app", "my_app", "wing_my_app"]}}
        result = col.query(query_embeddings=[[1.0, 0.0]], n_results=2, where=where)
        assert result.ids == [["a", "c"]]
        assert result.documents == [["a", "c"]]
        assert calls == ["my-app", "my_app", "wing_my_app"]
    finally:
        backend.close()


def test_native_query_over_a_wing_set_is_the_top_n_of_the_union(native_backend, monkeypatch):
    import mempalace.backends.rust_exact as rust_module

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(
        ids=["a", "b", "c", "d"],
        documents=["a", "b", "c", "d"],
        metadatas=[
            {"wing": "my_app"},
            {"wing": "other"},
            {"wing": "wing_my_app"},
            {"wing": "my-app"},
        ],
        embeddings=[[1.0, 0.0], [0.9, 0.1], [0.8, 0.2], [0.0, 1.0]],
    )

    def _no_python_scan(*_args, **_kwargs):
        raise AssertionError("a wing set left the native index")

    monkeypatch.setattr(rust_module.SQLiteExactCollection, "_query_once", _no_python_scan)
    where = {"wing": {"$in": ["my_app", "wing_my_app", "my-app"]}}
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=2, where=where).ids == [["a", "c"]]
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5, where=where).ids == [
        ["a", "c", "d"]
    ]


def test_native_external_commit_refresh(native_backend):
    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    col.query(query_embeddings=[[1.0, 0.0]])
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    other = SQLiteExactBackend()
    try:
        writer = other.get_collection(palace=palace, collection_name="test")
        writer.add(ids=["b"], documents=["beta"], embeddings=[[0.0, 1.0]])
        assert col.query(query_embeddings=[[0.0, 1.0]], n_results=1).ids == [["b"]]
    finally:
        other.close()


def test_empty_collection_survives_close(tmp_path):
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    first = RustExactBackend()
    first.get_collection(palace=palace, collection_name="empty", create=True)
    first.close()
    second = RustExactBackend()
    try:
        assert second.get_collection(palace=palace, collection_name="empty").count() == 0
    finally:
        second.close()


def test_native_format_detection_is_sqlite_only(tmp_path, monkeypatch):
    from mempalace.backends import detect_backends_for_path
    from mempalace.palace import resolve_backend_name

    monkeypatch.delenv("MEMPALACE_BACKEND", raising=False)
    monkeypatch.setattr("mempalace.palace._config_backend_value", lambda _: None)
    backend = RustExactBackend()
    try:
        backend.get_collection(str(tmp_path), "test", create=True)
        (tmp_path / ".rust_exact").touch()
        assert detect_backends_for_path(str(tmp_path)) == ["sqlite_exact"]
        assert resolve_backend_name(str(tmp_path), explicit="rust_exact") == "rust_exact"
        assert resolve_backend_name(str(tmp_path), explicit="sqlite_exact") == "sqlite_exact"
    finally:
        backend.close()


@pytest.mark.parametrize("count", [31, 10001])
def test_native_matches_python_ranking_and_filters(native_backend, count):
    import numpy as np

    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    vectors = np.random.default_rng(42).normal(size=(count, 4)).tolist()
    col.add(
        ids=[str(i) for i in range(count)],
        documents=["fixture"] * count,
        metadatas=[{"wing": "a" if i % 2 else "b"} for i in range(count)],
        embeddings=vectors,
    )
    python_backend = SQLiteExactBackend()
    try:
        reference = python_backend.get_collection(palace=palace, collection_name="test")
        for where in [None, {"wing": "a"}, {"wing": "missing"}]:
            for k in [0, 1, 10]:
                options = dict(query_embeddings=[[1.0, -0.3, 0.5, 0.1]], n_results=k, where=where)
                actual = col.query(**options)
                expected = reference.query(**options)
                assert actual.ids == expected.ids
                assert actual.distances[0] == pytest.approx(expected.distances[0], abs=1e-6)
        assert col._native_index is not None
    finally:
        python_backend.close()


def test_migrated_null_dimension_uses_native_index(native_backend):
    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    # A pre-dimension palace receives a nullable column on writable open.
    with col._cursor(write=True) as cur:
        cur.execute("UPDATE collections SET dimension=NULL WHERE name='test'")
    result = col.query(query_embeddings=[[1.0, 0.0]])
    assert result.ids == [["a"]]
    assert col._native_index is not None
    assert col._native_index.dim() == 2


@pytest.mark.parametrize("operation", ["update", "delete"])
@pytest.mark.parametrize("boundary", ["load", "before_hydrate", "after_hydrate"])
def test_native_retries_when_writer_commits_during_query(
    native_backend, monkeypatch, operation, boundary
):
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["a", "b"], documents=["alpha", "beta"], embeddings=[[1.0, 0.0], [0.0, 1.0]])
    peer = SQLiteExactBackend()
    writer = peer.get_collection(palace=palace, collection_name="test")
    changed = False

    def change_once():
        nonlocal changed
        if changed:
            return
        changed = True
        if operation == "delete":
            writer.delete(ids=["a"])
        else:
            writer.update(ids=["a"], documents=["changed alpha"], embeddings=[[-1.0, 0.0]])

    original_hydrate = col._hydrate
    original_load = col._ensure_native_index

    def hydrate(*args):
        if boundary == "before_hydrate":
            change_once()
        result = original_hydrate(*args)
        if boundary == "after_hydrate":
            change_once()
        return result

    def load(*args):
        index = original_load(*args)
        if boundary == "load":
            change_once()
        return index

    monkeypatch.setattr(col, "_hydrate", hydrate)
    monkeypatch.setattr(col, "_ensure_native_index", load)
    try:
        result = col.query(query_embeddings=[[1.0, 0.0]], n_results=2)
        assert changed
        assert result.ids == ([["b"]] if operation == "delete" else [["b", "a"]])
        assert result.documents == (
            [["beta"]] if operation == "delete" else [["beta", "changed alpha"]]
        )
        assert result.distances[0] == pytest.approx([1.0] if operation == "delete" else [1.0, 2.0])
    finally:
        peer.close()


def test_native_continuous_writes_fail_explicitly(native_backend, monkeypatch):
    from mempalace.backends.base import BackendError
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    peer = SQLiteExactBackend()
    writer = peer.get_collection(palace=palace, collection_name="test")
    original = col._hydrate
    calls = []

    def hydrate(*args):
        calls.append(1)
        writer.update(ids=["a"], documents=[str(len(calls))])
        return original(*args)

    monkeypatch.setattr(col, "_hydrate", hydrate)
    try:
        with pytest.raises(BackendError, match="changed repeatedly"):
            col.query(query_embeddings=[[1.0, 0.0]])
        assert len(calls) == 3
    finally:
        peer.close()


def test_native_immutable_snapshot_reopens_after_mid_query_commit(native_backend, monkeypatch):
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    writer = backend.get_collection(palace=palace, collection_name="test", create=True)
    writer.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    backend.close_palace(palace)
    col = backend.get_collection(palace=palace, collection_name="test", options={"read_only": True})
    assert col._handle.immutable
    original = col._hydrate
    changed = False

    def hydrate(*args):
        nonlocal changed
        if not changed:
            changed = True
            peer = SQLiteExactBackend()
            try:
                writer = peer.get_collection(palace=palace, collection_name="test")
                writer.update(ids=["a"], documents=["changed"], embeddings=[[-1.0, 0.0]])
            finally:
                peer.close()
        return original(*args)

    monkeypatch.setattr(col, "_hydrate", hydrate)
    result = col.query(query_embeddings=[[1.0, 0.0]])
    assert result.documents == [["changed"]]
    assert result.distances[0] == pytest.approx([2.0])


@pytest.mark.parametrize("read_only", [False, True])
def test_native_index_is_shared_across_fresh_wrappers(native_backend, monkeypatch, read_only):
    import mempalace.backends.rust_exact as rust_module

    backend, palace = native_backend
    writer = backend.get_collection(palace=palace, collection_name="test", create=True)
    writer.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    original = rust_module._NativeVectorIndex
    loads = []

    class CountingIndex:
        @staticmethod
        def load_from_rows(*args):
            loads.append(args)
            return original.load_from_rows(*args)

    monkeypatch.setattr(rust_module, "_NativeVectorIndex", CountingIndex)

    def search():
        col = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": read_only}
        )
        return col.query(query_embeddings=[[1.0, 0.0]]).ids

    assert search() == [["a"]]
    cold_loads = len(loads)
    assert cold_loads > 0
    assert search() == [["a"]]
    assert len(loads) == cold_loads, "warm wrapper unexpectedly reloaded the index"
    writer.add(ids=["b"], documents=["beta"], embeddings=[[0.0, 1.0]])
    assert search() == [["a", "b"]]
    refreshed_loads = len(loads)
    assert refreshed_loads == cold_loads, "1-row add should sync incrementally without full reload"
    assert backend.exact_cache_stats(palace.local_path)["incremental_syncs"] >= 1
    assert search() == [["a", "b"]]
    assert len(loads) == refreshed_loads, "warm wrapper unexpectedly reloaded after mutation"


@pytest.mark.parametrize("magnitude", [1e20, 1e-30, 2**-149])
@pytest.mark.parametrize("count", [4, 10004])
def test_native_finite_extremes_match_python_cosine(native_backend, magnitude, count):
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="extremes", create=True)
    vectors = [[magnitude, 0.0], [0.0, magnitude], [0.0, 0.0]]
    vectors.extend([[-magnitude, 0.0]] * (count - 3))
    ids = [str(i) for i in range(count)]
    col.add(ids=ids, documents=ids, embeddings=vectors)
    python_backend = SQLiteExactBackend()
    try:
        reference = python_backend.get_collection(palace=palace, collection_name="extremes")
        for query, distances in [
            ([magnitude, 0.0], [0.0, 1.0, 1.0, 2.0]),
            ([0.0, 0.0], [1.0, 1.0, 1.0, 1.0]),
        ]:
            actual = col.query(query_embeddings=[query], n_results=4)
            expected = reference.query(query_embeddings=[query], n_results=4)
            assert actual.ids == expected.ids == [["0", "1", "2", "3"]]
            assert actual.distances[0] == pytest.approx(distances, abs=1e-6)
            assert expected.distances[0] == pytest.approx(distances, abs=1e-6)
            assert col._native_index is not None
            for method in [col._native_index.query, col._native_index.query_parallel]:
                hits = method(query, 4)
                assert [hit[0] for hit in hits] == ["0", "1", "2", "3"]
                assert [hit[1] for hit in hits] == pytest.approx(distances, abs=1e-6)
    finally:
        python_backend.close()


def test_native_load_failure_after_commit_falls_back_after_cursor_exit(native_backend, monkeypatch):
    import mempalace.backends.rust_exact as rust_module
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    writer = backend.get_collection(palace=palace, collection_name="test", create=True)
    writer.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    backend.close_palace(palace)
    col = backend.get_collection(palace=palace, collection_name="test", options={"read_only": True})
    assert col._handle.immutable

    class FailingLoader:
        @staticmethod
        def load_from_rows(*args):
            peer = SQLiteExactBackend()
            try:
                changed = peer.get_collection(palace=palace, collection_name="test")
                changed.update(ids=["a"], documents=["changed"], embeddings=[[-1.0, 0.0]])
            finally:
                peer.close()
            raise RuntimeError("native loader unavailable")

    monkeypatch.setattr(rust_module, "_NativeVectorIndex", FailingLoader)
    result = col.query(query_embeddings=[[1.0, 0.0]])
    assert result.documents == [["changed"]]
    assert result.distances[0] == pytest.approx([2.0])


def test_exact_status_counts_shared_storage_once_and_tracks_invalidation(native_backend):
    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["a"], documents=["a"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])

    def status():
        return backend.exact_cache_status(palace.local_path)

    assert status() == {
        "native_available": True,
        "shared_matrices": 0,
        "numpy_matrices": 0,
        "native_indexes": 0,
        "vector_bytes": 0,
    }
    col.query(query_embeddings=[[1, 0]])
    assert status()["native_indexes"] == 1
    assert status()["vector_bytes"] == 8
    col.query(query_embeddings=[[1, 0]], where={"room": "r"})
    assert status() == {
        "native_available": True,
        "numpy_matrices": 1,
        "native_indexes": 1,
        "shared_matrices": 1,
        "vector_bytes": 8,
    }
    col.delete(ids=["a"])
    assert col.query(query_embeddings=[[1, 0]]).ids == [[]]
    assert status()["vector_bytes"] == 0
    col.add(ids=["b"], documents=["b"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])
    assert col.query(query_embeddings=[[1, 0]]).ids == [["b"]]
    assert status()["vector_bytes"] == 8
    backend.close_palace(palace)
    assert status()["vector_bytes"] == 0


@pytest.mark.parametrize("first", ["native", "filtered", "embeddings"])
@pytest.mark.parametrize("read_only", [False, True])
def test_shared_matrix_in_both_orders(native_backend, monkeypatch, first, read_only):
    import numpy as np

    backend, palace = native_backend
    writer = backend.get_collection(palace=palace, collection_name="test", create=True)
    writer.add(
        ids=["a", "b", "c", "d"],
        documents=["alpha", "beta", "gamma", "delta"],
        embeddings=[[1, 0], [0, 1], [1, 0], [-1, 0]],
        metadatas=[
            {"wing": "w", "room": "r", "source_file": "a\x00b"},
            {"wing": "w", "room": "s"},
            {"wing": "wing_w", "room": "r", "source_file": "a\x00b"},
            {},
        ],
    )

    def reject_second_scan(*args, **kwargs):
        pytest.fail("the shared index should satisfy this query without another SQLite scan")

    monkeypatch.setattr(RustExactCollection, "_load_all_vectors", reject_second_scan)
    monkeypatch.setattr(RustExactCollection, "_rows", reject_second_scan)
    queries = {
        "native": ({}, ["a", "c", "b", "d"]),
        "filtered": (
            {"where": {"$and": [{"wing": {"$in": ["wing_w", "w"]}}, {"room": "r"}]}},
            ["a", "c"],
        ),
        "embeddings": ({"include": ["embeddings"], "where": {"source_file": "a\x00b"}}, ["a", "c"]),
    }
    owner = None
    for name in [first, *queries]:
        col = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": read_only}
        )
        kwargs, expected = queries[name]
        result = col.query(query_embeddings=[[1, 0]], **kwargs)
        assert result.ids == [expected]
        if name == "embeddings":
            assert result.embeddings == [[[1.0, 0.0], [1.0, 0.0]]]
            result.embeddings[0][0][0] = 99
        if owner is None:
            owner = col._native_index
        assert owner is not None and col._native_index is owner
        assert not col._handle._vector_cache
        view = col._handle._native_cache["test"].view[1]
        assert view.base is owner
        assert view.__array_interface__["data"] == (owner.__array_interface__["data"][0], True)
        assert np.shares_memory(view, np.asarray(owner))
        assert not view.flags.owndata and not view.flags.writeable
        assert view[0, 0] == 1
        with pytest.raises(ValueError):
            view.flags.writeable = True
        with pytest.raises(ValueError):
            view[0, 0] = 0
        assert backend.exact_cache_status(palace.local_path)["vector_bytes"] == 32


def test_shared_view_outlives_writes_and_close(native_backend):
    import gc

    import numpy as np

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["a"], documents=["alpha"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])
    assert col.query(query_embeddings=[[1, 0]], where={"room": "r"}).ids == [["a"]]
    old = np.asarray(col._native_index)[:, :1]
    col.update(ids=["a"], embeddings=[[0, 1]], metadatas=[{"room": "s"}])
    assert col._native_index is not None
    assert col.query(query_embeddings=[[1, 0]], where={"room": "r"}).ids == [[]]
    assert col.query(query_embeddings=[[0, 1]]).distances == [[0.0]]
    new = np.asarray(col._native_index)
    assert not np.shares_memory(old, new)
    with pytest.raises(IndexError):
        col._native_index.id_at(1)
    backend.close_palace(palace)
    assert col._native_index is None
    gc.collect()
    assert old.tolist() == [[1.0]]
    assert new.tolist() == [[0.0, 1.0]]


def test_shared_norms_match_numpy_across_partial_batches(native_backend, monkeypatch):
    import numpy as np

    from mempalace.backends import rust_exact

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    rng = np.random.default_rng(72)
    vectors = rng.standard_normal((17, 385), dtype=np.float32)
    vectors[-1] = 0
    col.add(
        ids=[str(i) for i in range(len(vectors))],
        documents=["text"] * len(vectors),
        embeddings=vectors.tolist(),
    )
    col.query(query_embeddings=[vectors[0].tolist()], n_results=1)
    expected = np.linalg.norm(vectors, axis=1)
    for budget in (1, 5 * vectors.strides[0], vectors.nbytes):
        monkeypatch.setattr(rust_exact, "_NORM_SCRATCH_BYTES", budget)
        _, matrix, norms, _ = rust_exact._numpy_view(col._native_index)
        np.testing.assert_array_equal(norms.view(np.uint32), expected.view(np.uint32))
        np.testing.assert_array_equal(matrix, vectors)


def test_large_matrix_slice_keeps_native_pages_alive(native_backend):
    import gc

    import numpy as np

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    # Cross the 1 MiB macOS mapping threshold, including a partial final page.
    count = 1025
    first = [1.0] + [0.0] * 255
    last = [0.0] * 255 + [1.0]
    col.add(
        ids=[str(i) for i in range(count)],
        documents=["alpha"] * count,
        embeddings=[first] * (count - 1) + [last],
        metadatas=[{"room": "r"}] * count,
    )
    result = col.query(query_embeddings=[last], where={"room": "r"}, n_results=1)
    assert result.ids == [[str(count - 1)]]
    matrix = np.asarray(col._native_index)
    assert matrix.base is col._native_index
    assert not matrix.flags.writeable
    assert matrix.ctypes.data == col._native_index.__array_interface__["data"][0]
    tail = matrix[-1]
    del matrix
    col.update(ids=[str(count - 1)], embeddings=[first])
    assert col.query(query_embeddings=[last], n_results=1).distances == [[1.0]]
    # A 1-row update keeps the immutable base shared with a delta segment while
    # leaving the caller's slice of the original base matrix untouched.
    assert col._native_index.has_delta() is True
    np.testing.assert_array_equal(tail, last)
    compacted = col._native_index.compact()
    assert not np.shares_memory(tail, np.asarray(compacted))
    del compacted
    backend.close_palace(palace)
    gc.collect()
    np.testing.assert_array_equal(tail, last)


def test_shared_matrix_typed_and_general_filters_match_sqlite(native_backend):
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(
        ids=["a", "b", "c", "d"],
        documents=["alpha", "beta", "gamma", "delta"],
        embeddings=[[1, 0], [0, 1], [1, 0], [0, 0]],
        metadatas=[{"source_file": 2}, {"source_file": "2"}, {"source_file": 3.5}, {}],
    )
    peer = SQLiteExactBackend()
    try:
        other = peer.get_collection(palace=palace, collection_name="test")
        for kwargs in [
            {"where": {"source_file": 2}},
            {"where": {"source_file": "2"}},
            {"where": {"source_file": {"$in": [2, 3.5]}}},
            {"where_document": {"$contains": "ta"}},
            {"where": {"$or": [{"source_file": 2}, {"source_file": "2"}]}},
        ]:
            params = dict(
                query_embeddings=[[1, 0], [0, 1]],
                include=["documents", "distances", "embeddings", "metadatas"],
                **kwargs,
            )
            assert col.query(**params) == other.query(**params)
            assert col._native_index is not None and not col._handle._vector_cache
    finally:
        peer.close()


def test_legacy_extension_mixed_queries_hold_one_matrix(tmp_path, monkeypatch):
    import mempalace.backends.rust_exact as rust_module

    class LegacyIndex:
        @classmethod
        def load_from_rows(cls, *_args):
            return cls()

        def is_empty(self):
            return False

        def query_parallel(self, *_args):
            return [("a", 0.0)]

    monkeypatch.setattr(rust_module, "_NativeVectorIndex", LegacyIndex)
    backend = RustExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "test", create=True)
        col.add(ids=["a"], documents=["alpha"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])
        assert col.query(query_embeddings=[[1, 0]]).ids == [["a"]]
        assert col._native_index is not None
        assert col.query(query_embeddings=[[1, 0]], where={"room": "r"}).ids == [["a"]]
        assert col.query(query_embeddings=[[1, 0]]).ids == [["a"]]
        assert col._native_index is None
        assert backend.exact_cache_status(str(tmp_path))["vector_bytes"] == 8
    finally:
        backend.close()


def test_legacy_extension_darwin_skips_accelerate_without_len(tmp_path, monkeypatch):
    """On macOS (sys.platform == 'darwin'), legacy native indices lacking len()/dim()/
    rank_distances() must fall back to query_parallel() instead of raising AttributeError."""
    import mempalace.backends.rust_exact as rust_module

    calls = []

    class LegacyIndex:
        @classmethod
        def load_from_rows(cls, *_args):
            return cls()

        def is_empty(self):
            return False

        def query_parallel(self, *args):
            calls.append(args)
            return [("a", 0.0)]

    monkeypatch.setattr(rust_module.sys, "platform", "darwin")
    monkeypatch.setattr(rust_module, "_NativeVectorIndex", LegacyIndex)
    backend = RustExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "test", create=True)
        col.add(ids=["a"], documents=["alpha"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])
        assert col.query(query_embeddings=[[1, 0]]).ids == [["a"]]
        assert len(calls) == 1
        assert col._native_index is not None
        assert backend.exact_cache_status(str(tmp_path))["native_indexes"] == 1
        assert col.query(query_embeddings=[[1, 0]], where={"room": "r"}).ids == [["a"]]
        assert col.query(query_embeddings=[[1, 0]]).ids == [["a"]]
        assert col._native_index is None
        assert backend.exact_cache_status(str(tmp_path))["vector_bytes"] == 8
    finally:
        backend.close()


def test_shared_wing_union_keeps_row_order_for_ties_and_escaped_labels(native_backend):
    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(
        ids=["first", "second", "third"],
        documents=["a", "b", "c"],
        embeddings=[[1, 0]] * 3,
        metadatas=[{"wing": "x\x00y"}, {"wing": "plain"}, {"wing": "other"}],
    )
    params = dict(query_embeddings=[[1, 0]], n_results=1)
    assert col.query(**params, where={"wing": "x\x00y"}).ids == [["first"]]
    where = {"wing": {"$in": ["missing", "plain", "x\x00y"]}}
    assert col.query(**params, where=where).ids == [["first"]]
    assert col.query(**params, where=where, include=["embeddings"]).ids == [["first"]]


def test_shared_distance_ranking_validates_layout_and_ties(native_backend):
    import numpy as np

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["c", "a", "b"], documents=["C", "A", "B"], embeddings=[[1, 0]] * 3)
    col.query(query_embeddings=[[1, 0]], where={"room": "missing"})
    native = col._native_index
    data = np.array([0.5, 0, 0.5], dtype=np.float32).tobytes()
    assert native.rank_distances(data, 2) == [("a", 0.0), ("c", 0.5)]
    assert native.rank_distances(data, 0) == []
    for invalid in [data[:-1], data[:4], np.array([0, 1, np.nan], dtype=np.float32).tobytes()]:
        with pytest.raises(ValueError):
            native.rank_distances(invalid, 2)


def test_shared_load_error_reuses_fallback_and_recovers_on_write(native_backend, monkeypatch):
    from mempalace.backends import rust_exact

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    col.add(ids=["one"], documents=["alpha"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])
    calls = []

    def fail(index):
        calls.append(True)
        raise ValueError("unsupported layout")

    with monkeypatch.context() as patch:
        patch.setattr(rust_exact, "_numpy_view", fail)
        assert col.query(query_embeddings=[[1, 0]], where={"room": "r"}).ids == [["one"]]
        # SQLite may advance data_version when the native reader opens a
        # WAL for the first time. The successful retry establishes the version.
        attempts = len(calls)
        assert attempts > 0
        assert col.query(query_embeddings=[[1, 0]]).ids == [["one"]]
        assert col.query(query_embeddings=[[1, 0]], where={"room": "r"}).ids == [["one"]]
        assert len(calls) == attempts
        assert col._native_index is None
        assert backend.exact_cache_status(palace.local_path)["vector_bytes"] == 8
    col.update(ids=["one"], embeddings=[[0, 1]])
    assert col.query(query_embeddings=[[0, 1]]).distances == [[0.0]]
    assert col._native_index is not None and not col._handle._vector_cache


def test_shared_cache_for_empty_collection_and_peer_commit(native_backend):
    import numpy as np

    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    backend, palace = native_backend
    col = backend.get_collection(palace=palace, collection_name="test", create=True)
    kwargs = dict(query_embeddings=[[1, 0]], where={"room": "r"}, include=["embeddings"])
    assert col.query(**kwargs).ids == [[]]
    assert np.asarray(col._native_index).shape == (0, 0)
    peer = SQLiteExactBackend()
    try:
        writer = peer.get_collection(palace=palace, collection_name="test")
        writer.add(ids=["a"], documents=["alpha"], embeddings=[[1, 0]], metadatas=[{"room": "r"}])
        assert col.query(**kwargs).embeddings == [[[1.0, 0.0]]]
        before = col._native_index
        writer.update(ids=["a"], embeddings=[[0, 1]], metadatas=[{"room": "s"}])
        assert col.query(**kwargs).ids == [[]]
        assert col.query(query_embeddings=[[0, 1]]).distances == [[0.0]]
        assert col._native_index is not before
        assert backend.exact_cache_status(palace.local_path)["vector_bytes"] == 8
    finally:
        peer.close()


def test_cold_native_stream_crosses_sqlite_boundary_in_pages(tmp_path, monkeypatch):
    """A fetchmany loop over the old SQL still does sqlite3_step per vector.

    Count actual SQLite result rows, not wall time under a synthetic GIL load.
    Check exact order, embedded zeroes, typed filters and a rowid gap as well.
    """
    import sqlite3
    from contextlib import closing

    from mempalace.backends import rust_exact, sqlite_exact

    class CountRows(sqlite3.Cursor):
        seen = 0

        def __next__(self):
            row = super().__next__()
            self.seen += 1
            return row

        def fetchone(self):
            row = super().fetchone()
            self.seen += int(row is not None)
            return row

        def fetchmany(self, *args):
            rows = super().fetchmany(*args)
            self.seen += len(rows)
            return rows

        def fetchall(self):
            rows = super().fetchall()
            self.seen += len(rows)
            return rows

    class Capture:
        @staticmethod
        def load_from_rows(rows, count, dim, watermark):
            assert count == 95 and dim == 4
            first = next(rows)
            # A separate WAL writer changes the last page after page one.
            # The loader must stay on the snapshot that supplied the count.
            with closing(sqlite3.connect(database, timeout=2)) as peer, peer:
                peer.execute("UPDATE documents SET embedding=zeroblob(16) WHERE id='page-95'")
            return [first, *rows]

    monkeypatch.setattr(rust_exact, "_NativeVectorIndex", Capture)
    monkeypatch.setattr(sqlite_exact, "_LOAD_CHUNK_ROWS", 16)
    backend = RustExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "drawers", create=True)
        col.add(
            ids=[f"page-{i}" for i in range(96)],
            documents=["text"] * 96,
            embeddings=[[i, -3.5, 0, 1 / 7] for i in range(96)],
            metadatas=[
                {"wing": "w\x00x" if i % 2 else 5, "room": f"r-{i}", "source_file": "雪/🦋"}
                for i in range(96)
            ],
        )
        col.delete(ids=["page-18"])
        with col._cursor(write=True) as cur:
            cur.execute("UPDATE documents SET rowid = -1 WHERE id = 'page-90'")
        with col._cursor() as cur:
            database = cur.execute("PRAGMA database_list").fetchone()[2]
            cid = col._collection_id(cur)
            _, stream = col._vector_rows(cur, cid)
            expected = list(map(tuple, stream))
            counted = cur.connection.cursor(factory=CountRows)
            try:
                rows = rust_exact._load_native_index(col, counted, cid)
                assert rows == expected
                assert counted.seen < 32
                assert not cur.connection.in_transaction
                assert cur.execute("SELECT embedding FROM documents WHERE id='page-95'").fetchone()[
                    0
                ] == bytes(16)
            finally:
                counted.close()
    finally:
        backend.close()
