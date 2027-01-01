import math
import os
import re
import sqlite3
import subprocess
import sys
import threading

import numpy as np
import pytest
from _chroma_palace_helper import make_minimal_chroma_sqlite, make_minimal_sqlite_exact_sqlite

import mempalace.backends.sqlite_exact as sqlite_exact_module
from mempalace.backends import (
    BackendMismatchError,
    CollectionNotInitializedError,
    DimensionMismatchError,
    PalaceRef,
    QueryResult,
    UnsupportedCapabilityError,
    available_backends,
)
from mempalace.backends.sqlite_exact import SQLiteExactBackend


def _collection(tmp_path, name="mempalace_drawers", create=True):
    backend = SQLiteExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    return backend, backend.get_collection(palace=palace, collection_name=name, create=create)


def test_sqlite_exact_missing_collection_error_names_collection(tmp_path):
    """CollectionNotInitializedError must identify the missing collection, not
    the palace path — consistent with line 287 and the other backends."""
    backend, _ = _collection(tmp_path, name="mempalace_drawers")
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    with pytest.raises(CollectionNotInitializedError) as exc:
        backend.get_collection(palace=palace, collection_name="does_not_exist", create=False)
    assert "does_not_exist" in str(exc.value)
    assert str(tmp_path) not in str(exc.value)

    with pytest.raises(CollectionNotInitializedError) as exc2:
        backend.delete_collection(str(tmp_path), "also_missing")
    assert "also_missing" in str(exc2.value)
    assert str(tmp_path) not in str(exc2.value)


def test_registry_exposes_sqlite_exact():
    assert "sqlite_exact" in available_backends()


def test_sqlite_exact_add_query_filters_and_persistence(tmp_path):
    backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=[
            "alpha vector memory",
            "beta sqlite exact memory",
            "gamma filtered memory",
        ],
        metadatas=[
            {"wing": "alpha", "room": "notes", "chunk_index": 0, "tags": "core,vector"},
            {"wing": "alpha", "room": "notes", "chunk_index": 1, "tags": "sqlite,exact"},
            {"wing": "gamma", "room": "archive", "chunk_index": 2, "tags": "old"},
        ],
        embeddings=[[1.0, 0.0], [0.0, 1.0], [0.2, 0.8]],
    )

    ranked = col.query(query_embeddings=[[1.0, 0.0]], n_results=3)
    assert ranked.ids[0] == ["a", "c", "b"]
    assert ranked.distances[0][0] == pytest.approx(0.0)

    filtered = col.get(
        where={
            "$and": [
                {"wing": "alpha"},
                {"chunk_index": {"$gte": 1}},
                {"tags": {"$contains": "sqlite"}},
            ]
        },
        include=["documents", "metadatas", "embeddings"],
    )
    assert filtered.ids == ["b"]
    assert filtered.documents == ["beta sqlite exact memory"]
    assert filtered.embeddings == [[0.0, 1.0]]

    col.update(ids=["b"], metadatas=[{"room": "lab"}])
    assert col.get(ids=["b"]).metadatas[0]["room"] == "lab"

    backend.close_palace(str(tmp_path))
    reopened = backend.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
        create=False,
    )
    assert reopened.count() == 3
    assert reopened.get(ids=["a"]).documents == ["alpha vector memory"]


def test_sqlite_exact_write_failure_rolls_back_whole_batch(tmp_path):
    _backend, col = _collection(tmp_path)

    with pytest.raises(Exception):
        col.add(
            ids=["dup", "dup"],
            documents=["first write", "duplicate write"],
            metadatas=[{}, {}],
            embeddings=[[1.0, 0.0], [0.0, 1.0]],
        )

    assert col.count() == 0


def test_sqlite_exact_enforces_collection_dimension(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(ids=["a"], documents=["two dims"], metadatas=[{}], embeddings=[[1.0, 0.0]])

    with pytest.raises(DimensionMismatchError):
        col.add(ids=["b"], documents=["three dims"], metadatas=[{}], embeddings=[[1.0, 0.0, 0.0]])
    with pytest.raises(DimensionMismatchError):
        col.upsert(
            ids=["b"], documents=["three dims"], metadatas=[{}], embeddings=[[1.0, 0.0, 0.0]]
        )
    with pytest.raises(DimensionMismatchError):
        col.update(ids=["a"], embeddings=[[1.0, 0.0, 0.0]])
    with pytest.raises(DimensionMismatchError):
        col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=1)

    assert col.count() == 1
    assert col.get(ids=["a"]).documents == ["two dims"]


def test_sqlite_exact_get_preserves_requested_id_order_and_duplicates(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b"],
        documents=["doc a", "doc b"],
        metadatas=[{}, {}],
        embeddings=[[1, 0], [0, 1]],
    )

    result = col.get(ids=["b", "a", "b"], include=["documents"])

    assert result.ids == ["b", "a", "b"]
    assert result.documents == ["doc b", "doc a", "doc b"]


@pytest.mark.parametrize(
    "filters",
    [
        {"where": {"wing": "keep"}},
        {"where_document": {"$contains": "needle"}},
        {
            "where": {"wing": "keep"},
            "where_document": {"$contains": "needle"},
        },
    ],
)
def test_sqlite_exact_get_ids_intersects_filters(tmp_path, filters):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["requested", "not-requested", "filtered-out"],
        documents=["needle requested", "needle other", "different"],
        metadatas=[{"wing": "keep"}, {"wing": "keep"}, {"wing": "drop"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )

    result = col.get(
        ids=["filtered-out", "requested", "requested"],
        include=[],
        **filters,
    )

    assert result.ids == ["requested", "requested"]
    assert result.documents == []
    assert result.metadatas == []


def _doc_select_sql(col, action):
    """Run ``action`` while tracing SQL; return (result, [documents SELECTs]).

    The documents-table scan in ``_rows`` is the only statement that is both
    ``FROM documents`` and ``ORDER BY rowid`` (``count`` lacks the ORDER BY),
    so filtering on both isolates it from collection-id lookups and commits.
    """
    statements = []
    conn = col._handle.conn
    conn.set_trace_callback(statements.append)
    try:
        result = action()
    finally:
        conn.set_trace_callback(None)
    selects = [s for s in statements if "FROM documents" in s and "ORDER BY rowid" in s]
    return result, selects


def _seed(col, n):
    col.add(
        ids=[f"d{i}" for i in range(n)],
        documents=[f"doc {i}" for i in range(n)],
        metadatas=[{"wing": "w", "n": i} for i in range(n)],
        embeddings=[[float(i), 1.0] for i in range(n)],
    )


def test_sqlite_exact_get_unfiltered_page_pushes_limit_offset(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 10)

    result, selects = _doc_select_sql(
        col, lambda: col.get(limit=3, offset=2, include=["documents"])
    )

    assert result.ids == ["d2", "d3", "d4"]
    assert result.documents == ["doc 2", "doc 3", "doc 4"]
    assert len(selects) == 1
    assert "LIMIT" in selects[0]
    assert "OFFSET" in selects[0]


def test_sqlite_exact_get_equality_filter_pushes_limit(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 6)

    result, selects = _doc_select_sql(
        col,
        lambda: col.get(where={"wing": "w"}, limit=2, offset=1, include=["metadatas"]),
    )

    assert result.ids == ["d1", "d2"]
    assert len(selects) == 1
    assert "LIMIT" in selects[0]
    assert "OFFSET" in selects[0]
    assert "embedding" not in selects[0].split("FROM documents")[0]
    assert "document" not in selects[0].split("FROM documents")[0]


def test_sqlite_exact_get_offset_only_and_limit_only_push(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 5)

    limit_only, limit_sql = _doc_select_sql(col, lambda: col.get(limit=2))
    assert limit_only.ids == ["d0", "d1"]
    assert len(limit_sql) == 1
    assert "LIMIT" in limit_sql[0]
    assert "OFFSET" not in limit_sql[0]

    offset_only, offset_sql = _doc_select_sql(col, lambda: col.get(offset=3))
    assert offset_only.ids == ["d3", "d4"]
    assert len(offset_sql) == 1
    assert "OFFSET" in offset_sql[0]
    # SQLite requires a LIMIT before OFFSET; an offset-only page uses LIMIT -1.
    assert "LIMIT" in offset_sql[0]


def test_sqlite_exact_get_negative_bounds_use_python_slice(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 5)

    # Negative limit means Python "all but last", which a SQL LIMIT (negative ==
    # unbounded in SQLite) cannot express, so it must stay on the slice path.
    neg_limit, neg_limit_sql = _doc_select_sql(col, lambda: col.get(limit=-1))
    assert neg_limit.ids == ["d0", "d1", "d2", "d3"]
    assert len(neg_limit_sql) == 1
    assert "LIMIT" not in neg_limit_sql[0]

    # Negative offset means Python "last N"; it must not reach SQL either.
    neg_offset, neg_offset_sql = _doc_select_sql(col, lambda: col.get(offset=-2))
    assert neg_offset.ids == ["d3", "d4"]
    assert len(neg_offset_sql) == 1
    assert "OFFSET" not in neg_offset_sql[0]


def test_sqlite_exact_get_pages_tile_without_overlap(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 10)

    seen = []
    offset = 0
    while True:
        page = col.get(limit=4, offset=offset)
        if not page.ids:
            break
        seen.extend(page.ids)
        offset += len(page.ids)

    assert seen == [f"d{i}" for i in range(10)]
    # The same set, same rowid order, as a single unfiltered scan.
    assert col.get().ids == seen


def test_sqlite_exact_get_limit_zero_pushes_empty_page(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 3)

    # limit=0 is a real bound, not "no limit": it pushes LIMIT 0 and returns
    # nothing, matching the old rows[:0] slice. Guards the `is not None` check
    # against an `if limit:` regression that would treat 0 as unbounded.
    result, selects = _doc_select_sql(col, lambda: col.get(limit=0))
    assert result.ids == []
    assert len(selects) == 1
    assert "LIMIT" in selects[0]


def test_sqlite_exact_get_offset_zero_is_a_full_scan(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 3)

    # offset=0 with no limit is not a page request, so it stays on the full scan.
    result, selects = _doc_select_sql(col, lambda: col.get(offset=0))
    assert result.ids == ["d0", "d1", "d2"]
    assert len(selects) == 1
    assert "LIMIT" not in selects[0]
    assert "OFFSET" not in selects[0]


def test_sqlite_exact_get_ids_looks_up_by_primary_key(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 5)

    statements = []
    conn = col._handle.conn
    conn.set_trace_callback(statements.append)
    try:
        result = col.get(ids=["d4", "d3", "d2", "d1"], offset=1, limit=2)
    finally:
        conn.set_trace_callback(None)

    assert result.ids == ["d3", "d2"]
    in_selects = [s for s in statements if "FROM documents" in s and "IN (" in s]
    assert in_selects
    assert all("ORDER BY rowid" not in s for s in in_selects)


def test_sqlite_exact_upsert_delete_and_multi_collection_isolation(tmp_path):
    backend, drawers = _collection(tmp_path, "drawers")
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    closets = backend.get_collection(palace=palace, collection_name="closets", create=True)

    drawers.upsert(
        ids=["same"], documents=["drawer one"], metadatas=[{"kind": "drawer"}], embeddings=[[1, 0]]
    )
    closets.upsert(
        ids=["same"], documents=["closet one"], metadatas=[{"kind": "closet"}], embeddings=[[0, 1]]
    )
    drawers.upsert(
        ids=["same"],
        documents=["drawer replaced"],
        metadatas=[{"kind": "drawer", "version": 2}],
        embeddings=[[1, 0]],
    )

    assert drawers.count() == 1
    assert closets.count() == 1
    assert drawers.get(ids=["same"]).documents == ["drawer replaced"]
    assert closets.get(ids=["same"]).documents == ["closet one"]

    drawers.delete(where={"version": {"$in": [2, 3]}})
    assert drawers.count() == 0
    assert closets.count() == 1


def test_sqlite_exact_lexical_search_and_python_fallback(tmp_path, monkeypatch):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=[
            "ordinary project note",
            "rareterm rareterm sqlite exact note",
            "rareterm unrelated archive",
        ],
        metadatas=[
            {"wing": "w", "room": "a"},
            {"wing": "w", "room": "b"},
            {"wing": "old", "room": "b"},
        ],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )

    hits = col.lexical_search(query="rareterm sqlite", n_results=2, where={"wing": "w"}).hits
    assert [hit.id for hit in hits] == ["b"]

    monkeypatch.setattr(col, "_fts_available", lambda _cur: False)
    fallback_hits = col.lexical_search(query="rareterm sqlite", n_results=2).hits
    assert fallback_hits[0].id == "b"


