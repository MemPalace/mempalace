"""A ``--since``/``--before`` search must find the drawers filed in that window.

The palace holds many drawers that match the query better than the few filed in
the window, so any path that ranks first and applies the dates afterwards to a
capped pool comes back empty.
"""

import pytest

from mempalace.date_window import parse_window
from mempalace.palace import get_collection
from mempalace.searcher import _bm25_only_via_sqlite, search, search_memories

QUERY = "deploy status"
JANUARY = {"since": "2026-01-10", "before": "2026-01-20"}
WANTED = {"jan0.md", "jan1.md", "jan2.md"}


def _file(palace_path, backend, rows):
    """File ``(id, text, wing, filed_at)`` rows; ``filed_at=None`` leaves the date out."""
    col = get_collection(palace_path, create=True, backend=backend)
    metadatas = []
    for drawer_id, _text, wing, filed_at in rows:
        meta = {"wing": wing, "room": "standup", "source_file": f"{drawer_id}.md"}
        if filed_at:
            meta["filed_at"] = filed_at
        metadatas.append(meta)
    col.upsert(ids=[r[0] for r in rows], documents=[r[1] for r in rows], metadatas=metadatas)
    return col


def _crowd(n, filed_at, wing="ops", prefix="near"):
    return [(f"{prefix}{i}", f"deploy status {prefix}{i}", wing, filed_at) for i in range(n)]


def _january(wing="ops"):
    return [
        (
            f"jan{i}",
            f"winter retrospective number {i} mentions the deploy among many other subjects",
            wing,
            f"2026-01-1{i + 2}T09:00:00.000000+00:00",
        )
        for i in range(3)
    ]


@pytest.fixture(params=["chroma", "sqlite_exact"])
def backend(request, monkeypatch):
    monkeypatch.setenv("MEMPALACE_BACKEND", request.param)
    return request.param


JUNE = "2026-06-01T09:00:00.000000+00:00"


@pytest.fixture
def crowded(palace_path, backend):
    """Newer, closer drawers than the default candidate pool holds, and three
    January ones."""
    _file(palace_path, backend, _crowd(120, JUNE) + _january())
    return palace_path


def _sources(result):
    assert "error" not in result, result
    return {hit["source_file"] for hit in result["results"]}


def test_700_closer_drawers_do_not_hide_the_window(
    palace_path, backend, config, kg, monkeypatch, capsys
):
    """The library, the CLI and the MCP tool, past every candidate cap."""
    from _mcp_server_helpers import _patch_mcp_server

    _file(palace_path, backend, _crowd(700, JUNE) + _january())
    for n_results in (5, 100):
        result = search_memories(QUERY, palace_path, n_results=n_results, **JANUARY)
        assert _sources(result) == WANTED
        assert "date_filter_pool_truncated" not in result

    search(QUERY, palace_path, **JANUARY)
    out = capsys.readouterr().out
    assert all(source in out for source in WANTED)
    assert "NOTICE" not in out

    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace.mcp_server import tool_search

    assert _sources(tool_search(QUERY, **JANUARY)) == WANTED


@pytest.mark.parametrize("strategy", ["vector", "union", "lexical"])
def test_window_finds_drawers_behind_closer_ones(crowded, strategy):
    result = search_memories(QUERY, crowded, candidate_strategy=strategy, **JANUARY)
    assert _sources(result) == WANTED
    assert "date_filter_pool_truncated" not in result


@pytest.mark.parametrize(
    "window",
    [{"before": "2026-02-01"}, {"since": "2026-06-02"}],
    ids=["before-only", "since-only"],
)
def test_one_sided_windows(palace_path, backend, window):
    rows = _crowd(120, JUNE) + _january()
    if "since" in window:
        rows = [
            (i, text, wing, "2026-06-03T09:00:00.000000+00:00" if i.startswith("jan") else filed)
            for i, text, wing, filed in rows
        ]
    _file(palace_path, backend, rows)
    assert _sources(search_memories(QUERY, palace_path, **window)) == WANTED


