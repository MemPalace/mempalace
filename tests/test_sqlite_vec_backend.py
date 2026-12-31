"""Dedicated regression tests for the sqlite_vec backend.

Every test here maps to a real bug found in review: the upsert-existing-id
crash, filtered queries missing matches beyond a bounded ANN window,
delete_collection lifecycle (never-written / recreate-with-new-dimension /
str-path call shape), magic-header detection, and the rowid->doc_id vec table
migration. Parity with test_sqlite_exact_backend.py.
"""

import os
import sqlite3
import struct

import pytest

from mempalace.backends import (
    BackendClosedError,
    DimensionMismatchError,
    PalaceRef,
    available_backends,
)
from mempalace.backends.sqlite_vec import SQLiteVecBackend

pytest.importorskip(
    "sqlite_vec",
    reason="sqlite_vec backend tests require the optional sqlite-vec dependency",
)
pytestmark = pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "enable_load_extension"),
    reason="interpreter's sqlite3 cannot load extensions (macOS python.org builds)",
)

DIM = 8


def _collection(tmp_path, name="mempalace_drawers", create=True):
    backend = SQLiteVecBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    return backend, backend.get_collection(palace=palace, collection_name=name, create=create)


def _vec(value):
    return [value] * DIM


def test_registry_exposes_sqlite_vec():
    assert "sqlite_vec" in available_backends()


def test_upsert_existing_id_updates_and_stays_queryable(tmp_path):
    """Re-upserting an existing id must not hit a vec0 UNIQUE constraint and
    must update the stored document in place (miner write path)."""
    backend, col = _collection(tmp_path)
    col.add(documents=["prvi"], ids=["d1"], embeddings=[_vec(0.1)])
    col.upsert(documents=["prvi-azuriran"], ids=["d1"], embeddings=[_vec(0.2)])
    col.upsert(documents=["drugi"], ids=["d2"], embeddings=[_vec(0.3)])

    got = col.get(ids=["d1"])
    assert got["documents"] == ["prvi-azuriran"]

    result = col.query(query_embeddings=[_vec(0.2)], n_results=2)
    assert result["ids"][0][0] == "d1"

    # a second upsert cycle over the same id must stay stable
    col.upsert(documents=["prvi-azuriran-2"], ids=["d1"], embeddings=[_vec(0.25)])
    assert col.get(ids=["d1"])["documents"] == ["prvi-azuriran-2"]


def _seed_groups(col):
    ids, docs, metas, embs = [], [], [], []
    for i in range(30):
        ids.append(f"a{i}")
        docs.append(f"grupa a {i}")
        metas.append({"group": "a", "n": i})
        embs.append(_vec(0.01 + i * 0.001))
    for i in range(10):
        ids.append(f"b{i}")
        docs.append(f"grupa b {i}")
        metas.append({"group": "b", "n": 100 + i})
        embs.append(_vec(0.9 + i * 0.001))
    col.add(documents=docs, ids=ids, metadatas=metas, embeddings=embs)
    return _vec(0.95)


def test_filtered_query_finds_matches_beyond_any_window(tmp_path):
    """30 nearer non-matching rows must not hide 10 farther matching rows —
    ranking covers the whole collection, not a bounded ANN window."""
    backend, col = _collection(tmp_path)
    query = _seed_groups(col)

    result = col.query(query_embeddings=[query], n_results=5, where={"group": "b"})
    found = result["ids"][0]
    assert len(found) == 5
    assert all(doc_id.startswith("b") for doc_id in found)

    no_match = col.query(query_embeddings=[query], n_results=3, where={"group": "missing"})
    assert no_match["ids"][0] == []


def test_filtered_query_scalar_operators_pushdown(tmp_path):
    backend, col = _collection(tmp_path)
    query = _seed_groups(col)

    result = col.query(query_embeddings=[query], n_results=3, where={"n": {"$gte": 102}})
    assert {100 + int(doc_id[1:]) for doc_id in result["ids"][0]} >= {102}

    result = col.query(
        query_embeddings=[query],
        n_results=4,
        where={"group": {"$in": ["b"]}, "n": {"$lt": 103}},
    )
    assert set(result["ids"][0]) == {"b0", "b1", "b2"}


def test_filtered_query_or_falls_back_to_python(tmp_path):
    backend, col = _collection(tmp_path)
    query = _seed_groups(col)

    result = col.query(
        query_embeddings=[query], n_results=4, where={"$or": [{"n": 100}, {"n": 108}]}
    )
    assert set(result["ids"][0]) == {"b0", "b8"}


def test_filtered_query_where_document(tmp_path):
    backend, col = _collection(tmp_path)
    query = _seed_groups(col)

    result = col.query(
        query_embeddings=[query],
        n_results=3,
        where={"group": "b"},
        where_document={"$contains": "b 1"},
    )
    assert set(result["ids"][0]) == {"b1"}


def test_unfiltered_query_ranks_by_direction(tmp_path):
    backend, col = _collection(tmp_path)
    e1 = [1.0, 0, 0, 0, 0, 0, 0, 0]
    e2 = [0, 1.0, 0, 0, 0, 0, 0, 0]
    col.add(
        documents=[f"a{i}" for i in range(5)] + [f"b{i}" for i in range(5)],
        ids=[f"a{i}" for i in range(5)] + [f"b{i}" for i in range(5)],
        embeddings=[e1] * 5 + [e2] * 5,
    )
    result = col.query(query_embeddings=[[0.2, 0.98, 0, 0, 0, 0, 0, 0]], n_results=3)
    assert all(doc_id.startswith("b") for doc_id in result["ids"][0])


def test_delete_collection_never_written(tmp_path):
    """Deleting a created-but-never-written collection has no vec0 table yet
    and must not raise 'no such table'."""
    backend, _ = _collection(tmp_path, name="empty_collection")
    backend.delete_collection(str(tmp_path), "empty_collection")
    assert "empty_collection" not in backend.list_collection_names(str(tmp_path))


def test_delete_collection_allows_recreate_with_new_dimension(tmp_path):
    """Dropping must remove the vec0 table and its meta rows, so recreating
    the same collection with a different dimension works."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    backend.delete_collection(str(tmp_path), "mempalace_drawers")

    _, fresh = _collection(tmp_path)
    fresh.add(documents=["y"], ids=["y1"], embeddings=[[0.5] * 16])
    result = fresh.query(query_embeddings=[[0.5] * 16], n_results=1)
    assert result["ids"][0] == ["y1"]

    with open(tmp_path / "sqlite_vec.sqlite3", "rb") as db:
        header = db.read(16)
    assert header == b"SQLite format 3\x00"


def test_delete_collection_accepts_palace_ref_and_path(tmp_path):
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    backend.delete_collection(
        PalaceRef(id=str(tmp_path), local_path=str(tmp_path)), "mempalace_drawers"
    )
    _, col2 = _collection(tmp_path)
    col2.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    backend.delete_collection(str(tmp_path), "mempalace_drawers")
    assert "mempalace_drawers" not in backend.list_collection_names(str(tmp_path))


def test_delete_on_never_written_collection(tmp_path):
    """delete() on a created-but-never-written collection has no vec0 table
    and must not raise 'no such table' (cross-palace isolation regression)."""
    backend, col = _collection(tmp_path, name="empty_collection")
    col.delete(ids=["ghost"])
    col.delete(where={"wing": "empty"})
    assert col.count() == 0
    assert col.query(query_embeddings=[_vec(0.1)], n_results=3)["ids"][0] == []


def test_delete_keeps_vec_table_consistent(tmp_path):
    backend, col = _collection(tmp_path)
    col.add(documents=["y"], ids=["y1"], embeddings=[[0.9] * 16])
    col.add(documents=["z"], ids=["z1"], embeddings=[[0.1] * 16])
    col.delete(ids=["y1"])
    result = col.query(query_embeddings=[[0.9] * 16], n_results=5)
    assert result["ids"][0] == ["z1"]


def test_legacy_rowid_vec_table_rebuilds_on_write(tmp_path):
    """A pre-merge rowid-keyed vec0 table is rebuilt as doc_id-keyed on the
    next write, preserving already-stored vectors."""
    import sqlite_vec

    backend, col = _collection(tmp_path)
    col.add(documents=["staro"], ids=["l1"], embeddings=[_vec(0.1)])

    old_blob = struct.pack("8f", *(_vec(0.1)))
    conn = sqlite3.connect(tmp_path / "sqlite_vec.sqlite3")
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)
    conn.execute("DROP TABLE doc_vec_mempalace_drawers")
    conn.execute(
        "CREATE VIRTUAL TABLE doc_vec_mempalace_drawers USING vec0("
        "  embedding float[8] distance_metric=cosine)"
    )
    rowid = conn.execute("SELECT rowid FROM documents WHERE id = 'l1'").fetchone()[0]
    conn.execute(
        "INSERT INTO doc_vec_mempalace_drawers (rowid, embedding) VALUES (?, ?)",
        (rowid, old_blob),
    )
    conn.commit()
    conn.close()

    col.upsert(documents=["novo"], ids=["l2"], embeddings=[_vec(0.8)])
    assert "l1" in col.query(query_embeddings=[_vec(0.1)], n_results=5)["ids"][0]
    assert col.query(query_embeddings=[_vec(0.8)], n_results=1)["ids"][0] == ["l2"]


def test_detect_requires_sqlite_magic_header(tmp_path):
    assert SQLiteVecBackend.detect(str(tmp_path)) is False

    (tmp_path / "sqlite_vec.sqlite3").write_bytes(b"\x00" * 16)
    assert SQLiteVecBackend.detect(str(tmp_path)) is False

    with open(tmp_path / "sqlite_vec.sqlite3", "wb") as db:
        db.write(b"SQLite format 3\x00" + b"\x00" * 16)
    assert SQLiteVecBackend.detect(str(tmp_path)) is True


def test_query_dimension_mismatch_raises(tmp_path):
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    with pytest.raises(DimensionMismatchError):
        col.query(query_embeddings=[[0.1] * 4], n_results=1)


def test_numeric_filter_coercion_matches_python_fallback(tmp_path):
    """$gt/$lt pushdown must coerce like the Python fallback does: a string
    '95' is numerically below 100, never 'greater than every number' as raw
    SQLite cross-type ordering would have it."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["s1", "s2"],
        ids=["s1", "s2"],
        metadatas=[{"n": "105"}, {"n": "95"}],
        embeddings=[_vec(0.1), _vec(0.2)],
    )
    result = col.query(query_embeddings=[_vec(0.1)], n_results=5, where={"n": {"$gt": 100}})
    assert set(result["ids"][0]) == {"s1"}

    result = col.query(query_embeddings=[_vec(0.1)], n_results=5, where={"n": {"$lt": 100}})
    assert set(result["ids"][0]) == {"s2"}


