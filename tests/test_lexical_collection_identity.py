"""Held lexical reads must not cross collection UUIDs after replacement."""

import sqlite3
from types import SimpleNamespace

import pytest
from test_chroma_fast_read_identity import (
    native_handle as _native_handle,
    sql_snapshot as _sql_snapshot,
)

from mempalace.backends import chroma, chroma_sqlite

native_handle = _native_handle
sql_snapshot = _sql_snapshot


@pytest.mark.parametrize("where", [None, {"origin": "replacement"}])
def test_native_replacement_is_not_a_lexical_result(native_handle, where):
    held, replace = native_handle
    original = held._collection_id
    replace()
    assert chroma._clear_chroma_system_cache()
    with pytest.raises(chroma_sqlite.CollectionIdentityChanged):
        got = held.lexical_search(query="REPLACEMENT", where=where)
        print("LEAKED_IDS", [hit.id for hit in got.hits])
    assert held._collection_id == original


@pytest.mark.parametrize("where", [None, {"origin": "original"}])
@pytest.mark.parametrize("reset", [False, True])
def test_native_same_uuid_keeps_results(native_handle, where, reset):
    held, _ = native_handle
    if reset:
        assert chroma._clear_chroma_system_cache()
    assert [h.id for h in held.lexical_search(query="ORIGINAL", where=where).hits] == ["original"]


@pytest.mark.parametrize("where", [None, {"origin": "replacement"}])
def test_native_replacement_without_reset_refuses(native_handle, where):
    held, replace = native_handle
    replace()
    with pytest.raises(chroma_sqlite.CollectionIdentityChanged):
        held.lexical_search(query="REPLACEMENT", where=where)


@pytest.mark.parametrize("query", ["ORIGINAL", "or", "", "no-such-match"])
@pytest.mark.parametrize("where", [None, {"origin": "original"}])
@pytest.mark.parametrize("change", ["missing", "ambiguous", "replaced"])
def test_snapshot_identity_refuses_before_any_candidate_selection(
    sql_snapshot, query, where, change
):
    held, replace, writer, _ = sql_snapshot
    if change == "missing":
        writer.execute("DELETE FROM collections")
        writer.commit()
    elif change == "ambiguous":
        writer.execute("INSERT INTO collections VALUES ('other-uuid','drawers')")
        writer.commit()
    else:
        replace()
    with pytest.raises(chroma_sqlite.CollectionIdentityChanged):
        held.lexical_search(query=query, where=where)


@pytest.mark.parametrize("where", [None, {"origin": "original"}])
@pytest.mark.parametrize("query", ["ORIGINAL", "or", ""])
def test_unknown_held_uuid_refuses(tmp_path, where, query):
    held = chroma.ChromaCollection(SimpleNamespace(name="drawers", id=None), str(tmp_path))
    with pytest.raises(chroma_sqlite.CollectionIdentityChanged):
        held.lexical_search(query=query, where=where)


@pytest.mark.parametrize("where", [None, {"origin": "original"}])
@pytest.mark.parametrize("query", ["ORIGINAL", "or", "", "no-such-match"])
def test_identity_and_fallback_rows_share_snapshot(sql_snapshot, monkeypatch, where, query):
    held, replace, writer, readers = sql_snapshot
    # The fixture deliberately lacks FTS. Force that path even on its one row.
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 0)
    verify = chroma_sqlite._require_collection_identity
    checks = []

    def check_then_commit(conn, name, expected):
        assert conn.in_transaction
        verify(conn, name, expected)
        checks.append(expected)
        replace()

    monkeypatch.setattr(chroma_sqlite, "_require_collection_identity", check_then_commit)
    hits = held.lexical_search(query=query, where=where).hits
    assert [h.id for h in hits] == (["original"] if query == "ORIGINAL" else [])
    assert checks == ["original-uuid"]
    assert writer.execute("SELECT id FROM collections").fetchone()[0] == "replacement-uuid"
    for reader in readers:
        with pytest.raises(sqlite3.ProgrammingError):
            reader.execute("SELECT 1")


def test_deferred_stream_checks_when_entered(sql_snapshot):
    held, replace, _, _ = sql_snapshot
    context = chroma_sqlite._sqlite_lexical_stream(
        held._palace_path,
        "drawers",
        "ORIGINAL",
        where=None,
        limit=500,
        expected_collection_id=held._collection_id,
    )
    replace()
    with pytest.raises(chroma_sqlite.CollectionIdentityChanged):
        with context as rows:
            list(rows())


def test_deferred_rows_keep_checked_snapshot(sql_snapshot):
    held, replace, _, _ = sql_snapshot
    with chroma_sqlite._sqlite_lexical_stream(
        held._palace_path,
        "drawers",
        "ORIGINAL",
        where=None,
        limit=500,
        expected_collection_id=held._collection_id,
    ) as rows:
        replace()
        assert [row[0] for row in rows()] == ["original"]
        assert [row[0] for row in rows()] == ["original"]


@pytest.mark.parametrize("change", ["no_database", "no_identity_table"])
def test_unverifiable_database_refuses(tmp_path, change):
    if change == "no_identity_table":
        with sqlite3.connect(tmp_path / "chroma.sqlite3") as conn:
            conn.execute("CREATE TABLE unrelated(id TEXT)")
    with pytest.raises(chroma_sqlite.CollectionIdentityChanged):
        chroma_sqlite.sqlite_lexical_rows(
            str(tmp_path), "drawers", "", where=None, limit=500, expected_collection_id="held-uuid"
        )


def test_standalone_reader_remains_optional_and_scores_unchanged(sql_snapshot):
    from mempalace.lexical import bm25_scores

    held, _, _, _ = sql_snapshot
    rows = chroma_sqlite.sqlite_lexical_rows(
        held._palace_path, "drawers", "ORIGINAL", where=None, limit=500
    )
    expected = bm25_scores("ORIGINAL", [row[1] for row in rows])
    for where in (None, {"origin": "original"}):
        hits = held.lexical_search(query="ORIGINAL", where=where).hits
        assert [(h.id, h.score) for h in hits] == [("original", float(expected[0]))]