def test_sqlite_exact_lexical_search_filters_after_full_fts_window(tmp_path):
    _backend, col = _collection(tmp_path)
    ids = [f"old-{i}" for i in range(12)] + ["target"]
    col.add(
        ids=ids,
        documents=["needle shared lexical note" for _ in ids],
        metadatas=[{"wing": "old"} for _ in range(12)] + [{"wing": "target"}],
        embeddings=[[1.0, 0.0] for _ in ids],
    )

    hits = col.lexical_search(query="needle", n_results=1, where={"wing": "target"}).hits

    assert [hit.id for hit in hits] == ["target"]


def test_sqlite_exact_logical_filters_evaluate_sibling_predicates(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b"],
        documents=["alpha document", "beta document"],
        metadatas=[
            {"wing": "w", "room": "wrong", "kind": "note"},
            {"wing": "w", "room": "right", "kind": "note"},
        ],
        embeddings=[[1, 0], [0, 1]],
    )

    result = col.get(where={"$and": [{"wing": "w"}], "room": "right"})

    assert result.ids == ["b"]


def test_sqlite_exact_close_palace_marks_existing_collections_closed(tmp_path):
    backend, col = _collection(tmp_path)
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col.add(ids=["a"], documents=["doc"], metadatas=[{}], embeddings=[[1, 0]])

    backend.close_palace(palace)

    assert not col.health().ok
    with pytest.raises(Exception):
        col.count()


def test_sqlite_exact_read_only_open_skips_schema_init_and_refuses_writes(tmp_path):
    backend, col = _collection(tmp_path)
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col.add(ids=["a"], documents=["doc"], metadatas=[{}], embeddings=[[1, 0]])
    backend.close_palace(palace)

    db_path = tmp_path / "sqlite_exact.sqlite3"
    before = db_path.read_bytes()
    assert not (tmp_path / "sqlite_exact.sqlite3-wal").exists()
    assert not (tmp_path / "sqlite_exact.sqlite3-shm").exists()
    db_path.chmod(0o400)
    tmp_path.chmod(0o500)
    try:
        read_only = backend.get_collection(
            palace=palace,
            collection_name="mempalace_drawers",
            create=False,
            options={"read_only": True},
        )

        assert read_only.count() == 1
        assert read_only._handle.read_only is True
        assert read_only._handle.conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            read_only.add(
                ids=["b"],
                documents=["blocked"],
                metadatas=[{}],
                embeddings=[[1, 0]],
            )
        assert not (tmp_path / "sqlite_exact.sqlite3-wal").exists()
        assert not (tmp_path / "sqlite_exact.sqlite3-shm").exists()
    finally:
        tmp_path.chmod(0o700)
        db_path.chmod(0o600)
        backend.close_palace(palace)
    assert db_path.read_bytes() == before


def test_read_only_analyze_rejects_before_locking(tmp_path):
    from unittest.mock import patch

    from mempalace.backends.base import BackendClosedError

    backend, writer = _collection(tmp_path)
    try:
        reader = backend.get_collection(
            str(tmp_path), "mempalace_drawers", options={"read_only": True}
        )
        # Fail immediately instead of racing a refresh that holds the registry
        # lock and waits for this handle while ANALYZE takes them in reverse.
        with patch.object(reader._handle, "lock") as lock:
            lock.__enter__.side_effect = AssertionError("read-only ANALYZE took the handle lock")
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.run_maintenance("analyze")

        reader.close()
        with pytest.raises(BackendClosedError):
            reader.run_maintenance("analyze")
        assert writer.run_maintenance("analyze").status == "ran"
    finally:
        backend.close()


def test_sqlite_exact_read_only_open_sees_active_writer_wal(tmp_path):
    writer_backend, writer = _collection(tmp_path)
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    writer.add(ids=["wal-row"], documents=["uncheckpointed"], metadatas=[{}], embeddings=[[1, 0]])

    db_path = tmp_path / "sqlite_exact.sqlite3"
    wal_path = tmp_path / "sqlite_exact.sqlite3-wal"
    shm_path = tmp_path / "sqlite_exact.sqlite3-shm"
    assert wal_path.is_file()
    assert shm_path.is_file()
    before = {path: path.read_bytes() for path in (db_path, wal_path, shm_path)}
    for path in before:
        path.chmod(0o400)
    tmp_path.chmod(0o500)
    try:
        reader_code = """
import sys
from mempalace.backends import PalaceRef
from mempalace.backends.sqlite_exact import SQLiteExactBackend

backend = SQLiteExactBackend()
palace = PalaceRef(id=sys.argv[1], local_path=sys.argv[1])
reader = backend.get_collection(
    palace=palace,
    collection_name="mempalace_drawers",
    create=False,
    options={"read_only": True},
)
print(reader.get(ids=["wal-row"]).documents[0])
backend.close_palace(palace)
"""
        result = subprocess.run(
            [sys.executable, "-c", reader_code, str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "uncheckpointed"
        assert {path: path.read_bytes() for path in before} == before
    finally:
        tmp_path.chmod(0o700)
        for path in before:
            path.chmod(0o600)
        writer_backend.close_palace(palace)


def test_sqlite_exact_read_only_reopens_when_wal_appears_after_immutable_open(tmp_path):
    """An immutable clean-database reader must reopen once a writer starts.

    If a read-only MCP opens a cleanly closed palace before any writer is
    alive, the connection uses immutable=1. A later daemon/HTTP writer creates
    WAL sidecars; the cached immutable handle must not keep serving the
    pre-writer snapshot forever.
    """
    writer_backend, writer = _collection(tmp_path)
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    writer.add(
        ids=["seed"],
        documents=["seed drawer"],
        metadatas=[{}],
        embeddings=[[1, 0]],
    )
    # Force a full checkpoint so the on-disk database is clean (no WAL) when
    # the first read-only open happens.
    with writer._handle.lock:
        writer._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer._handle.conn.commit()
    writer_backend.close_palace(palace)

    db_path = tmp_path / "sqlite_exact.sqlite3"
    wal_path = tmp_path / "sqlite_exact.sqlite3-wal"
    shm_path = tmp_path / "sqlite_exact.sqlite3-shm"
    assert db_path.is_file()
    assert not wal_path.exists()
    assert not shm_path.exists()

    reader_backend = SQLiteExactBackend()
    first = reader_backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    assert first.count() == 1
    first_handle = first._handle
    assert first_handle.immutable is True
    assert first_handle.read_only is True

    # A peer writer starts after the immutable reader cached its connection.
    later_writer_backend, later_writer = _collection(tmp_path)
    later_writer.add(
        ids=["post-writer"],
        documents=["written after immutable open"],
        metadatas=[{}],
        embeddings=[[0, 1]],
    )
    assert wal_path.is_file()
    assert shm_path.is_file()

    # Same backend instance: cache hit must detect WAL and reopen mode=ro.
    second = reader_backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    assert first_handle.closed is True
    assert second._handle is not first_handle
    assert second._handle.immutable is False
    assert second.count() == 2
    got = second.get(ids=["post-writer"])
    assert got.documents[0] == "written after immutable open"

    later_writer_backend.close_palace(palace)
    reader_backend.close_palace(palace)


def test_sqlite_exact_immutable_reader_keeps_cache_on_partial_wal_sidecar(tmp_path):
    """A lone -wal or -shm file must not retire the immutable reader.

    Incomplete sidecar pairs are a transient mid-open state; forcing a
    reconnect would raise from ``_connect_read_only`` and break recall.
    """
    writer_backend, writer = _collection(tmp_path)
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    writer.add(ids=["seed"], documents=["seed"], metadatas=[{}], embeddings=[[1, 0]])
    with writer._handle.lock:
        writer._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer._handle.conn.commit()
    writer_backend.close_palace(palace)

    wal_path = tmp_path / "sqlite_exact.sqlite3-wal"
    shm_path = tmp_path / "sqlite_exact.sqlite3-shm"
    assert not wal_path.exists() and not shm_path.exists()

    reader_backend = SQLiteExactBackend()
    first = reader_backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    first_handle = first._handle
    assert first_handle.immutable is True

    # Simulate a torn writer open: only one sidecar present.
    wal_path.write_bytes(b"not-a-real-wal")
    second = reader_backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    assert second._handle is first_handle
    assert first_handle.closed is False
    assert second.count() == 1

    reader_backend.close_palace(palace)


def test_sqlite_exact_direct_write_contends_with_palace_owner(tmp_path, monkeypatch):
    from mempalace.palace import MineAlreadyRunning

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    backend, col = _collection(tmp_path)
    holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(MineAlreadyRunning):
            col.add(ids=["blocked"], documents=["doc"], metadatas=[{}], embeddings=[[1, 0]])
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=10)
        backend.close()


@pytest.mark.parametrize("operation", ["add", "vacuum"])
def test_sqlite_exact_waiting_thread_reacquires_palace_lease(tmp_path, monkeypatch, operation):
    """A thread queued on the handle must not inherit stale re-entrant credit.

    Thread A owns both the handle and palace locks. Thread B reaches the handle
    while A still owns the palace, then pauses immediately after the handle is
    released. An external process acquires the palace before B continues. B
    must contend again and refuse both ordinary writes and VACUUM.
    """
    from mempalace.palace import MineAlreadyRunning

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    backend, col = _collection(tmp_path)
    col.add(ids=["seed"], documents=["seed"], metadatas=[{}], embeddings=[[1, 0]])

    release_a = threading.Event()
    a_ready = threading.Event()
    b_handle_attempted = threading.Event()
    b_has_handle = threading.Event()
    allow_b = threading.Event()
    writer_ref = {"thread": None}

    class CoordinatedRLock:
        def __init__(self):
            self._lock = threading.RLock()
            self._writer_coordinated = False

        def __enter__(self):
            is_writer = threading.current_thread() is writer_ref["thread"]
            if is_writer and not self._writer_coordinated:
                self._writer_coordinated = True
                b_handle_attempted.set()
            self._lock.acquire()
            if is_writer and self._writer_coordinated and not b_has_handle.is_set():
                b_has_handle.set()
                if not allow_b.wait(10):
                    self._lock.release()
                    raise AssertionError("timed out waiting to resume writer B")
            return self

        def __exit__(self, *exc):
            self._lock.release()
            return False

    col._handle.lock = CoordinatedRLock()
    errors = {}

    def owner_a():
        try:
            with col._cursor(write=True):
                a_ready.set()
                if not release_a.wait(10):
                    raise AssertionError("timed out waiting to release writer A")
        except BaseException as exc:  # pragma: no cover - diagnostic path
            errors["a"] = exc

    if operation == "vacuum":
        monkeypatch.setattr(
            col,
            "maintenance_state",
            lambda: {"row_count": 1, "page_count": 1, "freelist_pages": 0},
        )

    def writer_b():
        try:
            if operation == "add":
                col.add(
                    ids=["writer-b"],
                    documents=["must not be written"],
                    metadatas=[{}],
                    embeddings=[[0, 1]],
                )
            else:
                col.run_maintenance("compact")
        except BaseException as exc:
            errors["b"] = exc

    thread_a = threading.Thread(target=owner_a, name="sqlite-owner-a", daemon=True)
    thread_b = threading.Thread(target=writer_b, name="sqlite-writer-b", daemon=True)
    writer_ref["thread"] = thread_b
    holder = None
    try:
        thread_a.start()
        assert a_ready.wait(10), "writer A did not acquire both locks"

        thread_b.start()
        assert b_handle_attempted.wait(10), "writer B did not reach the handle lock"

        release_a.set()
        assert b_has_handle.wait(10), "writer B did not acquire the released handle"
        thread_a.join(timeout=10)
        assert not thread_a.is_alive(), "writer A did not release the palace lease"
        assert "a" not in errors

        holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(tmp_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=os.environ.copy(),
        )
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "ready"

        allow_b.set()
        thread_b.join(timeout=10)
        assert not thread_b.is_alive(), "writer B did not finish contention"
        assert isinstance(errors.get("b"), MineAlreadyRunning)

        if operation == "add":
            assert col.get(ids=["writer-b"]).ids == []
    finally:
        release_a.set()
        allow_b.set()
        thread_a.join(timeout=10)
        thread_b.join(timeout=10)
        if holder is not None:
            if holder.stdin is not None:
                holder.stdin.close()
            holder.wait(timeout=10)
        backend.close()


def test_palace_wrapper_embeds_for_sqlite_exact(tmp_path, monkeypatch):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.palace import get_collection

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
    monkeypatch.setattr(
        embedding_wrapper,
        "_embed_texts",
        lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
    )

    col = get_collection(str(tmp_path), create=True)
    col.add(ids=["a"], documents=["abcd"], metadatas=[{"wing": "w"}])

    result = col.query(query_texts=["abcd"], n_results=1)
    assert result.ids == [["a"]]


def test_backend_mismatch_protection(tmp_path, monkeypatch):
    from mempalace.palace import get_collection

    make_minimal_chroma_sqlite(tmp_path)
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")

    with pytest.raises(BackendMismatchError):
        get_collection(str(tmp_path), create=True)


def test_mixed_backend_artifacts_are_rejected_even_when_chroma_selected(tmp_path, monkeypatch):
    from mempalace.palace import resolve_backend_name

    make_minimal_chroma_sqlite(tmp_path)
    make_minimal_sqlite_exact_sqlite(tmp_path)
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "chroma")

    with pytest.raises(BackendMismatchError):
        resolve_backend_name(str(tmp_path))


