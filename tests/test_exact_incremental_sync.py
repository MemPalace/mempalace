"""Comprehensive regression tests for incremental exact vector search.

Exercises both the pure-Python ``SQLiteExactBackend`` and the native
``RustExactBackend`` across local writes, peer/external SQLite commits,
metadata-only updates, doc-only updates, triggers/reconcile ops, VACUUM,
changelog pruning, consolidation thresholds, concurrency, legacy upgrade,
exact ranking/tie-breaking parity, observability, and NumPy view lifetimes.
"""

from __future__ import annotations

import contextlib
import gc
import os
import sqlite3
import threading
from array import array
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

import mempalace.backends.rust_exact as rust_exact_mod
import mempalace.backends.sqlite_exact as sqlite_exact_mod
from mempalace.backends import PalaceRef
from mempalace.backends.base import BackendError
from mempalace.backends.rust_exact import RustExactBackend
from mempalace.backends.sqlite_exact import (
    _CHANGELOG_EPOCH_KEY,
    _CHANGELOG_FLOOR_KEY,
    _CHANGELOG_TRIGGERS,
    _DB_FILENAME,
    SQLiteExactBackend,
    SQLiteExactCollection,
)


def _native_supports_incremental() -> bool:
    idx = rust_exact_mod._NativeVectorIndex
    return idx is not None and hasattr(idx, "apply_delta") and hasattr(idx, "watermark")


@pytest.fixture(params=["sqlite_exact", "rust_exact"])
def exact_backend(request, tmp_path):
    kind = request.param
    if kind == "rust_exact" and not _native_supports_incremental():
        if os.environ.get("MEMPALACE_REQUIRE_NATIVE") == "1":
            pytest.fail("MEMPALACE_REQUIRE_NATIVE=1 requires incremental NativeVectorIndex")
        pytest.skip("incremental native extension not installed in this environment")
    backend = SQLiteExactBackend() if kind == "sqlite_exact" else RustExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        yield kind, backend, palace
    finally:
        backend.close()


def _blob(vec: list[float]) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def _count_changelog_rows(db_path: str) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM vector_changelog").fetchone()[0])


# ---------------------------------------------------------------------------
# 1. Single/batch inserts, updates (vec/doc/meta), deletes & auto-promotion
# ---------------------------------------------------------------------------


def test_single_and_batch_inserts_sync_incrementally(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["d0", "d1"],
        documents=["zero", "one"],
        metadatas=[{"wing": "w0", "room": "r0"}, {"wing": "w1", "room": "r1"}],
        embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=5).ids == [["d0", "d1"]]
    stats0 = backend.exact_cache_stats(palace.local_path)
    assert stats0["full_reloads"] == 1
    assert stats0["delta_rows"] == 0

    # Single insert -> incremental sync, 0 full reloads.
    col.add(
        ids=["d2"],
        documents=["two"],
        metadatas=[{"wing": "w0", "room": "r2"}],
        embeddings=[[0.9, 0.1, 0.0]],
    )
    res = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=5)
    assert res.ids == [["d0", "d2", "d1"]]
    stats1 = backend.exact_cache_stats(palace.local_path)
    assert stats1["full_reloads"] == 1
    assert stats1["incremental_syncs"] >= 1
    assert stats1["delta_rows"] == 1
    assert stats1["delta_bytes"] == 12

    # Batch insert of 20 rows -> incremental sync, 0 full reloads.
    col.add(
        ids=[f"b{i}" for i in range(20)],
        documents=[f"batch {i}" for i in range(20)],
        metadatas=[{"wing": "batch", "room": f"r{i % 3}"} for i in range(20)],
        embeddings=[[0.0, 0.0, 1.0] for _ in range(20)],
    )
    res_batch = col.query(query_embeddings=[[0.0, 0.0, 1.0]], n_results=25, where={"wing": "batch"})
    assert res_batch.ids == [[f"b{i}" for i in range(20)]]
    stats2 = backend.exact_cache_stats(palace.local_path)
    assert stats2["full_reloads"] == 1
    assert stats2["delta_rows"] == 21


def test_doc_only_and_metadata_only_updates(exact_backend):
    kind, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b"],
        documents=["doc a", "doc b"],
        metadatas=[
            {"wing": "w1", "room": "r1", "source_file": "f1.md", "filed_at": "2026-01-01"},
            {"wing": "w2", "room": "r2", "source_file": "f2.md", "filed_at": "2026-01-01"},
        ],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=2).ids == [["a", "b"]]
    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    clog_before = _count_changelog_rows(db_path)
    stats_before = backend.exact_cache_stats(palace.local_path)

    # Doc-only update fires 0 triggers and causes a no-op sync (0 reloads, 0 delta rows).
    col.update(ids=["a"], documents=["updated doc a"])
    assert _count_changelog_rows(db_path) == clog_before
    res_doc = col.query(query_embeddings=[[1.0, 0.0]], n_results=1, include=["documents"])
    assert res_doc.ids == [["a"]]
    assert res_doc.documents == [["updated doc a"]]
    stats_doc = backend.exact_cache_stats(palace.local_path)
    assert stats_doc["full_reloads"] == stats_before["full_reloads"]
    assert stats_doc["noop_syncs"] == stats_before["noop_syncs"] + 1
    assert stats_doc["delta_rows"] == 0
    assert stats_doc["tombstone_rows"] == 0

    # Non-facet metadata update (filed_at only): metadata-only sync, 0 delta rows,
    # and in Python fallback the base facet code arrays are not copied.
    base_codes_before = None
    if kind == "sqlite_exact":
        cid = col._handle.conn.execute(
            "SELECT id FROM collections WHERE name='drawers'"
        ).fetchone()[0]
        base_codes_before = dict(col._handle._vector_cache[cid].base.facets.codes)
    col.update(ids=["a"], metadatas=[{"filed_at": "2026-02-02"}])
    res_nonfacet = col.query(query_embeddings=[[1.0, 0.0]], n_results=1, include=["metadatas"])
    assert res_nonfacet.metadatas[0][0]["filed_at"] == "2026-02-02"
    stats_nf = backend.exact_cache_stats(palace.local_path)
    assert stats_nf["full_reloads"] == stats_before["full_reloads"]
    assert stats_nf["metadata_only_syncs"] == stats_before["metadata_only_syncs"] + 1
    assert stats_nf["delta_rows"] == 0
    if kind == "sqlite_exact":
        assert base_codes_before is not None
        after_codes = col._handle._vector_cache[cid].base.facets.codes
        for key in ("wing", "room", "source_file"):
            assert after_codes[key] is base_codes_before[key]

    # Facet metadata update (wing + room): metadata-only sync, 0 delta rows, filters update.
    col.update(ids=["a"], metadatas=[{"wing": "w_moved", "room": "r_moved"}])
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": "w1"}).ids == [[]]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": "w_moved"}).ids == [["a"]]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"room": "r_moved"}).ids == [["a"]]
    stats_facet = backend.exact_cache_stats(palace.local_path)
    assert stats_facet["full_reloads"] == stats_before["full_reloads"]
    assert stats_facet["metadata_only_syncs"] == stats_before["metadata_only_syncs"] + 2
    assert stats_facet["delta_rows"] == 0
    assert stats_facet["tombstone_rows"] == 0

    # Metadata-only update on a row currently inside delta!
    col.add(
        ids=["c"],
        documents=["doc c"],
        metadatas=[{"wing": "w_delta", "room": "r_delta"}],
        embeddings=[[0.5, 0.5]],
    )
    assert col.query(query_embeddings=[[0.5, 0.5]], where={"wing": "w_delta"}).ids == [["c"]]
    col.update(ids=["c"], metadatas=[{"wing": "w_delta_moved"}])
    assert col.query(query_embeddings=[[0.5, 0.5]], where={"wing": "w_delta"}).ids == [[]]
    assert col.query(query_embeddings=[[0.5, 0.5]], where={"wing": "w_delta_moved"}).ids == [["c"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == 1


def test_deletes_and_delete_all_auto_promotion(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b", "c"],
        documents=["a", "b", "c"],
        metadatas=[{"wing": "w"}] * 3,
        embeddings=[[1.0, 0.0], [0.8, 0.2], [0.0, 1.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b", "c"]]

    # Delete 1 base row -> tombstone without reload.
    col.delete(ids=["b"])
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "c"]]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": "w"}).ids == [["a", "c"]]
    stats = backend.exact_cache_stats(palace.local_path)
    assert stats["full_reloads"] == 1
    assert stats["tombstone_rows"] == 1

    # Add a delta row then delete it -> delta drops back to 0.
    col.add(ids=["d"], documents=["d"], metadatas=[{"wing": "w"}], embeddings=[[0.5, 0.5]])
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "d", "c"]]
    col.delete(ids=["d"])
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "c"]]
    assert backend.exact_cache_stats(palace.local_path)["delta_rows"] == 0

    # Delete all remaining rows -> dead base auto-promotes to empty (0 vector_bytes!).
    col.delete(ids=["a", "c"])
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [[]]
    assert backend.exact_cache_status(palace.local_path)["vector_bytes"] == 0
    stats_empty = backend.exact_cache_stats(palace.local_path)
    assert stats_empty["full_reloads"] == 1
    assert stats_empty["tombstone_rows"] == 0
    assert stats_empty["delta_rows"] == 0

    # Insert into now-empty collection -> auto-promotes straight to clean base.
    col.add(ids=["fresh"], documents=["fresh"], metadatas=[{"wing": "w"}], embeddings=[[0.0, 1.0]])
    assert col.query(query_embeddings=[[0.0, 1.0]], n_results=5).ids == [["fresh"]]
    stats_fresh = backend.exact_cache_stats(palace.local_path)
    assert stats_fresh["full_reloads"] == 1
    assert stats_fresh["delta_rows"] == 0
    assert stats_fresh["tombstone_rows"] == 0


# ---------------------------------------------------------------------------
# 2. Unrelated collection writes, delete_collection & rollbacks
# ---------------------------------------------------------------------------


