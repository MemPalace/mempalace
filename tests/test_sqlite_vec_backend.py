"""Dedicated regression tests for the sqlite_vec backend.

Every test here maps to a real bug found in review: the upsert-existing-id
crash, filtered queries missing matches beyond a bounded ANN window,
delete_collection lifecycle (never-written / recreate-with-new-dimension /
str-path call shape), magic-header detection, and the rowid->doc_id vec table
migration. Parity with test_sqlite_exact_backend.py.
"""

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
    assert "drawers" not in backend.list_collection_names(str(tmp_path))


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
    ProgrammingError. The sibling marks retirement on the handle first."""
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
    with pytest.raises(BackendClosedError):
        ro.get()  # the old binding fails cleanly, not mid-cursor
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