def test_sqlite_exact_detect_matches_palace_with_sqlite_header(tmp_path):
    """A real SQLite database at ``<path>/sqlite_exact.sqlite3`` registers
    as sqlite_exact. Mirrors the chroma analog at
    ``test_chroma_detect_matches_palace_with_sqlite_header``.
    """
    make_minimal_sqlite_exact_sqlite(tmp_path)
    assert SQLiteExactBackend.detect(str(tmp_path)) is True
    assert SQLiteExactBackend.detect(str(tmp_path.parent)) is False


def test_sqlite_exact_detect_rejects_empty_sqlite_exact_sqlite(tmp_path):
    """A 0-byte ``sqlite_exact.sqlite3`` is not a sqlite_exact palace (#1893).

    Same root cause as the chroma side: bare ``sqlite3.connect()`` against
    a missing path leaves a 0-byte file behind because the SQLite header is
    written on the first statement, not on connect. Detection must reject
    that artifact so it cannot trip ``BackendMismatchError`` against a real
    non-sqlite_exact backend marker in the same directory.
    """
    (tmp_path / "sqlite_exact.sqlite3").write_bytes(b"")
    assert SQLiteExactBackend.detect(str(tmp_path)) is False


def test_sqlite_exact_detect_rejects_non_sqlite_file(tmp_path):
    """A non-SQLite file at the ``sqlite_exact.sqlite3`` path is not
    sqlite_exact. Defends against partial writes / garbage content / anything
    that lands at the canonical path but isn't actually a SQLite database.
    """
    (tmp_path / "sqlite_exact.sqlite3").write_bytes(b"not a sqlite file" * 4)
    assert SQLiteExactBackend.detect(str(tmp_path)) is False


def test_sqlite_exact_exact_ranking_uses_cosine(tmp_path):
    _backend, col = _collection(tmp_path)
    halfway = [0.5, math.sqrt(0.75)]
    col.add(
        ids=["half", "orthogonal", "same"],
        documents=["half", "orthogonal", "same"],
        metadatas=[{}, {}, {}],
        embeddings=[halfway, [0.0, 1.0], [1.0, 0.0]],
    )

    result = col.query(query_embeddings=[[1.0, 0.0]], n_results=3)
    assert result.ids[0] == ["same", "half", "orthogonal"]
    assert result.distances[0] == pytest.approx([0.0, 0.5, 1.0])


def test_search_union_uses_sqlite_exact_lexical_search(tmp_path, monkeypatch):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.palace import get_collection
    from mempalace.searcher import search_memories

    def fake_embed(texts, **_kwargs):
        vectors = []
        for text in texts:
            if text == "rareterm":
                vectors.append([1.0, 0.0])
            elif "rareterm" in text:
                vectors.append([0.0, 1.0])
            else:
                vectors.append([0.5, math.sqrt(0.75)])
        return vectors

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
    monkeypatch.setattr(embedding_wrapper, "_embed_texts", fake_embed)

    col = get_collection(str(tmp_path), create=True)
    col.add(
        ids=["d1", "d2", "d3", "rare"],
        documents=[
            "ordinary support note",
            "ordinary billing note",
            "ordinary project note",
            "rareterm rareterm rareterm policy note",
        ],
        metadatas=[
            {"wing": "w", "room": "r", "source_file": "/tmp/d1.md", "chunk_index": 0},
            {"wing": "w", "room": "r", "source_file": "/tmp/d2.md", "chunk_index": 0},
            {"wing": "w", "room": "r", "source_file": "/tmp/d3.md", "chunk_index": 0},
            {"wing": "w", "room": "r", "source_file": "/tmp/rare.md", "chunk_index": 0},
        ],
    )

    result = search_memories(
        "rareterm",
        str(tmp_path),
        n_results=1,
        candidate_strategy="union",
        max_distance=1.5,
    )

    assert result["results"][0]["source_file"] == "rare.md"
    assert result["results"][0]["matched_via"] == "bm25_backend"
    assert result["results"][0]["distance"] <= 1.5


def test_search_closets_use_lexical_not_vector_on_sqlite_exact(tmp_path, monkeypatch):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.backends.sqlite_exact import SQLiteExactCollection
    from mempalace.palace import get_closets_collection, get_collection
    from mempalace.searcher import search_memories

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
    monkeypatch.setattr(
        embedding_wrapper, "_embed_texts", lambda texts, **_kwargs: [[1.0, 0.0] for _ in texts]
    )

    drawers = get_collection(str(tmp_path), create=True)
    closets = get_closets_collection(str(tmp_path), create=True)
    drawers.add(
        ids=["d1"],
        documents=["meshkit trust path"],
        metadatas=[{"source_file": "a.md", "wing": "w", "room": "r", "chunk_index": 0}],
    )
    closets.add(
        ids=["c1"],
        documents=["topic|meshkit|→d1"],
        metadatas=[{"source_file": "a.md", "wing": "w"}],
    )

    called = {"query": 0, "lex": 0}
    orig_query = SQLiteExactCollection.query
    orig_lex = SQLiteExactCollection.lexical_search

    def wrapped_query(self, *args, **kwargs):
        if self._collection_name == "mempalace_closets":
            called["query"] += 1
        return orig_query(self, *args, **kwargs)

    def wrapped_lex(self, *args, **kwargs):
        if self._collection_name == "mempalace_closets":
            called["lex"] += 1
        return orig_lex(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteExactCollection, "query", wrapped_query)
    monkeypatch.setattr(SQLiteExactCollection, "lexical_search", wrapped_lex)

    result = search_memories("meshkit", str(tmp_path), n_results=1)
    assert "error" not in result
    assert called["lex"] == 1
    assert called["query"] == 0


def test_search_union_reports_unsupported_lexical_capability(monkeypatch, tmp_path):
    import mempalace.searcher as searcher

    class NoLexicalCollection:
        def query(self, **_kwargs):
            return QueryResult(
                ids=[["a"]],
                documents=[["ordinary note"]],
                metadatas=[[{"source_file": "/tmp/a.md", "chunk_index": 0}]],
                distances=[[0.5]],
            )

        def lexical_search(self, **_kwargs):
            raise UnsupportedCapabilityError("no lexical support")

    monkeypatch.setattr(searcher, "get_collection", lambda *_args, **_kwargs: NoLexicalCollection())
    monkeypatch.setattr(
        searcher,
        "get_closets_collection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("no closets")),
    )

    result = searcher.search_memories(
        "anything",
        str(tmp_path),
        n_results=1,
        candidate_strategy="union",
    )

    assert result["unsupported_capability"] == "supports_lexical_search"