def test_unrelated_collection_writes_and_delete_collection(exact_backend):
    _, backend, palace = exact_backend
    drawers = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    closets = backend.get_collection(palace=palace, collection_name="closets", create=True)
    drawers.add(ids=["d1"], documents=["d1"], metadatas=[{"wing": "w"}], embeddings=[[1.0, 0.0]])
    closets.add(ids=["c1"], documents=["c1"], metadatas=[{"wing": "w"}], embeddings=[[0.0, 1.0]])
    assert drawers.query(query_embeddings=[[1.0, 0.0]]).ids == [["d1"]]
    assert closets.query(query_embeddings=[[0.0, 1.0]]).ids == [["c1"]]
    stats0 = backend.exact_cache_stats(palace.local_path)
    assert stats0["full_reloads"] == 2

    # Writes to closets + ANALYZE + embedder identity must not reload or delta-touch drawers.
    closets.add(ids=["c2"], documents=["c2"], metadatas=[{"wing": "w"}], embeddings=[[1.0, 0.0]])
    closets.update(ids=["c1"], metadatas=[{"wing": "w2"}])
    closets.delete(ids=["c1"])
    closets.run_maintenance("analyze")
    assert drawers.query(query_embeddings=[[1.0, 0.0]]).ids == [["d1"]]
    stats1 = backend.exact_cache_stats(palace.local_path)
    assert stats1["full_reloads"] == 2
    assert stats1["noop_syncs"] >= 1
    assert stats1["delta_rows"] == 0

    # delete_collection drops closets from cache while drawers stays warm!
    bytes_before = backend.exact_cache_status(palace.local_path)["vector_bytes"]
    backend.delete_collection(palace.local_path, "closets")
    bytes_after = backend.exact_cache_status(palace.local_path)["vector_bytes"]
    assert bytes_after < bytes_before
    assert drawers.query(query_embeddings=[[1.0, 0.0]]).ids == [["d1"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == 2


def test_rolled_back_transactions_keep_cache_and_changelog_clean(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(ids=["a"], documents=["alpha"], metadatas=[{"wing": "w"}], embeddings=[[1.0, 0.0]])
    assert col.query(query_embeddings=[[1.0, 0.0]]).ids == [["a"]]
    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    clog_before = _count_changelog_rows(db_path)

    with pytest.raises(sqlite3.IntegrityError):
        col.add(
            ids=["good", "a"],
            documents=["g", "dup"],
            metadatas=[{"wing": "w"}, {"wing": "w"}],
            embeddings=[[0.0, 1.0], [0.0, 1.0]],
        )

    assert _count_changelog_rows(db_path) == clog_before
    assert col.query(query_embeddings=[[0.0, 1.0]], n_results=5).ids == [["a"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == 1


# ---------------------------------------------------------------------------
# 3. External SQLite connections (INSERT/UPDATE/DELETE/OR REPLACE/OR IGNORE/rowid)
# ---------------------------------------------------------------------------


def test_external_sqlite_commits_and_conflict_triggers(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b", "c"],
        documents=["da", "db", "dc"],
        metadatas=[{"wing": "w1"}, {"wing": "w1"}, {"wing": "w2"}],
        embeddings=[[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b", "c"]]
    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    reloads0 = backend.exact_cache_stats(palace.local_path)["full_reloads"]

    with sqlite3.connect(db_path) as ext:
        assert ext.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        cid = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]

        # 1. External INSERT
        ext.execute(
            """
            INSERT INTO documents
                (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
            VALUES (?, 'd', 'dd', '{"wing":"w1"}', ?, 2, '2026-01-01', '2026-01-01')
            """,
            (cid, _blob([0.9, 0.1])),
        )
        ext.commit()
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "d", "b", "c"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 2. External INSERT OR REPLACE (PK conflict with recursive_triggers=OFF!):
    # Must NOT leave replaced rowid of 'a' as a ghost duplicate.
    with sqlite3.connect(db_path) as ext:
        cid = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        ext.execute(
            """
            INSERT OR REPLACE INTO documents
                (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
            VALUES (?, 'a', 'da-replaced', '{"wing":"w9"}', ?, 2, '2026-01-01', '2026-01-01')
            """,
            (cid, _blob([0.0, -1.0])),
        )
        ext.commit()
    res = col.query(query_embeddings=[[1.0, 0.0]], n_results=10)
    assert res.ids[0].count("a") == 1
    assert res.ids == [["d", "b", "a", "c"]] or set(res.ids[0]) == {"a", "b", "c", "d"}
    assert col.query(query_embeddings=[[0.0, -1.0]], n_results=1).ids == [["a"]]
    assert (
        col.query(query_embeddings=[[0.0, -1.0]], where={"wing": "w1"}, n_results=10)
        .ids[0]
        .count("a")
        == 0
    )
    assert col.query(query_embeddings=[[0.0, -1.0]], where={"wing": "w9"}, n_results=10).ids == [
        ["a"]
    ]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 3. External INSERT OR IGNORE on existing PK (fires BEFORE INSERT op=5 without deleting!)
    with sqlite3.connect(db_path) as ext:
        cid = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        ext.execute(
            """
            INSERT OR IGNORE INTO documents
                (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
            VALUES (?, 'd', 'ignored', '{"wing":"bad"}', ?, 2, '2026-01-01', '2026-01-01')
            """,
            (cid, _blob([-1.0, 0.0])),
        )
        ext.commit()
    assert col.query(query_embeddings=[[0.9, 0.1]], n_results=1).ids == [["d"]]
    assert col.query(query_embeddings=[[0.9, 0.1]], where={"wing": "w1"}, n_results=1).ids == [
        ["d"]
    ]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 4. External UPDATE OR REPLACE ... SET id = ... (displaces conflicting rowid via bu_pk!)
    with sqlite3.connect(db_path) as ext:
        cid = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        ext.execute(
            "UPDATE OR REPLACE documents SET id = 'c' WHERE collection_id = ? AND id = 'b'",
            (cid,),
        )
        ext.commit()
    res_ur = col.query(query_embeddings=[[0.0, 1.0]], n_results=10)
    assert "b" not in res_ur.ids[0]
    assert res_ur.ids[0].count("c") == 1
    assert res_ur.ids[0][0] == "c"
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 5. External UPDATE rowid (changes tie-break order and frees old rowid!)
    with sqlite3.connect(db_path) as ext:
        cid = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        # Give 'a' and 'd' identical embeddings, then move 'a' to a smaller rowid than 'd'.
        ext.execute(
            "UPDATE documents SET embedding = ? WHERE collection_id = ? AND id IN ('a', 'd')",
            (_blob([1.0, 0.0]), cid),
        )
        ext.execute(
            "UPDATE documents SET rowid = 500 WHERE collection_id = ? AND id = 'd'",
            (cid,),
        )
        ext.execute(
            "UPDATE documents SET rowid = 100 WHERE collection_id = ? AND id = 'a'",
            (cid,),
        )
        ext.commit()
    res_rid = col.query(query_embeddings=[[1.0, 0.0]], n_results=2)
    assert res_rid.ids == [["a", "d"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 6. External DELETE + INSERT reusing exact same rowid
    with sqlite3.connect(db_path) as ext:
        cid = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        ext.execute("DELETE FROM documents WHERE rowid = 100")
        ext.execute(
            """
            INSERT INTO documents
                (rowid, collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
            VALUES (100, ?, 'reused', 'reused-doc', '{"wing":"reused"}', ?, 2, '2026-01-01', '2026-01-01')
            """,
            (cid, _blob([1.0, 0.0])),
        )
        ext.commit()
    res_reuse = col.query(
        query_embeddings=[[1.0, 0.0]],
        n_results=2,
        include=["documents", "metadatas", "distances"],
    )
    assert res_reuse.ids == [["reused", "d"]]
    assert res_reuse.documents[0][0] == "reused-doc"
    assert res_reuse.metadatas[0][0]["wing"] == "reused"
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0


# ---------------------------------------------------------------------------
# 4. Concurrent readers during writes & immutable read-only handoff
# ---------------------------------------------------------------------------


def test_concurrent_readers_see_consistent_snapshots(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=[f"d{i}" for i in range(10)],
        documents=[f"v0-d{i}" for i in range(10)],
        metadatas=[{"wing": "w0", "ver": 0} for _ in range(10)],
        embeddings=[[1.0, float(i) * 0.05] for i in range(10)],
    )
    col.query(query_embeddings=[[1.0, 0.0]], n_results=5)

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer_loop():
        try:
            for step in range(1, 25):
                target = f"d{step % 10}"
                col.update(
                    ids=[target],
                    documents=[f"v{step}-{target}"],
                    metadatas=[{"wing": f"w{step % 3}", "ver": step}],
                    embeddings=[[float(step), 1.0]],
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    def reader_loop():
        try:
            reader = backend.get_collection(
                palace=palace, collection_name="drawers", options={"read_only": True}
            )
            while not stop.is_set():
                try:
                    res = reader.query(
                        query_embeddings=[[1.0, 0.0]],
                        n_results=5,
                        include=["documents", "metadatas", "distances", "embeddings"],
                    )
                except BackendError:
                    # Expected only when 3 consecutive retries all collide with commits.
                    continue
                for doc_id, doc, meta, emb in zip(
                    res.ids[0], res.documents[0], res.metadatas[0], res.embeddings[0]
                ):
                    ver = meta["ver"]
                    assert doc == f"v{ver}-{doc_id}", f"torn read: {doc_id} doc={doc} meta={meta}"
                    if ver > 0:
                        assert emb[0] == pytest.approx(float(ver), abs=1e-4)
        except BaseException as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(writer_loop), pool.submit(reader_loop), pool.submit(reader_loop)]
        for fut in futs:
            fut.result(timeout=30)
    assert not errors


def test_immutable_readonly_reopen_preserves_warm_base_matrix(exact_backend):
    _, backend, palace = exact_backend
    writer = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    writer.add(
        ids=["a", "b"],
        documents=["da", "db"],
        metadatas=[{"wing": "w"}] * 2,
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    with writer._handle.lock:
        writer._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer._handle.conn.commit()
    backend.close_palace(palace)

    ro = backend.get_collection(
        palace=palace, collection_name="drawers", create=False, options={"read_only": True}
    )
    first_handle = ro._handle
    assert first_handle.immutable is True
    assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
    reloads_before = backend.exact_cache_stats(palace.local_path)["full_reloads"]

    # Peer writer commits 1 new row (creates WAL sidecars).
    peer = SQLiteExactBackend()
    try:
        peer_col = peer.get_collection(palace=palace, collection_name="drawers", create=False)
        peer_col.add(
            ids=["c"], documents=["dc"], metadatas=[{"wing": "w"}], embeddings=[[0.9, 0.1]]
        )

        # Reader retires immutable handle, hands off warm base to new handle, and syncs delta!
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "c", "b"]]
        assert first_handle.closed is True
        assert ro._handle is not first_handle
        stats = backend.exact_cache_stats(palace.local_path)
        assert stats["full_reloads"] == reloads_before
        assert stats["incremental_syncs"] >= 1
    finally:
        peer.close()


# ---------------------------------------------------------------------------
# 5. Legacy DB read-only fallback + live upgrade, dropped trigger, VACUUM, pruning
# ---------------------------------------------------------------------------


def _make_legacy_db_without_changelog(palace_path: str) -> None:
    backend = SQLiteExactBackend()
    palace = PalaceRef(id=palace_path, local_path=palace_path)
    try:
        col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
        col.add(
            ids=["a", "b"],
            documents=["da", "db"],
            metadatas=[{"wing": "w"}, {"wing": "w"}],
            embeddings=[[1.0, 0.0], [0.0, 1.0]],
        )
    finally:
        backend.close()
    db_path = os.path.join(palace_path, _DB_FILENAME)
    with sqlite3.connect(db_path) as conn:
        for trigger in _CHANGELOG_TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute("DROP TABLE IF EXISTS vector_changelog")
        conn.execute(
            "DELETE FROM meta WHERE key IN (?, ?)",
            (_CHANGELOG_EPOCH_KEY, _CHANGELOG_FLOOR_KEY),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()


def test_legacy_db_readonly_fallback_and_live_upgrade(exact_backend):
    _, backend, palace = exact_backend
    _make_legacy_db_without_changelog(palace.local_path)

    # Read-only open on legacy DB must not create vector_changelog or mutate schema.
    ro = backend.get_collection(
        palace=palace, collection_name="drawers", create=False, options={"read_only": True}
    )
    assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    with sqlite3.connect(db_path) as check:
        assert (
            check.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vector_changelog'"
            ).fetchone()
            is None
        )

    # Peer opens read-write -> _init_schema upgrades DB with vector_changelog + 8 triggers.
    peer = SQLiteExactBackend()
    try:
        pw = peer.get_collection(palace=palace, collection_name="drawers", create=False)
        pw.add(ids=["c"], documents=["dc"], metadatas=[{"wing": "w"}], embeddings=[[0.9, 0.1]])

        # Reader picks up upgrade via ONE safe full reload (watermark was None),
        # acquiring a valid watermark for all future writes!
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "c", "b"]]
        reloads_after_upgrade = backend.exact_cache_stats(palace.local_path)["full_reloads"]

        # Next write syncs incrementally with 0 full reloads!
        pw.add(ids=["d"], documents=["dd"], metadatas=[{"wing": "w"}], embeddings=[[0.8, 0.2]])
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "c", "d", "b"]]
        stats = backend.exact_cache_stats(palace.local_path)
        assert stats["full_reloads"] == reloads_after_upgrade
        assert stats["incremental_syncs"] >= 1
    finally:
        peer.close()


@pytest.mark.parametrize("dropped_trigger", _CHANGELOG_TRIGGERS)
def test_dropped_trigger_detected_via_schema_version_forces_full_reload(
    exact_backend, dropped_trigger
):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(ids=["a", "b"], documents=["da", "db"], metadatas=[{}, {}], embeddings=[[1, 0], [0, 1]])
    assert col.query(query_embeddings=[[1, 0]], n_results=5).ids == [["a", "b"]]
    reloads0 = backend.exact_cache_stats(palace.local_path)["full_reloads"]

    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    with sqlite3.connect(db_path) as ext:
        ext.execute(f"DROP TRIGGER {dropped_trigger}")
        ext.execute(
            "UPDATE documents SET embedding = ? WHERE id = 'a'",
            (_blob([-1.0, 0.0]),),
        )
        ext.commit()

    assert col.query(query_embeddings=[[1, 0]], n_results=5).ids == [["b", "a"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0 + 1
    if isinstance(backend, RustExactBackend):
        assert col._native_index is not None
        assert col._native_index.watermark() is None


def test_restore_and_catch_up_before_reader_polls(exact_backend):
    """An equal or higher log head does not prove we are on the same timeline."""
    kind, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(ids=["a", "b"], documents=["a", "b"], metadatas=[{}, {}], embeddings=[[1, 0], [0, 1]])
    db = os.path.join(palace.local_path, _DB_FILENAME)
    with (
        contextlib.closing(sqlite3.connect(db)) as peer,
        contextlib.closing(sqlite3.connect(":memory:")) as backup,
    ):
        peer.backup(backup)
        col.update(ids=["a", "b"], embeddings=[[0, 1], [1, 0]])
        assert col.query(query_embeddings=[[1, 0]]).ids == [["b", "a"]]
        backup.backup(peer)
        peer.execute("""UPDATE documents SET metadata_json = '{"wing":"restored"}'""")
        peer.commit()
        assert peer.execute("SELECT max(seq) FROM vector_changelog").fetchone()[0] == 4
        assert col.query(query_embeddings=[[1, 0]]).ids == [["a", "b"]]
        if kind == "rust_exact":
            assert col._native_index is not None


def test_repaired_log_does_not_hide_missed_updates(exact_backend):
    """A probe of one collection must not bless another's stale watermark."""
    kind, backend, palace = exact_backend
    warm = []
    for name in ("drawers", "closets"):
        col = backend.get_collection(palace=palace, collection_name=name, create=True)
        col.add(
            ids=["a", "b"], documents=["a", "b"], metadatas=[{}, {}], embeddings=[[1, 0], [0, 1]]
        )
        assert col.query(query_embeddings=[[1, 0]]).ids == [["a", "b"]]
        warm.append(col)
    db = os.path.join(palace.local_path, _DB_FILENAME)
    with contextlib.closing(sqlite3.connect(db)) as peer:
        peer.execute("DROP TRIGGER trg_documents_clog_au_vec")
        peer.execute("UPDATE documents SET embedding=? WHERE id='a'", (_blob([-1, 0]),))
        peer.commit()
    with contextlib.closing(SQLiteExactBackend()) as writer:
        writer.get_collection(palace=palace, collection_name="drawers", create=False)
    for col in warm:
        assert col.query(query_embeddings=[[1, 0]]).ids == [["b", "a"]]
        if kind == "rust_exact":
            assert col._native_index is not None


def test_vacuum_maintenance_bumps_epoch_and_forces_safe_reload(exact_backend):
    kind, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b", "c"],
        documents=["da", "db", "dc"],
        metadatas=[{"wing": "w"}] * 3,
        embeddings=[[1.0, 0.0], [0.5, 0.5], [0.0, 1.0]],
    )
    peer_backend = SQLiteExactBackend() if kind == "sqlite_exact" else RustExactBackend()
    try:
        reader = peer_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b", "c"]]
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b", "c"]]
        reader_reloads0 = peer_backend.exact_cache_stats(palace.local_path)["full_reloads"]

        db_path = os.path.join(palace.local_path, _DB_FILENAME)
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            epoch_before = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (_CHANGELOG_EPOCH_KEY,)
            ).fetchone()[0]

        col.delete(ids=["a"])
        col.run_maintenance("compact")

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            epoch_after = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (_CHANGELOG_EPOCH_KEY,)
            ).fetchone()[0]
            assert epoch_after != epoch_before
            assert len(epoch_after) == 32
            assert int(conn.execute("SELECT COUNT(*) FROM vector_changelog").fetchone()[0]) == 0

        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["b", "c"]]
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["b", "c"]]
        assert (
            peer_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reader_reloads0 + 1
        )
    finally:
        peer_backend.close()


def test_changelog_pruning_past_reader_cursor_falls_back_to_full_reload(exact_backend, monkeypatch):
    kind, backend, palace = exact_backend
    monkeypatch.setattr(sqlite_exact_mod, "_PRUNE_WRITE_INTERVAL", 5)
    monkeypatch.setattr(sqlite_exact_mod, "_PRUNE_MAX_SPAN", 10)
    monkeypatch.setattr(sqlite_exact_mod, "_PRUNE_KEEP_TAIL", 3)

    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(ids=["seed"], documents=["seed"], metadatas=[{}], embeddings=[[1.0, 0.0]])
    peer_backend = SQLiteExactBackend() if kind == "sqlite_exact" else RustExactBackend()
    try:
        reader = peer_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["seed"]]
        reloads0 = peer_backend.exact_cache_stats(palace.local_path)["full_reloads"]

        # Issue >15 writes so amortized pruning advances floor_seq past reader's watermark.seq.
        for i in range(18):
            col.add(
                ids=[f"p{i}"],
                documents=[f"doc {i}"],
                metadatas=[{}],
                embeddings=[[0.0, 1.0]],
            )
        db_path = os.path.join(palace.local_path, _DB_FILENAME)
        with sqlite3.connect(db_path) as conn:
            floor = int(
                conn.execute(
                    "SELECT value FROM meta WHERE key = ?", (_CHANGELOG_FLOOR_KEY,)
                ).fetchone()[0]
            )
            assert floor > 1

        res = reader.query(query_embeddings=[[1.0, 0.0]], n_results=30)
        assert len(res.ids[0]) == 19
        assert res.ids[0][0] == "seed"
        assert peer_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0 + 1
    finally:
        peer_backend.close()