# ── Review-round tests (independent model review, 2026-12-07) ─────────────
# Each test pins one finding that the pre-existing suite could not see:
# the Python-filter branch ranked by insertion rowid (blocker a returned),
# case-folded vec0 table collisions, the dead FTS-cleanup guard in
# delete_collection, the full-collection scan of get(ids=...), n_results=0,
# read-only opens that mutated, and inverted lexical score signs.


def _unit_angle(angle: float) -> list[float]:
    import math

    v = [0.0] * DIM
    v[0], v[1] = math.cos(angle), math.sin(angle)
    return v


def test_filtered_python_branch_returns_nearest_not_rowid(tmp_path):
    """$or forces the Python-filter branch. Insertion order is FARTHEST-first;
    a rowid-ordered truncation would return m0,m1,m2 - the query must return
    the NEAREST matches (m5,m4,m3), proving distances rank the whole set."""
    backend, col = _collection(tmp_path)
    ids, docs, metas, embs = [], [], [], []
    for k in range(6):
        ids.append(f"m{k}")
        docs.append(f"needle {k}")
        metas.append({"kind": "m"})
        embs.append(_unit_angle((6 - k) * 0.15))  # m5 closest to [1,0,...]
    for k in range(6):
        ids.append(f"x{k}")
        docs.append(f"noise {k}")
        metas.append({"kind": "x"})
        embs.append(_unit_angle(0.02))  # closer than any m, but filtered out
    col.add(documents=docs, ids=ids, metadatas=metas, embeddings=embs)

    result = col.query(
        query_embeddings=[[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]],
        n_results=3,
        where={"$or": [{"kind": "m"}, {"kind": "never"}]},
    )
    assert result["ids"][0] == ["m5", "m4", "m3"]
    dists = result["distances"][0]
    assert dists == sorted(dists)


def test_collection_names_cannot_collide_by_case(tmp_path):
    """SQLite folds doc_vec_Foo and doc_vec_foo into one table; the names are
    BINARY-unique rows. Creation must reject the collision, not share a table."""
    backend, foo = _collection(tmp_path, name="Foo")
    foo.add(documents=["f"], ids=["f1"], embeddings=[_vec(0.5)])
    with pytest.raises(ValueError):
        backend.get_collection(
            palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
            collection_name="foo",
            create=True,
        )
    # the original collection must stay intact and queryable
    assert foo.query(query_embeddings=[_vec(0.5)], n_results=1)["ids"][0] == ["f1"]


def test_delete_collection_clears_fts_rows(tmp_path):
    """The meta lookup compared sqlite3.Row to a tuple: always False, so
    docs_fts rows were never deleted and grew unbounded across cycles."""
    backend, col = _collection(tmp_path)
    col.add(documents=["alpha needle text"], ids=["t1"], embeddings=[_vec(0.5)])
    backend.delete_collection(str(tmp_path), "mempalace_drawers")

    conn = sqlite3.connect(tmp_path / "sqlite_vec.sqlite3")
    try:
        left = conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0]
    finally:
        conn.close()
    assert left == 0


def test_get_by_ids_uses_targeted_lookup(tmp_path):
    """get(ids=[one]) must not read every row and every embedding blob of a
    200-row collection: assert the executed SQL, via a recording handle."""

    class _RecordingCursor:
        def __init__(self, real, sqls):
            self._real = real
            self._sqls = sqls

        def execute(self, sql, *args, **kwargs):
            self._sqls.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

    class _RecordingConn:
        def __init__(self, real):
            self._real = real
            self.sqls: list[str] = []

        def cursor(self):
            return _RecordingCursor(self._real.cursor(), self.sqls)

        def execute(self, sql, *args, **kwargs):
            self.sqls.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    backend, col = _collection(tmp_path)
    col.add(
        documents=[f"d{i}" for i in range(200)],
        ids=[f"i{i}" for i in range(200)],
        embeddings=[_vec(0.1 + (i % 9) * 0.01) for i in range(200)],
    )
    handle = col._handle
    real = handle.conn
    rec = _RecordingConn(real)
    handle.conn = rec
    try:
        got = col.get(ids=["i7"])
    finally:
        handle.conn = real
    assert got["ids"] == ["i7"]
    doc_reads = [s for s in rec.sqls if "FROM documents" in s]
    # exactly ONE targeted statement: no full-collection scan, no per-row pass
    assert len(doc_reads) == 1
    assert " IN (" in doc_reads[0]


def test_query_zero_results_returns_empty(tmp_path):
    """n_results=0 used to return one hit: max(n*3, 10) fetched ten, then the
    len>=0 break kept the first append."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    result = col.query(query_embeddings=[_vec(0.5)], n_results=0)
    assert result["ids"][0] == []
    assert result["distances"][0] == []


def test_read_only_open_does_not_mutate(tmp_path):
    """A read-only inspection must not create WAL sidecars nor write schema:
    the old path ignored options and ran _init_schema (meta write + WAL)."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    backend.close()  # clean shutdown checkpoints and removes the WAL

    db = tmp_path / "sqlite_vec.sqlite3"
    before = db.stat().st_mtime_ns
    ro_backend = SQLiteVecBackend()
    ro = ro_backend.get_collection(str(tmp_path), "mempalace_drawers", options={"read_only": True})
    assert ro.get()["ids"] == ["x1"]
    # inspections on the same backend must also stay write-free
    assert ro_backend.list_collection_names(str(tmp_path)) == ["mempalace_drawers"]
    assert not (tmp_path / "sqlite_vec.sqlite3-wal").exists()
    assert db.stat().st_mtime_ns == before
    with pytest.raises(sqlite3.OperationalError):
        ro.add(documents=["nope"], ids=["n1"], embeddings=[_vec(0.3)])
    ro_backend.close()


def test_read_only_handle_retires_when_writer_touches(tmp_path):
    """immutable=1 bypasses SQLite change detection: a cached read-only
    handle must not serve a stale snapshot once a writer commits - the
    sibling retires such handles, this test pins the same contract."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    backend.close()  # checkpoint: the writer leaves no sidecar behind

    ro_backend = SQLiteVecBackend()
    ro = ro_backend.get_collection(str(tmp_path), "mempalace_drawers", options={"read_only": True})
    assert ro.get()["ids"] == ["x1"]

    writer = SQLiteVecBackend()
    wcol = writer.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
    )
    wcol.add(documents=["y"], ids=["y2"], embeddings=[_vec(0.6)])
    writer.close()  # final close checkpoints the WAL into the main db

    # retirement happens on the next backend-level open (the status/wakeup
    # pattern); the retired handle is then marked closed, so collections
    # already bound to it fail with BackendClosedError instead of serving a
    # frozen snapshot (see test_retired_read_only_handle_raises_backend_closed)
    ro2 = ro_backend.get_collection(str(tmp_path), "mempalace_drawers", options={"read_only": True})
    try:
        assert "y2" in ro2.get()["ids"]
    finally:
        ro_backend.close()


def test_lexical_fts_scores_are_higher_is_better(tmp_path):
    """FTS5 rank is negative-best; the LexicalHit contract (sibling backend and
    this class's own BM25 fallback) is positive-best. Inverted signs make any
    downstream merge rank upside down."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["zeta zeta zeta alpha", "beta beta gamma delta"],
        ids=["strong", "weak"],
        embeddings=[_vec(0.5), _vec(0.6)],
    )
    hits = col.lexical_search(query="alpha zeta", n_results=5).hits
    assert [h.id for h in hits][0] == "strong"
    assert all(h.score > 0 for h in hits)
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)


