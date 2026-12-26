"""max_distance: no default cutoff, one scale for every metric, and no silent drops."""

import math
import uuid
from unittest.mock import MagicMock, patch

import pytest
from _chroma_palace_helper import make_minimal_chroma_sqlite

from mempalace.backends import LexicalHit, LexicalResult
from mempalace.search_util import _cosine_scale_distance
from mempalace.searcher import (
    _finalize_candidate_hits,
    _vector_distance,
    search,
    search_memories,
)

_ANGLES = {"near": 0.5, "mid": 1.2, "far": 1.9}


def _vector_col(metric: str, distances: list) -> MagicMock:
    col = MagicMock()
    col.distance_metric = metric
    n = len(distances)
    col.query.return_value = {
        "ids": [[f"d{i}" for i in range(n)]],
        "documents": [[f"document number {i}" for i in range(n)]],
        "metadatas": [
            [{"wing": "w", "room": "r", "source_file": f"/p/doc{i}.md"} for i in range(n)]
        ],
        "distances": [distances],
    }
    return col


def _search(col, **kwargs) -> dict:
    with patch("mempalace.searcher.get_collection", return_value=col):
        with patch(
            "mempalace.searcher.get_closets_collection",
            side_effect=RuntimeError("no closets"),
        ):
            return search_memories("document", "/unused", n_results=5, **kwargs)


def _sources(result: dict) -> set:
    return {hit["source_file"] for hit in result["results"]}


def test_a_distant_hit_is_returned_by_default():
    result = _search(_vector_col("cosine", [0.2, 1.7]))

    assert _sources(result) == {"doc0.md", "doc1.md"}
    assert "filtered_by_max_distance" not in result


@pytest.mark.parametrize("second, winner", [(0.20004, "d0"), (0.20001, "d1")])
def test_only_true_distance_ties_prefer_the_newer_drawer(second, winner):
    col = _vector_col("cosine", [0.20001, second])
    older, newer = col.query.return_value["metadatas"][0]
    older["authored_at"] = "2025-01-01T00:00:00Z"
    newer["authored_at"] = "2026-01-01T00:00:00Z"

    hits = _search(col)["results"]

    assert hits[0]["drawer_id"] == winner
    assert [hit["distance"] for hit in hits] == [0.2, 0.2]


def test_a_cutoff_drops_and_counts_what_it_dropped():
    result = _search(_vector_col("cosine", [0.2, 1.7]), max_distance=1.0)

    assert _sources(result) == {"doc0.md"}
    assert result["filtered_by_max_distance"] == 1


@pytest.mark.parametrize(
    "metric, distances",
    [
        # Chroma's squared l2: 1.44 is cosine 0.72 for unit vectors, 3.61 is 1.805.
        ("l2", [1.44, 3.61]),
        # Chroma's ip is 1 - dot, already cosine for unit vectors.
        ("ip", [0.1, 1.5]),
    ],
)
def test_the_cutoff_reads_on_the_cosine_scale_for_every_metric(metric, distances):
    result = _search(_vector_col(metric, distances), max_distance=1.0)

    assert _sources(result) == {"doc0.md"}
    assert result["filtered_by_max_distance"] == 1


@pytest.mark.parametrize("space", ["cosine", "l2", "ip"])
def test_distances_match_what_a_real_chroma_collection_reports(space):
    """The union recompute and the cosine-scale mapping follow Chroma's own
    query distances (squared l2, 1 - dot), not textbook Euclidean or -dot."""
    import chromadb

    query = [1.0, 0.0]
    docs = {name: [math.cos(angle), math.sin(angle)] for name, angle in _ANGLES.items()}
    col = chromadb.EphemeralClient().create_collection(
        f"cutoff_{space}_{uuid.uuid4().hex}", metadata={"hnsw:space": space}
    )
    col.add(ids=list(docs), embeddings=list(docs.values()), documents=list(docs))

    raw = col.query(query_embeddings=[query], n_results=len(docs))
    for doc_id, reported in zip(raw["ids"][0], raw["distances"][0]):
        vector = docs[doc_id]
        true_cosine = 1.0 - (query[0] * vector[0] + query[1] * vector[1])
        assert _vector_distance(query, vector, space) == pytest.approx(reported, abs=1e-4)
        assert _cosine_scale_distance(reported, space) == pytest.approx(true_cosine, abs=1e-4)