# ---------------------------------------------------------------------------
# 6. Consolidation thresholds (small <=4 MiB compact vs large >4 MiB drop-before-reload)
# ---------------------------------------------------------------------------


def test_consolidation_small_base_compacts_in_memory(exact_backend, monkeypatch):
    _, backend, palace = exact_backend
    monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 4)
    monkeypatch.setattr(sqlite_exact_mod, "_COMPACT_BASE_BYTES_LIMIT", 4 * 1024 * 1024)

    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=[f"base{i}" for i in range(6)],
        documents=["b"] * 6,
        metadatas=[{"wing": "w"}] * 6,
        embeddings=[[0.0, 1.0] for _ in range(6)],
    )
    assert len(col.query(query_embeddings=[[1.0, 0.0]], n_results=20).ids[0]) == 6
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == 1

    # Add 5 rows one by one; the 5th crosses _MAX_DELTA_ROWS=4 -> in-memory compact().
    for i in range(5):
        col.add(
            ids=[f"d{i}"],
            documents=[f"d{i}"],
            metadatas=[{"wing": "w"}],
            embeddings=[[1.0, 0.0]],
        )
        res = col.query(query_embeddings=[[1.0, 0.0]], n_results=20)
        assert len(res.ids[0]) == 6 + i + 1

    stats = backend.exact_cache_stats(palace.local_path)
    assert stats["full_reloads"] == 1, "small base should compact in memory without full reload"
    assert stats["compactions"] >= 1
    assert stats["delta_rows"] == 0
    assert stats["tombstone_rows"] == 0


def test_consolidation_large_base_drops_before_full_reload(exact_backend, monkeypatch):
    kind, backend, palace = exact_backend
    monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 3)
    # Force base_bytes > limit so consolidation chooses drop-before-reload (1x RAM).
    monkeypatch.setattr(sqlite_exact_mod, "_COMPACT_BASE_BYTES_LIMIT", 16)

    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=[f"base{i}" for i in range(10)],
        documents=["b"] * 10,
        metadatas=[{"wing": "w"}] * 10,
        embeddings=[[0.0, 1.0] for _ in range(10)],
    )
    assert len(col.query(query_embeddings=[[1.0, 0.0]], n_results=20).ids[0]) == 10
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == 1

    # Verify old cached matrix is already dropped when the replacement full reload begins!
    cache_empty_at_reload: list[bool] = []
    if kind == "sqlite_exact":
        orig_load = SQLiteExactCollection._load_all_vectors

        def spy_load(self, cur, cid, expected):
            cache_empty_at_reload.append(cid not in self._handle._vector_cache)
            return orig_load(self, cur, cid, expected)

        monkeypatch.setattr(SQLiteExactCollection, "_load_all_vectors", spy_load)
    else:
        orig_loader = rust_exact_mod._load_native_index

        def spy_native_load(collection, cur, cid):
            name = collection._collection_name
            cache_empty_at_reload.append(name not in col._handle._native_cache)
            return orig_loader(collection, cur, cid)

        monkeypatch.setattr(rust_exact_mod, "_load_native_index", spy_native_load)

    for i in range(4):
        col.add(
            ids=[f"d{i}"],
            documents=[f"d{i}"],
            metadatas=[{"wing": "w"}],
            embeddings=[[1.0, 0.0]],
        )
        res = col.query(query_embeddings=[[1.0, 0.0]], n_results=20)
        assert len(res.ids[0]) == 10 + i + 1

    stats = backend.exact_cache_stats(palace.local_path)
    assert stats["compactions"] >= 1
    assert stats["full_reloads"] == 2
    assert stats["delta_rows"] == 0
    assert cache_empty_at_reload == [True], "old base matrix must be dropped before full reload"


