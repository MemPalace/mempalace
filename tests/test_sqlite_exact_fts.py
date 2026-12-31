"""FTS5 ranking and hydration must agree with the unindexed collection filter."""

import json

import pytest

from mempalace.backends import sqlite_exact
from mempalace.backends._filters import matches_where
from mempalace.backends.sqlite_exact import SQLiteExactBackend
from mempalace.lexical import tokenize
from mempalace.stored_text import decode_record


@pytest.fixture
def palace(tmp_path, monkeypatch):
    backend = SQLiteExactBackend()
    try:
        drawer = backend.get_collection(str(tmp_path), "drawers", create=True)
        if not drawer._fts_available(drawer._handle.conn):
            pytest.skip("SQLite was built without FTS5")
        closet = backend.get_collection(str(tmp_path), "closets", create=True)
        # An accidental SQL error may fall back to a different BM25 implementation.
        monkeypatch.setattr(sqlite_exact, "bm25_scores", lambda *_: pytest.fail("lost FTS5"))
        yield drawer, closet
    finally:
        backend.close()


def add(col, key, text, wing, room="r"):
    col.add(
        ids=[key], documents=[text], metadatas=[{"wing": wing, "room": room}], embeddings=[[1, 0]]
    )


def reference(col, query, where, k):
    """Original FTS5 corpus, scan order and scores, with independent text lookup."""
    with col._cursor() as cur:
        cid = col._collection_id(cur)
        records = {
            key: decode_record(doc, json.loads(metadata))
            for key, doc, metadata in cur.execute(
                "SELECT id,document,metadata_json FROM documents WHERE collection_id=?", (cid,)
            )
        }
        return [
            (key, *records[key], -float(score))
            for key, score in cur.execute(
                "SELECT doc_id, bm25(docs_fts) AS rank FROM docs_fts "
                "WHERE docs_fts MATCH ? AND collection_id = ? ORDER BY rank",
                (" OR ".join(tokenize(query)), cid),
            )
            if matches_where(records[key][1], where)
        ][:k]


def checked(col, query, where=None, k=5):
    expected = reference(col, query, where, k)
    result = col.lexical_search(query=query, where=where, n_results=k)
    assert [(h.id, h.document, h.metadata, h.score) for h in result.hits] == expected
    return [h.id for h in result.hits]


def test_interleaved_collections_keep_global_bm25_and_rowid_ties(palace):
    drawers, closets = palace
    # Same logical IDs in both collections, gaps within each rowid span and
    # different frequencies outside the scope. Lexical ID order breaks ties wrong.
    for i in range(40):
        key = f"id-{100 - i}"
        add(drawers, key, "café needle" if i % 4 else "other needle", "x" if i % 3 else "wing_x")
        add(closets, key, "needle needle glossary" if i % 6 else "glossary", "x", "closet")
    drawers.delete(ids=["id-95"])
    closets.delete(ids=["id-97"])
    for col in palace:
        for query in ["needle", "café needle", "needle needle", "absent"]:
            for where in [None, {"wing": {"$in": ["wing_x", "x"]}}, {"room": "r"}]:
                checked(col, query, where, 13)
    assert checked(drawers, "needle", k=3) == ["id-100", "id-99", "id-98"]


def test_fts_only_pushes_safe_conjuncts_and_rechecks_decoded_metadata(palace):
    col, _ = palace
    for i, wing in enumerate(["x", "wing_x", "y", "1", 1, "w\x00x", "w\ud801", "x' OR 1=1 --"]):
        add(col, str(i), f"literal\x00needle {i}", wing, "r" if i % 2 else "other")
    for where in [
        {"wing": "x' OR 1=1 --"},
        {"wing": "w\x00x"},
        {"wing": "w\ud801"},
        {"wing": 1},
        {"wing": {"$eq": "1"}},
        {"wing": {"$in": ["x", "1", "wing_x"]}},
        {"wing": {"$in": []}},
        {"wing": {"$in": [f"X{i}" for i in range(510)] + ["x"]}},
        {"$or": [{"wing": "x"}, {"room": "r"}]},
        {"$and": [{"wing": {"$in": ["x", "wing_x"]}}, {"room": "r"}]},
        {"$and": [{"wing": "x"}], "room": "r"},
        {"$and": [{"wing": "x"}, {"$or": [{"room": "r"}, {"room": "other"}]}]},
        {"wing": "x", "unknown": None},
        {"wing": {"$ne": "x"}},
    ]:
        checked(col, "needle", where)