def test_search_vector_disabled_fallback_is_chroma_only(tmp_path, monkeypatch):
    from mempalace.searcher import search_memories

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")

    result = search_memories("anything", str(tmp_path), vector_disabled=True)

    assert result["unsupported_capability"] == "chroma_hnsw_fallback"
    assert result["backend"] == "sqlite_exact"


def test_concurrent_first_open_single_connection_no_leak(tmp_path, monkeypatch):
    """Two threads first-opening the same palace concurrently must share one
    handle and one sqlite connection.

    The barrier inside the patched ``sqlite3.connect`` releases immediately
    only when both threads pass the cache-miss check together: the broken
    interleaving, which also ran ``_init_schema`` concurrently on a fresh
    file and surfaced "database is locked". With creation serialized under
    ``_clients_lock`` the second thread waits on the lock instead, the
    winner's barrier times out, and exactly one connection is ever created.
    """
    created = []
    barrier = threading.Barrier(2)
    real_connect = sqlite3.connect

    def racing_connect(*args, **kwargs):
        try:
            barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        conn = real_connect(*args, **kwargs)
        created.append(conn)
        return conn

    monkeypatch.setattr(sqlite_exact_module.sqlite3, "connect", racing_connect)

    backend = SQLiteExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    results = [None, None]
    errors = []

    def open_collection(i):
        try:
            results[i] = backend.get_collection(
                palace=palace, collection_name="drawers", create=True
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=open_collection, args=(i,), daemon=True) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert len(created) == 1
    assert results[0]._handle is results[1]._handle

    backend.close()
    with pytest.raises(sqlite3.ProgrammingError):
        created[0].execute("SELECT 1")


def test_sqlite_exact_backend_advertises_supports_metadata_facets():
    assert "supports_metadata_facets" in SQLiteExactBackend.capabilities


def test_sqlite_exact_collection_exposes_backend(tmp_path):
    backend, col = _collection(tmp_path)
    assert col._backend is backend
    from mempalace.backends.embedding_wrapper import EmbeddingCollection

    wrapped = EmbeddingCollection(col)
    assert wrapped._backend is backend
    assert "supports_metadata_facets" in wrapped._backend.capabilities


def test_sqlite_exact_facet_counts(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["1", "2", "3", "4"],
        documents=["a", "b", "c", "d"],
        metadatas=[
            {"wing": "alpha"},
            {"wing": "alpha"},
            {"wing": "beta"},
            {"wing": "gamma"},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0], [1, 0]],
    )
    assert col.facet_counts("wing") == {
        "alpha": 2,
        "beta": 1,
        "gamma": 1,
    }


def test_sqlite_exact_facet_counts_where(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["1", "2", "3"],
        documents=["a", "b", "c"],
        metadatas=[
            {"wing": "engineering", "room": "backend"},
            {"wing": "engineering", "room": "frontend"},
            {"wing": "design", "room": "ux"},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0]],
    )
    assert col.facet_counts("room", where={"wing": "engineering"}) == {
        "backend": 1,
        "frontend": 1,
    }


def test_sqlite_exact_facet_counts_rejects_local_filters(tmp_path):
    _backend, col = _collection(tmp_path)
    with pytest.raises(UnsupportedCapabilityError):
        col.facet_counts(
            "room",
            where={"$or": [{"wing": "a"}, {"wing": "b"}]},
        )


def test_sqlite_exact_facet_counts_ignores_missing_metadata(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["1", "2", "3"],
        documents=["a", "b", "c"],
        metadatas=[
            {"wing": "alpha"},
            {"wing": "beta"},
            {},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0]],
    )
    assert col.facet_counts("wing") == {"alpha": 1, "beta": 1}


def test_sqlite_exact_facet_counts_empty_collection(tmp_path):
    _backend, col = _collection(tmp_path)
    assert col.facet_counts("wing") == {}


def test_sqlite_exact_query_unfiltered_does_not_load_documents_for_ranking(tmp_path):
    """Unfiltered query ranks from id+embedding only, then hydrates top-k."""
    _backend, col = _collection(tmp_path)
    _seed(col, 6)

    statements = []
    conn = col._handle.conn
    conn.set_trace_callback(statements.append)
    try:
        result = col.query(
            query_embeddings=[[5.0, 1.0]],
            n_results=2,
            include=["documents", "metadatas", "distances"],
        )
    finally:
        conn.set_trace_callback(None)

    assert result.ids[0][0] == "d5"
    ranking = [
        s
        for s in statements
        if "FROM documents" in s and "embedding" in s and "ORDER BY rowid" in s
    ]
    assert ranking, statements
    for sql in ranking:
        select_list = sql.split("FROM documents", 1)[0]
        assert "embedding" in select_list
        # Ranking may json_extract metadata keys but must not load the
        # verbatim document column for every row.
        assert re.search(r"\bdocument\b", select_list) is None


def test_sqlite_exact_query_respects_equality_where(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["keep", "drop"],
        documents=["keep me", "drop me"],
        metadatas=[{"wing": "keep"}, {"wing": "drop"}],
        embeddings=[[1.0, 0.0], [1.0, 0.0]],
    )
    ranked = col.query(
        query_embeddings=[[1.0, 0.0]],
        n_results=5,
        where={"wing": "keep"},
        include=["documents", "metadatas", "distances"],
    )
    assert ranked.ids[0] == ["keep"]
    assert ranked.documents[0] == ["keep me"]


def test_sqlite_exact_query_where_uses_cached_matrix(tmp_path):
    """After the first scan, equality filters slice the cached matrix."""
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["keep", "drop"],
        documents=["keep me", "drop me"],
        metadatas=[{"wing": "keep"}, {"wing": "drop"}],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    col.query(query_embeddings=[[1.0, 0.0]], n_results=2)
    ranked = col.query(
        query_embeddings=[[1.0, 0.0]],
        n_results=5,
        where={"wing": "keep"},
        include=["documents"],
    )
    assert ranked.ids[0] == ["keep"]
    assert ranked.documents[0] == ["keep me"]


def test_sqlite_exact_query_cache_invalidates_on_add(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["old"],
        documents=["old"],
        metadatas=[{}],
        embeddings=[[0.0, 1.0]],
    )
    first = col.query(query_embeddings=[[1.0, 0.0]], n_results=1)
    assert first.ids[0] == ["old"]

    col.add(
        ids=["new"],
        documents=["new"],
        metadatas=[{}],
        embeddings=[[1.0, 0.0]],
    )
    second = col.query(query_embeddings=[[1.0, 0.0]], n_results=1)
    assert second.ids[0] == ["new"]


def test_sqlite_exact_query_cache_invalidates_after_external_handle_write(tmp_path):
    reader_backend, reader = _collection(tmp_path)
    reader.add(
        ids=["old"],
        documents=["old"],
        metadatas=[{}],
        embeddings=[[0.0, 1.0]],
    )
    first = reader.query(query_embeddings=[[1.0, 0.0]], n_results=1)
    assert first.ids[0] == ["old"]

    writer_backend = SQLiteExactBackend()
    writer = writer_backend.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
        create=False,
    )
    writer.add(
        ids=["new"],
        documents=["new"],
        metadatas=[{}],
        embeddings=[[1.0, 0.0]],
    )

    second = reader.query(query_embeddings=[[1.0, 0.0]], n_results=2)
    assert second.ids[0] == ["new", "old"]

    writer_backend.close()
    reader_backend.close()


def test_sqlite_exact_wing_room_counts(tmp_path):
    from mempalace.backends.sqlite_exact import sqlite_wing_room_counts

    _backend, col = _collection(tmp_path)
    col.add(
        ids=["1", "2", "3"],
        documents=["a", "b", "c"],
        metadatas=[
            {"wing": "alpha", "room": "notes"},
            {"wing": "alpha", "room": "code"},
            {"wing": "beta", "room": "notes"},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0]],
    )

    total, wing_rooms = sqlite_wing_room_counts(str(tmp_path), "mempalace_drawers")
    assert total == 3
    assert wing_rooms["alpha"]["notes"] == 1
    assert wing_rooms["alpha"]["code"] == 1
    assert wing_rooms["beta"]["notes"] == 1


def test_sqlite_exact_get_metadatas_skips_document_and_embedding(tmp_path):
    _backend, col = _collection(tmp_path)
    _seed(col, 3)

    result, selects = _doc_select_sql(col, lambda: col.get(limit=2, include=["metadatas"]))
    assert result.ids == ["d0", "d1"]
    assert result.documents == []
    assert result.embeddings is None
    assert len(selects) == 1
    select_list = selects[0].split("FROM documents")[0]
    assert "metadata_json" in select_list
    assert re.search(r"\bdocument\b", select_list) is None
    assert "embedding" not in select_list


def test_sqlite_exact_room_wing_hall_counts(tmp_path):
    from mempalace.backends.sqlite_exact import sqlite_room_wing_hall_counts

    _backend, col = _collection(tmp_path)
    col.add(
        ids=["1", "2", "3"],
        documents=["a", "b", "c"],
        metadatas=[
            {"room": "chromadb", "wing": "wing_code", "hall": "db", "date": "2026-01-02"},
            {"room": "chromadb", "wing": "wing_project", "hall": "db"},
            {"room": "auth", "wing": "wing_code", "hall": "security"},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0]],
    )
    rows = sqlite_room_wing_hall_counts(str(tmp_path), "mempalace_drawers")
    grouped = {(room, wing, hall): (n, last) for room, wing, hall, n, last in rows}
    assert grouped[("chromadb", "wing_code", "db")] == (1, "2026-01-02")
    assert grouped[("chromadb", "wing_project", "db")] == (1, "")
    assert grouped[("auth", "wing_code", "security")] == (1, "")


def test_sqlite_exact_locus_columns_and_index(tmp_path):
    from mempalace.backends.sqlite_exact import _LOCUS_FIELDS, _LOCUS_INDEX

    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a"],
        documents=["alpha note"],
        metadatas=[{"wing": "alpha", "room": "notes", "hall": "db"}],
        embeddings=[[1.0, 0.0]],
    )
    conn = col._handle.conn
    from mempalace.backends.sqlite_exact import _document_column_names

    cols = _document_column_names(conn)
    assert set(_LOCUS_FIELDS) <= cols
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(documents)").fetchall()}
    assert _LOCUS_INDEX in indexes
    row = conn.execute("SELECT wing, room, hall FROM documents WHERE id = 'a'").fetchone()
    assert tuple(row) == ("alpha", "notes", "db")


def test_sqlite_exact_equality_where_uses_locus_column(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["keep", "drop"],
        documents=["keep me", "drop me"],
        metadatas=[{"wing": "keep", "hall": "db"}, {"wing": "drop", "hall": "other"}],
        embeddings=[[1.0, 0.0], [1.0, 0.0]],
    )
    result, selects = _doc_select_sql(
        col, lambda: col.get(where={"wing": "keep"}, include=["metadatas"])
    )
    assert result.ids == ["keep"]
    assert selects
    assert "json_extract" not in selects[0]
    assert "wing =" in selects[0] or "wing=?" in selects[0].replace(" ", "")

    hall = col.get(where={"hall": "db"}, include=["metadatas"])
    assert hall.ids == ["keep"]