def test_consolidation_tombstone_ratio_triggers_compaction(exact_backend, monkeypatch):
    _, backend, palace = exact_backend
    monkeypatch.setattr(sqlite_exact_mod, "_TOMBSTONE_COMPACT_MIN_BASE", 10)
    monkeypatch.setattr(sqlite_exact_mod, "_TOMBSTONE_COMPACT_RATIO", 0.2)

    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=[f"r{i}" for i in range(10)],
        documents=["x"] * 10,
        metadatas=[{"wing": "w"}] * 10,
        embeddings=[[1.0, float(i)] for i in range(10)],
    )
    assert len(col.query(query_embeddings=[[1.0, 0.0]], n_results=20).ids[0]) == 10
    col.delete(ids=["r0", "r1"])  # 2/10 = 0.20 >= threshold
    assert len(col.query(query_embeddings=[[1.0, 0.0]], n_results=20).ids[0]) == 8
    stats = backend.exact_cache_stats(palace.local_path)
    assert stats["compactions"] >= 1
    assert stats["tombstone_rows"] == 0


# ---------------------------------------------------------------------------
# 7. Exact ranking, tie-breaking, float32 extremes, filters, embeddings & lexical parity
# ---------------------------------------------------------------------------


def test_exact_tie_breaking_and_float32_extremes_across_segments(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["row1", "row2", "row3"],
        documents=["d1", "d2", "d3"],
        metadatas=[{"wing": "w"}] * 3,
        embeddings=[[0.0, 1.0], [1.0, 0.0], [1.0, 0.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=3).ids == [["row2", "row3", "row1"]]

    # Insert row4 into delta FIRST, then update row1 (lower rowid!) into delta SECOND.
    # delta.rowids is [4, 1] (unsorted!); exact rowid tie-break must rank row1 < row2 < row3 < row4!
    col.add(ids=["row4"], documents=["d4"], metadatas=[{"wing": "w"}], embeddings=[[1.0, 0.0]])
    col.update(ids=["row1"], embeddings=[[1.0, 0.0]])

    for k in (1, 2, 3, 4):
        expected = ["row1", "row2", "row3", "row4"][:k]
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=k).ids == [expected]
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=k, where={"wing": "w"}).ids == [
            expected
        ]
        assert col.query(
            query_embeddings=[[1.0, 0.0]],
            n_results=k,
            include=["embeddings", "distances", "documents"],
        ).ids == [expected]

    # Float32 extremes across base + delta must match cold reference bit-for-bit.
    for mag in (1e20, 1e-30, 2**-149):
        cname = f"ext_{str(mag).replace('-', 'm').replace('+', 'p').replace('.', '_')}"
        ec = backend.get_collection(palace=palace, collection_name=cname, create=True)
        ec.add(
            ids=["e0", "e1"],
            documents=["0", "1"],
            metadatas=[{}, {}],
            embeddings=[[mag, 0.0], [0.0, mag]],
        )
        ec.query(query_embeddings=[[mag, 0.0]], n_results=2)
        ec.add(
            ids=["e2", "e3"],
            documents=["2", "3"],
            metadatas=[{}, {}],
            embeddings=[[0.0, 0.0], [-mag, 0.0]],
        )
        res_inc = ec.query(query_embeddings=[[mag, 0.0]], n_results=4)
        assert res_inc.ids == [["e0", "e1", "e2", "e3"]]
        assert res_inc.distances[0] == pytest.approx([0.0, 1.0, 1.0, 2.0], abs=1e-6)


def test_full_parity_against_cold_reference_across_filters_embeddings_and_lexical(exact_backend):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    rng = np.random.default_rng(123)
    vecs = rng.standard_normal((12, 4)).astype(np.float32).tolist()
    col.add(
        ids=[f"id{i}" for i in range(12)],
        documents=[f"alpha keyword{i % 4} item {i}" for i in range(12)],
        metadatas=[
            {
                "wing": "w_a" if i % 3 == 0 else ("w_b" if i % 3 == 1 else "w\x00esc"),
                "room": f"r{i % 2}",
                "source_file": 2 if i == 11 else f"f{i % 3}.md",
                "score": i,
            }
            for i in range(12)
        ],
        embeddings=vecs,
    )
    # Warm base snapshot
    col.query(query_embeddings=[vecs[0]], n_results=5)

    # Apply a mixed sequence of mutations that exercise base tombstones, delta rows,
    # delta meta updates, base meta updates, and doc-only updates.
    col.add(
        ids=["id12", "id13"],
        documents=["alpha keyword0 added twelve", "beta keyword1 added thirteen"],
        metadatas=[
            {"wing": "w_a", "room": "r0", "source_file": "f0.md", "score": 12},
            {"wing": "w_b", "room": "r1", "source_file": "2", "score": 13},
        ],
        embeddings=[vecs[0], vecs[1]],
    )
    col.update(ids=["id2"], embeddings=[vecs[0]], documents=["alpha keyword2 vec updated"])
    col.update(ids=["id3"], metadatas=[{"wing": "w_b", "room": "r1"}])
    col.update(ids=["id4"], documents=["alpha doc only updated"])
    col.delete(ids=["id5", "id6"])
    col.update(ids=["id12"], metadatas=[{"room": "r1"}])

    # Compare every query shape against a fresh cold-loaded reference backend!
    ref_backend = SQLiteExactBackend()
    try:
        ref = ref_backend.get_collection(palace=palace, collection_name="drawers", create=False)
        queries = [
            {},
            {"where": {"wing": "w_a"}},
            {"where": {"wing": "w\x00esc"}},
            {"where": {"wing": {"$in": ["w_a", "w_b"]}}},
            {"where": {"room": "r1"}},
            {"where": {"$and": [{"wing": {"$in": ["w_a", "w_b"]}}, {"room": "r1"}]}},
            {"where": {"$or": [{"source_file": 2}, {"source_file": "2"}]}},
            {"where": {"score": {"$gte": 8}}},
            {"where_document": {"$contains": "updated"}},
        ]
        for q_kwargs in queries:
            params = dict(
                query_embeddings=[vecs[0], vecs[1]],
                n_results=6,
                include=["documents", "metadatas", "distances", "embeddings"],
                **q_kwargs,
            )
            actual = col.query(**params)
            expected = ref.query(**params)
            assert actual.ids == expected.ids, f"ids mismatch for {q_kwargs}"
            assert actual.documents == expected.documents
            assert actual.metadatas == expected.metadatas
            for a_d, e_d in zip(actual.distances, expected.distances):
                assert a_d == pytest.approx(e_d, abs=1e-6)
            for a_e, e_e in zip(actual.embeddings, expected.embeddings):
                assert len(a_e) == len(e_e)
                for av, ev in zip(a_e, e_e):
                    assert av == pytest.approx(ev, abs=1e-6)

        # Lexical search parity
        assert (
            col.lexical_search(query="alpha updated", n_results=5).hits
            == ref.lexical_search(query="alpha updated", n_results=5).hits
        )
    finally:
        ref_backend.close()


# ---------------------------------------------------------------------------
# 8. Observability contract & NumPy view lifetime safety
# ---------------------------------------------------------------------------


def test_observability_status_keys_unchanged_and_stats_exposed(exact_backend):
    kind, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(ids=["a", "b"], documents=["da", "db"], metadatas=[{}, {}], embeddings=[[1, 0], [0, 1]])
    col.query(query_embeddings=[[1, 0]])

    status = backend.exact_cache_status(palace.local_path)
    expected_keys = {"numpy_matrices", "native_indexes", "vector_bytes"}
    if kind == "rust_exact":
        expected_keys |= {"native_available", "shared_matrices"}
    assert set(status) == expected_keys

    stats = backend.exact_cache_stats(palace.local_path)
    expected_stat_keys = {
        "full_reloads",
        "incremental_syncs",
        "metadata_only_syncs",
        "noop_syncs",
        "compactions",
        "delta_rows",
        "delta_bytes",
        "tombstone_rows",
    }
    assert set(stats) == expected_stat_keys

    detailed = backend.exact_cache_status(palace.local_path, detailed=True)
    assert expected_keys <= set(detailed)
    assert expected_stat_keys <= set(detailed)


def test_numpy_view_lifetime_safe_across_deltas_compactions_and_close(exact_backend, monkeypatch):
    kind, backend, palace = exact_backend
    monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 2)
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b", "c"],
        documents=["da", "db", "dc"],
        metadatas=[{"wing": "w"}] * 3,
        embeddings=[[1.0, 0.0], [0.0, 1.0], [0.6, 0.8]],
    )
    col.query(query_embeddings=[[1.0, 0.0]], where={"wing": "w"})
    if kind == "sqlite_exact":
        cid = col._handle.conn.execute(
            "SELECT id FROM collections WHERE name='drawers'"
        ).fetchone()[0]
        saved_slice = col._handle._vector_cache[cid].base.matrix[-1].copy()
        saved_view = col._handle._vector_cache[cid].base.matrix[-1]
    else:
        saved_view = np.asarray(col._native_index)[-1]
        saved_slice = saved_view.copy()

    # Apply deltas + trigger compaction + close_palace + GC.
    col.update(ids=["c"], embeddings=[[-1.0, 0.0]])
    col.query(query_embeddings=[[1.0, 0.0]])
    col.add(
        ids=["d", "e"], documents=["dd", "de"], metadatas=[{}, {}], embeddings=[[0, -1], [1, 1]]
    )
    col.query(query_embeddings=[[1.0, 0.0]])
    backend.close_palace(palace)
    gc.collect()
    np.testing.assert_array_equal(saved_view, saved_slice)


# ---------------------------------------------------------------------------
# 9. RustExactCollection contract tests with faithful PyO3 mock
#    (verifies every rust_exact.py incremental branch regardless of wheel version)
# ---------------------------------------------------------------------------


class _MockStorage:
    def __init__(self, arr: np.ndarray):
        self._arr = np.ascontiguousarray(arr, dtype=np.float32)
        self._arr.flags.writeable = False

    @property
    def __array_interface__(self):
        return {
            "version": 3,
            "shape": self._arr.shape,
            "typestr": "<f4",
            "data": (self._arr.ctypes.data, True),
        }


def _pack_filter_columns(rows: list[tuple[object, object, object]]) -> dict:
    out = {}
    for idx, key in enumerate(("wing", "room", "source_file")):
        labels: list[str] = []
        by_name: dict[str, int] = {}
        codes = array("I")
        has_non_text = False
        for r in rows:
            val = r[idx]
            if val is None:
                codes.append(0)
            elif isinstance(val, str):
                code = by_name.get(val)
                if code is None:
                    code = len(labels) + 1
                    labels.append(val)
                    by_name[val] = code
                codes.append(code)
            else:
                has_non_text = True
                codes.append(0)
        out[key] = (None if has_non_text else labels, codes.tobytes())
    return out