# ── Review-round tests, second pass (independent deepseek-v4-pro review,
# forwarded by IRIS 2026-12-07 n3997) ──
# Pins: unvalidated name in backend delete DDL, JSON1 CAST coercion leaking
# non-numeric text through range filters, the retired ro handle that stayed
# "open", the FTS window truncation before metadata filtering, and the
# missing-flag path that dropped a live vec0 table without backfill.


def test_delete_collection_rejects_injection_names(tmp_path):
    """The backend delete concatenated the name straight into DROP DDL; the
    same identifier charset the collection constructor enforces must reject
    hostile names with a clean ValueError and leave the palace untouched."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    with pytest.raises(ValueError):
        backend.delete_collection(str(tmp_path), 'evil"; DROP TABLE collections; --')
    assert backend.list_collection_names(str(tmp_path)) == ["mempalace_drawers"]
    assert col.get()["ids"] == ["x1"]
    # a legitimate delete still works
    backend.delete_collection(str(tmp_path), "mempalace_drawers")
    assert backend.list_collection_names(str(tmp_path)) == []


def test_delete_collection_failure_leaves_no_open_transaction(tmp_path):
    """A mid-delete failure used to leave an open write transaction on the
    shared writer connection: the dropped vec table and deleted documents
    stayed visible to every other collection on that handle until someone
    else committed. The rollback path must restore the pre-delete view."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    # force the FTS cleanup statement to fail: flag says available, table gone
    raw = sqlite3.connect(tmp_path / "sqlite_vec.sqlite3")
    try:
        raw.execute("DROP TABLE docs_fts")
        raw.commit()
    finally:
        raw.close()

    with pytest.raises(sqlite3.OperationalError):
        backend.delete_collection(str(tmp_path), "mempalace_drawers")
    # same (cached, shared) handle must still see the document: the DELETE
    # FROM documents was executed before the failing statement and must have
    # been rolled back, not left pending on the open transaction
    assert col.get()["ids"] == ["x1"]


def test_range_pushdown_matches_python_filter_semantics(tmp_path):
    """CAST('abc' AS REAL)=0.0 let non-numeric strings satisfy numeric range
    filters via JSON1 pushdown while _compare() rejects them outright; probe
    showed query() returning the text row and get() not. Both paths must
    agree, and a non-numeric operand must match nothing, not coerce to 0."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["five", "zero", "text"],
        ids=["d5", "d0", "dabc"],
        metadatas=[{"n": 5}, {"n": 0}, {"n": "abc"}],
        embeddings=[_vec(0.1), _vec(0.2), _vec(0.3)],
    )
    q = col.query(query_embeddings=[_vec(0.15)], n_results=10, where={"n": {"$lt": 1}})
    assert sorted(q["ids"][0]) == ["d0"]
    g = col.get(where={"n": {"$lt": 1}})
    assert sorted(g["ids"]) == ["d0"]  # pushdown and python paths agree
    q2 = col.query(query_embeddings=[_vec(0.15)], n_results=10, where={"n": {"$gt": "abc"}})
    assert q2["ids"][0] == []


def test_retired_read_only_handle_raises_backend_closed(tmp_path):
    """Retirement closed the connection but left handle.closed False, so a
    bound collection passed _ensure_open and died mid-query on a raw
    ProgrammingError. The sibling marks retirement on the handle first.

    With the sqlite_exact-mirrored refresh (read-only collections reopen a
    stale immutable snapshot at cursor entry), the surviving contract is:
    while the palace lifetime is open the collection follows the fresh file
    instead of crashing, and after close_palace - the one act that ends the
    lifetime - the old binding fails cleanly with BackendClosedError."""
    backend, col = _collection(tmp_path)
    col.add(documents=["x"], ids=["x1"], embeddings=[_vec(0.5)])
    backend.close()

    ro_backend = SQLiteVecBackend()
    ro = ro_backend.get_collection(str(tmp_path), "mempalace_drawers", options={"read_only": True})
    assert ro.get()["ids"] == ["x1"]  # warms the immutable cache

    writer = SQLiteVecBackend()
    wcol = writer.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
    )
    wcol.add(documents=["y"], ids=["y2"], embeddings=[_vec(0.6)])
    writer.close()  # checkpoint changes the file signature

    fresh = ro_backend.get_collection(
        str(tmp_path), "mempalace_drawers", options={"read_only": True}
    )
    assert "y2" in fresh.get()["ids"]  # backend-level reopen is fresh
    assert "y2" in ro.get()["ids"]  # the bound collection follows the palace
    ro_backend.close_palace(str(tmp_path))
    with pytest.raises(BackendClosedError):
        ro.get()  # the ended lifetime fails cleanly, not mid-cursor
    ro_backend.close()


def test_lexical_fts_window_with_filter(tmp_path):
    """LIMIT n_results*3 applied BEFORE _matches_where: three high-ranked
    wrong-filter docs pushed the only matching doc out of the window and the
    search returned nothing. With a filter the window is the full match set."""
    backend, col = _collection(tmp_path)
    docs = ["needle " * reps + "filler words here" for reps in (9, 8, 7)]
    docs.append("needle mention")
    col.add(
        documents=docs,
        ids=["z0", "z1", "z2", "m1"],
        metadatas=[{"kind": "z"}, {"kind": "z"}, {"kind": "z"}, {"kind": "m"}],
        embeddings=[_vec(0.1), _vec(0.2), _vec(0.3), _vec(0.4)],
    )
    hits = col.lexical_search(query="needle", n_results=1, where={"kind": "m"}).hits
    assert [h.id for h in hits] == ["m1"]


def test_missing_vec0_meta_flag_adopts_instead_of_wiping(tmp_path):
    """With vec0_table_created missing but the table alive, the old code
    dropped and recreated the table empty: every existing vector vanished
    from ANN while documents stayed and count() looked healthy."""
    backend, col = _collection(tmp_path)
    col.add(documents=["one"], ids=["d1"], embeddings=[_vec(0.4)])
    backend.close()

    raw = sqlite3.connect(tmp_path / "sqlite_vec.sqlite3")
    try:
        raw.execute("DELETE FROM meta WHERE key = 'vec0_table_created:mempalace_drawers'")
        raw.commit()
    finally:
        raw.close()

    backend2 = SQLiteVecBackend()
    col2 = backend2.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
    )
    col2.add(documents=["two"], ids=["d2"], embeddings=[_vec(0.5)])
    got = col2.query(query_embeddings=[_vec(0.45)], n_results=5)["ids"][0]
    backend2.close()
    assert "d1" in got and "d2" in got


def test_adopted_table_dimension_conflict_raises(tmp_path):
    """The adopt path must never silently keep a wrong-dimension table: a
    declared dimension conflict is an error, not a wipe and not garbage."""
    backend, col = _collection(tmp_path)
    col.add(documents=["one"], ids=["d1"], embeddings=[_vec(0.4)])
    backend.close()

    raw = sqlite3.connect(tmp_path / "sqlite_vec.sqlite3")
    try:
        raw.execute("DELETE FROM meta WHERE key = 'vec0_table_created:mempalace_drawers'")
        raw.execute("UPDATE collections SET dimension = 4 WHERE name = 'mempalace_drawers'")
        raw.commit()
    finally:
        raw.close()

    backend2 = SQLiteVecBackend()
    col2 = backend2.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
    )
    with pytest.raises(DimensionMismatchError):
        col2.add(documents=["small"], ids=["d4"], embeddings=[[0.1, 0.2, 0.3, 0.4]])
    backend2.close()


# ── Third review round (domiscd 2026-12-25; IRIS plan n4829) ───────────────
# Each test pins one required finding: hyphenated names (item 5), palace write
# lease (item 6), the fts rowid-alias contract (item 7), None-operand filter
# parity (item 8), close_palace eviction (item 4), the base single-pass
# contract, and the vec0 k=4096 ceiling.


def test_hyphenated_collection_names_survive_every_sql_site(tmp_path):
    """Item 5: '-' is legal in the name charset but the interpolated
    doc_vec_team-notes parsed as an expression, so the FIRST write failed.
    Quoting must hold across DDL, DML, ANN read, lexical read and the drop."""
    backend, col = _collection(tmp_path, name="team-42-notes")
    col.add(documents=["alpha"], ids=["h1"], embeddings=[_vec(0.2)])
    col.upsert(documents=["beta"], ids=["h2"], embeddings=[_vec(0.7)])
    assert col.query(query_embeddings=[_vec(0.7)], n_results=2)["ids"][0][0] == "h2"
    assert col.count() == 2
    assert [hit.id for hit in col.lexical_search(query="beta", n_results=3).hits] == ["h2"]
    backend.delete_collection(str(tmp_path), "team-42-notes")
    assert backend.list_collection_names(str(tmp_path)) == []


def test_null_operand_filters_match_python_filter(tmp_path):
    """Item 8: json_extract cannot separate 'key missing' from 'stored null'
    and every SQL comparison against NULL is NULL, so a None operand in the
    operator dict pushed down to the INVERTED row set. With the guard the
    clause falls back to _matches_where and query() must agree with get()."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["p1", "p2", "p3", "p4"],
        ids=["p1", "p2", "p3", "p4"],
        metadatas=[{"tag": "kept"}, {"tag": None}, {"other": 1}, {}],
        embeddings=[_vec(0.1), _vec(0.2), _vec(0.3), _vec(0.4)],
    )
    expected = {
        # $ne None: only the row whose tag exists AND is not null (p2 stores
        # null - the value equals None, so negation fails; missing keys read
        # as None and fail the same way).
        frozenset(("tag", "$ne", None)): {"p1"},
        frozenset(("tag", "$nin", None, "zz")): {"p1"},
        frozenset(("tag", "$eq", None)): {"p2"},
        frozenset(("tag", "$in", None, "kept")): {"p1", "p2"},
    }
    for where, want in (
        ({"tag": {"$ne": None}}, expected[frozenset(("tag", "$ne", None))]),
        ({"tag": {"$nin": [None, "zz"]}}, expected[frozenset(("tag", "$nin", None, "zz"))]),
        ({"tag": {"$eq": None}}, expected[frozenset(("tag", "$eq", None))]),
        ({"tag": {"$in": [None, "kept"]}}, expected[frozenset(("tag", "$in", None, "kept"))]),
    ):
        got = set(col.get(where=where)["ids"])
        assert got == want, where
        assert (
            set(col.query(query_embeddings=[_vec(0.1)], n_results=10, where=where)["ids"][0])
            == want
        )


