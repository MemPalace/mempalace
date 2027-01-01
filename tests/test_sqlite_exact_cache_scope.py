"""Independent current-base checks for the cache contribution in PR #2926.

Use explicit tiny vectors, not an embedding model. Count actual vector reloads
as well as checking fresh answers, stable ties, peer writes and rollbacks.
"""

import sqlite3

import pytest

from mempalace.backends import PalaceRef
from mempalace.backends.sqlite_exact import SQLiteExactBackend, SQLiteExactCollection


@pytest.fixture
def cached_pair(tmp_path, monkeypatch):
    backend = SQLiteExactBackend()
    try:
        ref = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
        drawers, closets = [
            backend.get_collection(palace=ref, collection_name=name, create=True)
            for name in ("drawers", "closets")
        ]
        for col in (drawers, closets):
            col.add(
                ids=["a", "b"],
                documents=["first text", "second text"],
                metadatas=[{"wing": "keep"}, {"wing": "keep"}],
                embeddings=[[1.0, 0.0], [1.0, 0.0]],
            )
        loads = []
        original = SQLiteExactCollection._load_all_vectors

        def counted(self, *args, **kwargs):
            loads.append(self._collection_name)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(SQLiteExactCollection, "_load_all_vectors", counted)
        for col in (drawers, closets):
            assert col.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a", "b"]]
        assert loads == ["drawers", "closets"]
        yield backend, ref, drawers, closets, loads
    finally:
        backend.close()


@pytest.mark.parametrize("operation", ["add", "upsert", "update", "delete"])
def test_other_collection_write_preserves_warm_drawers(cached_pair, operation):
    _, _, drawers, closets, loads = cached_pair
    if operation in ("add", "upsert"):
        getattr(closets, operation)(
            ids=["c"], documents=["new"], metadatas=[{}], embeddings=[[0, 1]]
        )
    elif operation == "update":
        closets.update(ids=["a"], metadatas=[{"wing": "changed"}])
    else:
        closets.delete(ids=["a"])
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a", "b"]]
    assert loads == ["drawers", "closets"], "unrelated write reloaded drawers"


def test_written_collection_refreshes_vector_metadata_and_tie_order(cached_pair):
    backend, ref, drawers, _, loads = cached_pair
    drawers.update(ids=["a"], metadatas=[{"wing": "moved"}], embeddings=[[0, 1]])
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["b", "a"]]
    assert drawers.query(query_embeddings=[[1, 0]], where={"wing": "keep"}).ids == [["b"]]
    assert loads == ["drawers", "closets"]
    assert backend.exact_cache_stats(ref.local_path)["incremental_syncs"] >= 1
    drawers.update(ids=["a"], embeddings=[[1, 0]])
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a", "b"]]
    drawers.delete(ids=["b"])
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a"]]
    assert loads == ["drawers", "closets"]


def test_failed_write_keeps_committed_cache_and_answers(cached_pair):
    _, _, drawers, _, loads = cached_pair
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        drawers.add(
            ids=["new", "a"],
            documents=["new", "duplicate"],
            metadatas=[{}, {}],
            embeddings=[[0, 1], [0, 1]],
        )
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a", "b"]]
    assert drawers.count() == 2
    assert loads == ["drawers", "closets"]


def test_cache_scope_lookup_failure_rolls_back_before_commit(cached_pair, monkeypatch):
    _, ref, drawers, _, _ = cached_pair
    handle = drawers._handle
    original = drawers._collection_id
    calls = []
    cached_ids = {key: id(value) for key, value in handle._vector_cache.items()}

    def fail_second_lookup(cur):
        calls.append(handle.conn.in_transaction)
        if len(calls) == 2:
            cur.execute("SELECT * FROM intentionally_missing_cache_scope_table")
        return original(cur)

    with monkeypatch.context() as fault:
        fault.setattr(drawers, "_collection_id", fail_second_lookup)
        with pytest.raises(sqlite3.OperationalError, match="intentionally_missing_cache_scope"):
            drawers.update(ids=["a"], metadatas=[{"wing": "must-not-commit"}])
    assert calls == [False, True], "cache bookkeeping ran after the durable commit"
    assert not handle.conn.in_transaction
    assert {key: id(value) for key, value in handle._vector_cache.items()} == cached_ids
    peer = SQLiteExactBackend()
    try:
        other = peer.get_collection(palace=ref, collection_name="drawers", create=False)
        assert other.get(ids=["a"], include=["metadatas"]).metadatas[0]["wing"] == "keep"
        drawers.update(ids=["a"], metadatas=[{"wing": "healthy-retry"}])
        assert other.get(ids=["a"], include=["metadatas"]).metadatas[0]["wing"] == "healthy-retry"
    finally:
        peer.close()