class _ContractMockNativeIndex:
    """In-memory Python double matching the pinned PyO3 NativeVectorIndex contract."""

    load_calls: list[tuple] = []
    rank_segment_calls: int = 0
    compact_calls: int = 0

    def __init__(
        self,
        *,
        dim: int,
        base_rowids: list[int],
        base_ids: list[str],
        base_mat: np.ndarray,
        base_meta: list[tuple[object, object, object]],
        base_token: object,
        base_filter_gen: tuple[int, int, int],
        tombstones: set[int],
        delta_rowids: list[int],
        delta_ids: list[str],
        delta_mat: np.ndarray,
        delta_meta: list[tuple[object, object, object]],
        watermark: tuple[str, int, int, int] | None,
    ):
        self._dim = dim
        self._base_rowids = base_rowids
        self._base_ids = base_ids
        self._base_mat = np.ascontiguousarray(base_mat, dtype=np.float32)
        self._base_mat.flags.writeable = False
        self._base_meta = base_meta
        self._base_token = base_token
        self._base_filter_gen = base_filter_gen
        self._tombstones = set(tombstones)
        self._delta_rowids = delta_rowids
        self._delta_ids = delta_ids
        self._delta_mat = np.ascontiguousarray(delta_mat, dtype=np.float32)
        self._delta_mat.flags.writeable = False
        self._delta_meta = delta_meta
        self._watermark = watermark

    @classmethod
    def load_from_rows(cls, rows, count, dim, watermark=None):
        cls.load_calls.append((count, dim, watermark))
        rows = list(rows)
        assert len(rows) == count
        rowids = [int(r[0]) for r in rows]
        ids = [str(r[1]) for r in rows]
        vecs = [np.frombuffer(r[2], dtype=np.float32) for r in rows]
        d = int(dim or (vecs[0].size if vecs else 0))
        mat = np.stack(vecs) if vecs else np.zeros((0, d), dtype=np.float32)
        meta = [(r[3], r[4], r[5]) for r in rows]
        wm = watermark
        return cls(
            dim=d,
            base_rowids=rowids,
            base_ids=ids,
            base_mat=mat,
            base_meta=meta,
            base_token=object(),
            base_filter_gen=(1, 1, 1),
            tombstones=set(),
            delta_rowids=[],
            delta_ids=[],
            delta_mat=np.zeros((0, d), dtype=np.float32),
            delta_meta=[],
            watermark=wm,
        )

    def has_delta(self) -> bool:
        return bool(self._delta_rowids or self._tombstones)

    def len(self) -> int:
        return (len(self._base_rowids) - len(self._tombstones)) + len(self._delta_rowids)

    def is_empty(self) -> bool:
        return self.len() == 0

    def dim(self) -> int:
        return self._dim

    def base_len(self) -> int:
        return len(self._base_rowids)

    def delta_len(self) -> int:
        return len(self._delta_rowids)

    def tombstone_count(self) -> int:
        return len(self._tombstones)

    def base_ptr(self) -> int:
        return id(self._base_token)

    def base_filter_gen(self) -> tuple[int, int, int]:
        return self._base_filter_gen

    def watermark(self):
        return self._watermark

    def with_watermark(self, epoch, seq, min_rowid, max_rowid):
        return _ContractMockNativeIndex(
            dim=self._dim,
            base_rowids=self._base_rowids,
            base_ids=self._base_ids,
            base_mat=self._base_mat,
            base_meta=self._base_meta,
            base_token=self._base_token,
            base_filter_gen=self._base_filter_gen,
            tombstones=self._tombstones,
            delta_rowids=self._delta_rowids,
            delta_ids=self._delta_ids,
            delta_mat=self._delta_mat,
            delta_meta=self._delta_meta,
            watermark=(str(epoch), int(seq), int(min_rowid), int(max_rowid)),
        )

    @property
    def __array_interface__(self):
        if self.has_delta():
            raise ValueError("cannot export flat array when has_delta() is True")
        return {
            "version": 3,
            "shape": self._base_mat.shape,
            "typestr": "<f4",
            "data": (self._base_mat.ctypes.data, True),
        }

    def base_view(self):
        return _MockStorage(self._base_mat)

    def delta_view(self):
        return _MockStorage(self._delta_mat)

    def id_at(self, row: int) -> str:
        if self.has_delta():
            raise ValueError("has_delta")
        return self._base_ids[row]

    def base_id_at(self, row: int) -> str:
        return self._base_ids[row]

    def delta_id_at(self, row: int) -> str:
        return self._delta_ids[row]

    def base_rowids_bytes(self) -> bytes:
        return np.asarray(self._base_rowids, dtype="<i8").tobytes()

    def delta_rowids_bytes(self) -> bytes:
        return np.asarray(self._delta_rowids, dtype="<i8").tobytes()

    def base_tombstones_bytes(self):
        if not self._tombstones:
            return None
        return bytes(1 if i in self._tombstones else 0 for i in range(len(self._base_rowids)))

    def filter_columns(self):
        if self.has_delta():
            raise ValueError("has_delta")
        return _pack_filter_columns(self._base_meta)

    def base_filter_columns(self):
        return _pack_filter_columns(self._base_meta)

    def delta_filter_columns(self):
        return _pack_filter_columns(self._delta_meta)

    def apply_delta(self, upserts, meta_updates, deletes, watermark=None):
        tomb = set(self._tombstones)
        base_pos = {rid: i for i, rid in enumerate(self._base_rowids)}
        delta_rows = {
            rid: (did, vec, meta)
            for rid, did, vec, meta in zip(
                self._delta_rowids, self._delta_ids, self._delta_mat, self._delta_meta
            )
        }
        for rid in deletes:
            delta_rows.pop(rid, None)
            if rid in base_pos:
                tomb.add(base_pos[rid])
        dim = self._dim
        for rid, did, blob, w, r, sf in upserts:
            vec = np.frombuffer(blob, dtype=np.float32)
            if dim == 0:
                dim = int(vec.size)
            elif vec.size != dim:
                return None
            if rid in base_pos:
                tomb.add(base_pos[rid])
            delta_rows[rid] = (did, vec.copy(), (w, r, sf))
        new_base_meta = list(self._base_meta)
        g0, g1, g2 = self._base_filter_gen
        for rid, w, r, sf in meta_updates:
            if rid in delta_rows:
                did, vec, _ = delta_rows[rid]
                delta_rows[rid] = (did, vec, (w, r, sf))
            elif rid in base_pos and base_pos[rid] not in tomb:
                slot = base_pos[rid]
                old = new_base_meta[slot]
                if old[0] != w:
                    g0 += 1
                if old[1] != r:
                    g1 += 1
                if old[2] != sf:
                    g2 += 1
                new_base_meta[slot] = (w, r, sf)
            else:
                return None
        d_rowids = list(delta_rows.keys())
        d_ids = [delta_rows[r][0] for r in d_rowids]
        d_mat = (
            np.stack([delta_rows[r][1] for r in d_rowids])
            if d_rowids
            else np.zeros((0, dim), dtype=np.float32)
        )
        d_meta = [delta_rows[r][2] for r in d_rowids]
        if len(tomb) == len(self._base_rowids):
            order = sorted(range(len(d_rowids)), key=lambda i: d_rowids[i])
            return _ContractMockNativeIndex(
                dim=dim,
                base_rowids=[d_rowids[i] for i in order],
                base_ids=[d_ids[i] for i in order],
                base_mat=d_mat[order] if order else np.zeros((0, dim), dtype=np.float32),
                base_meta=[d_meta[i] for i in order],
                base_token=object(),
                base_filter_gen=(1, 1, 1),
                tombstones=set(),
                delta_rowids=[],
                delta_ids=[],
                delta_mat=np.zeros((0, dim), dtype=np.float32),
                delta_meta=[],
                watermark=watermark,
            )
        return _ContractMockNativeIndex(
            dim=dim,
            base_rowids=self._base_rowids,
            base_ids=self._base_ids,
            base_mat=self._base_mat,
            base_meta=new_base_meta,
            base_token=self._base_token,
            base_filter_gen=(g0, g1, g2),
            tombstones=tomb,
            delta_rowids=d_rowids,
            delta_ids=d_ids,
            delta_mat=d_mat,
            delta_meta=d_meta,
            watermark=watermark,
        )

    def compact(self):
        type(self).compact_calls += 1
        items = [
            (self._base_rowids[i], self._base_ids[i], self._base_mat[i], self._base_meta[i])
            for i in range(len(self._base_rowids))
            if i not in self._tombstones
        ] + [
            (self._delta_rowids[i], self._delta_ids[i], self._delta_mat[i], self._delta_meta[i])
            for i in range(len(self._delta_rowids))
        ]
        items.sort(key=lambda t: t[0])
        return _ContractMockNativeIndex(
            dim=self._dim,
            base_rowids=[t[0] for t in items],
            base_ids=[t[1] for t in items],
            base_mat=np.stack([t[2] for t in items])
            if items
            else np.zeros((0, self._dim), dtype=np.float32),
            base_meta=[t[3] for t in items],
            base_token=object(),
            base_filter_gen=(1, 1, 1),
            tombstones=set(),
            delta_rowids=[],
            delta_ids=[],
            delta_mat=np.zeros((0, self._dim), dtype=np.float32),
            delta_meta=[],
            watermark=self._watermark,
        )

    def _score_all(self, q, wings):
        qv = np.asarray(q, dtype=np.float32)
        cands = []
        for seg_idx, (rids, ids, mat, meta, dead) in enumerate(
            [
                (
                    self._base_rowids,
                    self._base_ids,
                    self._base_mat,
                    self._base_meta,
                    self._tombstones,
                ),
                (self._delta_rowids, self._delta_ids, self._delta_mat, self._delta_meta, set()),
            ]
        ):
            if len(rids) == 0:
                continue
            dists = sqlite_exact_mod._cosine_distances(mat, qv)
            for i, (rid, did, m) in enumerate(zip(rids, ids, meta)):
                if seg_idx == 0 and i in dead:
                    continue
                if wings is not None and m[0] not in wings:
                    continue
                cands.append((float(dists[i]), rid, did, m[0], m[1]))
        cands.sort(key=lambda c: (c[0], c[1]))
        return cands

    def query_parallel(self, q, k=10, filter_wing=None):
        wings = {filter_wing} if filter_wing is not None else None
        return [
            (did, dist, max(0.0, 1.0 - dist), w, r)
            for dist, _, did, w, r in self._score_all(q, wings)[:k]
        ]

    def query_wings(self, q, k, names):
        return [(did, dist) for dist, _, did, _, _ in self._score_all(q, set(names))[:k]]

    def rank_segment_distances(self, base_data: bytes, delta_data: bytes, k: int):
        type(self).rank_segment_calls += 1
        bd = np.frombuffer(base_data, dtype=np.float32)
        dd = np.frombuffer(delta_data, dtype=np.float32)
        cands = [
            (float(bd[i]), self._base_rowids[i], self._base_ids[i])
            for i in range(len(self._base_rowids))
            if i not in self._tombstones
        ] + [
            (float(dd[i]), self._delta_rowids[i], self._delta_ids[i])
            for i in range(len(self._delta_rowids))
        ]
        cands.sort(key=lambda c: (c[0], c[1]))
        return [(did, dist) for dist, _, did in cands[:k]]