def test_palace_write_lease_blocks_backend_writes(tmp_path):
    """Item 6: with another PROCESS holding mine_palace_lock for the palace,
    a backend mutation must be refused like `mempalace mine` refuses it - the
    in-process RLock alone never notices the second writer."""
    import os
    import subprocess
    import sys

    from mempalace.palace import MineAlreadyRunning

    backend, col = _collection(tmp_path)
    col.add(documents=["pre"], ids=["pre"], embeddings=[_vec(0.1)])

    holder_code = (
        "import sys\n"
        "from mempalace.palace import mine_palace_lock\n"
        "with mine_palace_lock(sys.argv[1]):\n"
        "    print('ready', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "ready"
        with pytest.raises(MineAlreadyRunning):
            col.add(documents=["during"], ids=["during"], embeddings=[_vec(0.5)])
        assert col.get(ids=["during"])["ids"] == []
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.wait(timeout=30)
        backend.close()


def test_fts_rowid_alias_survives_compact(tmp_path):
    """Item 7: docs_fts.rowid aliases documents.seq, an explicit INTEGER
    PRIMARY KEY, so VACUUM (which renumbered the old TEXT-composite-PK table
    and silently orphaned every fts row) keeps the mapping and the lexical
    path correct."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=[f"needle word{i}" for i in range(30)],
        ids=[f"c{i}" for i in range(30)],
        embeddings=[_vec(0.1 + (i % 5) * 0.1) for i in range(30)],
    )
    db = str(tmp_path / "sqlite_vec.sqlite3")
    conn = sqlite3.connect(db)
    pairs = conn.execute("SELECT seq, id FROM documents ORDER BY seq").fetchall()
    joined = conn.execute(
        "SELECT COUNT(*) FROM documents d JOIN docs_fts f ON f.rowid = d.seq"
    ).fetchone()[0]
    conn.close()
    assert joined == 30

    col.run_maintenance("compact")

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT seq, id FROM documents ORDER BY seq").fetchall() == pairs
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM documents d JOIN docs_fts f ON f.rowid = d.seq"
        ).fetchone()[0]
        == 30
    )
    assert conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0] == 30
    conn.close()
    hits = col.lexical_search(query="needle word7", n_results=5).hits
    assert hits and hits[0].id == "c7"


def test_legacy_documents_table_upgrades_rowids(tmp_path):
    """A database written before the seq contract: reopening must rebuild
    documents with seq == the old implicit rowid and re-derive every
    docs_fts rowid, so no document or lexical hit is lost in the upgrade."""
    backend, col = _collection(tmp_path)
    col.add(documents=["old apple"], ids=["a1"], metadatas=[{"m": 1}], embeddings=[_vec(0.1)])
    col.add(documents=["old bridge"], ids=["a2"], metadatas=[{"m": 2}], embeddings=[_vec(0.9)])
    db = str(tmp_path / "sqlite_vec.sqlite3")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE documents_old_shape ("
        "collection_id INTEGER NOT NULL, id TEXT NOT NULL, document TEXT NOT NULL,"
        "metadata_json TEXT NOT NULL, embedding BLOB NOT NULL, dim INTEGER NOT NULL,"
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        "PRIMARY KEY (collection_id, id))"
    )
    conn.execute(
        "INSERT INTO documents_old_shape SELECT collection_id, id, document, metadata_json, "
        "embedding, dim, created_at, updated_at FROM documents"
    )
    conn.execute("DROP TABLE documents")
    conn.execute("ALTER TABLE documents_old_shape RENAME TO documents")
    conn.execute("DELETE FROM docs_fts")
    conn.execute(
        "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) "
        "VALUES (9991, 1, 'a1', 'old apple'), (9992, 1, 'a2', 'old bridge')"
    )
    conn.commit()
    conn.close()
    backend.close()

    backend2, col2 = _collection(tmp_path)
    conn = sqlite3.connect(db)
    try:
        assert "seq" in [r[1] for r in conn.execute("PRAGMA table_info(documents)")]
        assert conn.execute("SELECT seq, id FROM documents ORDER BY seq").fetchall() == [
            (1, "a1"),
            (2, "a2"),
        ]
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM documents d JOIN docs_fts f ON f.rowid = d.seq"
            ).fetchone()[0]
            == 2
        )
        assert conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0] == 2
    finally:
        conn.close()
    assert col2.get(ids=["a1"])["documents"] == ["old apple"]
    hits = col2.lexical_search(query="bridge", n_results=2).hits
    assert hits and hits[0].id == "a2"
    col2.upsert(documents=["old bridge two"], ids=["a2"], embeddings=[_vec(0.9)])
    assert col2.count() == 2
    backend2.close()


def test_failed_legacy_rebuild_preserves_old_shape(tmp_path):
    """Third-round review finding: the rename/copy/drop steps autocommitted
    one by one, so a copy that FAILED left an empty new-shape documents table
    beside the untouched legacy rows - every later open saw seq, skipped the
    rebuild, and the collection read as silently empty forever. The rebuild is
    one transaction now: the failure must restore the old shape byte-for-byte,
    and fixing the cause must let the upgrade proceed."""
    backend, col = _collection(tmp_path)
    col.add(documents=["alpha one"], ids=["a1"], metadatas=[{"m": 1}], embeddings=[_vec(0.1)])
    col.add(documents=["alpha two"], ids=["a2"], metadatas=[{"m": 2}], embeddings=[_vec(0.9)])
    db = str(tmp_path / "sqlite_vec.sqlite3")
    backend.close()

    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE pre_seq_documents ("
        "collection_id INTEGER NOT NULL, id TEXT NOT NULL, document TEXT NOT NULL,"
        "metadata_json TEXT NOT NULL, embedding BLOB NOT NULL,"
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        "PRIMARY KEY (collection_id, id))"
    )
    # Old-old shape without the dim column: the copy SELECT is guaranteed to
    # fail AFTER rename and recreate, exactly the window that used to orphan
    # every row.
    conn.execute(
        "INSERT INTO pre_seq_documents (collection_id, id, document, metadata_json, "
        "embedding, created_at, updated_at) SELECT collection_id, id, document, "
        "metadata_json, embedding, created_at, updated_at FROM documents"
    )
    conn.execute("DROP TABLE documents")
    conn.execute("ALTER TABLE pre_seq_documents RENAME TO documents")
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.OperationalError):
        _collection(tmp_path)

    conn = sqlite3.connect(db)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(documents)")]
        assert "seq" not in cols, "failed rebuild must not leave the new-shape table"
        assert conn.execute("SELECT id FROM documents ORDER BY rowid").fetchall() == [
            ("a1",),
            ("a2",),
        ], "failed rebuild must keep every legacy row reachable"
        left = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%pre_seq%'")
        }
        assert left == set(), f"failed rebuild left residue: {left}"
    finally:
        conn.close()

    # Fix the cause and the same palace upgrades cleanly, no silent loss.
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE documents ADD COLUMN dim INTEGER NOT NULL DEFAULT 8")
    conn.commit()
    conn.close()
    backend2, col2 = _collection(tmp_path)
    assert col2.count() == 2
    assert col2.get(ids=["a1"])["documents"] == ["alpha one"]
    backend2.close()


def test_cached_open_fts_repair_is_durable_under_lease(tmp_path):
    """Third-round review finding: the parity repair on the cached-writable-
    handle path left its DELETE+INSERT transaction open after releasing the
    lease - invisible to every other connection until some unrelated cursor
    happened to commit it (and a half-failed repair could then commit the
    emptied index through a plain read). The repair must be finished inside
    the lease."""
    backend, col = _collection(tmp_path)
    col.add(documents=["durable one"], ids=["s1"], metadatas=[{"m": 1}], embeddings=[_vec(0.1)])
    col.add(documents=["durable two"], ids=["s2"], metadatas=[{"m": 2}], embeddings=[_vec(0.9)])
    db = str(tmp_path / "sqlite_vec.sqlite3")
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))

    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM docs_fts WHERE doc_id = 's2'")
    conn.commit()
    conn.close()

    # Writable reopen on the SAME backend takes the cached-handle path and
    # fires the drift probe.
    backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=False)

    check = sqlite3.connect(db)
    try:
        assert check.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0] == 2
        assert (
            check.execute(
                "SELECT COUNT(*) FROM documents d JOIN docs_fts f ON f.rowid = d.seq"
            ).fetchone()[0]
            == 2
        )
    finally:
        check.close()
    hits = col.lexical_search(query="durable", n_results=5).hits
    assert {h.id for h in hits} == {"s1", "s2"}
    backend.close()


def test_close_palace_evicts_writer_and_reader_handles(tmp_path):
    """Item 4: close_palace was not overridden, and the base default is a
    silent no-op, so a per-palace close left both caches (keyed palace_path
    for writers, db_path for readers) holding open connections forever."""
    backend, col = _collection(tmp_path)
    col.add(documents=["cp"], ids=["cp"], embeddings=[_vec(0.3)])
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    ro = backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    assert backend._clients and backend._ro_clients

    backend.close_palace(palace)
    assert backend._palace_identity(str(tmp_path)) not in backend._clients
    assert backend._db_path(backend._palace_identity(str(tmp_path))) not in backend._ro_clients
    with pytest.raises(BackendClosedError):
        col.get(ids=["cp"])
    with pytest.raises(BackendClosedError):
        ro.get(ids=["cp"])

    # A fresh backend reopens the same palace without residue, and closing an
    # unknown palace is a no-op.
    backend.close_palace(str(tmp_path / "never-opened"))
    backend2, col2 = _collection(tmp_path)
    assert col2.get(ids=["cp"])["ids"] == ["cp"]
    backend2.close()


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        os.sep,
        "/",
        os.sep + os.sep,
        os.sep + "." + os.sep,
        os.sep + "sub" + os.sep + "..",
    ],
    ids=["plain", "sep", "slash", "double-sep", "dot-segment", "parent-segment"],
)
def test_close_palace_one_identity_per_palace(tmp_path, suffix):
    """IRIS n4834 finding A + qwen4-max delta round on fc6958e8: every
    spelling of one palace must share ONE cache/lifetime identity, or
    close_palace evicts half and the read binding RESURRECTS the closed
    palace through _refresh_read_handle. Plain normpath was the first fix
    and it broke on exactly the '.' spelling below, so the backend now
    keys by the same canonical identity the palace lease uses."""
    backend = SQLiteVecBackend()
    palace_dir = os.path.normpath(str(tmp_path)) + suffix
    palace = PalaceRef(id=palace_dir, local_path=palace_dir)
    col = backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=True)
    col.add(documents=["ts"], ids=["ts"], embeddings=[_vec(0.3)])
    ro = backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    key = backend._palace_identity(palace_dir)
    assert set(backend._palace_lifetimes) == {key}, (
        f"one palace must hold exactly one lifetime key, got {sorted(backend._palace_lifetimes)}"
    )
    assert key in backend._clients

    backend.close_palace(palace)
    assert not backend._palace_lifetimes
    assert not backend._clients
    assert not backend._ro_clients
    with pytest.raises(BackendClosedError):
        col.get(ids=["ts"])
    with pytest.raises(BackendClosedError):
        ro.get(ids=["ts"])

    # and the palace itself must REOPEN clean on the same backend
    col3 = backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=False)
    assert col3.get(ids=["ts"])["documents"] == ["ts"]
    backend.close()


def test_close_palace_relative_dot_palace(tmp_path, monkeypatch):
    """The '.'-relative spelling is the fixed point where dirname(join('.',
    f)) collapses to '' - the resurrection qwen4-max measured as introduced
    by the first (normpath) pass. Canonical identity absolutizes it, so
    close must evict everything and both bindings must stay dead."""
    monkeypatch.chdir(tmp_path)
    backend = SQLiteVecBackend()
    palace = PalaceRef(id=".", local_path=".")
    col = backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=True)
    col.add(documents=["rel"], ids=["rel"], embeddings=[_vec(0.3)])
    ro = backend.get_collection(
        palace=palace,
        collection_name="mempalace_drawers",
        create=False,
        options={"read_only": True},
    )
    assert set(backend._palace_lifetimes) == {backend._palace_identity(str(tmp_path))}
    assert os.path.isabs(next(iter(backend._palace_lifetimes)))

    backend.close_palace(palace)
    assert not backend._palace_lifetimes
    assert not backend._clients
    assert not backend._ro_clients
    with pytest.raises(BackendClosedError):
        col.get(ids=["rel"])
    with pytest.raises(BackendClosedError):
        ro.get(ids=["rel"])
    backend.close()


def test_get_all_metadata_and_rows_are_single_pass(tmp_path):
    """base.py contract: get() answers a filtered limit/offset by slicing a
    FULLY MATERIALIZED row list, so the default page loop is O(n^2) here and
    the docstring says such backends MUST override. Pin correctness AND that
    the documents table is walked exactly once per call."""

    class _RecordingCursor:
        def __init__(self, real, sqls):
            self._real = real
            self._sqls = sqls

        def execute(self, sql, *args, **kwargs):
            self._sqls.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

    class _RecordingConn:
        def __init__(self, real):
            self._real = real
            self.sqls: list[str] = []

        def cursor(self):
            return _RecordingCursor(self._real.cursor(), self.sqls)

        def execute(self, sql, *args, **kwargs):
            self.sqls.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    backend, col = _collection(tmp_path)
    # 1200 matching rows, deliberately over the base default page_size=1000:
    # the inherited page loop would then take at least two FULL scans, so a
    # one-scan assertion actually distinguishes the override from the default
    # (20 rows could never fail against the un-overridden base).
    col.add(
        documents=[f"doc {i}" for i in range(1200)],
        ids=[f"g{i}" for i in range(1200)],
        metadatas=[{"n": 1} for _ in range(1200)],
        embeddings=[_vec(0.1) for _ in range(1200)],
    )
    want_ids = [f"g{i}" for i in range(1200)]

    handle = col._handle
    real = handle.conn
    rec = _RecordingConn(real)
    handle.conn = rec
    try:
        metas = col.get_all_metadata(where={"n": 1})
        doc_reads = [s for s in rec.sqls if "FROM documents" in s]
        assert len(doc_reads) == 1
        mark = len(rec.sqls)
        rows = col.get_all_rows(where={"n": 1}, include=["metadatas", "documents"])
        doc_reads2 = [s for s in rec.sqls[mark:] if "FROM documents" in s]
        assert len(doc_reads2) == 1
    finally:
        handle.conn = real

    assert metas == [{"n": 1} for _ in want_ids]
    assert rows["ids"] == want_ids
    assert rows["documents"] == [f"doc {i}" for i in range(1200)]
    assert col.get_all_metadata() == [{"n": 1} for _ in range(1200)]


def test_deep_query_above_vec_k_cap_falls_back(tmp_path):
    """vec0 refuses k above 4096 outright (measured on sqlite-vec 0.1.9), and
    the unfiltered path asks for max(n*3, 10): n_results=2000 used to raise
    OperationalError from the library. It must instead take the exact-scan
    path and still return the full distance-ordered ranking."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=[f"q{i}" for i in range(50)],
        ids=[f"q{i}" for i in range(50)],
        embeddings=[_unit_angle(i * 0.03) for i in range(50)],
    )
    res = col.query(query_embeddings=[_unit_angle(0.0)], n_results=2000)
    ids = res["ids"][0]
    assert len(ids) == 50
    assert ids[0] == "q0"
    dists = res["distances"][0]
    assert dists == sorted(dists)


