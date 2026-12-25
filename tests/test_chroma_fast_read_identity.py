"""Held UUID boundaries for optimized metadata and recency reads."""

import sqlite3
from types import SimpleNamespace

import pytest

from mempalace.backends import _inproc_sqlite, chroma, chroma_sqlite
from mempalace.backends.base import PalaceRef


@pytest.fixture
def native_handle(tmp_path):
    backend = chroma.ChromaBackend()
    path = str(tmp_path / "palace")

    def open_collection():
        return backend.get_collection(
            palace=PalaceRef(id=path, local_path=path),
            collection_name="drawers",
            create=True,
            options={"caller_vectors": True},
        )

    held = open_collection()
    held.add(
        ids=["original"],
        documents=["ORIGINAL"],
        embeddings=[[1.0, 0.0]],
        metadatas=[{"origin": "original", "filed_at": "2026-01-01"}],
    )

    def replace():
        backend.delete_collection(path, "drawers")
        fresh = open_collection()
        assert fresh._collection_id != held._collection_id
        fresh.add(
            ids=["replacement"],
            documents=["REPLACEMENT"],
            embeddings=[[0.0, 1.0]],
            metadatas=[{"origin": "replacement", "filed_at": "2026-02-01"}],
        )

    try:
        yield held, replace
    finally:
        _inproc_sqlite.release_all()
        backend.close()


def invoke(held, method):
    if method == "iter_metadata":
        return [m["origin"] for m in held.iter_metadata()]
    if method == "get_all_metadata":
        return [m["origin"] for m in held.get_all_metadata()]
    return held.get_recent(limit=1).ids


@pytest.mark.parametrize("method", ["iter_metadata", "get_all_metadata", "get_recent"])
@pytest.mark.parametrize("replacement", [False, True])
def test_native_fast_reads_pin_original_uuid(native_handle, method, replacement):
    held, replace = native_handle
    original = held._collection_id
    if replacement:
        replace()
    assert chroma._clear_chroma_system_cache()
    for _ in range(2):
        if replacement:
            with pytest.raises(RuntimeError, match="collection identity"):
                invoke(held, method)
        else:
            assert invoke(held, method) == ["original"]
        assert held._collection_id == original


def test_deferred_iterator_checks_identity_when_consumed(native_handle):
    held, replace = native_handle
    rows = held.iter_metadata()
    replace()
    assert chroma._clear_chroma_system_cache()
    with pytest.raises(RuntimeError, match="collection identity"):
        list(rows)


@pytest.mark.parametrize("method", ["iter_metadata", "get_all_metadata", "get_recent"])
def test_unknown_held_identity_refuses_before_optimized_read(tmp_path, method):
    held = chroma.ChromaCollection(SimpleNamespace(name="drawers", id=None), str(tmp_path))
    with pytest.raises(RuntimeError, match="collection identity"):
        invoke(held, method)


@pytest.mark.parametrize("method", ["get_all_metadata", "get_recent"])
@pytest.mark.parametrize("replacement", [False, True])
def test_unavailable_fast_read_uses_guarded_fallback(
    native_handle, monkeypatch, method, replacement
):
    held, replace = native_handle
    if replacement:
        replace()
    assert chroma._clear_chroma_system_cache()
    monkeypatch.setattr(chroma, "sqlite_iter_metadata", lambda *a, **kw: None)
    monkeypatch.setattr(chroma, "_sqlite_recent_records", lambda *a, **kw: None)
    if replacement:
        with pytest.raises(RuntimeError, match="collection identity"):
            invoke(held, method)
    else:
        assert invoke(held, method) == ["original"]