def test_sqlite_exact_migrates_locus_columns_on_existing_palace(tmp_path):
    import numpy as np

    from mempalace.backends.sqlite_exact import (
        _LOCUS_FIELDS,
        _LOCUS_INDEX,
        _SOURCE_FILE_INDEX,
    )

    db = tmp_path / "sqlite_exact.sqlite3"
    conn = sqlite3.connect(str(db))
    blob = np.asarray([1.0, 0.0], dtype=np.float32).tobytes()
    conn.executescript(
        """
        CREATE TABLE collections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        );
        CREATE TABLE documents (
            collection_id INTEGER NOT NULL,
            id TEXT NOT NULL,
            document TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            embedding BLOB NOT NULL,
            dim INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (collection_id, id)
        );
        """
    )
    conn.execute(
        "INSERT INTO collections(id, name, created_at) VALUES (1, 'mempalace_drawers', 't')"
    )
    conn.execute(
        """
        INSERT INTO documents
            (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
        VALUES (1, 'a', 'alpha note', ?, ?, 2, 't', 't')
        """,
        ('{"hall":"db","room":"notes","wing":"alpha"}', blob),
    )
    conn.commit()
    conn.close()

    _backend, col = _collection(tmp_path, create=False)
    handle = col._handle.conn
    from mempalace.backends.sqlite_exact import _document_column_names

    cols = _document_column_names(handle)
    assert set(_LOCUS_FIELDS) <= cols
    indexes = {row[1] for row in handle.execute("PRAGMA index_list(documents)").fetchall()}
    assert _LOCUS_INDEX in indexes
    assert _SOURCE_FILE_INDEX in indexes
    plan = handle.execute(
        "EXPLAIN QUERY PLAN SELECT document FROM documents "
        "WHERE collection_id = 1 AND json_extract(metadata_json, '$.source_file') = ?",
        ("C:/convo/keep.jsonl",),
    ).fetchall()
    assert _SOURCE_FILE_INDEX in " ".join(str(row[-1]) for row in plan)
    assert tuple(
        handle.execute("SELECT wing, room, hall FROM documents WHERE id='a'").fetchone()
    ) == (
        "alpha",
        "notes",
        "db",
    )
    from mempalace.backends.sqlite_exact import sqlite_wing_room_counts

    total, wings = sqlite_wing_room_counts(str(tmp_path), "mempalace_drawers")
    assert total == 1
    assert wings["alpha"]["notes"] == 1


def test_sqlite_exact_source_file_index_used_for_equality_get(tmp_path):
    """The closet-enrichment source filter must use its expression index."""
    from mempalace.backends.sqlite_exact import _SOURCE_FILE_INDEX

    _backend, col = _collection(tmp_path)
    col.add(
        ids=["keep", "drop"],
        documents=["keep me", "drop me"],
        metadatas=[
            {"source_file": "C:/convo/keep.jsonl", "wing": "w", "chunk_index": 0},
            {"source_file": "C:/convo/drop.jsonl", "wing": "w", "chunk_index": 0},
        ],
        embeddings=[[1.0, 0.0], [1.0, 0.0]],
    )
    conn = col._handle.conn
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(documents)").fetchall()}
    assert _SOURCE_FILE_INDEX in indexes

    result, selects = _doc_select_sql(
        col,
        lambda: col.get(where={"source_file": "C:/convo/keep.jsonl"}, include=["documents"]),
    )
    assert result.ids == ["keep"]
    assert selects
    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT document FROM documents "
        "WHERE collection_id = 1 AND json_extract(metadata_json, '$.source_file') = ?",
        ("C:/convo/keep.jsonl",),
    ).fetchall()
    plan_text = " ".join(str(row[-1]) for row in plan)
    assert _SOURCE_FILE_INDEX in plan_text, plan_text
    assert "idx_documents_collection" not in plan_text


@pytest.mark.parametrize("k", [0, 1, 3, 8, 12])
def test_top_k_preserves_stable_cutoff_ties(tmp_path, k):
    backend, col = _collection(tmp_path)
    try:
        ids = [str(i) for i in range(8)]
        col.add(ids=ids, documents=ids, embeddings=[[1.0, 0.0]] * 8)
        assert col.query(query_embeddings=[[1.0, 0.0]], n_results=k).ids == [ids[:k]]
    finally:
        backend.close()


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
def test_search_open_works_while_other_process_holds_writer_lease(
    tmp_path, monkeypatch, backend_name
):
    from mempalace.palace import _open_collection_or_explain
    from mempalace.searcher import _open_search_collection

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend_name)
    backend, col = _collection(tmp_path)
    col.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        reader, error = _open_search_collection(str(tmp_path), "mempalace_drawers")
        assert error is None
        assert reader.query(query_embeddings=[[1.0, 0.0]]).ids == [["a"]]
        diagnostic_reader = _open_collection_or_explain(str(tmp_path), read_only=True)
        assert diagnostic_reader.count() == 1
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
        backend.close()


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
def test_read_only_cache_refreshes_after_completed_writer_cycle(tmp_path, backend_name):
    from mempalace.backends import get_backend_class

    writer_backend, writer = _collection(tmp_path)
    writer.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
    writer_backend.close()
    backend = get_backend_class(backend_name)()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        first = backend.get_collection(
            palace=palace, collection_name="mempalace_drawers", options={"read_only": True}
        )
        assert first.query(query_embeddings=[[1.0, 0.0]]).ids == [["a"]]
        assert first._handle.immutable
        code = """
import sys
from mempalace.backends.sqlite_exact import SQLiteExactBackend
b = SQLiteExactBackend()
c = b.get_collection(sys.argv[1], "mempalace_drawers", create=False)
c.add(ids=["b"], documents=["beta"], embeddings=[[0.0, 1.0]])
c._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
b.close()
"""
        subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, timeout=30)
        assert not (tmp_path / "sqlite_exact.sqlite3-wal").exists()
        assert not (tmp_path / "sqlite_exact.sqlite3-shm").exists()
        second = backend.get_collection(
            palace=palace, collection_name="mempalace_drawers", options={"read_only": True}
        )
        result = second.query(query_embeddings=[[0.0, 1.0]], n_results=1)
        assert result.ids == [["b"]]
        assert result.documents == [["beta"]]
        assert second.count() == 2
        assert first._handle.closed
        assert second._handle.immutable
    finally:
        backend.close()


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
@pytest.mark.parametrize("dimension_column", [False, True])
def test_legacy_schema_search_is_read_only(tmp_path, monkeypatch, backend_name, dimension_column):
    import json
    import struct

    from mempalace.palace import get_backend
    from mempalace.searcher import _open_search_collection

    db_path = tmp_path / "sqlite_exact.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE collections(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE documents(collection_id INTEGER, id TEXT, document TEXT, metadata_json TEXT,
                       embedding BLOB, dim INTEGER, PRIMARY KEY(collection_id, id));