def test_fts_write_shares_the_document_transaction(tmp_path):
    """IRIS n4829 condition: the fts row must not be writeable on its own.
    When the fts replace explodes mid-write, the documents row added in the
    same call must roll back with it - no searchable phantom, no unsearchable
    row."""
    backend, col = _collection(tmp_path)
    col.add(documents=["first"], ids=["r1"], embeddings=[_vec(0.1)])
    real_replace = col._replace_fts
    calls: list[str] = []

    def boom(cur, collection_id, doc_id, document):
        calls.append(doc_id)
        if doc_id == "r2":
            raise RuntimeError("fts write exploded")
        return real_replace(cur, collection_id, doc_id, document)

    col._replace_fts = boom
    try:
        with pytest.raises(RuntimeError):
            col.add(documents=["second"], ids=["r2"], embeddings=[_vec(0.2)])
    finally:
        col._replace_fts = real_replace
    assert col.get(ids=["r2"])["ids"] == []
    assert col.count() == 1
    backend.close()


def test_fts_probe_catches_permuted_doc_ids(tmp_path):
    """IRIS n4838 B3: the two existence probes fix the rowid ALIAS, but an
    out-of-band swap of docs_fts.doc_id keeps every rowid paired while pointing
    each fts row at the WRONG document - a later rowid-targeted delete would
    remove the wrong text. The probe now also compares the stored id mapping,
    and a writable open repairs it. The blind spot is proven in-test: the OLD
    two probes alone report the permuted table clean."""
    backend, col = _collection(tmp_path)
    col.add(documents=["alpha river"], ids=["d1"], metadatas=[{"m": 1}], embeddings=[_vec(0.1)])
    col.add(documents=["beta forest"], ids=["d2"], metadatas=[{"m": 2}], embeddings=[_vec(0.9)])
    db = str(tmp_path / "sqlite_vec.sqlite3")
    backend.close()

    conn = sqlite3.connect(db)
    conn.execute("UPDATE docs_fts SET doc_id = CASE rowid WHEN 1 THEN 'd2' ELSE 'd1' END")
    conn.commit()
    old_probes = (
        "SELECT 1 FROM documents d LEFT JOIN docs_fts f ON f.rowid = d.seq "
        "WHERE f.rowid IS NULL LIMIT 1",
        "SELECT 1 FROM docs_fts f LEFT JOIN documents d ON d.seq = f.rowid "
        "WHERE d.seq IS NULL LIMIT 1",
    )
    assert all(conn.execute(sql).fetchone() is None for sql in old_probes), (
        "premise broken: the existence probes now see the permutation"
    )
    assert conn.execute(SQLiteVecBackend._FTS_PROBE_SQL[1]).fetchone() is not None, (
        "id-mapping clause failed to catch permuted doc_ids"
    )
    conn.close()

    backend2, col2 = _collection(tmp_path, create=False)
    conn = sqlite3.connect(db)
    try:
        assert (
            conn.execute(
                "SELECT 1 FROM docs_fts f JOIN documents d ON d.seq = f.rowid "
                "WHERE f.doc_id != d.id OR CAST(f.collection_id AS INTEGER) != d.collection_id"
            ).fetchone()
            is None
        ), "reopen did not repair the permuted mapping"
    finally:
        conn.close()
    assert col2.get(ids=["d1"])["documents"] == ["alpha river"]
    backend2.close()


