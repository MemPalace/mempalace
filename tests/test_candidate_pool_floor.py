"""Regression tests for the rerank-pool floor (#2175).

The drawer vector query over-fetches a rerank pool and the hybrid re-ranker
only sees what that pool contains. When the pool was exactly ``n_results * 3``
the default limit produced a 15-candidate pool, so on a corpus with many
near-duplicate machine-text chunks those chunks could exhaust the pool before a
more distinctive drawer was retrieved. The same query then returned different
documents for different ``limit`` values, with the best match missing at the
default limit.

The pool is now floored at ``_MIN_RERANK_POOL`` so the re-ranker always sees a
fixed minimum depth, while still growing for callers that ask for more results.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mempalace.searcher import (
    _candidate_pool_limits,
    _candidate_pool_size,
    search_memories,
)

_MIN_RERANK_POOL = 50  # Public contract; permits baseline reproduction before the fix.


def test_small_limits_keep_the_floored_pool():
    """A small limit must not shrink the pool below the re-ranker's depth."""
    assert _candidate_pool_size(1, False) == _MIN_RERANK_POOL
    assert _candidate_pool_size(5, False) == _MIN_RERANK_POOL


def test_pool_still_grows_with_the_requested_limit():
    """Above the floor the historical ``n_results * 3`` over-fetch is kept."""
    assert _candidate_pool_size(20, False) == 60
    assert _candidate_pool_size(200, False) == 600


def test_date_window_pool_keeps_its_bounds_above_the_floor():
    """The date-window widening keeps its ``n_results * 15`` growth and 500 cap."""
    assert _candidate_pool_size(5, True) == 75
    assert _candidate_pool_size(100, True) == 500
    assert _candidate_pool_size(600, True) == 600


def test_date_window_never_fetches_fewer_than_no_window():
    """A window filters after retrieval, so it must not shrink the pool."""
    for n_results in (1, 2, 3, 5, 20):
        assert _candidate_pool_size(n_results, True) >= _candidate_pool_size(n_results, False)
    assert _candidate_pool_size(1, True) == _MIN_RERANK_POOL


def test_union_mode_reranks_the_whole_floored_pool():
    """Union mode no longer cuts the vector pool to ``n_results`` before the rerank."""
    assert _candidate_pool_limits("union", 5) == (_MIN_RERANK_POOL, _MIN_RERANK_POOL)
    assert _candidate_pool_limits("union", 5, True) == (75, 75)


def test_small_limits_share_one_pool():
    """Every limit whose 4x pool fits under the floor ranks the same candidates."""
    limits = {_candidate_pool_limits("vector", n) for n in range(1, 13)}
    assert limits == {(_MIN_RERANK_POOL, _MIN_RERANK_POOL)}


# ── End to end: the same query must not change its answer with the limit ──────

QUERY = "quasar token rotation"
TARGET = "quasar token rotation runbook for the on-call engineer"
TARGET_RANK = 30  # past the old 20-row pool for n_results=5, inside the floor


def _vector_rows(total=40):
    """Near-duplicate machine text ahead of one distinctive drawer."""
    rows = []
    for index in range(total):
        if index == TARGET_RANK:
            rows.append(("target", TARGET, "/notes/runbook.md", 0.40))
        else:
            text = f"generated report table row {index} alpha beta gamma delta"
            rows.append((f"dup-{index}", text, "/generated/report.md", 0.30 + index * 0.001))
    return rows


def _fake_drawers(rows, lexical_hits=None):
    col = MagicMock()

    def query(**kwargs):
        top = rows[: kwargs["n_results"]]
        return {
            "ids": [[row[0] for row in top]],
            "documents": [[row[1] for row in top]],
            "metadatas": [
                [
                    {"wing": "w", "room": "r", "source_file": row[2], "chunk_index": index}
                    for index, row in enumerate(top)
                ]
            ],
            "distances": [[row[3] for row in top]],
        }

    col.query.side_effect = query
    col.lexical_search.side_effect = lambda **kwargs: SimpleNamespace(
        hits=list(lexical_hits or [])[: kwargs["n_results"]]
    )
    return col


def _empty_closets():
    closets = MagicMock()
    closets.query.return_value = {
        "ids": [[]],
        "documents": [[]],
        "metadatas": [[]],
        "distances": [[]],
    }
    return closets