def _lexical_col(hits: list) -> MagicMock:
    col = MagicMock()
    col.distance_metric = "cosine"
    col.lexical_search.return_value = LexicalResult(hits=hits)
    return col


def _lexical_hit(hit_id: str, source: str) -> LexicalHit:
    return LexicalHit(
        id=hit_id,
        document=f"lexical text for {hit_id}",
        metadata={"wing": "w", "room": "r", "source_file": source, "chunk_index": 0},
        score=3.0,
    )


def _union(col, *, max_distance, stats, known_distances=None):
    return _finalize_candidate_hits(
        candidate_strategy="union",
        hits=[],
        drawers_col=col,
        query="lexical text",
        wing=None,
        room=None,
        n_results=5,
        max_distance=max_distance,
        stats=stats,
        known_distances=known_distances,
    )


@pytest.mark.parametrize("fusion", ["weighted_linear", "rrf"])
def test_union_ranks_lexical_hits_before_rounding_distances(fusion):
    col = _lexical_col([_lexical_hit("far", "/p/far.md"), _lexical_hit("near", "/p/near.md")])
    with patch("mempalace.searcher._resolve_hybrid_rank_settings", return_value=(0.6, 0.4, fusion)):
        hits, error = _union(
            col, max_distance=None, stats={}, known_distances={"far": 0.20004, "near": 0.20001}
        )

    assert error is None
    assert [hit["drawer_id"] for hit in hits] == ["near", "far"]
    assert [hit["distance"] for hit in hits] == [0.2, 0.2]


def test_union_does_not_readmit_what_the_vector_path_dropped():
    col = _lexical_col([_lexical_hit("far", "/p/far.md"), _lexical_hit("new", "/p/new.md")])
    col.get.side_effect = RuntimeError("embeddings unavailable")
    stats: dict = {}

    with patch("mempalace.backends.embedding_wrapper._embed_texts", return_value=[[1.0, 0.0]]):
        hits, _ = _union(col, max_distance=0.5, stats=stats, known_distances={"far": 0.71})

    assert [hit["source_file"] for hit in hits] == ["new.md"]
    assert hits[0]["fallback_reason"] == "distance_unavailable"
    assert "filtered_by_max_distance" not in stats


def test_union_counts_each_dropped_drawer_once():
    """Four drawers past the cutoff on both the vector and lexical side are
    reported as four, and none comes back as an unscored lexical hit."""
    col = _vector_col("cosine", [0.6, 0.7, 0.8, 0.9])
    col.lexical_search.return_value = LexicalResult(
        hits=[_lexical_hit(f"d{i}", f"/p/doc{i}.md") for i in range(4)]
    )
    col.get.side_effect = RuntimeError("embeddings unavailable")

    with patch("mempalace.backends.embedding_wrapper._embed_texts", return_value=[[1.0, 0.0]]):
        result = _search(col, max_distance=0.5, candidate_strategy="union")

    assert result["results"] == []
    assert result["filtered_by_max_distance"] == 4


def test_a_bm25_only_hit_survives_a_failed_distance_lookup():
    col = _lexical_col([_lexical_hit("lex1", "/p/lex1.md")])
    col.get.side_effect = RuntimeError("embeddings unavailable")
    stats: dict = {}

    with patch("mempalace.backends.embedding_wrapper._embed_texts", return_value=[[1.0, 0.0]]):
        hits, error = _union(col, max_distance=0.5, stats=stats)

    assert error is None
    assert [hit["source_file"] for hit in hits] == ["lex1.md"]
    assert hits[0]["distance"] is None
    assert hits[0]["fallback_reason"] == "distance_unavailable"
    assert "filtered_by_max_distance" not in stats


