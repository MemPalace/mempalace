"""Regression probes adapting independent retained-recall findings.

Synthetic SQLite only; injected query failures do not reproduce or repair a
native Chroma index. The scoring oracle enumerates the complete known fixture,
not the production candidate selector.
"""

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from mempalace.backends import chroma, chroma_sqlite
from mempalace.lexical import bm25_scores


def _fixture(tmp_path, monkeypatch, *, sparse=True, created_at=False):
    db = tmp_path / "chroma.sqlite3"
    rows = []
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """CREATE TABLE collections(id TEXT PRIMARY KEY,name TEXT);
            CREATE TABLE segments(id TEXT PRIMARY KEY,collection TEXT,scope TEXT);
            CREATE TABLE embeddings(id INTEGER PRIMARY KEY,embedding_id TEXT,segment_id TEXT);
            CREATE TABLE embedding_metadata(id INTEGER,key TEXT,string_value TEXT,
                int_value INTEGER,float_value REAL,bool_value INTEGER);
            CREATE VIRTUAL TABLE embedding_fulltext_search USING fts5(string_value,tokenize='trigram');
            INSERT INTO collections VALUES('c','drawers');
            INSERT INTO segments VALUES('s','c','METADATA');"""
        )
        if created_at:
            conn.execute("ALTER TABLE embeddings ADD COLUMN created_at INTEGER")
        for i in range(602):
            doc = "ox quasar " + "filler " * (i % 5)
            wing = "keep" if (i == 0 if sparse else i % 3 != 0) else "drop"
            meta = {"wing": wing, "ordinal": i}
            rows.append((str(i), doc, meta))
            conn.execute(
                "INSERT INTO embeddings(id,embedding_id,segment_id) VALUES(?,?,'s')", (i, str(i))
            )
            if created_at:
                # Opposite to id order; catches accidentally replacing timestamp order.
                conn.execute("UPDATE embeddings SET created_at=? WHERE id=?", (1000 - i, i))
            conn.execute(
                "INSERT INTO embedding_fulltext_search(rowid,string_value) VALUES(?,?)", (i, doc)
            )
            conn.executemany(
                "INSERT INTO embedding_metadata(id,key,string_value) VALUES(?,?,?)",
                [(i, "chroma:document", doc), (i, "wing", wing)],
            )
            conn.execute(
                "INSERT INTO embedding_metadata(id,key,int_value) VALUES(?,'ordinal',?)", (i, i)
            )
    conn.close()
    monkeypatch.setattr(chroma_sqlite, "open_palace_reader", lambda path: sqlite3.connect(path))
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 0)
    return db, chroma.ChromaCollection(SimpleNamespace(name="drawers", id="c"), str(tmp_path)), rows


@pytest.mark.parametrize("mode", ["healthy_fts", "short_term", "unavailable_fts"])
def test_old_scoped_match(tmp_path, monkeypatch, mode):
    db, collection, _ = _fixture(tmp_path, monkeypatch)
    if mode == "unavailable_fts":
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE embedding_fulltext_search")
        conn.close()
    query = "ox" if mode == "short_term" else "quasar"
    assert [
        h.id
        for h in collection.lexical_search(query=query, n_results=1, where={"wing": "keep"}).hits
    ] == ["0"]


@pytest.mark.parametrize("created_at", [False, True])
@pytest.mark.parametrize("mode", ["short_term", "unavailable_fts"])
def test_recency_full_corpus_scores_ties_batches_and_snapshot(
    tmp_path, monkeypatch, created_at, mode
):
    db, collection, all_rows = _fixture(tmp_path, monkeypatch, sparse=False, created_at=created_at)
    if mode == "unavailable_fts":
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE embedding_fulltext_search")
        conn.close()
    query = "ox" if mode == "short_term" else "quasar"
    where = {"$or": [{"wing": "keep"}, {"ordinal": {"$gte": 590}}]}
    ordered = all_rows if created_at else list(reversed(all_rows))
    population = [r for r in ordered if r[2]["wing"] == "keep" or r[2]["ordinal"] >= 590]
    scores = bm25_scores(query, [r[1] for r in population])
    expected = sorted(
        [(r[0], r[1], r[2], float(score)) for r, score in zip(population, scores)],
        key=lambda hit: hit[3],
        reverse=True,
    )[:7]
    decoded, original = chroma_sqlite._decoded_rows, chroma._sqlite_lexical_stream
    sizes, passes = [], []

    def bounded(conn, row_ids, *args, **kwargs):
        sizes.append(len(row_ids))
        assert len(row_ids) <= 256
        return decoded(conn, row_ids, *args, **kwargs)

    @contextmanager
    def between_passes(*args, **kwargs):
        with original(*args, **kwargs) as rows:

            def iterate():
                passes.append(1)
                if len(passes) == 2:
                    with sqlite3.connect(db) as writer:
                        writer.execute("DELETE FROM embedding_metadata")
                    writer.close()
                yield from rows()

            yield iterate

    monkeypatch.setattr(chroma_sqlite, "_decoded_rows", bounded)
    monkeypatch.setattr(chroma, "_sqlite_lexical_stream", between_passes)
    got = collection.lexical_search(query=query, n_results=7, where=where).hits
    assert [(h.id, h.document, h.metadata, h.score) for h in got] == expected
    assert sizes == [256, 256, 90] * 2
    assert len(passes) == 2


@pytest.mark.parametrize("created_at", [False, True])
def test_unscoped_recency_keeps_legacy_cap_and_order(tmp_path, monkeypatch, created_at):
    db, _, _ = _fixture(tmp_path, monkeypatch, created_at=created_at)
    with chroma_sqlite._sqlite_lexical_stream(
        str(db.parent), "drawers", "ox", where=None, limit=3
    ) as rows:
        assert [r[0] for r in rows()] == (["0", "1", "2"] if created_at else ["601", "600", "599"])