def test_stray_pre_seq_table_does_not_brick_legacy_upgrade(tmp_path):
    """IRIS n4838 B4: a stray documents_pre_seq (from a crashed hand-made
    upgrade) made the legacy ALTER TABLE ... RENAME TO documents_pre_seq fail,
    and with it EVERY later open of the palace - the whole collection was
    unreachable through an error, with its rows fine underneath. The upgrade
    now renames the stray aside under an orphan name (bytes preserved per the
    deletion law) and proceeds."""
    backend, col = _collection(tmp_path)
    col.add(documents=["alpha one"], ids=["a1"], metadatas=[{"m": 1}], embeddings=[_vec(0.1)])
    db = str(tmp_path / "sqlite_vec.sqlite3")
    backend.close()

    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE legacy_documents ("
        "collection_id INTEGER NOT NULL, id TEXT NOT NULL, document TEXT NOT NULL,"
        "metadata_json TEXT NOT NULL, embedding BLOB NOT NULL, dim INTEGER NOT NULL,"
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        "PRIMARY KEY (collection_id, id))"
    )
    conn.execute(
        "INSERT INTO legacy_documents (collection_id, id, document, metadata_json, "
        "embedding, dim, created_at, updated_at) SELECT collection_id, id, document, "
        "metadata_json, embedding, dim, created_at, updated_at FROM documents"
    )
    conn.execute("DROP TABLE documents")
    conn.execute("ALTER TABLE legacy_documents RENAME TO documents")
    conn.execute("CREATE TABLE documents_pre_seq (collection_id INTEGER, id TEXT, document TEXT)")
    conn.execute("INSERT INTO documents_pre_seq VALUES (9, 'stray', 'kept-bytes')")
    conn.commit()
    conn.close()

    backend2, col2 = _collection(tmp_path, create=False)
    assert col2.count() == 1
    assert col2.get(ids=["a1"])["documents"] == ["alpha one"]

    conn = sqlite3.connect(db)
    try:
        orphans = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'documents_pre_seq_orphan_%'"
            )
        ]
        assert len(orphans) == 1, f"stray table not renamed aside: {orphans}"
        assert conn.execute(f'SELECT id, document FROM "{orphans[0]}"').fetchall() == [
            ("stray", "kept-bytes")
        ], "stray bytes were not preserved"
        assert (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'documents_pre_seq'").fetchone()
            is None
        )
    finally:
        conn.close()
    backend2.close()


# ── Round 5: independent review (Claude, 2026-12-26) ─────────────────────
# Each test pins one finding. The first was a blocker: a top-level operator in
# where validated clean, matched every row, and delete(where={"$contains":
# ...}) emptied the collection.


def test_top_level_operator_rejected_and_delete_respects_both_ids_and_where(tmp_path):
    from mempalace.backends.base import UnsupportedFilterError

    backend, col = _collection(tmp_path)
    col.add(
        documents=["alpha secret", "beta", "gamma"],
        ids=["a", "b", "c"],
        metadatas=[{"w": "keep"}, {"w": "x"}, {"w": "y"}],
        embeddings=[_vec(0.1), _vec(0.2), _vec(0.3)],
    )
    for bad in ({"$contains": "secret"}, {"$eq": "x"}, {"$ne": "x"}, {"$gt": 1}):
        with pytest.raises(UnsupportedFilterError):
            col.delete(where=bad)
        with pytest.raises(UnsupportedFilterError):
            col.get(where=bad)
        with pytest.raises(UnsupportedFilterError):
            col.query(query_embeddings=[_vec(0.1)], n_results=2, where=bad)
    assert col.count() == 3

    # ids AND where: the filter excludes 'a', so nothing is deleted
    col.delete(ids=["a"], where={"w": "nomatch"})
    assert col.count() == 3
    col.delete(ids=["a"], where={"w": "keep"})
    assert sorted(col.get()["ids"]) == ["b", "c"]