@pytest.fixture
def sql_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "chroma.sqlite3"
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.executescript("""
        CREATE TABLE collections(id TEXT, name TEXT);
        CREATE TABLE segments(id TEXT, collection TEXT, scope TEXT);
        CREATE TABLE embeddings(id INTEGER PRIMARY KEY, segment_id TEXT, embedding_id TEXT);
        CREATE TABLE embedding_metadata(id INTEGER, key TEXT, string_value TEXT,
            int_value INTEGER, float_value REAL, bool_value INTEGER);
        CREATE TABLE max_seq_id(segment_id TEXT, seq_id INTEGER);
        CREATE TABLE embeddings_queue(seq_id INTEGER, topic TEXT);
        INSERT INTO collections VALUES ('original-uuid', 'drawers');
        INSERT INTO segments VALUES ('metadata', 'original-uuid', 'METADATA');
        INSERT INTO max_seq_id VALUES ('metadata', 0);
        INSERT INTO embeddings VALUES (1, 'metadata', 'original');
        INSERT INTO embedding_metadata(id,key,string_value) VALUES
            (1,'origin','original'), (1,'filed_at','2026-01-01'),
            (1,'chroma:document','ORIGINAL');
    """)
    writer.commit()
    readers = []

    def open_reader(p):
        assert p == str(path)
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        readers.append(conn)
        return conn

    monkeypatch.setattr(chroma_sqlite, "open_palace_reader", open_reader)

    def replace():
        writer.executescript("""
            BEGIN;
            UPDATE collections SET id='replacement-uuid';
            UPDATE segments SET collection='replacement-uuid';
            UPDATE embeddings SET embedding_id='replacement';
            UPDATE embedding_metadata SET string_value='replacement' WHERE key='origin';
            UPDATE embedding_metadata SET string_value='REPLACEMENT' WHERE key='chroma:document';
            COMMIT;
        """)

    held = chroma.ChromaCollection(
        SimpleNamespace(name="drawers", id="original-uuid"), str(tmp_path)
    )
    try:
        yield held, replace, writer, readers
    finally:
        writer.close()
        for conn in readers:
            conn.close()


@pytest.mark.parametrize("method", ["iter_metadata", "get_all_metadata", "get_recent"])
def test_identity_and_rows_share_snapshot(sql_snapshot, monkeypatch, method):
    held, replace, writer, readers = sql_snapshot
    original_check = chroma_sqlite._require_collection_identity
    checks = []

    def check_then_replace(conn, name, expected):
        assert conn.in_transaction
        original_check(conn, name, expected)
        checks.append(expected)
        replace()  # A different connection commits after the identity SELECT.

    monkeypatch.setattr(chroma_sqlite, "_require_collection_identity", check_then_replace)
    assert invoke(held, method) == ["original"]
    assert checks == ["original-uuid"]
    assert writer.execute("SELECT id FROM collections").fetchone()[0] == "replacement-uuid"
    for conn in readers:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    with pytest.raises(RuntimeError, match="collection identity"):
        invoke(held, method)


def test_stream_keeps_snapshot_between_yields(sql_snapshot):
    held, replace, writer, _ = sql_snapshot
    writer.executescript("""
        INSERT INTO embeddings VALUES (2, 'metadata', 'second');
        INSERT INTO embedding_metadata(id,key,string_value) VALUES (2,'origin','second');
        INSERT INTO embeddings VALUES (3, 'metadata', 'third');
        INSERT INTO embedding_metadata(id,key,string_value) VALUES (3,'origin','third');
    """)
    rows = held.iter_metadata()
    assert next(rows)["origin"] == "original"
    replace()
    assert [m["origin"] for m in rows] == ["second", "third"]
    with pytest.raises(RuntimeError, match="collection identity"):
        list(held.iter_metadata())


@pytest.mark.parametrize("change", ["missing", "ambiguous"])
@pytest.mark.parametrize("method", ["iter_metadata", "get_all_metadata", "get_recent"])
def test_unresolvable_snapshot_identity_refuses(sql_snapshot, change, method):
    held, _, writer, _ = sql_snapshot
    if change == "missing":
        writer.execute("DELETE FROM collections")
    else:
        writer.execute("INSERT INTO collections VALUES ('another-uuid','drawers')")
    writer.commit()
    with pytest.raises(RuntimeError, match="collection identity"):
        invoke(held, method)