def test_neighbouring_days_do_not_crowd_the_window(palace_path, backend):
    """Stored text is only a day-wide approximation of the instant; the exact
    comparison has to happen before the cut, not after it."""
    _file(
        palace_path,
        backend,
        _crowd(80, "2026-01-09T23:59:59.000000+00:00", prefix="eve")
        # Naive legacy value, and one whose text says the 20th but whose
        # instant is the 19th.
        + _crowd(80, "2026-01-20T00:00:00", prefix="morrow")
        + _january()
        + [("jan3", "one more winter deploy note", "ops", "2026-01-20T01:00:00+05:00")],
    )
    for strategy in ("vector", "lexical"):
        result = search_memories(QUERY, palace_path, candidate_strategy=strategy, **JANUARY)
        assert _sources(result) == WANTED | {"jan3.md"}


def test_window_combines_with_wing_and_room(palace_path, backend):
    _file(
        palace_path,
        backend,
        _crowd(80, JUNE)
        + _crowd(80, "2026-01-12T09:00:00.000000+00:00", wing="other", prefix="other")
        + _january(),
    )
    result = search_memories(QUERY, palace_path, wing="ops", room="standup", **JANUARY)
    assert _sources(result) == WANTED
    assert _sources(search_memories(QUERY, palace_path, wing="ops", room="none", **JANUARY)) == (
        set()
    )


def test_empty_window_is_empty_and_complete(crowded, capsys):
    window = {"since": "2025-01-01", "before": "2025-02-01"}
    result = search_memories(QUERY, crowded, **window)
    assert _sources(result) == set()
    assert "date_filter_pool_truncated" not in result
    search(QUERY, crowded, **window)
    out = capsys.readouterr().out
    assert "No results found" in out
    assert "NOTICE" not in out


def test_undated_drawers_stay_out_of_every_window(palace_path, backend):
    _file(palace_path, backend, _crowd(120, None) + _january())
    assert _sources(search_memories(QUERY, palace_path, since="2000-01-01")) == WANTED


def test_window_filter_looks_each_text_match_up_by_id(palace_path):
    """Walking the window again for every match stalls a one-day search on
    20,000 drawers."""
    from mempalace.backends import chroma_sqlite

    _file(palace_path, "chroma", _january())
    window = parse_window(**JANUARY)
    with chroma_sqlite.sqlite_metadata_snapshot(palace_path, "mempalace_drawers") as conn:
        window_sql, params = chroma_sqlite._in_window_sql(
            conn, window, "embedding_fulltext_search.rowid"
        )
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT rowid FROM embedding_fulltext_search"
            f" WHERE embedding_fulltext_search MATCH 'deploy' {window_sql}",
            params,
        ).fetchall()
    lookups = [row[3] for row in plan if " fw " in row[3]]
    assert lookups and all("(id=? AND key=?)" in step for step in lookups), plan


@pytest.mark.parametrize("exact_up_to", [1, 1000], ids=["index", "vectors"])
def test_chroma_ranks_a_window_by_index_or_by_vectors(palace_path, monkeypatch, exact_up_to):
    """Both ways of ranking a window return its best drawers in the same order,
    including drawers the index walk never reaches."""
    import mempalace.backends.chroma as chroma

    monkeypatch.setattr(chroma, "_EXACT_RANK_MAX_IDS", exact_up_to)
    _file(palace_path, "chroma", _crowd(120, JUNE) + _january())
    result = search_memories(QUERY, palace_path, **JANUARY)
    assert _sources(result) == WANTED
    distances = [hit["distance"] for hit in result["results"]]
    assert distances == sorted(distances)


