"""Exact scoped BM25 ranking with bounded decoding and a stable snapshot."""

import random
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from mempalace.backends import chroma, chroma_sqlite
from mempalace.lexical import bm25_scores
from mempalace.stored_text import encode_record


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


_SCOPE_VALUES = {
    "wing": ["alpha", "Alpha", "beta", "\u540d\u524d", "nul\x00wing", "tail\udcff", "", None, 7],
    "room": ["r1", "r2", "r2 ", None],
    "source_file": ["/a/x.md", "/b/x.md", "C:\\b\\x.md", None],
}


@pytest.fixture
def mixed_scope_palace(lexical_palace):
    """Rows whose scope fields are missing, NULL, numeric, escaped or near misses."""
    db, collection = lexical_palace
    rng = random.Random(3187)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM embedding_metadata")
        conn.execute("DELETE FROM embedding_fulltext_search")
        conn.execute("INSERT INTO collections VALUES ('c2', 'other')")
        conn.execute("INSERT INTO segments VALUES ('s2', 'c2', 'METADATA')")
        conn.execute("UPDATE embeddings SET segment_id = 's2' WHERE id % 11 = 0")
        for i in range(601):
            words = rng.choices(
                ["vector", "vectorized", "rare", "of", "filler"], k=rng.randint(1, 6)
            )
            meta = {key: rng.choice(values) for key, values in _SCOPE_VALUES.items()}
            for key in list(meta):
                if rng.random() < 0.1:
                    del meta[key]
            doc, meta = encode_record(" ".join(words), meta)
            conn.execute(
                "INSERT INTO embedding_fulltext_search(rowid,string_value) VALUES (?,?)", (i, doc)
            )
            for key, value in {"chroma:document": doc, **meta}.items():
                column = "int_value" if isinstance(value, int) else "string_value"
                conn.execute(
                    f"INSERT INTO embedding_metadata(id,key,{column}) VALUES (?,?,?)",
                    (i, key, value),
                )
    conn.close()
    return db, collection


def _random_scope(rng):
    clauses = []
    for key in rng.sample(list(_SCOPE_VALUES), rng.randint(1, 3)):
        values = [*_SCOPE_VALUES[key], "absent"]
        value = rng.choice(values)
        shapes = [value, {"$eq": value}, {"$in": rng.sample(values, 2)}, {"$ne": value}]
        clauses.append({key: rng.choice(shapes)})
    if len(clauses) == 1:
        return clauses[0]
    return {rng.choice(["$and", "$and", "$or"]): clauses}


@pytest.mark.parametrize("path", ["direct", "fts", "recency"])
def test_sql_scope_returns_what_the_python_filter_returns(mixed_scope_palace, monkeypatch, path):
    """Same hits, scores, order and metadata as filtering every match in Python."""
    _, collection = mixed_scope_palace
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 5000 if path == "direct" else 0)
    query = "of" if path == "recency" else "vector rare"
    rng = random.Random(12)
    scopes = [_random_scope(rng) for _ in range(150)]
    found = [_observed(collection, query, where, 25) for where in scopes]
    pushed = [bool(chroma_sqlite._scope_sql(where)[0]) for where in scopes]
    assert any(hits for hits, sql in zip(found, pushed) if sql)
    assert not all(pushed)

    monkeypatch.setattr(chroma_sqlite, "_scope_sql", lambda where: ("", []))
    for where, hits in zip(scopes, found):
        assert hits == _observed(collection, query, where, 25), where


@pytest.mark.parametrize("path", ["direct", "fts", "recency"])
def test_scoped_search_reads_only_rows_in_scope(lexical_palace, monkeypatch, path):
    """A wing's lookup must not decode every other wing's matches (#3187)."""
    db, collection = lexical_palace
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 5000 if path == "direct" else 0)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE embedding_metadata SET string_value='tiny' WHERE key='wing' AND id<3")
    conn.close()
    decoded = chroma_sqlite._decoded_rows
    read = []

    def counted(conn, row_ids, *args, **kwargs):
        read.extend(row_ids)
        return decoded(conn, row_ids, *args, **kwargs)

    monkeypatch.setattr(chroma_sqlite, "_decoded_rows", counted)
    query = "of" if path == "recency" else "vector rare"
    hits = _observed(collection, query, {"wing": {"$in": ["tiny"]}}, 7)
    assert {hit[0] for hit in hits} == {"d0", "d1", "d2"}
    assert set(read) == {0, 1, 2}


def test_scope_with_more_values_than_sqlite_binds_still_filters(lexical_palace):
    _, collection = lexical_palace
    where = {"wing": {"$in": [*(f"w{i}" for i in range(40_000)), "keep"]}}
    assert _observed(collection, "vector rare", where, 7) == _observed(
        collection, "vector rare", {"wing": "keep"}, 7
    )