def test_rust_exact_incremental_contract_view_reuse_and_macos_dispatch(tmp_path, monkeypatch):
    _ContractMockNativeIndex.load_calls = []
    _ContractMockNativeIndex.rank_segment_calls = 0
    _ContractMockNativeIndex.compact_calls = 0
    monkeypatch.setattr(rust_exact_mod, "_NativeVectorIndex", _ContractMockNativeIndex)
    monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 3)

    backend = RustExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
        col.add(
            ids=["a", "b"],
            documents=["da", "db"],
            metadatas=[{"wing": "w1", "room": "r1"}, {"wing": "w2", "room": "r2"}],
            embeddings=[[1.0, 0.0], [0.0, 1.0]],
        )
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
        assert len(_ContractMockNativeIndex.load_calls) == 1
        base_norms_ref = col._handle._native_cache["drawers"].view.base.norms
        base_rowids_ref = col._handle._native_cache["drawers"].view.base.rowids
        base_facets_ref = col._handle._native_cache["drawers"].view.base.facets

        # 1. Insert -> base_ptr unchanged -> base norms, rowids, AND facets reused (0 ms!).
        col.add(
            ids=["c"],
            documents=["dc"],
            metadatas=[{"wing": "w1", "room": "r1"}],
            embeddings=[[0.9, 0.1]],
        )
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "c", "b"]]
        assert len(_ContractMockNativeIndex.load_calls) == 1
        view_after_add = col._handle._native_cache["drawers"].view
        assert view_after_add.base.norms is base_norms_ref
        assert view_after_add.base.rowids is base_rowids_ref
        assert view_after_add.base.facets is base_facets_ref
        assert col.query(query_embeddings=[[1.0, 0.0]], where={"room": "r1"}).ids == [["a", "c"]]

        # 2. Non-facet meta update -> base facets STILL reused!
        col.update(ids=["a"], metadatas=[{"filed_at": "2026-05-01"}])
        col.query(query_embeddings=[[1.0, 0.0]])
        assert col._handle._native_cache["drawers"].view.base.facets is base_facets_ref

        # 3. Facet meta update -> base_norms/rowids STILL reused, base_facets rebuilt!
        col.update(ids=["a"], metadatas=[{"room": "r9"}])
        assert col.query(query_embeddings=[[1.0, 0.0]], where={"room": "r9"}).ids == [["a"]]
        view_after_meta = col._handle._native_cache["drawers"].view
        assert view_after_meta.base.norms is base_norms_ref
        assert view_after_meta.base.rowids is base_rowids_ref
        assert view_after_meta.base.facets is not base_facets_ref

        # 4. macOS Accelerate dispatch calls rank_segment_distances when has_delta() is True!
        monkeypatch.setattr(rust_exact_mod.sys, "platform", "darwin")
        monkeypatch.setattr(_ContractMockNativeIndex, "len", lambda self: 10_000)
        hits = col._native_hits(col._native_index, np.asarray([1.0, 0.0], dtype=np.float32), 2, ())
        assert _ContractMockNativeIndex.rank_segment_calls == 1
        assert [h[0] for h in hits] == ["a", "c"]
        monkeypatch.undo()
        monkeypatch.setattr(rust_exact_mod, "_NativeVectorIndex", _ContractMockNativeIndex)
        monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 3)

        # 5. Exceeding _MAX_DELTA_ROWS on small base triggers compact() with 0 extra reloads!
        col.add(
            ids=["d", "e", "f"],
            documents=["d", "e", "f"],
            metadatas=[{}] * 3,
            embeddings=[[0.2, 0.8], [0.3, 0.7], [0.4, 0.6]],
        )
        assert len(col.query(query_embeddings=[[1.0, 0.0]], n_results=10).ids[0]) == 6
        assert _ContractMockNativeIndex.compact_calls == 1
        assert len(_ContractMockNativeIndex.load_calls) == 1
        assert backend.exact_cache_stats(palace.local_path)["compactions"] == 1

        # 6. The native loader consumes the existing immutable reader's stream.
        with col._handle.lock:
            col._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            col._handle.conn.commit()
        backend.close_palace(palace)
        ro = backend.get_collection(
            palace=palace, collection_name="drawers", create=False, options={"read_only": True}
        )
        assert ro._handle.immutable is True
        assert len(ro.query(query_embeddings=[[1.0, 0.0]], n_results=10).ids[0]) == 6
        assert _ContractMockNativeIndex.load_calls[-1][0] == 6
        assert not os.path.exists(os.path.join(palace.local_path, _DB_FILENAME + "-wal"))
    finally:
        backend.close()


def test_external_raw_vacuum_and_cross_collection_moves(exact_backend):
    _, backend, palace = exact_backend
    drawers = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    closets = backend.get_collection(palace=palace, collection_name="closets", create=True)
    drawers.add(
        ids=["d0", "d1", "d2"],
        documents=["d0", "d1", "d2"],
        metadatas=[{"wing": "w"}] * 3,
        embeddings=[[1.0, 0.0], [0.5, 0.5], [0.0, 1.0]],
    )
    closets.add(
        ids=["c0"],
        documents=["c0"],
        metadatas=[{"wing": "w"}],
        embeddings=[[0.0, 1.0]],
    )
    assert drawers.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["d0", "d1", "d2"]]
    assert closets.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["c0"]]
    reloads0 = backend.exact_cache_stats(palace.local_path)["full_reloads"]

    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    # 1. Cross-collection UPDATE sets collection_id -> removes from drawers, adds to closets.
    with contextlib.closing(sqlite3.connect(db_path)) as ext:
        cid_d = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        cid_c = ext.execute("SELECT id FROM collections WHERE name='closets'").fetchone()[0]
        ext.execute(
            "UPDATE documents SET collection_id = ? WHERE collection_id = ? AND id = 'd0'",
            (cid_c, cid_d),
        )
        ext.commit()
    assert drawers.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["d1", "d2"]]
    assert closets.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["d0", "c0"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 2. Cross-collection explicit rowid INSERT OR REPLACE displaces row in drawers.
    with contextlib.closing(sqlite3.connect(db_path)) as ext:
        cid_d = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        cid_c = ext.execute("SELECT id FROM collections WHERE name='closets'").fetchone()[0]
        d1_rowid = ext.execute(
            "SELECT rowid FROM documents WHERE collection_id = ? AND id = 'd1'", (cid_d,)
        ).fetchone()[0]
        ext.execute(
            """
            INSERT OR REPLACE INTO documents
                (rowid, collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
            VALUES (?, ?, 'c_stolen', 'stolen', '{"wing":"w"}', ?, 2, '2026-01-01', '2026-01-01')
            """,
            (d1_rowid, cid_c, _blob([0.9, 0.1])),
        )
        ext.commit()
    assert drawers.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["d2"]]
    assert set(closets.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids[0]) == {
        "d0",
        "c_stolen",
        "c0",
    }
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

    # 3. Belt-and-suspenders (min_rowid, max_rowid) mismatch guard:
    # simulate an external raw VACUUM / trigger-bypass tool that renumbers rowid
    # without bumping vector_changelog_epoch or leaving changelog entries for drawers.
    with contextlib.closing(sqlite3.connect(db_path)) as ext:
        cid_d = ext.execute("SELECT id FROM collections WHERE name='drawers'").fetchone()[0]
        max_before = int(
            ext.execute("SELECT COALESCE(MAX(seq), 0) FROM vector_changelog").fetchone()[0]
        )
        ext.execute(
            "UPDATE documents SET rowid = 999 WHERE collection_id = ? AND id = 'd2'",
            (cid_d,),
        )
        ext.execute("DELETE FROM vector_changelog WHERE seq > ?", (max_before,))
        ext.commit()
    reloads_before_vac = backend.exact_cache_stats(palace.local_path)["full_reloads"]
    assert drawers.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["d2"]]
    assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads_before_vac + 1


def test_rust_exact_contract_fallbacks_large_base_and_legacy_wheel(tmp_path, monkeypatch):
    _ContractMockNativeIndex.load_calls = []
    _ContractMockNativeIndex.compact_calls = 0
    monkeypatch.setattr(rust_exact_mod, "_NativeVectorIndex", _ContractMockNativeIndex)
    monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 2)
    # Force base_bytes > limit so consolidation chooses drop-before-reload (1x RAM).
    monkeypatch.setattr(sqlite_exact_mod, "_COMPACT_BASE_BYTES_LIMIT", 8)

    backend = RustExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
        col.add(
            ids=["a", "b", "c"],
            documents=["da", "db", "dc"],
            metadatas=[{"wing": "w"}] * 3,
            embeddings=[[1.0, 0.0], [0.5, 0.5], [0.0, 1.0]],
        )
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b", "c"]]
        assert len(_ContractMockNativeIndex.load_calls) == 1

        # apply_delta returning None triggers safe full reload without crashing.
        orig_apply = _ContractMockNativeIndex.apply_delta
        monkeypatch.setattr(_ContractMockNativeIndex, "apply_delta", lambda *a, **kw: None)
        col.add(ids=["d"], documents=["dd"], metadatas=[{"wing": "w"}], embeddings=[[0.9, 0.1]])
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "d", "b", "c"]]
        assert len(_ContractMockNativeIndex.load_calls) == 2
        monkeypatch.setattr(_ContractMockNativeIndex, "apply_delta", orig_apply)

        # Exceed _MAX_DELTA_ROWS=2 with base_bytes (32) > limit (8): drop-before-reload!
        empty_on_reload: list[bool] = []
        orig_load = _ContractMockNativeIndex.load_from_rows

        @classmethod
        def spy_load(cls, *args):
            empty_on_reload.append("drawers" not in col._handle._native_cache)
            return orig_load.__func__(cls, *args)

        monkeypatch.setattr(_ContractMockNativeIndex, "load_from_rows", spy_load)
        for i in range(3):
            col.add(
                ids=[f"x{i}"],
                documents=[f"x{i}"],
                metadatas=[{"wing": "w"}],
                embeddings=[[0.1, 0.9]],
            )
            col.query(query_embeddings=[[1.0, 0.0]], n_results=10)
        assert empty_on_reload == [True]
        assert _ContractMockNativeIndex.compact_calls == 0
        assert backend.exact_cache_stats(palace.local_path)["compactions"] == 1

        # A path-only wheel must never open a live WAL through a second SQLite.
        class _OlderWheelIndex:
            loads = 0

            @classmethod
            def load_from_sqlite(cls, db_path, collection_name=None):
                cls.loads += 1
                return cls()

            def is_empty(self):
                return False

            def len(self):
                return 7

            def dim(self):
                return 2

            def query_parallel(self, q, k=10, filter_wing=None):
                return [("a", 0.0, 1.0, "w", None)]

        backend.close_palace(palace)
        monkeypatch.setattr(rust_exact_mod, "_NativeVectorIndex", _OlderWheelIndex)
        col2 = backend.get_collection(palace=palace, collection_name="drawers", create=False)
        assert col2.query(query_embeddings=[[1.0, 0.0]], n_results=1).ids == [["a"]]
        col2.add(ids=["legacy"], documents=["l"], metadatas=[{}], embeddings=[[0.0, 1.0]])
        assert col2.query(query_embeddings=[[1.0, 0.0]], n_results=1).ids == [["a"]]
        assert _OlderWheelIndex.loads == 0
        assert col2._native_index is None
        # Both vectors match exactly; rowid breaks the tie in favor of c.
        assert col2.query(query_embeddings=[[0.0, 1.0]], n_results=2).ids == [["c", "legacy"]]
    finally:
        backend.close()