@pytest.mark.parametrize("metric", ["cosine", "l2", "ip"])
def test_vector_ranking_reports_the_index_distances(palace_path, metric):
    import chromadb

    from mempalace.backends.chroma import ChromaCollection

    raw = chromadb.PersistentClient(path=palace_path).create_collection(
        "distances", metadata={"hnsw:space": metric}
    )
    vectors = [[1.0, 0.0, 0.5], [0.2, 0.9, 0.1], [0.4, 0.4, 0.8], [2.0, 1.0, 0.0]]
    ids = ["a", "b", "c", "d"]
    raw.add(ids=ids, embeddings=vectors, documents=ids, metadatas=[{"n": i} for i in range(4)])
    request = {
        "query_embeddings": [[0.9, 0.1, 0.3]],
        "n_results": 3,
        "include": ["documents", "metadatas", "distances"],
    }
    expected = raw.query(**request)
    got = ChromaCollection(raw)._query_ids(ids, **request)
    for field in ("ids", "documents", "metadatas"):
        assert got[field] == expected[field]
    assert got["distances"][0] == pytest.approx(expected["distances"][0], abs=1e-5)


def test_window_holding_every_drawer_ranks_once(crowded, monkeypatch):
    """A window that hides nothing costs the same one vector query as no window."""
    col = get_collection(crowded, create=False)
    calls = []
    query = type(col).query

    def counting(self, **kwargs):
        calls.append("filed_window" in kwargs)
        return query(self, **kwargs)

    monkeypatch.setattr(type(col), "query", counting)
    result = search_memories(QUERY, crowded, since="2020-01-01")
    assert len(result["results"]) == 5
    assert "date_filter_pool_truncated" not in result
    assert calls and not any(calls)


def test_vector_disabled_search_applies_the_window_before_its_cap(palace_path):
    """The day before the window is inside the text range SQL narrows by, so
    only the exact comparison keeps it from taking every candidate slot."""
    _file(
        palace_path,
        "chroma",
        _january() + _crowd(60, "2026-01-09T23:00:00.000000+00:00"),
    )
    since_dt, before_dt = parse_window(**JANUARY)
    # The second query has no term the text index can match, so the newest
    # drawers are ranked instead.
    for query in (QUERY, "de st"):
        result = _bm25_only_via_sqlite(
            query, palace_path, max_candidates=20, since_dt=since_dt, before_dt=before_dt
        )
        assert _sources(result) == WANTED
        assert "date_filter_pool_truncated" not in result
    routed = search_memories(QUERY, palace_path, vector_disabled=True, **JANUARY)
    assert routed["fallback"] == "bm25_only_via_sqlite"
    assert _sources(routed) == WANTED


def test_backend_without_the_capability_says_so(crowded, monkeypatch, capsys):
    """Other backends keep filtering the ranked pool, and must say so."""
    import mempalace.searcher as searcher

    monkeypatch.setattr(searcher, "_backend_capabilities", lambda _col: frozenset())
    for strategy in ("vector", "lexical"):
        result = search_memories(QUERY, crowded, candidate_strategy=strategy, **JANUARY)
        assert result["date_filter_pool_truncated"] is True
    search(QUERY, crowded, **JANUARY)
    out = capsys.readouterr().out
    assert "No results found" in out
    assert "NOTICE" in out and "--since/--before" in out
    # Nothing was hidden here, so there is nothing to warn about.
    search(QUERY, crowded, since="2020-01-01")
    assert "NOTICE" not in capsys.readouterr().out


def test_failed_window_query_is_reported(palace_path, backend, monkeypatch, capsys, caplog):
    """A drawer missing from the vector index makes the narrowed query raise."""
    _file(palace_path, backend, _crowd(10, JUNE) + _january())
    col = get_collection(palace_path, create=False)
    query = type(col).query

    def failing(self, **kwargs):
        if kwargs.get("filed_window"):
            raise RuntimeError("Error finding id")
        return query(self, **kwargs)

    monkeypatch.setattr(type(col), "query", failing)
    assert search_memories(QUERY, palace_path, **JANUARY)["date_filter_pool_truncated"] is True
    search(QUERY, palace_path, **JANUARY)
    assert "NOTICE" in capsys.readouterr().out
    # The CLI shows warnings on the terminal: the cause, not a traceback.
    failed = [r for r in caplog.records if "date window failed" in r.getMessage()]
    assert failed and all("Error finding id" in r.getMessage() for r in failed)
    assert not any(r.exc_info for r in failed)