@pytest.mark.parametrize("legacy", ["unsynced", "collection_index", "locus_index"])
def test_legacy_or_incomplete_schema_keeps_fts_scores(palace, legacy):
    col, _ = palace
    add(col, "b", "first needle", "w")
    add(col, "a", "other needle", "w")
    with col._cursor(write=True) as cur:
        if legacy == "unsynced":
            cur.execute("DELETE FROM meta WHERE key='fts5_rowid_synced'")
            cur.execute("DELETE FROM docs_fts")
            cur.execute(
                "INSERT INTO docs_fts(rowid,collection_id,doc_id,document) "
                "SELECT rowid+100,collection_id,id,document FROM documents"
            )
        elif legacy == "collection_index":
            cur.execute("DROP INDEX idx_documents_collection")
        else:
            cur.execute("DROP INDEX idx_documents_coll_wing_room_hall")
    assert checked(col, "needle", {"wing": "w"}) == ["b", "a"]
    assert checked(col, "needle") == ["b", "a"]


def test_fts_ranking_and_hydration_share_snapshot_on_rowid_reuse(palace, tmp_path, monkeypatch):
    writer, _ = palace
    add(writer, "original", "needle one", "w")
    backend = SQLiteExactBackend()
    try:
        reader = backend.get_collection(str(tmp_path), "drawers", options={"read_only": True})
        read = reader._document_rows
        committed = False

        def replace_before_hydration(cur, cid, keys, **kwargs):
            nonlocal committed
            assert kwargs["by_rowid"]
            if not committed:
                writer.delete(ids=["original"])
                add(writer, "replacement", "different text", "w")
                row = writer._handle.conn.execute("SELECT rowid FROM documents").fetchone()
                assert row[0] == keys[0]
                committed = True
            return read(cur, cid, keys, **kwargs)

        monkeypatch.setattr(reader, "_document_rows", replace_before_hydration)
        hits = reader.lexical_search(query="needle").hits
        assert committed and [(h.id, h.document) for h in hits] == [("original", "needle one")]
        assert not reader.lexical_search(query="needle").hits
        assert checked(reader, "different") == ["replacement"]
        assert not reader._handle.conn.in_transaction
    finally:
        backend.close()


def test_moved_rowids_use_fts_identity_before_scope_and_limit(palace):
    drawers, closets = palace
    add(drawers, "same", "needle drawer", "west")
    add(drawers, "other", "haystack", "east")
    add(closets, "same", "needle closet", "north")
    with drawers._cursor(write=True) as cur:
        # Move the matching drawer outside its former range, give its old
        # address to a non-match, and move a different collection into range.
        cur.execute("UPDATE documents SET rowid = 100 WHERE rowid = 1")
        cur.execute("UPDATE documents SET rowid = 1 WHERE rowid = 2")
        cur.execute("UPDATE documents SET rowid = 2 WHERE rowid = 3")
        # Simulate an older database whose stale sync flag was never cleared.
        cur.execute("UPDATE meta SET value='1' WHERE key='fts5_rowid_synced'")

    for col, wing in [(drawers, "west"), (closets, "north")]:
        assert checked(col, "needle", k=1) == ["same"]
        assert checked(col, "needle", {"wing": wing}, k=1) == ["same"]
        assert not checked(col, "needle", {"wing": "east"}, k=1)
    assert checked(drawers, "haystack", {"wing": "east"}, k=1) == ["other"]


@pytest.mark.parametrize("operation", ["delete", "update", "delete_collection"])
def test_moved_rowids_preserve_other_collection_on_write(palace, operation, tmp_path):
    drawers, closets = palace
    add(drawers, "a", "needle drawer", "west")
    add(closets, "b", "needle closet", "north")
    with drawers._cursor(write=True) as cur:
        cur.execute("UPDATE documents SET rowid = 100 WHERE rowid = 1")
        cur.execute("UPDATE documents SET rowid = 1 WHERE rowid = 2")
        cur.execute("UPDATE documents SET rowid = 2 WHERE rowid = 100")
    if operation == "delete":
        drawers.delete(ids=["a"])
    elif operation == "update":
        drawers.update(ids=["a"], documents=["replacement"])
    else:
        backend = SQLiteExactBackend()
        try:
            backend.delete_collection(str(tmp_path), "drawers")
        finally:
            backend.close()
    assert checked(closets, "needle") == ["b"]