def test_snapshot_changed_retry_keeps_warm_base_matrix(exact_backend, monkeypatch):
    _, backend, palace = exact_backend
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b"],
        documents=["alpha", "beta"],
        metadatas=[{"wing": "w"}, {"wing": "w"}],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], n_results=2).ids == [["a", "b"]]
    reloads0 = backend.exact_cache_stats(palace.local_path)["full_reloads"]

    peer = SQLiteExactBackend()
    try:
        writer = peer.get_collection(palace=palace, collection_name="drawers", create=False)
        orig_hydrate = col._hydrate
        fired = False

        def hydrate_with_concurrent_write(*args, **kwargs):
            nonlocal fired
            if not fired:
                fired = True
                writer.add(
                    ids=["c"],
                    documents=["gamma"],
                    metadatas=[{"wing": "w"}],
                    embeddings=[[0.9, 0.1]],
                )
            return orig_hydrate(*args, **kwargs)

        monkeypatch.setattr(col, "_hydrate", hydrate_with_concurrent_write)
        res = col.query(query_embeddings=[[1.0, 0.0]], n_results=3)
        assert fired
        assert res.ids == [["a", "c", "b"]]
        # Retrying after _SnapshotChanged keeps the warm base matrix (0 full reloads!).
        assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0
        assert backend.exact_cache_stats(palace.local_path)["incremental_syncs"] >= 1
    finally:
        peer.close()


def test_hybrid_search_parity_after_incremental_mutations(exact_backend, monkeypatch):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.backends import get_backend
    from mempalace.searcher import search_memories

    kind, _fixture_backend, palace = exact_backend
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", kind)

    def fake_embed(texts, **_kwargs):
        out = []
        for text in texts:
            t = text.lower()
            out.append(
                [
                    1.0 if "quantum" in t else 0.1,
                    1.0 if "sqlite" in t else 0.1,
                    1.0 if "garden" in t else 0.1,
                ]
            )
        return out

    monkeypatch.setattr(embedding_wrapper, "_embed_texts", fake_embed)
    backend = get_backend(kind)
    col = backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=True)
    col.add(
        ids=["h1", "h2", "h3"],
        documents=[
            "quantum physics research notes",
            "sqlite incremental vector design",
            "botanical garden planting guide",
        ],
        metadatas=[
            {"wing": "science", "room": "lab", "source_file": "q.md"},
            {"wing": "code", "room": "db", "source_file": "s.md"},
            {"wing": "home", "room": "yard", "source_file": "g.md"},
        ],
        embeddings=fake_embed(
            [
                "quantum physics research notes",
                "sqlite incremental vector design",
                "botanical garden planting guide",
            ]
        ),
    )

    try:
        # Warm read-only search path via hybrid union search.
        warm = search_memories(
            "sqlite incremental",
            palace.local_path,
            n_results=5,
            candidate_strategy="union",
        )
        assert warm["results"][0]["drawer_id"] == "h2"
        reloads0 = backend.exact_cache_stats(palace.local_path)["full_reloads"]

        # Incremental mutations: insert + metadata move + delete.
        col.add(
            ids=["h4"],
            documents=["quantum sqlite hybrid benchmark notes"],
            metadatas=[{"wing": "code", "room": "db", "source_file": "h.md"}],
            embeddings=fake_embed(["quantum sqlite hybrid benchmark notes"]),
        )
        col.update(ids=["h1"], metadatas=[{"wing": "code"}])
        col.delete(ids=["h3"])

        after_inc = search_memories(
            "quantum sqlite",
            palace.local_path,
            wing="code",
            n_results=5,
            candidate_strategy="union",
        )
        assert backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0

        # Close palace to force a completely cold reload and verify 100% parity.
        backend.close_palace(palace)
        cold = search_memories(
            "quantum sqlite",
            palace.local_path,
            wing="code",
            n_results=5,
            candidate_strategy="union",
        )
        assert [r["drawer_id"] for r in after_inc["results"]] == [
            r["drawer_id"] for r in cold["results"]
        ]
        assert [r["text"] for r in after_inc["results"]] == [r["text"] for r in cold["results"]]
        assert [r["similarity"] for r in after_inc["results"]] == pytest.approx(
            [r["similarity"] for r in cold["results"]], abs=1e-6
        )
    finally:
        backend.close_palace(palace)


# ---------------------------------------------------------------------------
# 10. Targeted verifier regression tests (collection_id, backup/file-swap,
#     \x01mpesc: double-decoding, linear O(M) Python delta norm computation)
# ---------------------------------------------------------------------------


def test_delete_and_recreate_same_collection_name_has_no_ghost_rows(exact_backend):
    """Deleting and recreating a collection with the same name changes collection_id;
    a warm peer/RO handle must reload instead of merging delta rows onto deleted base."""
    kind, backend, palace = exact_backend
    writer = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    writer.add(
        ids=["ghost1", "ghost2"],
        documents=["old one", "old two"],
        metadatas=[{"wing": "w_old"}, {"wing": "w_old"}],
        embeddings=[[1.0, 0.0], [0.9, 0.1]],
    )
    peer_backend = SQLiteExactBackend() if kind == "sqlite_exact" else RustExactBackend()
    try:
        reader = peer_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [
            ["ghost1", "ghost2"]
        ]
        reloads0 = peer_backend.exact_cache_stats(palace.local_path)["full_reloads"]

        # Delete & recreate "drawers" (AUTOINCREMENT gives a new collection_id) + add 1 row.
        backend.delete_collection(palace.local_path, "drawers")
        recreated = backend.get_collection(palace=palace, collection_name="drawers", create=True)
        recreated.add(
            ids=["fresh1"],
            documents=["new one"],
            metadatas=[{"wing": "w_new"}],
            embeddings=[[0.0, 1.0]],
        )

        # Peer reader must NEVER return ghost1/ghost2 on either unfiltered or filtered paths.
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["fresh1"]]
        assert reader.query(
            query_embeddings=[[1.0, 0.0]], where={"wing": "w_old"}, n_results=5
        ).ids == [[]]
        assert reader.query(
            query_embeddings=[[1.0, 0.0]], where={"wing": "w_new"}, n_results=5
        ).ids == [["fresh1"]]
        assert peer_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0 + 1
        status = peer_backend.exact_cache_status(palace.local_path)
        assert status["numpy_matrices"] == 1
        assert status["vector_bytes"] == 8
    finally:
        peer_backend.close()


def test_rust_exact_contract_delete_and_recreate_has_no_ghost_rows(tmp_path, monkeypatch):
    """Contract-mock test verifying RustExactCollection._NativeSnapshot.collection_id guard."""
    _ContractMockNativeIndex.load_calls = []
    monkeypatch.setattr(rust_exact_mod, "_NativeVectorIndex", _ContractMockNativeIndex)

    writer_backend = SQLiteExactBackend()
    reader_backend = RustExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        writer = writer_backend.get_collection(
            palace=palace, collection_name="drawers", create=True
        )
        writer.add(
            ids=["ghost1", "ghost2"],
            documents=["g1", "g2"],
            metadatas=[{"wing": "w1"}, {"wing": "w1"}],
            embeddings=[[1.0, 0.0], [0.8, 0.2]],
        )
        reader = reader_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [
            ["ghost1", "ghost2"]
        ]
        assert len(_ContractMockNativeIndex.load_calls) == 1

        writer_backend.delete_collection(palace.local_path, "drawers")
        recreated = writer_backend.get_collection(
            palace=palace, collection_name="drawers", create=True
        )
        recreated.add(
            ids=["fresh1"],
            documents=["f1"],
            metadatas=[{"wing": "w2"}],
            embeddings=[[0.0, 1.0]],
        )

        # Must drop the old collection_id=1 snapshot and reload collection_id=2 cleanly.
        assert reader.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["fresh1"]]
        assert reader.query(
            query_embeddings=[[1.0, 0.0]], where={"wing": "w1"}, n_results=5
        ).ids == [[]]
        assert len(_ContractMockNativeIndex.load_calls) == 2
    finally:
        reader_backend.close()
        writer_backend.close()


def test_backup_restore_lower_global_seq_and_file_swap_safety(exact_backend, tmp_path, monkeypatch):
    """Restoring an earlier backup (same epoch, lower global_head_seq, same rowid bounds)
    and swapping in an unrelated DB file must trigger full reloads, never stale no-ops."""
    kind, backend, palace = exact_backend
    db_path = os.path.join(palace.local_path, _DB_FILENAME)
    backup_path = str(tmp_path / "earlier_backup.sqlite3")

    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["a", "b"],
        documents=["da", "db"],
        metadatas=[{"wing": "w"}, {"wing": "w"}],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    with col._handle.lock:
        col._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        col._handle.conn.commit()
    # Snapshot earlier timeline (epoch E, global_head_seq=2, rowids=[1, 2]).
    with (
        contextlib.closing(sqlite3.connect(db_path)) as src,
        contextlib.closing(sqlite3.connect(backup_path)) as dst,
    ):
        src.backup(dst)

    # Advance timeline with same rowid bounds [1, 2] and higher global_head_seq=4.
    col.update(ids=["a", "b"], embeddings=[[0.0, 1.0], [1.0, 0.0]])
    with col._handle.lock:
        col._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        col._handle.conn.commit()

    reader_backend = SQLiteExactBackend() if kind == "sqlite_exact" else RustExactBackend()
    try:
        ro = reader_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["b", "a"]]
        reloads_before = reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]

        # Restore earlier backup into db_path (same epoch, same min/max rowid, LOWER global_head_seq!).
        backend.close_palace(palace)
        with (
            contextlib.closing(sqlite3.connect(backup_path)) as src,
            contextlib.closing(sqlite3.connect(db_path)) as dst,
        ):
            src.backup(dst)
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dst.commit()

        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
        assert (
            reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]
            == reloads_before + 1
        )

        # Now create a completely unrelated palace with identical shape/seq but its own UUID epoch,
        # and verify overwriting db_path forces a reload via unique UUID epoch!
        other_dir = str(tmp_path / "other_palace")
        other_palace = PalaceRef(id=other_dir, local_path=other_dir)
        other_backend = SQLiteExactBackend()
        try:
            ocol = other_backend.get_collection(
                palace=other_palace, collection_name="drawers", create=True
            )
            ocol.add(
                ids=["a", "b"],
                documents=["other-a", "other-b"],
                metadatas=[{"wing": "w"}, {"wing": "w"}],
                embeddings=[[0.0, 1.0], [1.0, 0.0]],
            )
            with ocol._handle.lock:
                ocol._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                ocol._handle.conn.commit()
        finally:
            other_backend.close()

        other_db = os.path.join(other_dir, _DB_FILENAME)
        with (
            contextlib.closing(sqlite3.connect(db_path)) as c1,
            contextlib.closing(sqlite3.connect(other_db)) as c2,
        ):
            e1 = c1.execute(
                "SELECT value FROM meta WHERE key = ?", (_CHANGELOG_EPOCH_KEY,)
            ).fetchone()[0]
            e2 = c2.execute(
                "SELECT value FROM meta WHERE key = ?", (_CHANGELOG_EPOCH_KEY,)
            ).fetchone()[0]
            assert e1 != e2
            assert len(e1) == 32 and len(e2) == 32

        reloads_before_swap = reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]
        if os.name != "nt":
            os.replace(other_db, db_path)
        else:
            with (
                contextlib.closing(sqlite3.connect(other_db)) as src,
                contextlib.closing(sqlite3.connect(db_path)) as dst,
            ):
                src.backup(dst)
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                dst.commit()

        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["b", "a"]]
        assert (
            reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]
            == reloads_before_swap + 1
        )

        # Verify _connect passes detach_caches=False whenever (st_dev, st_ino) changes or st_ino==0.
        reader_backend.close_palace(palace)
        with contextlib.closing(sqlite3.connect(db_path)) as cleanup:
            cleanup.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            cleanup.commit()
        ro2 = reader_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert ro2._handle.immutable is True
        ro2.query(query_embeddings=[[1.0, 0.0]], n_results=5)
        detach_flags: list[bool] = []
        orig_retire = reader_backend._retire_read_only_handle

        def spy_retire(path, handle, *, detach_caches=False):
            detach_flags.append(detach_caches)
            return orig_retire(path, handle, detach_caches=detach_caches)

        orig_sig_fn = reader_backend._database_signature

        def fake_swapped_inode_sig(path):
            sig = orig_sig_fn(path)
            return (sig[0], sig[1] + 999999, *sig[2:])

        monkeypatch.setattr(reader_backend, "_retire_read_only_handle", spy_retire)
        monkeypatch.setattr(reader_backend, "_database_signature", fake_swapped_inode_sig)
        reopened = reader_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert detach_flags == [False]
        assert not reopened._handle._vector_cache
        assert not reopened._handle._native_cache

        # Also verify st_ino == 0 falls back conservatively to detach_caches=False.
        reopened.query(query_embeddings=[[1.0, 0.0]], n_results=5)
        monkeypatch.setattr(
            reader_backend,
            "_database_signature",
            lambda path: (orig_sig_fn(path)[0], 0, *orig_sig_fn(path)[2:]),
        )
        reopened2 = reader_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert detach_flags == [False, False]
        assert not reopened2._handle._vector_cache
        assert not reopened2._handle._native_cache
    finally:
        reader_backend.close()