INSERT INTO collections VALUES(1, 'mempalace_drawers');
""")
        if dimension_column:
            conn.execute("ALTER TABLE collections ADD COLUMN dimension INTEGER")
            conn.execute("UPDATE collections SET dimension=2")
        conn.execute(
            "INSERT INTO documents VALUES(1, 'a', 'alpha memory', ?, ?, 2)",
            (json.dumps({"wing": "project", "room": "notes"}), struct.pack("<ff", 1, 0)),
        )
    before = db_path.read_bytes()
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend_name)
    # Any attempted preflight migration would need this lease and fail.
    holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        reader, error = _open_search_collection(str(tmp_path), "mempalace_drawers")
        assert error is None
        result = reader.query(query_embeddings=[[1.0, 0.0]], where={"wing": "project"})
        assert result.ids == [["a"]]
        assert result.documents == [["alpha memory"]]
        assert reader.get(where={"wing": "project"}).ids == ["a"]
        assert reader.facet_counts("room", where={"wing": "project"}) == {"notes": 1}
        assert reader.lexical_search(query="alpha", where={"wing": "project"}).hits[0].id == "a"
        with pytest.raises(DimensionMismatchError):
            reader.query(query_embeddings=[[1.0]])
        assert db_path.read_bytes() == before
        assert not (tmp_path / "sqlite_exact.sqlite3-wal").exists()
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
        get_backend(backend_name).close_palace(str(tmp_path))


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
def test_hybrid_search_keeps_closet_boost_under_writer_lease(tmp_path, monkeypatch, backend_name):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.backends import get_backend
    from mempalace.searcher import search_memories

    backend, drawers = _collection(tmp_path)
    closets = backend.get_collection(str(tmp_path), "mempalace_closets", create=True)
    meta = {"source_file": "fixture.md", "wing": "project", "room": "notes", "chunk_index": 0}
    drawers.add(ids=["a"], documents=["meshkit memory"], metadatas=[meta], embeddings=[[1.0, 0.0]])
    closets.add(ids=["c"], documents=["meshkit index"], metadatas=[meta], embeddings=[[1.0, 0.0]])
    backend.close()
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend_name)
    monkeypatch.setattr(
        embedding_wrapper, "_embed_texts", lambda texts, **_kwargs: [[1.0, 0.0] for _ in texts]
    )
    holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        result = search_memories("meshkit", str(tmp_path), n_results=1)
        assert "error" not in result
        assert result["results"][0]["matched_via"] == "drawer+closet"
        assert result["results"][0]["closet_boost"] > 0
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
        get_backend(backend_name).close_palace(str(tmp_path))


def test_leaf_commit_changes_signature_when_stat_does_not(tmp_path, monkeypatch):
    """Immutable readers must notice a checkpoint the filesystem clock missed.

    A leaf write can leave page_count, freelist, schema_version, and the file
    change counter untouched. On a coarse clock, st_mtime_ns stays put too, so
    the stat half of ``_database_signature`` is frozen here.
    """
    backend, col = _collection(tmp_path)
    try:
        col.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
        col._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db_path = os.path.join(str(tmp_path), "sqlite_exact.sqlite3")
        recorded = {}
        real_stat = sqlite_exact_module.os.stat

        def recording_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if os.fspath(path) == db_path:
                recorded["st"] = st
            return st

        monkeypatch.setattr(sqlite_exact_module.os, "stat", recording_stat)
        first = backend._database_signature(db_path)
        monkeypatch.setattr(sqlite_exact_module.os, "stat", real_stat)
        col.add(ids=["b"], documents=["beta"], embeddings=[[0.0, 1.0]])
        col._handle.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        frozen = recorded["st"]

        def frozen_stat(path, *args, **kwargs):
            if os.fspath(path) == db_path:
                return frozen
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(sqlite_exact_module.os, "stat", frozen_stat)
        second = backend._database_signature(db_path)
        assert second[:5] == first[:5]
        assert second != first
        assert second[-1][-1] != first[-1][-1]
    finally:
        backend.close()


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
def test_retired_reader_wrappers_reconnect_but_explicit_close_stays_closed(tmp_path, backend_name):
    from mempalace.backends import get_backend
    from mempalace.backends.base import BackendClosedError

    backend = type(get_backend(backend_name))()
    peer = SQLiteExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        writer = peer.get_collection(palace=palace, collection_name="test", create=True)
        writer.add(ids=["a"], documents=["alpha"], embeddings=[[1.0, 0.0]])
        peer.close_palace(palace)
        old = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": True}
        )
        old_handle = old._handle
        stale = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": True}
        )
        writer = peer.get_collection(palace=palace, collection_name="test")
        writer.add(ids=["b"], documents=["beta"], embeddings=[[0.0, 1.0]])
        peer.close_palace(palace)
        fresh = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": True}
        )
        assert old_handle.closed
        assert old.count() == 2
        assert old.query(query_embeddings=[[0.0, 1.0]], n_results=1).ids == [["b"]]
        old.close()
        with pytest.raises(BackendClosedError):
            old.query(query_embeddings=[[1.0, 0.0]])
        backend.close_palace(palace)
        with pytest.raises(BackendClosedError):
            fresh.count()
        reopened = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": True}
        )
        assert reopened.count() == 2
        with pytest.raises(BackendClosedError):
            stale.count()
    finally:
        peer.close()
        backend.close()


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact", "rust_fallback"])
@pytest.mark.parametrize("operation", ["update", "delete"])
@pytest.mark.parametrize("boundary", ["load", "before_hydrate", "after_hydrate"])
def test_exact_query_retries_entire_batch_across_all_engines(
    tmp_path, monkeypatch, backend_name, operation, boundary
):
    from mempalace.backends.rust_exact import RustExactBackend, _NativeVectorIndex

    backend = SQLiteExactBackend() if backend_name == "sqlite_exact" else RustExactBackend()
    peer = SQLiteExactBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        writer = peer.get_collection(palace=palace, collection_name="test", create=True)
        writer.add(ids=["a", "b"], documents=["alpha", "beta"], embeddings=[[1.0, 0.0], [0.0, 1.0]])
        col = backend.get_collection(
            palace=palace, collection_name="test", options={"read_only": True}
        )
        kwargs = (
            {"include": ["documents", "distances", "embeddings"]}
            if backend_name == "rust_fallback"
            else {}
        )
        # Warm either engine's cache before injecting the next-query commit.
        col.query(query_embeddings=[[1.0, 0.0]], **kwargs)
        method = "_hydrate"
        if boundary == "load":
            method = (
                "_ensure_native_index"
                if backend_name == "rust_exact" and _NativeVectorIndex is not None
                else "_rank_vectors"
            )
        original = getattr(col, method)
        changed = False

        def change():
            nonlocal changed
            if changed:
                return
            changed = True
            if operation == "delete":
                writer.delete(ids=["a"])
            else:
                writer.update(ids=["a"], documents=["changed alpha"], embeddings=[[-1.0, 0.0]])

        def intercept(*args, **kw):
            if boundary == "before_hydrate":
                change()
            result = original(*args, **kw)
            if boundary != "before_hydrate":
                change()
            return result

        monkeypatch.setattr(col, method, intercept)
        result = col.query(query_embeddings=[[1.0, 0.0], [1.0, 0.0]], n_results=2, **kwargs)
        assert changed
        assert result.ids == ([["b"], ["b"]] if operation == "delete" else [["b", "a"], ["b", "a"]])
        assert result.documents == (
            [["beta"], ["beta"]]
            if operation == "delete"
            else [["beta", "changed alpha"], ["beta", "changed alpha"]]
        )
        for distances in result.distances:
            assert distances == pytest.approx([1.0] if operation == "delete" else [1.0, 2.0])
    finally:
        peer.close()
        backend.close()


def test_sqlite_exact_metadata_only_update_keeps_document_embedding_and_fts(tmp_path):
    """A wing/room move must not touch the document, its vector or its FTS row (#audit split)."""
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b"],
        documents=["rareterm alpha note", "plain beta note"],
        metadatas=[{"wing": "w", "room": "r", "keep": 1}, {"wing": "w", "room": "r"}],
        embeddings=[[1, 0], [0, 1]],
    )
    col.update(
        ids=["a", "missing"], metadatas=[{"wing": "target", "last_modified": "t"}, {"wing": "x"}]
    )

    got = col.get(ids=["a"], include=["documents", "metadatas", "embeddings"])
    assert got["documents"] == ["rareterm alpha note"]
    assert got["metadatas"][0] == {"wing": "target", "room": "r", "keep": 1, "last_modified": "t"}
    assert list(got["embeddings"][0]) == [1.0, 0.0]
    # The FTS row survived untouched and the new wing filter finds it.
    hits = col.lexical_search(query="rareterm", n_results=5, where={"wing": "target"}).hits
    assert [hit.id for hit in hits] == ["a"]
    assert col.lexical_search(query="rareterm", n_results=5, where={"wing": "w"}).hits == []


def test_sqlite_wing_source_counts_is_scoped_to_the_collection(tmp_path):
    """Drawers and closets share one table; the audit must not count closets."""
    from mempalace.backends.sqlite_exact import sqlite_wing_source_counts

    backend, drawers = _collection(tmp_path, name="mempalace_drawers")
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    closets = backend.get_collection(
        palace=palace, collection_name="mempalace_closets", create=True
    )
    src = "/Users/me/.claude/projects/-Users-me-dev-thing/s.jsonl"
    meta = {"wing": "convos", "room": "technical", "source_file": src}
    drawers.add(
        ids=["a", "b"], documents=["x", "y"], metadatas=[meta, meta], embeddings=[[1.0, 0.0]] * 2
    )
    drawers.add(
        ids=["c"],
        documents=["z"],
        metadatas=[{"wing": "convos", "room": "technical", "source_file": "notes.md"}],
        embeddings=[[1.0, 0.0]],
    )
    closets.add(ids=["k"], documents=["idx"], metadatas=[meta], embeddings=[[1.0, 0.0]])

    rows = sqlite_wing_source_counts(str(tmp_path), "mempalace_drawers")
    assert rows == [("convos", src, 2)]  # not 3: the closet is another collection
    assert sqlite_wing_source_counts(str(tmp_path), "mempalace_closets") == [("convos", src, 1)]
    assert sqlite_wing_source_counts(str(tmp_path), "nope") is None
    assert sqlite_wing_source_counts(str(tmp_path / "missing"), "mempalace_drawers") is None


@pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
def test_sqlite_and_rust_exact_iter_metadata_avoids_offset_paging(
    tmp_path, monkeypatch, backend_name
):
    from mempalace.backends import get_backend
    from mempalace.palace import (
        CONVO_CHUNKER_VERSION,
        NORMALIZE_VERSION,
        _fast_collection_metadata,
        prefetch_complete_mtimes,
        prefetch_mined_set,
    )

    backend = type(get_backend(backend_name))()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        col = backend.get_collection(
            palace=palace, collection_name="mempalace_drawers", create=True
        )
        col.add(
            ids=["d1", "d2", "d3"],
            documents=["doc1", "doc2", "doc3"],
            metadatas=[
                {
                    "wing": "w1",
                    "room": "r1",
                    "entities": "Alice;Bob",
                    "source_file": "/f1.md",
                    "source_mtime": 100.0,
                    "chunk_total": 1,
                    "normalize_version": NORMALIZE_VERSION,
                    "convo_chunker_version": CONVO_CHUNKER_VERSION,
                    "extract_mode": "exchange",
                    "content_hash": "h1",
                },
                {
                    "wing": "w1",
                    "room": "r2",
                    "source_file": "/f2.md",
                    "source_mtime": 200.0,
                    "chunk_total": 1,
                    "normalize_version": NORMALIZE_VERSION,
                },
                {},
            ],
            embeddings=[[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]],
        )

        # Ensure none of the fast metadata readers fall back to col.get()
        monkeypatch.setattr(
            col,
            "get",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("should use iter_metadata instead of get()")
            ),
        )

        stream = _fast_collection_metadata(
            col,
            ("wing", "entities"),
            require_key="entities",
            equals={"wing": "w1"},
        )
        assert stream is not None
        assert list(stream) == [{"wing": "w1", "entities": "Alice;Bob"}]

        assert col.get_all_metadata() == [
            {
                "wing": "w1",
                "room": "r1",
                "entities": "Alice;Bob",
                "source_file": "/f1.md",
                "source_mtime": 100.0,
                "chunk_total": 1,
                "normalize_version": NORMALIZE_VERSION,
                "convo_chunker_version": CONVO_CHUNKER_VERSION,
                "extract_mode": "exchange",
                "content_hash": "h1",
            },
            {
                "wing": "w1",
                "room": "r2",
                "source_file": "/f2.md",
                "source_mtime": 200.0,
                "chunk_total": 1,
                "normalize_version": NORMALIZE_VERSION,
            },
            {},
        ]
        assert prefetch_mined_set(col, extract_mode="exchange") == {"/f1.md": 100.0}
        assert prefetch_complete_mtimes(col, ["/f1.md", "/f2.md"]) == {
            "/f1.md": (100.0,),
            "/f2.md": (200.0,),
        }
    finally:
        backend.close()


def test_sqlite_exact_fts_rowid_sync_and_no_unindexed_delete(tmp_path):
    """Ensure docs_fts.rowid == documents.rowid and writes never scan UNINDEXED FTS columns."""
    backend, col = _collection(tmp_path)
    try:
        if not col._fts_available(col._handle.conn):
            pytest.skip("SQLite FTS5 not available in this build")

        traced_sql: list[str] = []
        col._handle.conn.set_trace_callback(traced_sql.append)
        try:
            col.add(
                ids=["d1", "d2"],
                documents=["first alpha text", "second beta text"],
                metadatas=[{"wing": "w"}, {"wing": "w"}],
                embeddings=[[1.0, 0.0], [0.0, 1.0]],
            )
            # Brand-new add() must not issue any DELETE FROM docs_fts at all.
            assert not any("DELETE FROM docs_fts" in s for s in traced_sql)

            traced_sql.clear()
            col.upsert(
                ids=["d2", "d3"],
                documents=["updated beta text", "third gamma text"],
                metadatas=[{"wing": "w"}, {"wing": "w"}],
                embeddings=[[0.0, 1.0], [1.0, 1.0]],
            )
            # Existing d2 triggers exactly one rowid-based delete; new d3 triggers none.
            fts_deletes = [s for s in traced_sql if "DELETE FROM docs_fts" in s]
            assert len(fts_deletes) == 1
            assert "WHERE rowid =" in fts_deletes[0]
            assert "collection_id" not in fts_deletes[0]

            traced_sql.clear()
            col.update(ids=["d1"], documents=["replaced alpha text"])
            fts_deletes = [s for s in traced_sql if "DELETE FROM docs_fts" in s]
            assert len(fts_deletes) == 1
            assert "WHERE rowid =" in fts_deletes[0]

            # Verify rowid alignment across all rows.
            rows = col._handle.conn.execute(
                """
                SELECT d.rowid, f.rowid, d.id, f.doc_id, f.document
                FROM documents d
                JOIN docs_fts f ON f.rowid = d.rowid
                ORDER BY d.id
                """
            ).fetchall()
            assert len(rows) == 3
            for d_rowid, f_rowid, d_id, f_doc_id, _doc in rows:
                assert d_rowid == f_rowid
                assert d_id == f_doc_id

            # Lexical search reflects updated text and not stale text.
            assert [h.id for h in col.lexical_search(query="replaced", n_results=5).hits] == ["d1"]
            assert col.lexical_search(query="first", n_results=5).hits == []
            assert [h.id for h in col.lexical_search(query="updated", n_results=5).hits] == ["d2"]

            traced_sql.clear()
            col.delete(ids=["d2"])
            fts_deletes = [s for s in traced_sql if "DELETE FROM docs_fts" in s]
            assert len(fts_deletes) == 1
            assert "WHERE rowid IN" in fts_deletes[0]
            assert "collection_id" not in fts_deletes[0]
            assert col.lexical_search(query="updated", n_results=5).hits == []
        finally:
            col._handle.conn.set_trace_callback(None)
    finally:
        backend.close()