def test_range_filter_agrees_on_date_like_strings(tmp_path):
    """$gt pushdown matched '2026-01-05' (CAST -> 2026.0) while the Python
    evaluator dropped it (float() raises): query() and get() disagreed. Ranges
    are evaluated in Python now, so both must return nothing."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["d1", "d2"],
        ids=["i1", "i2"],
        metadatas=[{"v": "2026-01-05"}, {"v": "1.2.3"}],
        embeddings=[_vec(0.1), _vec(0.2)],
    )
    assert col.get(where={"v": {"$gt": 1}})["ids"] == []
    q = col.query(query_embeddings=[_vec(0.1)], n_results=5, where={"v": {"$gt": 1}})
    assert q["ids"][0] == []


def _sql_insert_legacy_zero(tmp_path, collection_name="mempalace_drawers"):
    """Write a zero-vector row the way an older build could: into documents AND
    into the vec0 table, bypassing the write-time rejection."""
    import sqlite_vec

    db = os.path.join(str(tmp_path), "sqlite_vec.sqlite3")
    blob = struct.pack(f"{DIM}f", *([0.0] * DIM))
    conn = sqlite3.connect(db)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        cid = conn.execute(
            "SELECT id FROM collections WHERE name = ?", (collection_name,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO documents(collection_id, id, document, metadata_json, embedding, dim, "
            "created_at, updated_at) VALUES (?, 'z', 'zero', '{\"w\": \"z\"}', ?, ?, 'x', 'x')",
            (cid, blob, DIM),
        )
        conn.execute(
            f'INSERT INTO "doc_vec_{collection_name}"(doc_id, embedding) VALUES (?, ?)',
            ("z", blob),
        )
        conn.commit()
    finally:
        conn.close()


def test_add_and_upsert_reject_zero_vector(tmp_path):
    """Claude round-6 F1 + follow-up F1: one invalid-direction vector inside
    vec0 corrupts the KNN result for OTHER rows; zero, NaN, inf and a vector
    whose float32 squared norm underflows are all refused at write."""
    backend, col = _collection(tmp_path)
    col.add(documents=["ok"], ids=["ok"], embeddings=[_vec(0.1)])
    nanv = list(_vec(0.3))
    nanv[3] = float("nan")
    infv = list(_vec(0.3))
    infv[3] = float("inf")
    bads = [[0.0] * DIM, nanv, infv, [1e-30] * DIM, [1e19] * DIM]
    for i, bad in enumerate(bads):
        with pytest.raises(ValueError):
            col.add(documents=["bad"], ids=[f"bad{i}"], embeddings=[bad])
        with pytest.raises(ValueError):
            col.upsert(documents=["bad"], ids=[f"bad{i}"], embeddings=[bad])
    with pytest.raises(ValueError):
        col.add(
            documents=["ok2", "z2"],
            ids=["ok2", "z2"],
            embeddings=[_vec(0.2), [0.0] * DIM],
        )
    assert col.count() == 1


def test_query_with_invalid_direction_is_refused(tmp_path):
    """Claude follow-up 3: a zero/NaN/inf query embedding would give NULL for
    every row (no ordering) or a -inf distance; it is refused like a stored
    vector, on the unfiltered and the filtered path."""
    backend, col = _collection(tmp_path)
    col.add(documents=["ok"], ids=["ok"], embeddings=[_vec(0.1)])
    nanq = list(_vec(0.1))
    nanq[0] = float("nan")
    for q in ([0.0] * DIM, nanq, [1e-30] * DIM):
        with pytest.raises(ValueError):
            col.query(query_embeddings=[q], n_results=1)
        with pytest.raises(ValueError):
            col.query(query_embeddings=[q], n_results=1, where={"w": {"$ne": "x"}})


def test_legacy_zero_row_stays_updatable(tmp_path):
    """Claude follow-up F3: BaseCollection.update() re-sends the stored
    embedding when only metadata changes; a legacy zero row (documents-only
    after the purge) must accept that unchanged blob and stay out of vec0,
    while a NEW invalid vector is still refused."""
    backend, col = _collection(tmp_path)
    col.add(documents=["ok"], ids=["ok"], embeddings=[_vec(0.1)])
    _sql_insert_legacy_zero(tmp_path)
    # A fresh handle = a new process opening a legacy palace: its first write
    # purges the zero row from vec0, then update() re-sends the stored zero
    # blob and it must be accepted and kept OUT of vec0.
    b2 = SQLiteVecBackend()
    col2 = b2.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
        create=True,
    )
    col2.update(ids=["z"], metadatas=[{"w": "new"}])
    b2.close()
    assert col.get(ids=["z"])["metadatas"][0]["w"] == "new"
    import sqlite_vec

    conn = sqlite3.connect(os.path.join(str(tmp_path), "sqlite_vec.sqlite3"))
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM doc_vec_mempalace_drawers WHERE doc_id = 'z'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()
    r = col.query(query_embeddings=[_vec(0.1)], n_results=5)
    assert r["ids"][0][0] == "ok"
    # the SAME zero blob is accepted (idempotent update); a DIFFERENT invalid
    # vector for the same id is refused
    bad = list(_vec(0.4))
    bad[0] = float("nan")
    with pytest.raises(ValueError):
        col.upsert(documents=["z"], ids=["z"], embeddings=[bad])


def _sql_connect(tmp_path):
    """A second, independent connection (extension loaded): simulates another
    process/older build touching the same database."""
    import sqlite_vec

    conn = sqlite3.connect(os.path.join(str(tmp_path), "sqlite_vec.sqlite3"))
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def test_foreign_write_invalidates_purge_memory(tmp_path):
    """Claude follow-up 2: an older build writing a zero row through ANOTHER
    connection after our first write bumps PRAGMA data_version, which empties
    the per-handle purge memory; the next write cleans again."""
    backend, col = _collection(tmp_path)
    col.add(documents=["ok"], ids=["ok"], embeddings=[_vec(0.1)])
    _sql_insert_legacy_zero(tmp_path)  # a second connection commits
    col.add(documents=["ok2"], ids=["ok2"], embeddings=[_vec(0.2)])
    conn = _sql_connect(tmp_path)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM doc_vec_mempalace_drawers WHERE doc_id = 'z'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 0


def test_legacy_tiny_vector_ranks_last_not_first(tmp_path):
    """Claude follow-up 3: vec_distance_cosine(tiny, query) is -inf, which
    sorted the row FIRST; the SQL branch now ranks it via NULL (last) at 1.0."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["exact"],
        ids=["exact"],
        metadatas=[{"w": "e"}],
        embeddings=[[1.0] + [0.0] * (DIM - 1)],
    )
    conn = _sql_connect(tmp_path)
    try:
        cid = conn.execute(
            "SELECT id FROM collections WHERE name = 'mempalace_drawers'"
        ).fetchone()[0]
        tiny = struct.pack(f"{DIM}f", *([1e-30] * DIM))
        conn.execute(
            "INSERT INTO documents(collection_id, id, document, metadata_json, embedding, dim, "
            "created_at, updated_at) VALUES (?, 'tiny', 'tiny', '{\"w\": \"t\"}', ?, ?, 'x', 'x')",
            (cid, tiny, DIM),
        )
        conn.commit()
    finally:
        conn.close()
    q = [1.0] + [0.0] * (DIM - 1)
    r = col.query(query_embeddings=[q], n_results=2, where={"w": {"$ne": "nope"}})
    assert r["ids"][0] == ["exact", "tiny"]
    assert r["distances"][0][-1] == 1.0


def test_duplicate_id_batch_does_not_leave_a_stale_vec_row(tmp_path):
    """Claude follow-up nit 4: upsert(ids=['z','z'], [good, unchanged zero])
    on a legacy zero row writes zero into documents; the vec row must be
    DELETEd even for the skip_vec entry (no stale good vector left)."""
    backend, col = _collection(tmp_path)
    col.add(documents=["ok"], ids=["ok"], embeddings=[_vec(0.1)])
    _sql_insert_legacy_zero(tmp_path)
    b2 = SQLiteVecBackend()
    col2 = b2.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
        create=True,
    )
    col2.upsert(
        documents=["a", "b"],
        ids=["z", "z"],
        embeddings=[_vec(0.3), [0.0] * DIM],
    )
    b2.close()
    conn = _sql_connect(tmp_path)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM doc_vec_mempalace_drawers WHERE doc_id = 'z'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 0