def test_non_immutable_readonly_handle_detects_inode_swap(exact_backend, tmp_path, monkeypatch):
    """Non-immutable read-only handles (?mode=ro when WAL sidecars exist) must detect
    atomic file replacement (inode change) at both _connect() and mid-query _index_version(),
    retiring with detach_caches=False instead of staying pinned to the unlinked old inode."""
    kind, backend, palace = exact_backend
    db_path = os.path.join(palace.local_path, _DB_FILENAME)

    writer = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    writer.add(
        ids=["a", "b"],
        documents=["da", "db"],
        metadatas=[{"wing": "w"}, {"wing": "w"}],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    with writer._handle.lock:
        writer._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer._handle.conn.commit()

    reader_backend = SQLiteExactBackend() if kind == "sqlite_exact" else RustExactBackend()
    try:
        # Opened while writer holds WAL sidecars -> non-immutable read-only handle!
        ro = reader_backend.get_collection(
            palace=palace, collection_name="drawers", options={"read_only": True}
        )
        assert ro._handle.read_only is True
        assert ro._handle.immutable is False
        assert ro._handle.file_identity is not None
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
        first_handle = ro._handle
        reloads0 = reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]

        # 1. Cross-platform verification of _connect() retiring non-immutable handle on inode swap.
        detach_flags: list[bool] = []
        orig_retire = reader_backend._retire_read_only_handle

        def spy_retire(path, handle, *, detach_caches=False):
            detach_flags.append(detach_caches)
            return orig_retire(path, handle, detach_caches=detach_caches)

        orig_file_id = reader_backend._file_identity
        fake_ino = [orig_file_id(db_path)[1]]

        def fake_file_identity(path):
            dev, _ = orig_file_id(path)
            return (dev, fake_ino[0])

        monkeypatch.setattr(reader_backend, "_retire_read_only_handle", spy_retire)
        monkeypatch.setattr(reader_backend, "_file_identity", fake_file_identity)

        fake_ino[0] += 1000
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
        assert first_handle.closed is True
        assert ro._handle is not first_handle
        assert ro._handle.file_identity == (orig_file_id(db_path)[0], fake_ino[0])
        assert detach_flags == [False]
        assert reader_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads0 + 1

        # 2. Mid-query inode swap inside _hydrate triggers _SnapshotChanged and safe reopen.
        second_handle = ro._handle
        reloads1 = reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]
        orig_hydrate = ro._hydrate
        swapped_mid_query = False

        def swap_during_hydrate(*args, **kwargs):
            nonlocal swapped_mid_query
            if not swapped_mid_query:
                swapped_mid_query = True
                fake_ino[0] += 1000
            return orig_hydrate(*args, **kwargs)

        monkeypatch.setattr(ro, "_hydrate", swap_during_hydrate)
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
        assert swapped_mid_query is True
        assert second_handle.closed is True
        assert ro._handle is not second_handle
        assert detach_flags == [False, False]
        assert reader_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads1 + 1

        # 3. Also test real in-place DB replacement with an unrelated UUID epoch (same inode)
        #    and, on POSIX, a real atomic os.replace() while the non-immutable handle is open.
        monkeypatch.undo()
        # Re-align ro._handle.file_identity with the real on-disk inode before step 3.
        assert ro.query(query_embeddings=[[1.0, 0.0]], n_results=5).ids == [["a", "b"]]
        assert ro._handle.file_identity == reader_backend._file_identity(db_path)
        assert ro._handle.immutable is False
        backend.close_palace(palace)
        other_dir = str(tmp_path / "swapped_palace")
        other_palace = PalaceRef(id=other_dir, local_path=other_dir)
        other_backend = SQLiteExactBackend()
        try:
            ocol = other_backend.get_collection(
                palace=other_palace, collection_name="drawers", create=True
            )
            ocol.add(
                ids=["a", "b"],
                documents=["swapped-a", "swapped-b"],
                metadatas=[{"wing": "w_swapped"}, {"wing": "w_swapped"}],
                embeddings=[[0.0, 1.0], [1.0, 0.0]],
            )
            with ocol._handle.lock:
                ocol._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                ocol._handle.conn.commit()
        finally:
            other_backend.close()

        other_db = os.path.join(other_dir, _DB_FILENAME)
        reloads2 = reader_backend.exact_cache_stats(palace.local_path)["full_reloads"]
        if os.name != "nt":
            prev_handle = ro._handle
            os.replace(other_db, db_path)
            res = ro.query(query_embeddings=[[1.0, 0.0]], n_results=5, include=["documents"])
            assert res.ids == [["b", "a"]]
            assert res.documents == [["swapped-b", "swapped-a"]]
            assert prev_handle.closed is True
            assert ro._handle is not prev_handle
            assert (
                reader_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads2 + 1
            )
        else:
            with (
                contextlib.closing(sqlite3.connect(other_db)) as src,
                contextlib.closing(sqlite3.connect(db_path)) as dst,
            ):
                src.backup(dst)
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                dst.commit()
            res = ro.query(query_embeddings=[[1.0, 0.0]], n_results=5, include=["documents"])
            assert res.ids == [["b", "a"]]
            assert res.documents == [["swapped-b", "swapped-a"]]
            assert (
                reader_backend.exact_cache_stats(palace.local_path)["full_reloads"] == reloads2 + 1
            )
    finally:
        reader_backend.close()


def test_escaped_prefix_facets_not_double_decoded_across_deltas_and_compaction(
    exact_backend, monkeypatch
):
    """Facet strings starting with ``\\x01mpesc:`` must survive multiple delta writes
    and in-memory compaction without being double-decoded."""
    _, backend, palace = exact_backend
    monkeypatch.setattr(sqlite_exact_mod, "_MAX_DELTA_ROWS", 3)
    monkeypatch.setattr(sqlite_exact_mod, "_COMPACT_BASE_BYTES_LIMIT", 4 * 1024 * 1024)

    tricky_wing = "\x01mpesc:wing\\0name"
    tricky_room = "\x01mpesc:room\\\\slash"
    tricky_src = "\x01mpesc:src\\0file.md"
    plain_wing = "wing\x00name"

    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.add(
        ids=["base0", "base1"],
        documents=["b0", "b1"],
        metadatas=[
            {"wing": tricky_wing, "room": tricky_room, "source_file": tricky_src},
            {"wing": plain_wing, "room": "plain", "source_file": "plain.md"},
        ],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": tricky_wing}).ids == [["base0"]]

    # Delta 1: add a row with \x01mpesc:-prefixed facets.
    col.add(
        ids=["d1"],
        documents=["d1"],
        metadatas=[{"wing": tricky_wing, "room": tricky_room, "source_file": tricky_src}],
        embeddings=[[0.9, 0.1]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": tricky_wing}).ids == [
        ["base0", "d1"]
    ]

    # Delta 2: add another row -> copies surviving d1 via reverse_lookup() -> append_decoded().
    col.add(
        ids=["d2"],
        documents=["d2"],
        metadatas=[{"wing": "other", "room": "other", "source_file": "other.md"}],
        embeddings=[[0.8, 0.2]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": tricky_wing}).ids == [
        ["base0", "d1"]
    ]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"room": tricky_room}).ids == [
        ["base0", "d1"]
    ]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"source_file": tricky_src}).ids == [
        ["base0", "d1"]
    ]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": plain_wing}).ids == [["base1"]]

    # Delta 3 & 4: cross _MAX_DELTA_ROWS=3 -> triggers in-memory compaction copying both
    # base0 and d1 via reverse_lookup() -> append_decoded()!
    col.add(
        ids=["d3", "d4"],
        documents=["d3", "d4"],
        metadatas=[{"wing": "other"}, {"wing": "other"}],
        embeddings=[[0.7, 0.3], [0.6, 0.4]],
    )
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": tricky_wing}).ids == [
        ["base0", "d1"]
    ]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"room": tricky_room}).ids == [
        ["base0", "d1"]
    ]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"source_file": tricky_src}).ids == [
        ["base0", "d1"]
    ]
    assert col.query(query_embeddings=[[1.0, 0.0]], where={"wing": plain_wing}).ids == [["base1"]]
    assert backend.exact_cache_stats(palace.local_path)["compactions"] >= 1


def test_python_delta_builder_computes_norms_once_per_batch(tmp_path, monkeypatch):
    """_build_python_delta_segment must call np.linalg.norm once per batch, not O(M^2)."""
    backend = SQLiteExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
        col.add(
            ids=["base0"],
            documents=["b0"],
            metadatas=[{"wing": "w"}],
            embeddings=[[1.0, 0.0, 0.0, 0.0]],
        )
        col.query(query_embeddings=[[1.0, 0.0, 0.0, 0.0]], n_results=1)

        batch_n = 25
        batch_vecs = [[float(i + 1), 2.0, 3.0, 4.0] for i in range(batch_n)]
        col.add(
            ids=[f"d{i}" for i in range(batch_n)],
            documents=["x"] * batch_n,
            metadatas=[{"wing": "w"}] * batch_n,
            embeddings=batch_vecs,
        )

        orig_norm = np.linalg.norm
        batch_norm_shapes: list[tuple[int, ...]] = []

        def counting_norm(x, *args, **kwargs):
            if getattr(x, "ndim", 0) == 2:
                batch_norm_shapes.append(tuple(x.shape))
            return orig_norm(x, *args, **kwargs)

        monkeypatch.setattr(np.linalg, "norm", counting_norm)
        res = col.query(query_embeddings=[[1.0, 0.0, 0.0, 0.0]], n_results=5)
        assert res.ids[0][0] == "base0"
        assert batch_norm_shapes == [(batch_n, 4)], (
            f"expected 1 vectorized norm call for {batch_n}-row delta batch, got {batch_norm_shapes}"
        )
    finally:
        backend.close()