def test_sqlite_exact_legacy_fts_rowid_migration(tmp_path):
    """Opening a pre-3.11.1 DB whose docs_fts.rowid != documents.rowid resyncs automatically."""
    backend, col = _collection(tmp_path)
    if not col._fts_available(col._handle.conn):
        backend.close()
        pytest.skip("SQLite FTS5 not available in this build")

    col.add(
        ids=["a", "b"],
        documents=["obsoletetoken alpha", "legacy beta"],
        metadatas=[{"wing": "w"}, {"wing": "w"}],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    # Simulate pre-3.11.1 state where docs_fts has drifted rowids and no fts5_rowid_synced flag.
    conn = col._handle.conn
    conn.execute("DELETE FROM meta WHERE key = 'fts5_rowid_synced'")
    conn.execute("DELETE FROM docs_fts")
    conn.execute(
        "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES (100, 1, 'a', 'obsoletetoken alpha')"
    )
    conn.execute(
        "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES (200, 1, 'b', 'legacy beta')"
    )
    conn.commit()
    backend.close()

    # Reopen writably: _init_schema -> _ensure_fts_rowid_sync must rebuild docs_fts with matching rowids.
    backend2, col2 = _collection(tmp_path)
    try:
        synced = col2._handle.conn.execute(
            "SELECT value FROM meta WHERE key = 'fts5_rowid_synced'"
        ).fetchone()
        assert synced is not None and synced[0] == "1"
        mismatches = col2._handle.conn.execute(
            """
            SELECT COUNT(*)
            FROM documents d
            LEFT JOIN docs_fts f ON f.rowid = d.rowid
            WHERE f.rowid IS NULL OR f.doc_id != d.id
            """
        ).fetchone()[0]
        assert mismatches == 0

        # Updating 'a' now cleanly replaces its FTS entry without leaving ghost rows.
        col2.update(ids=["a"], documents=["modernized alpha"])
        assert col2.lexical_search(query="obsoletetoken", n_results=5).hits == []
        assert [h.id for h in col2.lexical_search(query="modernized", n_results=5).hits] == ["a"]
    finally:
        backend2.close()


def test_sqlite_exact_pushes_eq_and_in_filters(tmp_path):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["nul", "surrogate", "plain", "bare"],
        documents=["nul", "surrogate", "plain", "bare"],
        metadatas=[{"wing": "a\x00b"}, {"wing": "x\udcffy"}, {"wing": "plain"}, {}],
        embeddings=[[1.0, 0.0]] * 4,
    )
    result, selects = _doc_select_sql(
        col, lambda: col.get(where={"wing": {"$in": ["a\x00b", "x\udcffy"]}})
    )
    assert result.ids == ["nul", "surrogate"]
    assert selects and "wing IN (" in selects[0]
    result, selects = _doc_select_sql(col, lambda: col.get(where={"wing": {"$eq": "x\udcffy"}}))
    assert result.ids == ["surrogate"]
    assert selects and "wing = " in selects[0]
    assert col.get(where={"wing": {"$in": []}}).ids == []
    # ``None`` also matches a missing key, which only the Python path knows.
    assert col.get(where={"wing": {"$in": ["plain", None]}}).ids == ["plain", "bare"]


def _brute_force_recent(col, where, limit):
    from mempalace.timeutil import recency_key

    everything = col.get(where=where, include=["metadatas"])
    pairs = list(zip(everything.ids, everything.metadatas))
    dated = sorted((p for p in pairs if p[1].get("filed_at")), key=lambda p: p[0])
    dated.sort(key=lambda p: recency_key(p[1]["filed_at"]), reverse=True)
    undated = [p for p in pairs if not p[1].get("filed_at")]  # storage order
    return [drawer_id for drawer_id, _ in (dated + undated)[:limit]]


def _mixed_form_palace(col, zone, n=240):
    """Drawers in two spellings of one wing plus another wing, filed over a
    few days as naive local time in ``zone``, UTC ``+00:00`` and UTC ``Z``,
    inserted in shuffled order; a few carry no ``filed_at``."""
    import random
    from datetime import datetime, timedelta, timezone

    rng = random.Random(2851)
    base = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)
    ids, metas = [], []
    for i in range(n):
        instant = base - timedelta(minutes=rng.randrange(4 * 24 * 60))
        form = i % 3
        if form == 0:
            stamp = instant.astimezone(zone).replace(tzinfo=None).isoformat()
        elif form == 1:
            stamp = instant.isoformat(timespec="microseconds")
        else:
            stamp = instant.strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {"wing": ("proj_a", "wing_proj_a", "other")[i % 5 % 3], "filed_at": stamp}
        if i % 37 == 0:
            del meta["filed_at"]
        ids.append(f"d{i:03d}")
        metas.append(meta)
    order = list(range(n))
    rng.shuffle(order)
    col.add(
        ids=[ids[i] for i in order],
        documents=[f"drawer {ids[i]}" for i in order],
        metadatas=[metas[i] for i in order],
        embeddings=[[1.0, 0.0]] * n,
    )


@pytest.mark.parametrize("hours", [9, -11], ids=["utc+9", "utc-11"])
def test_sqlite_exact_wing_alias_recency_is_exact(monkeypatch, tmp_path, hours):
    from datetime import timedelta, timezone

    from mempalace import timeutil
    from mempalace.backends.base import BaseCollection
    from mempalace.layers import fetch_recent_window

    zone = timezone(timedelta(hours=hours))
    monkeypatch.setattr(timeutil, "_LOCAL_TZ", zone)
    backend, col = _collection(tmp_path)
    try:
        _mixed_form_palace(col, zone)

        def approximate(*args, **kwargs):
            raise AssertionError("fell back to the windowed base get_recent")

        monkeypatch.setattr(BaseCollection, "get_recent", approximate)
        aliases = {"wing": {"$in": ["proj_a", "wing_proj_a"]}}
        for where in (None, aliases, {"wing": "other"}):
            for limit in (1, 25, 150, 400):
                expected = _brute_force_recent(col, where, limit)
                assert col.get_recent(limit=limit, where=where).ids == expected
        _docs, metas = fetch_recent_window(col, wing="proj_a", max_scan=25, budget=None)
        expected = _brute_force_recent(col, aliases, 25)
        assert metas == col.get(ids=expected, include=["metadatas"]).metadatas
    finally:
        backend.close_palace(str(tmp_path))


class _RecordingCursor:
    def __init__(self, cur, log):
        self._cur, self._log = cur, log

    def execute(self, sql, params=()):
        self._log.append((sql, tuple(params)))
        return self._cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


def _recency_plans(col, where):
    """Query plans of the ordering reads ``get_recent`` runs for ``where``."""
    import contextlib

    log = []
    original = col._cursor

    @contextlib.contextmanager
    def recording(**kwargs):
        with original(**kwargs) as cur:
            yield _RecordingCursor(cur, log)

    col._cursor = recording
    try:
        col.get_recent(limit=10, where=where)
    finally:
        del col._cursor
    reads = [(sql, p) for sql, p in log if "ORDER BY" in sql and "FROM documents" in sql]
    assert reads
    conn = col._handle.conn
    return [
        " ".join(str(row[-1]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, p))
        for sql, p in reads
    ]


def test_sqlite_exact_recency_reads_use_filed_at_indexes(tmp_path):
    from datetime import timezone

    from mempalace.backends.sqlite_exact import _FILED_AT_INDEX, _WING_FILED_AT_INDEX

    backend, col = _collection(tmp_path)
    try:
        _mixed_form_palace(col, timezone.utc)
        for plan in _recency_plans(col, None):
            assert f"INDEX {_FILED_AT_INDEX}" in plan, plan
        aliases = {"wing": {"$in": ["proj_a", "wing_proj_a"]}}
        room_scoped = {"$and": [aliases, {"room": "notes"}]}
        for plan in _recency_plans(col, aliases) + _recency_plans(col, room_scoped):
            assert f"INDEX {_WING_FILED_AT_INDEX}" in plan, plan
    finally:
        backend.close_palace(str(tmp_path))


def test_sqlite_exact_recency_indexes_are_additive_and_skipped_read_only(tmp_path):
    from datetime import timezone

    from mempalace.backends.sqlite_exact import _FILED_AT_INDEX, _WING_FILED_AT_INDEX

    recency = {_FILED_AT_INDEX, _WING_FILED_AT_INDEX}
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    backend, col = _collection(tmp_path)
    _mixed_form_palace(col, timezone.utc)
    aliases = {"wing": {"$in": ["proj_a", "wing_proj_a"]}}
    expected = {
        key: _brute_force_recent(col, w, 25) for key, w in (("all", None), ("wing", aliases))
    }
    backend.close_palace(palace)

    # A palace from before the indexes existed.
    conn = sqlite3.connect(str(tmp_path / "sqlite_exact.sqlite3"))
    for name in recency:
        conn.execute(f"DROP INDEX {name}")
    conn.commit()
    conn.close()

    def indexes(col):
        rows = col._handle.conn.execute("PRAGMA index_list(documents)").fetchall()
        return {row[1] for row in rows}

    reader_backend = SQLiteExactBackend()
    reader = reader_backend.get_collection(
        palace=palace, collection_name="mempalace_drawers", options={"read_only": True}
    )
    try:
        assert not recency & indexes(reader)
        assert reader.get_recent(limit=25).ids == expected["all"]
        assert reader.get_recent(limit=25, where=aliases).ids == expected["wing"]
    finally:
        reader_backend.close_palace(palace)

    for _ in range(2):  # idempotent across reopenings
        backend, col = _collection(tmp_path, create=False)
        try:
            assert recency <= indexes(col)
            assert col.count() == 240
            assert col.get_recent(limit=25, where=aliases).ids == expected["wing"]
        finally:
            backend.close_palace(palace)