def test_legacy_zero_row_ranks_last_on_sql_and_python_paths(tmp_path):
    """A zero row from an older build never crashes a query: on the SQL and
    Python filter paths its NULL distance renders 1.0 (sqlite_exact parity)
    and sorts LAST (not first); the unfiltered KNN path survives its
    presence."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["exact", "other"],
        ids=["exact", "other"],
        metadatas=[{"w": "e"}, {"w": "o"}],
        embeddings=[[1.0] + [0.0] * (DIM - 1), [0.0, 1.0] + [0.0] * (DIM - 2)],
    )
    _sql_insert_legacy_zero(tmp_path)
    q = [1.0] + [0.0] * (DIM - 1)
    r = col.query(query_embeddings=[q], n_results=2, where={"$or": [{"w": "e"}, {"w": "z"}]})
    assert r["ids"][0] == ["exact", "z"]
    assert r["distances"][0][-1] == 1.0
    r2 = col.query(query_embeddings=[q], n_results=1, where={"w": {"$ne": "nope"}})
    assert r2["ids"][0] == ["exact"]
    r3 = col.query(query_embeddings=[q], n_results=3, where={"w": {"$ne": "nope"}})
    assert r3["ids"][0][-1] == "z"
    assert r3["distances"][0][-1] == 1.0
    r4 = col.query(query_embeddings=[q], n_results=5)
    assert "exact" in r4["ids"][0]


def test_purge_removes_legacy_zero_from_vec_table_and_restores_knn(tmp_path):
    """Claude round-6 F1/F2: 1024 real rows, a zero row at the start of the
    second vec0 chunk, then more real rows. vec0's KNN returns wrong
    neighbours while no returned distance is NULL (the k-widening loop could
    not see it). The first ordinary write purges the zero row from vec0 and
    the KNN matches the exact top-10 again; the zero row stays in documents."""
    import numpy as np
    import sqlite_vec

    rng = np.random.default_rng(11)
    vecs = rng.normal(size=(1088, DIM)).astype(np.float32)
    vecs = vecs / np.linalg.norm(vecs, axis=1, keepdims=True)
    backend, col = _collection(tmp_path)
    col.add(
        documents=[f"d{i}" for i in range(1024)],
        ids=[f"r{i}" for i in range(1024)],
        embeddings=[v.tolist() for v in vecs[:1024]],
    )
    _sql_insert_legacy_zero(tmp_path)  # row 1024 = first slot of chunk 2
    db = os.path.join(str(tmp_path), "sqlite_vec.sqlite3")
    conn = sqlite3.connect(db)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        cid = conn.execute(
            "SELECT id FROM collections WHERE name = 'mempalace_drawers'"
        ).fetchone()[0]
        for i in range(1024, 1088):
            blob = vecs[i].tobytes()
            conn.execute(
                "INSERT INTO documents(collection_id, id, document, metadata_json, embedding, "
                "dim, created_at, updated_at) VALUES (?, ?, ?, '{}', ?, ?, 'x', 'x')",
                (cid, f"r{i}", f"d{i}", blob, DIM),
            )
            conn.execute(
                'INSERT INTO "doc_vec_mempalace_drawers"(doc_id, embedding) VALUES (?, ?)',
                (f"r{i}", blob),
            )
        # No persistent meta flag any more (Claude follow-up F2): the purge is
        # remembered per handle, so a fresh backend below simulates a new
        # process opening an old palace.
        conn.commit()
    finally:
        conn.close()

    q = vecs[5].astype(np.float32)
    sims = vecs @ q
    true10 = {f"r{i}" for i in np.argsort(-sims)[:10]}
    r = col.query(query_embeddings=[q.tolist()], n_results=10)
    corrupted = len(set(r["ids"][0]) & true10)
    assert corrupted < 10, f"premise broken: KNN healthy despite the zero row ({corrupted}/10)"
    b2 = SQLiteVecBackend()
    col2 = b2.get_collection(
        palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
        collection_name="mempalace_drawers",
        create=True,
    )
    col2.add(
        documents=["extra"], ids=["extra"], embeddings=[_vec(0.3)]
    )  # first write, fresh handle
    b2.close()
    r2 = col.query(query_embeddings=[q.tolist()], n_results=10)
    assert len(set(r2["ids"][0]) & true10) == 10, f"KNN still corrupted: {r2['ids'][0]}"
    assert col.get(ids=["z"])["ids"] == ["z"]
    assert col.count() == 1024 + 1 + 64 + 1


def test_unfiltered_query_asks_exactly_n_results(tmp_path, monkeypatch):
    """The reply claimed unfiltered queries ask exactly n_results; the code
    asked max(n_results*3, 10) (k=10 for n=1). Asked exactly now, and the
    exact-scan fallback starts above vec0's k=4096 ceiling."""
    from mempalace.backends.sqlite_vec import SQLiteVecCollection

    backend, col = _collection(tmp_path)
    col.add(
        documents=["a", "b", "c"],
        ids=["a", "b", "c"],
        embeddings=[_vec(0.1), _vec(0.2), _vec(0.3)],
    )
    calls = []
    orig = SQLiteVecCollection._knn_candidates

    def spy(self, cur, collection_id, q_blob, k):
        calls.append(k)
        return orig(self, cur, collection_id, q_blob, k)

    monkeypatch.setattr(SQLiteVecCollection, "_knn_candidates", spy)
    col.query(query_embeddings=[_vec(0.1)], n_results=1)
    col.query(query_embeddings=[_vec(0.1)], n_results=10)
    assert calls == [1, 10]
    col.query(query_embeddings=[_vec(0.1)], n_results=4097)
    assert calls == [1, 10], "k above 4096 must take the exact-scan path, not vec0"


def test_get_collection_missing_raises_collection_not_initialized(tmp_path):
    from mempalace.backends.base import CollectionNotInitializedError

    backend = SQLiteVecBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    other = backend.get_collection(palace=palace, collection_name="other", create=True)
    other.add(documents=["x"], ids=["1"], embeddings=[_vec(0.1)])
    with pytest.raises(CollectionNotInitializedError):
        backend.get_collection(palace=palace, collection_name="nope", create=False)
    with pytest.raises(CollectionNotInitializedError):
        backend.get_collection(
            palace=palace, collection_name="nope", create=False, options={"read_only": True}
        )
    backend.close()


def test_unknown_maintenance_kind_raises_contract_error(tmp_path):
    from mempalace.backends.base import UnsupportedMaintenanceKindError

    backend, col = _collection(tmp_path)
    with pytest.raises(UnsupportedMaintenanceKindError):
        col.run_maintenance("bogus")


def test_vec0_shadow_suffix_collection_names_rejected(tmp_path):
    """A collection named 'a_rowids' (or _info/_chunks/_vector_chunksNN) owns
    doc_vec_a_rowids, which is really collection 'a''s vec0 shadow table:
    creating it dropped 'a''s index and the next query segfaulted."""
    backend, col = _collection(tmp_path, name="a")
    col.add(documents=["one", "two"], ids=["1", "2"], embeddings=[_vec(0.1), _vec(0.2)])
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    for bad in ("a_rowids", "a_info", "a_chunks", "a_vector_chunks00"):
        with pytest.raises(ValueError):
            backend.get_collection(palace=palace, collection_name=bad, create=True)
    r = col.query(query_embeddings=[_vec(0.1)], n_results=2)
    assert sorted(r["ids"][0]) == ["1", "2"]


def test_delete_collection_failure_rolls_back_vec_table(tmp_path):
    """DROP TABLE ran before any DML opened the transaction, so it committed
    at once: after a mid-delete failure count() was 3 and query() returned
    nothing. The DROP is inside the transaction now."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["a", "b", "c"],
        ids=["a", "b", "c"],
        embeddings=[_vec(0.1), _vec(0.2), _vec(0.3)],
    )
    db = os.path.join(str(tmp_path), "sqlite_vec.sqlite3")
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TRIGGER block_collections_delete BEFORE DELETE ON collections "
            "BEGIN SELECT RAISE(ABORT, 'simulated mid-delete failure'); END"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(sqlite3.IntegrityError):
        backend.delete_collection(str(tmp_path), "mempalace_drawers")
    assert col.count() == 3
    r = col.query(query_embeddings=[_vec(0.1)], n_results=3)
    assert sorted(r["ids"][0]) == ["a", "b", "c"]


def test_interrupted_write_is_rolled_back_not_committed_later(tmp_path, monkeypatch):
    """_cursor rolled back on Exception only: a KeyboardInterrupt during add
    left the transaction open and the next read's commit() landed it."""
    backend, col = _collection(tmp_path)
    col.add(documents=["seed"], ids=["s"], embeddings=[_vec(0.1)])
    orig = col._replace_fts

    def boom(cur, collection_id, doc_id, document):
        if doc_id == "x2":
            raise KeyboardInterrupt()
        return orig(cur, collection_id, doc_id, document)

    monkeypatch.setattr(col, "_replace_fts", boom)
    with pytest.raises(KeyboardInterrupt):
        col.add(
            documents=["x1", "x2"],
            ids=["x1", "x2"],
            embeddings=[_vec(0.2), _vec(0.3)],
        )
    assert col.count() == 1  # the next read must not commit the interrupted batch
    monkeypatch.undo()
    col.add(documents=["y"], ids=["y"], embeddings=[_vec(0.4)])
    assert sorted(col.get()["ids"]) == ["s", "y"]


def test_cached_open_skips_fts_probe_when_files_unchanged(tmp_path, monkeypatch):
    """The parity probe (two COUNTs + joins) ran on EVERY cached writable
    open. It runs only when the db/-wal files changed since last verified."""
    backend, col = _collection(tmp_path)
    col.add(
        documents=["a", "b"],
        ids=["a", "b"],
        embeddings=[_vec(0.1), _vec(0.2)],
    )
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    probes = []
    orig = SQLiteVecBackend._fts_rowid_drift

    def counting(cls_, conn):
        probes.append(1)
        return orig.__func__(cls_, conn)

    monkeypatch.setattr(SQLiteVecBackend, "_fts_rowid_drift", classmethod(counting))
    backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=False)
    backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=False)
    assert probes == [], "unchanged files must not pay for a full parity probe"
    db = os.path.join(str(tmp_path), "sqlite_vec.sqlite3")
    conn = sqlite3.connect(db)
    try:
        conn.execute("DELETE FROM docs_fts WHERE rowid = (SELECT seq FROM documents WHERE id='a')")
        conn.commit()
    finally:
        conn.close()
    backend.get_collection(palace=palace, collection_name="mempalace_drawers", create=False)
    assert len(probes) == 1
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0] == 2
    finally:
        conn.close()