def test_peer_write_still_invalidates_and_refreshes(cached_pair):
    backend, ref, drawers, _, loads = cached_pair
    peer = SQLiteExactBackend()
    try:
        other = peer.get_collection(palace=ref, collection_name="drawers", create=False)
        other.update(ids=["a"], embeddings=[[0, 1]])
        assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["b", "a"]]
        assert loads == ["drawers", "closets"]
        assert backend.exact_cache_stats(ref.local_path)["incremental_syncs"] >= 1
    finally:
        peer.close()


def test_peer_commit_is_not_hidden_by_unrelated_local_write(cached_pair):
    backend, ref, drawers, closets, loads = cached_pair
    peer = SQLiteExactBackend()
    try:
        other = peer.get_collection(palace=ref, collection_name="drawers", create=False)
        other.update(ids=["a"], embeddings=[[0, 1]])
        # A local closet write must not advance the cached peer-version stamp:
        # the next drawer search must still notice the earlier peer commit.
        closets.update(ids=["a"], metadatas=[{"wing": "local-change"}])
        assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["b", "a"]]
        assert loads == ["drawers", "closets"]
        assert backend.exact_cache_stats(ref.local_path)["incremental_syncs"] >= 1
    finally:
        peer.close()


def test_unattributed_write_retains_conservative_cache_reset(cached_pair):
    _, _, drawers, _, loads = cached_pair
    handle = drawers._handle
    assert len(handle._vector_cache) == 2
    missing = SQLiteExactCollection(handle, "absent-collection")
    with missing._cursor(write=True) as cur:
        cur.execute("INSERT INTO meta(key, value) VALUES (?, ?)", ("cache-scope-test", "1"))
    assert handle._vector_cache == {}
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a", "b"]]
    assert loads == ["drawers", "closets", "drawers"]


def test_status_does_not_block_on_busy_handle_or_warm_a_cold_cache(cached_pair):
    from concurrent.futures import ThreadPoolExecutor

    backend, ref, drawers, _, loads = cached_pair
    with ThreadPoolExecutor(max_workers=1) as worker:
        for lock in (backend._clients_lock, drawers._handle.lock):
            with lock:
                partial = worker.submit(backend.exact_cache_status, ref.local_path).result(
                    timeout=3
                )
                assert partial["partial"] is True
    assert backend.exact_cache_status(ref.local_path) == {
        "numpy_matrices": 2,
        "native_indexes": 0,
        "vector_bytes": 32,
    }
    # Deleting all rows from drawers promotes the dead base to empty on sync.
    drawers.delete(ids=["a", "b"])
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [[]]
    assert backend.exact_cache_status(ref.local_path)["vector_bytes"] == 16
    assert loads == ["drawers", "closets"]


def test_legacy_db_without_changelog_falls_back_to_full_reload(cached_pair):
    from mempalace.backends.sqlite_exact import _CHANGELOG_TRIGGERS

    _, _, drawers, _, loads = cached_pair
    conn = drawers._handle.conn
    for trigger in _CHANGELOG_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    conn.execute("DROP TABLE vector_changelog")
    conn.commit()
    drawers.update(ids=["a"], embeddings=[[0, 1]])
    assert drawers.query(query_embeddings=[[1, 0]], n_results=5).ids == [["b", "a"]]
    assert loads == ["drawers", "closets", "drawers"]