def _legacy_load_all_vectors(col, cur, collection_id, expected):
    """Pre-streaming reference loader (fetchall + np.stack), kept to pin the streaming one."""
    from mempalace.backends.sqlite_exact import _decode_array, _json_field_sql, decode_value

    wing, room = (
        _json_field_sql(k, locus_columns=col._handle.has_locus_columns) for k in ("wing", "room")
    )
    sql = (
        f"SELECT id, embedding, {wing}, {room}, json_extract(metadata_json, '$.source_file') "
        "FROM documents WHERE collection_id = ? ORDER BY rowid"
    )
    ids, vecs, metas = [], [], []
    for doc_id, blob, w, r, sf in cur.execute(sql, (collection_id,)).fetchall():
        vec = _decode_array(blob)
        if vec is None or (expected is not None and vec.size != expected):
            continue
        ids.append(doc_id)
        vecs.append(vec)
        metas.append(
            {
                k: decode_value(v)
                for k, v in (("wing", w), ("room", r), ("source_file", sf))
                if v is not None
            }
        )
    if not vecs:
        return (
            ids,
            np.zeros((0, expected or 0), dtype=np.float32),
            np.zeros((0,), dtype=np.float32),
            metas,
        )
    mat = np.stack(vecs)
    return ids, mat, np.linalg.norm(mat, axis=1), metas


def _unpack_vector_facets(compact):
    """Compare every row of the new representation against the reference loader."""
    ids, matrix, norms, facets = compact
    decoded = {key: list(values) for key, values in facets.values.items()}
    assert all(len(column) == len(ids) for column in facets.codes.values())
    return (
        ids,
        matrix,
        norms,
        [
            {
                key: decoded[key][column[i]]
                for key, column in facets.codes.items()
                if decoded[key][column[i]] is not None
            }
            for i in range(len(ids))
        ],
    )


@pytest.mark.parametrize("rows", [0, 1, 4095, 4096, 4097, 9000])
@pytest.mark.parametrize("dim", [2, 384])
def test_load_all_vectors_streaming_matches_legacy(tmp_path, rows, dim):
    _, col = _collection(tmp_path)
    rng = np.random.default_rng(7)
    for start in range(0, rows, 2000):
        n = min(2000, rows - start)
        col.add(
            ids=[f"d{start + i}" for i in range(n)],
            documents=["x"] * n,
            metadatas=[
                {"wing": f"w{i % 3}", "room": "r", "source_file": f"/f{i}"} for i in range(n)
            ],
            embeddings=rng.standard_normal((n, dim)).astype("float32").tolist(),
        )
    with col._cursor() as cur:
        cid = col._collection_id(cur)
        expected = col._collection_dimension(cur, cid)
        new = _unpack_vector_facets(col._load_all_vectors(cur, cid, expected))
        old = _legacy_load_all_vectors(col, cur, cid, expected)
    assert new[0] == old[0] and new[3] == old[3]
    assert np.array_equal(new[1], old[1]) and np.array_equal(new[2], old[2])
    assert new[1].shape == (rows, dim if rows else expected or 0)


def test_load_all_vectors_streaming_skips_odd_dims_and_rows_added_after_count(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sqlite_exact_module, "_LOAD_CHUNK_ROWS", 3)
    _, col = _collection(tmp_path)
    col.add(
        ids=[f"d{i}" for i in range(10)],
        documents=["x"] * 10,
        metadatas=[{"wing": "w"}] * 10,
        embeddings=[[float(i + 1), 1.0, 0.0, 2.0] for i in range(10)],
    )
    odd = np.ones(3, dtype=np.float32).tobytes()
    col._handle.conn.execute("UPDATE documents SET embedding = ? WHERE id IN ('d2', 'd7')", (odd,))
    col._handle.conn.commit()
    with col._cursor() as cur:
        cid = col._collection_id(cur)
        old = _legacy_load_all_vectors(col, cur, cid, 4)
        assert len(old[0]) == 8
        loaded = _unpack_vector_facets(col._load_all_vectors(cur, cid, 4))
        assert all(np.array_equal(a, b) for a, b in zip(loaded, old))

        class UndercountingCursor:
            """COUNT(*) reports 1 row, as if rows were inserted after the count."""

            def execute(self, sql, *args):
                result = cur.execute(sql, *args)
                if sql.lstrip().startswith("SELECT COUNT"):
                    return type("R", (), {"fetchone": staticmethod(lambda: (1,))})
                return result

        new = _unpack_vector_facets(col._load_all_vectors(UndercountingCursor(), cid, 4))
    assert new[0] == old[0] and np.array_equal(new[1], old[1]) and np.array_equal(new[2], old[2])


def test_exact_facets_filter_aliases_without_reading_matching_documents(tmp_path):
    backend, col = _collection(tmp_path)
    try:
        col.add(
            ids=["skip", "first", "elsewhere", "second", "missing"],
            documents=["a", "b", "c", "d", "e"],
            metadatas=[
                {"wing": "other", "room": "r"},
                {"wing": "proj", "room": "r", "source_file": "a\x00b"},
                {"wing": "proj", "room": "other"},
                {"wing": "wing_proj", "room": "r", "source_file": "a\x00b"},
                {},
            ],
            embeddings=[[1, 0]] * 5,
        )

        def query(where):
            return col.query(query_embeddings=[[1, 0]], where=where, include=["distances"])

        query(None)
        alias = {"wing": {"$in": ["wing_proj", "proj", "proj"]}}
        for where, ids in [
            ({"$and": [alias, {"room": "r"}]}, ["first", "second"]),
            (
                {"$and": [alias, {"$and": [{"source_file": "a\x00b"}, {"room": "r"}]}]},
                ["first", "second"],
            ),
            ({"wing": None}, ["missing"]),
            ({"wing": {"$in": []}}, []),
            ({"$and": [{"room": "r"}, {"room": "other"}]}, []),
        ]:
            result, scans = _doc_select_sql(col, lambda where=where: query(where))
            assert not scans
            assert result.ids == [ids]
        assert query({"wing": {"$in": ["other", None]}}).ids == [["skip", "missing"]]
        assert query({"$or": [{"room": "other"}, {"wing": "other"}]}).ids == [["skip", "elsewhere"]]
        assert query({"$and": [alias, {"room": {"$ne": "r"}}]}).ids == [["elsewhere"]]
    finally:
        backend.close()


def test_exact_filtered_scoring_keeps_global_ties_and_original_embeddings(tmp_path, monkeypatch):
    backend, col = _collection(tmp_path)
    try:
        monkeypatch.setattr(sqlite_exact_module, "_LOAD_CHUNK_ROWS", 2)
        vecs = [[0, 1], [1, 1], [0, 1], [2, 0], [3, 0], [4, 0], [1, 0]]
        col.add(
            ids=list("abcdefg"),
            documents=list("ABCDEFG"),
            embeddings=vecs,
            metadatas=[{"room": "skip" if i in (0, 2) else "keep"} for i in range(len(vecs))],
        )
        sizes = []
        original = sqlite_exact_module._cosine_distances

        def traced(mat, *args):
            sizes.append(len(mat))
            return original(mat, *args)

        monkeypatch.setattr(sqlite_exact_module, "_cosine_distances", traced)
        opts = dict(
            n_results=3, where={"room": "keep"}, include=["documents", "distances", "embeddings"]
        )
        result = col.query(query_embeddings=[[1, 0]], **opts)
        assert sizes == [2, 2, 1]
        assert result.ids == [["d", "e", "f"]]
        assert result.documents == [["D", "E", "F"]]
        assert result.embeddings == [[vecs[3], vecs[4], vecs[5]]]
        assert result.distances == [[0.0] * 3]
        sizes.clear()
        batch = col.query(query_embeddings=[[1, 0], [0, 1]], **opts)
        assert sizes == [2, 2, 1] * 2
        assert batch.ids == [result.ids[0], ["b", "d", "e"]]
        assert batch.embeddings[0] == result.embeddings[0]
    finally:
        backend.close()


def test_filtered_fts_hydrates_bounded_batches_until_enough_survivors(tmp_path, monkeypatch):
    backend, col = _collection(tmp_path)
    try:
        if not col._fts_available(col._handle.conn):
            pytest.skip("SQLite lacks FTS5")
        ids = [f"id-{i}" for i in range(1100)]
        col.add(
            ids=ids,
            documents=["needle"] * len(ids),
            embeddings=[[1, 0]] * len(ids),
            metadatas=[{"wing": "target" if i in (622, 818) else "other"} for i in range(len(ids))],
        )
        calls = []
        read = col._document_rows

        def traced(cur, cid, chunk, **kwargs):
            assert kwargs["by_rowid"]
            calls.append(len(chunk))
            return read(cur, cid, chunk, **kwargs)

        monkeypatch.setattr(col, "_document_rows", traced)
        first = col.lexical_search(query="needle", where={"wing": "other"}, n_results=1)
        assert first.hits[0].id == ids[0]
        assert len(calls) == 1 and sum(calls) < len(ids)
        calls.clear()
        late = col.lexical_search(query="needle", where={"wing": "target"}, n_results=2)
        assert [hit.id for hit in late.hits] == [ids[622], ids[818]]
        assert calls == [2]
        calls.clear()
        late = col.lexical_search(query="needle", where={"wing": {"$contains": "get"}}, n_results=2)
        assert [hit.id for hit in late.hits] == [ids[622], ids[818]]
        assert len(calls) > 1 and sum(calls) < len(ids)
        assert max(calls) <= 256
        calls.clear()
        assert not col.lexical_search(query="needle", where={"wing": "absent"}).hits
        assert not calls
        assert not col.lexical_search(query="needle", where={"wing": "other"}, n_results=0).hits
    finally:
        backend.close()


def test_light_wing_probe_matches_visible_drawers_and_preserves_legacy(tmp_path):
    from mempalace.backends.sqlite_exact import sqlite_has_visible_wing

    def exists(wing, collection="mempalace_drawers"):
        return sqlite_has_visible_wing(str(tmp_path), collection, wing)

    assert not exists("w") and not (tmp_path / "sqlite_exact.sqlite3").exists()
    backend = SQLiteExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "mempalace_drawers", create=True)
        col.add(
            ids=list("abcdefg"),
            documents=list("abcdefg"),
            embeddings=[[1, 0]] * 7,
            metadatas=[
                {"wing": "w"},
                {"wing": "x\x00y"},
                {"wing": "hidden", "is_sentinel": "true"},
                {"wing": "hidden", "ingest_mode": "registry"},
                {"wing": "?"},
                {"wing": "w", "is_sentinel": 1},
                {"wing": "hidden", "is_sentinel": True},
            ],
        )
        assert exists("w") and exists("x\x00y")
        assert not exists("hidden") and not exists("?")
        assert not exists("W") and not exists("w", "other")
        with col._cursor(write=True) as cur:
            cur.execute("DROP INDEX idx_documents_coll_wing_room_hall")
        assert not exists("w")
    finally:
        backend.close()
