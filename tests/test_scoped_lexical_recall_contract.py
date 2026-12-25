"""Recall counterexample for a blind FTS-ranked cap in scoped union (#3187).

Synthetic relational Chroma fixture only: no native vector index or embedder.
Trigram substring hits and Python whole-token BM25 have different rankings.
"""

import sqlite3
from types import SimpleNamespace

from mempalace.backends import chroma, chroma_sqlite
from mempalace.lexical import bm25_scores


def test_scoped_lexical_winner_outside_ranked_fts_cap(tmp_path, monkeypatch):
    db = tmp_path / "chroma.sqlite3"
    conn = sqlite3.connect(db)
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
    distractor = "vectorization rarefied " * 10
    target = "vector rare " + "filler " * 500
    for row_id in range(1, 602):
        doc = distractor if row_id <= 600 else target
        doc_id = f"substring-{row_id}" if row_id <= 600 else "whole-word-winner"
        conn.execute("INSERT INTO embeddings VALUES (?, ?, 's')", (row_id, doc_id))
        conn.execute(
            "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES (?, ?)",
            (row_id, doc),
        )
        conn.executemany(
            "INSERT INTO embedding_metadata(id,key,string_value) VALUES (?,?,?)",
            [(row_id, "chroma:document", doc), (row_id, "wing", "keep")],
        )
    conn.commit()
    capped = conn.execute(
        "SELECT rowid FROM embedding_fulltext_search "
        "WHERE embedding_fulltext_search MATCH 'vector OR rare' ORDER BY rank LIMIT 500"
    ).fetchall()
    conn.close()
    assert (601,) not in capped, "fixture must put the winner beyond the proposed cap"
    # Exercise the real full-text branch on a small, bounded fixture.
    monkeypatch.setattr(chroma_sqlite, "_LEXICAL_DIRECT_MAX", 0)
    monkeypatch.setattr(chroma_sqlite, "open_palace_reader", lambda path: sqlite3.connect(path))
    corpus_sizes = []

    def observed(query, documents):
        corpus_sizes.append(len(documents))
        return bm25_scores(query, documents)

    monkeypatch.setattr(chroma, "bm25_scores", observed)
    collection = chroma.ChromaCollection(SimpleNamespace(name="drawers", id="c"), str(tmp_path))
    hits = collection.lexical_search(query="vector rare", n_results=5, where={"wing": "keep"}).hits
    assert [hit.id for hit in hits] == ["whole-word-winner"]
    # Diagnostic only: record the current materialization, not a contract that
    # a future exact streaming implementation must keep materializing it.
    print(f"scoped_BM25_corpus_sizes={corpus_sizes}; ranked_500_cap_loses_winner=True")