def test_a_bm25_only_hit_past_the_cutoff_is_dropped_and_counted():
    col = _lexical_col([_lexical_hit("near", "/p/near.md"), _lexical_hit("far", "/p/far.md")])
    col.get.return_value = {"ids": ["near", "far"], "embeddings": [[1.0, 0.0], [0.0, 1.0]]}
    stats: dict = {}

    with patch("mempalace.backends.embedding_wrapper._embed_texts", return_value=[[1.0, 0.0]]):
        hits, error = _union(col, max_distance=0.5, stats=stats)

    assert error is None
    assert [hit["source_file"] for hit in hits] == ["near.md"]
    assert hits[0]["distance"] == 0.0
    assert "fallback_reason" not in hits[0]
    assert stats["filtered_by_max_distance"] == 1


def test_a_failed_lexical_fetch_is_reported_not_silent():
    col = MagicMock()
    col.distance_metric = "cosine"
    col.lexical_search.side_effect = RuntimeError("fts down")
    stats: dict = {}

    hits, error = _union(col, max_distance=None, stats=stats)

    assert error is None
    assert hits == []
    assert stats["candidate_strategy_fallback"] == "lexical_search_failed"


# ── CLI ``mempalace search --max-distance`` ───────────────────────────


@pytest.fixture
def cli_palace(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    make_minimal_chroma_sqlite(palace)
    return str(palace)


def _cli_search(col, palace, **kwargs):
    with patch("mempalace.searcher.get_collection", return_value=col):
        return search("document", palace, n_results=5, **kwargs)


def test_cli_search_shows_distant_hits_without_a_cutoff(cli_palace, capsys):
    _cli_search(_vector_col("cosine", [0.2, 1.7]), cli_palace)

    out = capsys.readouterr().out
    assert "doc0.md" in out
    assert "doc1.md" in out
    assert "Max distance" not in out


def test_cli_search_cutoff_drops_weak_hits_and_says_how_many(cli_palace, capsys):
    _cli_search(_vector_col("cosine", [0.2, 1.7]), cli_palace, max_distance=1.0)

    out = capsys.readouterr().out
    assert "doc0.md" in out
    assert "doc1.md" not in out
    assert "Max distance: 1.0 (1 weaker match(es) dropped)" in out


def test_cli_search_cutoff_can_return_nothing(cli_palace, capsys):
    result = _cli_search(_vector_col("cosine", [1.5, 1.7]), cli_palace, max_distance=0.5)

    out = capsys.readouterr().out
    assert result is None
    assert "No results within --max-distance 0.5" in out
    assert "2 weaker match(es) dropped" in out
    assert "doc0.md" not in out


def test_cli_search_cutoff_reads_on_the_cosine_scale(cli_palace, capsys):
    # l2 distance 1.0 between unit vectors is cosine distance 0.5.
    _cli_search(_vector_col("l2", [1.0, 3.0]), cli_palace, max_distance=0.6)

    out = capsys.readouterr().out
    assert "doc0.md" in out
    assert "doc1.md" not in out


def test_cli_search_weak_hit_does_not_take_a_result_slot(cli_palace, capsys):
    # A BM25-strong but vector-distant drawer would rank first; the cutoff
    # must remove it before the n_results cut, not after.
    col = _vector_col("cosine", [0.3, 1.9])
    col.query.return_value["documents"] = [["unrelated text", "document document document"]]
    with patch("mempalace.searcher.get_collection", return_value=col):
        search("document", cli_palace, n_results=1, max_distance=1.0)

    out = capsys.readouterr().out
    assert "doc0.md" in out
    assert "doc1.md" not in out


def test_cli_media_search_forwards_max_distance(cli_palace, capsys):
    with patch("mempalace.searcher.search_memories", return_value={"results": []}) as mock_search:
        search("document", cli_palace, include_media=True, max_distance=0.4)

    assert mock_search.call_args.kwargs["max_distance"] == 0.4


def test_cli_bm25_fallback_says_the_cutoff_is_ignored(cli_palace, capsys):
    bm25_result = {"results": []}
    with (
        patch("mempalace.searcher.resolve_backend_name", return_value="chroma"),
        patch("mempalace.searcher._hnsw_capacity_diverged", return_value=True),
        patch("mempalace.searcher._bm25_only_via_sqlite", return_value=bm25_result),
    ):
        search("document", cli_palace, max_distance=0.4)

    assert "--max-distance is ignored" in capsys.readouterr().out
