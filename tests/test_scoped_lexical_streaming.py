"""Exact scoped BM25 ranking with bounded decoding and a stable snapshot."""

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from mempalace.backends import chroma, chroma_sqlite
from mempalace.lexical import bm25_scores


@pytest.fixture
def lexical_palace(tmp_path, monkeypatch):
    db = tmp_path / "chroma.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE collections(id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE segments(id TEXT PRIMARY KEY, collection TEXT, scope TEXT);
            CREATE TABLE embeddings(id INTEGER PRIMARY KEY, embedding_id TEXT, segment_id TEXT);
            CREATE TABLE embedding_metadata(
                id INTEGER, key TEXT, string_value TEXT, int_value INTEGER,
                float_value REAL, bool_value INTEGER
            );
            CREATE VIRTUAL TABLE embedding_fulltext_search USING fts5(string_value, tokenize='trigram');
            INSERT INTO collections VALUES ('c', 'drawers');
            INSERT INTO segments VALUES ('s', 'c', 'METADATA');
            """
        )
        for i in range(601):
            doc = "vector rare of " + "filler " * (i % 5)
            conn.execute("INSERT INTO embeddings VALUES (?, ?, 's')", (i, f"d{i}"))
            conn.execute(
                "INSERT INTO embedding_fulltext_search(rowid,string_value) VALUES (?,?)",
                (i, doc),
            )
            conn.executemany(
                "INSERT INTO embedding_metadata(id,key,string_value) VALUES (?,?,?)",
                [(i, "chroma:document", doc), (i, "wing", "keep" if i % 3 else "drop")],
            )
            conn.execute(
                "INSERT INTO embedding_metadata(id,key,int_value) VALUES (?,'ordinal',?)", (i, i)
            )
    conn.close()
    # Plain readers over our synthetic relational fixture; no native client or
    # lock-holder service. Production connection handling is otherwise unchanged.
    monkeypatch.setattr(chroma_sqlite, "open_palace_reader", lambda path: sqlite3.connect(path))
    collection = chroma.ChromaCollection(SimpleNamespace(name="drawers", id="c"), str(tmp_path))
    return db, collection


def _reference(db, query, where, n):
    rows = chroma_sqlite.sqlite_lexical_rows(
        str(db.parent), "drawers", query, where=where, limit=max(500, n)
    )
    scores = bm25_scores(query, [doc or "" for _, doc, _ in rows])
    hits = [
        (doc_id, doc or "", meta or {}, float(score))
        for (doc_id, doc, meta), score in zip(rows, scores)
        if score > 0
    ]
    return sorted(hits, key=lambda hit: hit[3], reverse=True)[:n]


def _observed(collection, query, where, n):
    return [
        (hit.id, hit.document, hit.metadata, hit.score)
        for hit in collection.lexical_search(query=query, where=where, n_results=n).hits
    ]


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("query", ["vector rare", "of", "missingword", ""])
@pytest.mark.parametrize("n", [0, 1, 7])
def test_streaming_matches_full_corpus_scores_and_stable_ties(
    lexical_palace, monkeypatch, direct, query, n
):
    db, collection = lexical_palace
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 5000 if direct else 0)
    where = {"wing": "keep"}
    expected = _reference(db, query, where, n)
    # Exact floats, order, full documents and typed metadata, not approximate overlap.
    assert _observed(collection, query, where, n) == expected


def test_streaming_bounds_decoded_batches_and_supports_python_filters(lexical_palace, monkeypatch):
    db, collection = lexical_palace
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 0)
    where = {"$or": [{"wing": "keep"}, {"ordinal": {"$gte": 590}}]}
    expected = _reference(db, "vector rare", where, 7)
    decoded = chroma_sqlite._decoded_rows
    sizes = []

    def bounded(conn, row_ids, *args, **kwargs):
        sizes.append(len(row_ids))
        assert len(row_ids) <= 256
        return decoded(conn, row_ids, *args, **kwargs)

    monkeypatch.setattr(chroma_sqlite, "_decoded_rows", bounded)
    assert _observed(collection, "vector rare", where, 7) == expected
    assert max(sizes) == 256
    assert len(sizes) == 6  # two complete passes of 256 + 256 + 89


def test_streaming_fts_failure_keeps_recency_fallback(lexical_palace, monkeypatch):
    db, collection = lexical_palace
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 0)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE embedding_fulltext_search")
    conn.close()
    where = {"wing": "keep"}
    assert _observed(collection, "vector rare", where, 7) == _reference(db, "vector rare", where, 7)


def test_both_scoring_passes_share_one_snapshot(lexical_palace, monkeypatch):
    db, collection = lexical_palace
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 0)
    where = {"wing": "keep"}
    expected = _reference(db, "vector rare", where, 7)
    original = chroma._sqlite_lexical_stream
    passes = []

    @contextmanager
    def concurrent_write(*args, **kwargs):
        with original(*args, **kwargs) as rows:

            def iterate():
                passes.append(len(passes) + 1)
                if len(passes) == 2:
                    # A real peer commit between corpus statistics and scoring.
                    with sqlite3.connect(db) as writer:
                        writer.execute("DELETE FROM embedding_fulltext_search")
                        writer.execute("DELETE FROM embedding_metadata")
                    writer.close()
                yield from rows()

            yield iterate

    monkeypatch.setattr(chroma, "_sqlite_lexical_stream", concurrent_write)
    assert _observed(collection, "vector rare", where, 7) == expected
    assert passes == [1, 2]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embedding_metadata").fetchone()[0] == 0
    conn.close()