def _search(drawers_col, closets_col=None, **kwargs):
    with patch("mempalace.searcher.get_collection", return_value=drawers_col):
        with patch(
            "mempalace.searcher.get_closets_collection",
            return_value=closets_col or _empty_closets(),
        ):
            return search_memories(QUERY, "/fake/palace", **kwargs)


def test_best_match_is_first_at_every_small_limit():
    """The drawer the re-ranker puts first at limit 20 is first at limit 1 and 5 too."""
    drawers_col = _fake_drawers(_vector_rows())
    ranked = {}
    for n_results in (1, 2, 5, 12, 20):
        result = _search(drawers_col, n_results=n_results)
        ranked[n_results] = [hit["drawer_id"] for hit in result["results"]]
        assert ranked[n_results][0] == "target"
    for n_results in (1, 2, 5):
        assert ranked[n_results] == ranked[12][:n_results]


def test_union_mode_reranks_vector_candidates_past_the_limit():
    """Union mode used to cut the vector side to ``n_results`` before the rerank."""
    drawers_col = _fake_drawers(_vector_rows())
    result = _search(drawers_col, n_results=5, candidate_strategy="union")
    assert result["results"][0]["drawer_id"] == "target"
    assert drawers_col.lexical_search.call_args.kwargs["n_results"] == _MIN_RERANK_POOL


def test_union_mode_lexical_fetch_grows_past_the_floor():
    drawers_col = _fake_drawers(_vector_rows())
    _search(drawers_col, n_results=20, candidate_strategy="union")
    assert drawers_col.lexical_search.call_args.kwargs["n_results"] == 60


def test_filter_fallback_fetch_is_floored():
    """The unfiltered retry after a failed filtered query keeps the floor."""
    rows = _vector_rows()
    drawers_col = _fake_drawers(rows)
    inner = drawers_col.query.side_effect
    calls = []

    def query(**kwargs):
        calls.append(kwargs)
        if "where" in kwargs:
            raise RuntimeError("Error finding id")
        return inner(**kwargs)

    drawers_col.query.side_effect = query
    result = _search(drawers_col, n_results=1, wing="w")
    assert [call["n_results"] for call in calls] == [_MIN_RERANK_POOL, _MIN_RERANK_POOL]
    assert result["results"][0]["drawer_id"] == "target"


def test_neighbor_context_is_fetched_only_for_returned_hits():
    """Closet-boosted candidates that miss the page cost no extra drawer reads."""
    rows = [
        (
            f"d-{index}",
            f"quasar token rotation note number {index}",
            f"/notes/{index}.md",
            0.2 + index * 0.01,
        )
        for index in range(30)
    ]
    drawers_col = _fake_drawers(rows)
    drawers_col.get.side_effect = lambda **kwargs: SimpleNamespace(
        documents=["before", "matched", "after"],
        metadatas=[{"chunk_index": 0}, {"chunk_index": 1}, {"chunk_index": 2}],
    )
    closets = MagicMock()
    closets.query.return_value = {
        "ids": [[f"closet-{index}" for index in range(5)]],
        "documents": [[QUERY] * 5],
        "metadatas": [[{"source_file": f"/notes/{index}.md"} for index in range(5)]],
        "distances": [[0.1] * 5],
    }
    result = _search(drawers_col, closets, n_results=2)
    hits = result["results"]
    assert len(hits) == 2
    assert [hit["matched_via"] for hit in hits] == ["drawer+closet"] * 2
    assert all(hit["context"] for hit in hits)
    assert drawers_col.get.call_count == 2


def test_closet_boosts_do_not_depend_on_the_limit():
    """A source boosted at limit 5 is boosted at limit 1 as well."""
    rows = [
        (f"d-{index}", f"plain note number {index}", f"/notes/{index}.md", 0.2 + index * 0.01)
        for index in range(10)
    ]
    closets = MagicMock()

    def closet_query(**kwargs):
        count = min(kwargs["n_results"], 5)
        return {
            "ids": [[f"closet-{index}" for index in range(count)]],
            "documents": [["pointer"] * count],
            "metadatas": [[{"source_file": f"/notes/{9 - index}.md"} for index in range(count)]],
            "distances": [[0.1] * count],
        }

    closets.query.side_effect = closet_query
    first = {}
    for n_results in (1, 5):
        result = _search(_fake_drawers(rows), closets, n_results=n_results)
        first[n_results] = result["results"][0]
    assert first[1]["drawer_id"] == first[5]["drawer_id"]
    assert first[1]["closet_boost"] == first[5]["closet_boost"]
