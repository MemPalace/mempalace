"""Tests for the hybrid closet+drawer retrieval in search_memories.

The hybrid path queries drawers directly (the floor) AND closets, applying a
rank-based boost to drawers whose source_file appears in top closet hits.
This avoids the "weak-closets regression" where low-signal closets (from
regex extraction on narrative content) could hide drawers that direct
search would have found.
"""

import pytest

import mempalace.searcher as searcher_mod
from mempalace.palace import (
    get_backend_for_palace,
    get_closets_collection,
    get_collection,
    upsert_closet_lines,
)
from mempalace.searcher import (
    _hybrid_rank,
    _resolve_hybrid_rank_fusion,
    _resolve_hybrid_rank_settings,
    _resolve_hybrid_rank_weights,
    search_memories,
)


def _close_palace(palace_path: str) -> None:
    """Release chromadb client handles so the next open rebuilds from disk.

    Windows CI intermittently returns zero hybrid hits right after a fast
    seed write (same class of flake as "Nothing found on disk" on tiny
    closet collections). Closing the cached client forces the next
    ``search_memories`` open to re-read segments that have been flushed.
    """
    try:
        get_backend_for_palace(palace_path).close_palace(palace_path)
    except Exception:
        pass


def _search(query: str, palace: str, **kwargs):
    """Search, retrying once after a client reopen if results are empty."""
    result = search_memories(query, palace, **kwargs)
    if result.get("results"):
        return result
    _close_palace(palace)
    return search_memories(query, palace, **kwargs)


def _seed_drawers(palace_path):
    """Insert 4 short drawers with deterministic content."""
    col = get_collection(palace_path, create=True)
    col.upsert(
        ids=["D1", "D2", "D3", "D4"],
        documents=[
            "We switched the auth service to use JWT tokens with a 24h expiry.",
            "Database migration to PostgreSQL 15 completed last Tuesday.",
            "The frontend team is debating whether to adopt TanStack Query.",
            "Kafka consumer rebalance timeout set to 45 seconds after incident.",
        ],
        metadatas=[
            {"wing": "backend", "room": "auth", "source_file": "fixture_D1.md"},
            {"wing": "backend", "room": "db", "source_file": "fixture_D2.md"},
            {"wing": "frontend", "room": "state", "source_file": "fixture_D3.md"},
            {"wing": "backend", "room": "queue", "source_file": "fixture_D4.md"},
        ],
    )
    _close_palace(palace_path)


def _seed_strong_closet_for(palace_path, drawer_id, source_file, topics):
    """Insert a closet whose content strongly overlaps the query keywords."""
    col = get_closets_collection(palace_path)
    lines = [f"{t}||→{drawer_id}" for t in topics]
    upsert_closet_lines(
        col,
        closet_id_base=f"closet_{drawer_id}",
        lines=lines,
        metadata={
            "wing": "backend",
            "room": "auth",
            "source_file": source_file,
            "generated_by": "test",
        },
    )
    # Keep this fixture above Chroma's batch_size=2 persistence floor. A
    # single-row closet collection can intermittently query as "Nothing found on
    # disk" on Windows when the deterministic test embedder makes writes fast.
    col.upsert(
        ids=[f"closet_{drawer_id}_sentinel"],
        documents=["test sentinel unrelated stabilization topic"],
        metadatas=[
            {
                "wing": "backend",
                "room": "auth",
                "source_file": f"{source_file}#sentinel",
                "generated_by": "test",
            }
        ],
    )
    _close_palace(palace_path)


# ── core invariant: closets can only HELP, never HIDE ─────────────────────


class TestHybridInvariant:
    def test_no_closets_degrades_to_direct_drawer_search(self, tmp_path):
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        # No closets created.
        result = _search("Kafka rebalance timeout", palace, n_results=3)
        ids = [h["source_file"] for h in result["results"]]
        assert ids, "should return results"
        assert "fixture_D4.md" in ids, "direct drawer search alone should surface the Kafka drawer"

    def test_weak_closets_do_not_hide_direct_drawer_hits(self, tmp_path):
        """A closet that points at a wrong drawer must NOT suppress the
        drawer that direct search would have ranked first."""
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        # Seed a misleading closet: it matches a generic phrase but points at D3.
        _seed_strong_closet_for(
            palace,
            drawer_id="D3",
            source_file="fixture_D3.md",
            topics=["Kafka queue tuning", "consumer rebalance config"],
        )
        result = _search("Kafka consumer rebalance timeout", palace, n_results=5)
        ids = [h["source_file"] for h in result["results"]]
        assert "fixture_D4.md" in ids, (
            "D4 must appear — direct drawer search alone would rank it first. "
            "Closet pointing to D3 should only boost D3, never hide D4."
        )

    def test_closet_boost_lifts_matching_drawer(self, tmp_path):
        """When a closet agrees with direct search, the matching drawer
        should be boosted to rank 1."""
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        _seed_strong_closet_for(
            palace,
            drawer_id="D1",
            source_file="fixture_D1.md",
            topics=["JWT auth tokens", "session expiry", "authentication service"],
        )
        result = _search("JWT auth tokens expiry", palace, n_results=3)
        ids = [h["source_file"] for h in result["results"]]
        assert ids, f"expected hybrid hits after seeding drawers+closets; got {result!r}"
        assert ids[0] == "fixture_D1.md"
        top = result["results"][0]
        assert top["matched_via"] == "drawer+closet"
        assert top["closet_boost"] > 0


# ── closet_boost metadata ────────────────────────────────────────────────


class TestClosetMetadata:
    def test_closet_preview_exposed_when_boosted(self, tmp_path):
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        _seed_strong_closet_for(
            palace,
            drawer_id="D1",
            source_file="fixture_D1.md",
            topics=["JWT auth tokens", "session expiry", "authentication service"],
        )
        result = _search("JWT auth tokens expiry", palace, n_results=2)
        top = result["results"][0]
        assert top["source_file"] == "fixture_D1.md"
        assert top["matched_via"] == "drawer+closet"
        assert top["closet_boost"] > 0
        assert "closet_preview" in top

    def test_drawer_only_hits_have_no_closet_preview(self, tmp_path):
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        # No closets
        result = _search("TanStack Query", palace, n_results=2)
        assert result["results"]
        for h in result["results"]:
            assert h["matched_via"] == "drawer"
            assert "closet_preview" not in h
            assert h["closet_boost"] == 0.0


# ── source_file filter scopes both drawer and closet queries (#1815) ──────


class TestSourceFileFilter:
    def test_source_file_filter_excludes_other_sources(self, tmp_path):
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        result = _search(
            "Kafka consumer rebalance timeout",
            palace,
            n_results=5,
            source_file="fixture_D4.md",
        )
        ids = [h["source_file"] for h in result["results"]]
        assert ids, "the matching source_file drawer should be returned"
        assert set(ids) == {"fixture_D4.md"}

    def test_source_file_filter_overrides_closet_boost_for_other_source(self, tmp_path):
        # A strong closet pointing at D1 must NOT leak D1 in when the search
        # is scoped to a different source_file — the where clause is applied
        # to the closet query too, not just the drawer query.
        palace = str(tmp_path / "palace")
        _seed_drawers(palace)
        _seed_strong_closet_for(
            palace,
            drawer_id="D1",
            source_file="fixture_D1.md",
            topics=["Kafka queue tuning", "consumer rebalance config"],
        )
        result = _search(
            "Kafka consumer rebalance",
            palace,
            n_results=5,
            source_file="fixture_D4.md",
        )
        ids = [h["source_file"] for h in result["results"]]
        assert "fixture_D1.md" not in ids
        assert set(ids) <= {"fixture_D4.md"}


@pytest.mark.parametrize("fusion", ["weighted_linear", "rrf"])
def test_hybrid_rank_breaks_score_ties_by_authored_at(fusion):
    """Identical-content hits get identical vector + BM25 scores; the tie must break
    toward the more recently authored drawer, not arbitrary backend order."""
    older = {
        "text": "alpha beta gamma",
        "distance": 0.2,
        "metadata": {"authored_at": "2026-06-21T10:00:00.000Z"},
    }
    newer = {
        "text": "alpha beta gamma",
        "distance": 0.2,
        "metadata": {"authored_at": "2026-06-27T10:00:00.000Z"},
    }
    # Input order puts the older drawer first; the tiebreak should reorder it.
    results = [older, newer]
    _hybrid_rank(results, "alpha beta gamma", fusion=fusion)
    assert results[0]["metadata"]["authored_at"] == "2026-06-27T10:00:00.000Z"
    assert results[1]["metadata"]["authored_at"] == "2026-06-21T10:00:00.000Z"


def test_hybrid_rank_tiebreak_compares_timestamp_instants():
    for nested in (False, True):
        results = []
        for timestamp in ("2026-09-09T08:00:00Z", "2026-09-09T01:00:00-09:00"):
            result = {"text": "alpha beta gamma", "distance": 0.2}
            metadata = {"authored_at": timestamp}
            result.update({"metadata": metadata} if nested else metadata)
            results.append(result)
        newer = results[1]

        _hybrid_rank(results, "alpha beta gamma")

        assert results[0] is newer


def test_hybrid_rank_tiebreak_handles_top_level_authored_at():
    """The search_memories path puts authored_at at the top level (no `metadata`
    nesting); the tie-break must read it there too."""
    older = {"text": "alpha beta gamma", "distance": 0.2, "authored_at": "2026-06-21T10:00:00.000Z"}
    newer = {"text": "alpha beta gamma", "distance": 0.2, "authored_at": "2026-06-27T10:00:00.000Z"}
    results = [older, newer]
    _hybrid_rank(results, "alpha beta gamma")
    assert results[0]["authored_at"] == "2026-06-27T10:00:00.000Z"
    assert results[1]["authored_at"] == "2026-06-21T10:00:00.000Z"


# ── configurable vector/BM25 blend weights (#2298) ───────────────────────
# The re-rank blend (vector vs BM25) used to be hardcoded 0.6/0.4. It now
# resolves MempalaceConfig().hybrid_rank_*_weight (env > config.json >
# default) through _resolve_hybrid_rank_weights, and _hybrid_rank accepts the
# weights as explicit params. These tests prove the whole chain is live and
# that a bad config value can never take a search down.


def test_resolve_hybrid_rank_weights_defaults_when_config_unset(monkeypatch):
    monkeypatch.delenv("MEMPALACE_HYBRID_VECTOR_WEIGHT", raising=False)
    monkeypatch.delenv("MEMPALACE_HYBRID_BM25_WEIGHT", raising=False)
    vector_weight, bm25_weight = _resolve_hybrid_rank_weights()
    assert (vector_weight, bm25_weight) == (0.6, 0.4)


def test_resolve_hybrid_rank_weights_honors_env(monkeypatch):
    monkeypatch.setenv("MEMPALACE_HYBRID_VECTOR_WEIGHT", "0.9")
    monkeypatch.setenv("MEMPALACE_HYBRID_BM25_WEIGHT", "0.1")
    vector_weight, bm25_weight = _resolve_hybrid_rank_weights()
    assert (vector_weight, bm25_weight) == (0.9, 0.1)


def test_resolve_hybrid_rank_weights_falls_back_when_config_raises(monkeypatch):
    """A config that blows up must not take a search down — resolver returns defaults."""

    class _Boom:
        def __init__(self):
            raise RuntimeError("config dir unreadable")

    monkeypatch.setattr(searcher_mod, "MempalaceConfig", _Boom)
    vector_weight, bm25_weight = _resolve_hybrid_rank_weights()
    assert (vector_weight, bm25_weight) == (0.6, 0.4)


def test_hybrid_rank_weights_change_the_blend_and_therefore_order():
    """The weight params must actually reach the blend, not just be accepted.

    A (distance 0.0 -> vector sim 1.0, no lexical overlap -> BM25 norm 0) vs B
    (distance 1.0 -> vector sim 0.0, matches the query -> BM25 norm 1.0).
    The vector-favoured default 0.6/0.4 gives A = 0.6, B = 0.4, so A wins; a
    BM25-favoured 0.1/0.9 gives A = 0.1, B = 0.9, so B wins. Same two
    candidates, same query, opposite winners - proof the configurable weights
    flow into _hybrid_rank's scored sort key rather than being accepted and
    ignored.
    """
    query = "quantum entanglement"
    # distance 0.0 keeps A inside the cosine [0, 2] range; distance 1.0 is
    # orthogonal (sim max(0, 1-1)=0), leaving B's whole score to BM25.
    a = {"text": "zebra quark", "distance": 0.0}
    b = {"text": "quantum entanglement", "distance": 1.0}

    default_order = [r["text"] for r in _hybrid_rank([dict(a), dict(b)], query)]
    assert default_order[0] == "zebra quark", "default 0.6/0.4 should favour the vector hit"

    custom_order = [
        r["text"]
        for r in _hybrid_rank([dict(a), dict(b)], query, vector_weight=0.1, bm25_weight=0.9)
    ]
    assert custom_order[0] == "quantum entanglement", (
        "a BM25-heavy blend must favour the lexical hit"
    )


def test_resolve_hybrid_rank_fusion_falls_back_when_config_raises(monkeypatch):
    """A broken config must not prevent search from using the stable default."""

    class _Boom:
        def __init__(self):
            raise RuntimeError("config dir unreadable")

    monkeypatch.setattr(searcher_mod, "MempalaceConfig", _Boom)
    assert _resolve_hybrid_rank_fusion() == "weighted_linear"


def test_resolve_hybrid_rank_settings_uses_one_config_instance(monkeypatch):
    instances = []

    class _Config:
        hybrid_rank_vector_weight = 0.7
        hybrid_rank_bm25_weight = 0.3
        hybrid_rank_fusion = "rrf"

        def __init__(self):
            instances.append(self)

    monkeypatch.setattr(searcher_mod, "MempalaceConfig", _Config)

    assert _resolve_hybrid_rank_settings() == (0.7, 0.3, "rrf")
    assert len(instances) == 1


def test_rrf_ordering_can_disagree_with_weighted_linear():
    query = "quantum entanglement"
    vector_hit = {"text": "zebra quark", "distance": 0.0}
    lexical_hit = {"text": query, "distance": 1.0}

    weighted = _hybrid_rank([dict(vector_hit), dict(lexical_hit)], query)
    rrf = _hybrid_rank([dict(vector_hit), dict(lexical_hit)], query, fusion="rrf")
    rrf_with_weights = _hybrid_rank(
        [dict(vector_hit), dict(lexical_hit)],
        query,
        vector_weight=100.0,
        bm25_weight=0.0,
        fusion="rrf",
    )

    assert weighted[0]["text"] == "zebra quark"
    # vector_hit = 1/(60+1); lexical_hit = 1/(60+2) + 1/(60+1).
    assert [result["text"] for result in rrf] == [query, "zebra quark"]
    assert [result["text"] for result in rrf_with_weights] == [query, "zebra quark"]


def test_rrf_vector_rank_includes_closet_boost():
    boosted = {"text": "alpha", "distance": 0.3, "closet_boost": 0.4}
    plain = {"text": "beta", "distance": 0.2}

    ranked = _hybrid_rank([plain, boosted], "unrelated", fusion="rrf")

    assert ranked[0] is boosted


def test_rrf_clamped_vector_ties_use_raw_distance():
    farther = {"text": "a", "distance": 1.9}
    nearer = {"text": "b", "distance": 1.1}

    ranked = _hybrid_rank([farther, nearer], "zz", fusion="rrf")

    assert ranked == [nearer, farther]


@pytest.mark.parametrize("strategy", ["vector", "union"])
def test_rrf_equal_vectors_let_the_stronger_keyword_match_win(tmp_path, monkeypatch, strategy):
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
    monkeypatch.setenv("MEMPALACE_HYBRID_FUSION", "rrf")
    monkeypatch.setattr(
        "mempalace.backends.embedding_wrapper._embed_texts", lambda *a, **kw: [[1, 0]]
    )
    palace = str(tmp_path / "palace")
    col = get_collection(palace, create=True)
    col.add(
        ids=["retry", "broker", "exact"],
        documents=["kafka retry", "kafka broker", "kafka timeout"],
        metadatas=[{"source_file": f"{i}.md"} for i in range(3)],
        # The distance rounds up to 0.2929. A union hit must use the same
        # precision as a vector hit to share its rank.
        embeddings=[[1.0, 1.0]] * 3,
    )

    result = search_memories("kafka timeout", palace, n_results=1, candidate_strategy=strategy)

    assert result["results"][0]["drawer_id"] == "exact"
    assert "_sort_key" not in result["results"][0]


def test_rrf_distinct_vector_distances_that_round_alike_keep_their_order():
    nearer = {"text": "kafka", "distance": 0.2, "_sort_key": 0.20001}
    farther = {
        "text": "kafka",
        "distance": 0.2,
        "_sort_key": 0.20004,
        "authored_at": "2026-06-27T10:00:00Z",
    }

    ranked = _hybrid_rank([nearer, farther], "kafka", fusion="rrf")

    assert ranked == [nearer, farther]


def test_rrf_equal_vectors_share_competition_rank(monkeypatch):
    monkeypatch.setattr(searcher_mod, "bm25_scores", lambda *args, **kwargs: [2.0, 1.0, 3.0])
    first = {"text": "first", "distance": 0.1}
    tied = {"text": "tied", "distance": 0.1}
    farther = {"text": "farther", "distance": 0.2}

    ranked = _hybrid_rank([first, tied, farther], "query", fusion="rrf")

    # Vector ranks 1, 1, 3 and BM25 ranks 2, 3, 1. The last two have the
    # same reciprocal sum, so the closer one wins the distance tie-break.
    assert ranked == [first, tied, farther]


def test_rrf_equal_bm25_scores_share_competition_rank(monkeypatch):
    monkeypatch.setattr(searcher_mod, "bm25_scores", lambda *args, **kwargs: [2.0, 2.0, 1.0])
    vector_first = {"text": "first", "distance": 0.1}
    bm25_tied = {"text": "tied", "distance": 0.3}
    vector_second = {"text": "second", "distance": 0.2}

    ranked = _hybrid_rank(
        [vector_first, bm25_tied, vector_second],
        "query",
        fusion="rrf",
    )

    # BM25 ranks are 1, 1, 3, so the second tied candidate outranks the
    # candidate with vector rank 2 and BM25 rank 3.
    assert ranked == [vector_first, bm25_tied, vector_second]


def test_rrf_candidate_with_no_distance_has_no_vector_rank():
    query = "quantum entanglement"
    vector_only = {"text": "zebra quark", "distance": 0.0}
    bm25_only = {"text": query, "distance": None}

    ranked = _hybrid_rank([dict(vector_only), dict(bm25_only)], query, fusion="rrf")

    # Each candidate receives exactly 1/(60+1); the existing distance tie-break
    # keeps the vector candidate first. Giving distance=None a vector rank would
    # instead put the BM25-only candidate first.
    assert [result["text"] for result in ranked] == ["zebra quark", query]


def test_rrf_candidate_with_zero_bm25_has_no_bm25_rank():
    query = "quantum entanglement"
    vector_only = {"text": "zebra quark", "distance": 0.0}
    combined = {"text": query, "distance": 1.0}

    ranked = _hybrid_rank([dict(vector_only), dict(combined)], query, fusion="rrf")

    # combined = 1/(60+2) + 1/(60+1), while vector_only = 1/(60+1).
    # Assigning a BM25 rank to the zero-score candidate would make them tie.
    assert [result["text"] for result in ranked] == [query, "zebra quark"]


def test_hybrid_rank_default_matches_explicit_weighted_linear():
    results = [
        {"text": "zebra quark", "distance": 0.0},
        {"text": "quantum entanglement", "distance": 1.0},
    ]

    implicit = _hybrid_rank([dict(result) for result in results], "quantum entanglement")
    explicit = _hybrid_rank(
        [dict(result) for result in results],
        "quantum entanglement",
        fusion="weighted_linear",
    )

    assert implicit == explicit


def test_hybrid_rank_normalizes_fusion_and_rejects_unknown_values():
    result = {"text": "alpha", "distance": 0.2}

    assert _hybrid_rank([result], "alpha", fusion=" RrF ") == [result]
    with pytest.raises(ValueError, match="fusion must be one of"):
        _hybrid_rank([result], "alpha", fusion="bogus")


# ── default-fusion parity ─────────────────────────────────────────────────
# ``_reference_weighted_linear_rank`` is the re-rank exactly as it stood before
# the fusion setting existed. The default (and explicit ``weighted_linear``)
# must reproduce it bit for bit: same scores, same order, same bm25_score.


def _reference_weighted_linear_rank(results, query, vector_weight, bm25_weight, metric):
    import math

    from mempalace.lexical import bm25_scores
    from mempalace.search_util import (
        _boosted_cosine_distance,
        _distance_to_similarity,
        _metric_scale_distance,
    )
    from mempalace.timeutil import recency_key

    if not results:
        return results
    docs = [r.get("text", "") for r in results]
    bm25_raw = bm25_scores(query, docs, stop_words=frozenset())
    max_bm25 = max(bm25_raw) if bm25_raw else 0.0
    bm25_norm = [s / max_bm25 for s in bm25_raw] if max_bm25 > 0 else [0.0] * len(bm25_raw)
    scored = []
    for r, raw, norm in zip(results, bm25_raw, bm25_norm):
        distance = r.get("distance")
        boost = r.get("closet_boost") or 0.0
        if boost and distance is not None:
            boosted = _boosted_cosine_distance(distance, boost, metric)
            distance = _metric_scale_distance(boosted, metric)
        vec_sim = _distance_to_similarity(distance, metric)
        r["bm25_score"] = round(raw, 3)
        scored.append((vector_weight * vec_sim + bm25_weight * norm, r))
    scored.sort(
        key=lambda pair: (
            pair[0],
            -pair[1]["distance"] if pair[1].get("distance") is not None else -math.inf,
            recency_key(
                pair[1].get("authored_at") or pair[1].get("metadata", {}).get("authored_at")
            ),
        ),
        reverse=True,
    )
    results[:] = [r for _, r in scored]
    return results


def _random_candidates(rng, metric):
    words = ["auth", "jwt", "token", "kafka", "timeout", "postgres", "query", "zebra"]
    candidates = []
    for index in range(rng.randint(1, 12)):
        text = " ".join(rng.choice(words) for _ in range(rng.randint(0, 6)))
        if metric == "ip":
            distance = rng.choice([None, round(rng.uniform(-0.5, 1.5), 2)])
        else:
            distance = rng.choice([None, round(rng.uniform(0.0, 2.0), 2), 0.5])
        candidate = {"id": index, "text": text, "distance": distance}
        if rng.random() < 0.3:
            candidate["closet_boost"] = rng.choice([0.1, 0.4])
        if rng.random() < 0.3:
            candidate["authored_at"] = rng.choice(
                ["2026-06-21T10:00:00Z", "2026-06-27T10:00:00Z", "2026-06-27T12:00:00+02:00"]
            )
        candidates.append(candidate)
    return candidates


@pytest.mark.parametrize("metric", ["cosine", "l2", "ip"])
@pytest.mark.parametrize("weights", [{}, {"vector_weight": 0.2, "bm25_weight": 0.8}])
@pytest.mark.parametrize("fusion", [{}, {"fusion": "weighted_linear"}])
def test_default_fusion_is_bit_identical_to_the_pre_setting_rank(metric, weights, fusion):
    import copy
    import random

    rng = random.Random(f"{metric}-{sorted(weights.items())}-{sorted(fusion.items())}")
    query = "auth token timeout"
    for _ in range(200):
        candidates = _random_candidates(rng, metric)
        expected = _reference_weighted_linear_rank(
            copy.deepcopy(candidates),
            query,
            weights.get("vector_weight", 0.6),
            weights.get("bm25_weight", 0.4),
            metric,
        )
        actual = _hybrid_rank(copy.deepcopy(candidates), query, metric=metric, **weights, **fusion)
        assert actual == expected


def test_resolved_default_settings_are_the_pre_setting_blend(monkeypatch, tmp_path):
    for name in (
        "MEMPALACE_HYBRID_VECTOR_WEIGHT",
        "MEMPALACE_HYBRID_BM25_WEIGHT",
        "MEMPALACE_HYBRID_FUSION",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    settings = _resolve_hybrid_rank_settings()
    assert settings == (0.6, 0.4, "weighted_linear")
    assert [type(value) for value in settings] == [float, float, str]


def test_rrf_scores_are_the_reciprocal_rank_sum():
    """Each candidate scores 1/(60 + vector rank) + 1/(60 + BM25 rank)."""
    query = "kafka timeout"
    candidates = [
        {"text": "kafka", "distance": 0.1},  # vector 1, BM25 2
        {"text": "unrelated words", "distance": 0.2},  # vector 2, no BM25
        {"text": "kafka timeout", "distance": 0.9},  # vector 3, BM25 1
    ]
    ranked = _hybrid_rank([dict(c) for c in candidates], query, fusion="rrf")

    # kafka = 1/61 + 1/62 = 0.03252; kafka timeout = 1/63 + 1/61 = 0.03227;
    # unrelated = 1/62 = 0.01613.
    assert [r["text"] for r in ranked] == ["kafka", "kafka timeout", "unrelated words"]
    assert all("bm25_score" in r for r in ranked)


# ── an unknown fusion strategy is a clear error, never a silent default ──


def test_resolve_hybrid_rank_settings_raises_on_unknown_fusion(monkeypatch):
    from mempalace.config import InvalidHybridRankFusionError

    monkeypatch.setenv("MEMPALACE_HYBRID_FUSION", "rff")
    with pytest.raises(InvalidHybridRankFusionError, match="MEMPALACE_HYBRID_FUSION='rff'"):
        _resolve_hybrid_rank_settings()
    # The weights alone still resolve: only the fusion choice is unusable.
    assert _resolve_hybrid_rank_weights() == (0.6, 0.4)


def test_search_memories_reports_an_unknown_fusion(tmp_path, monkeypatch):
    palace = str(tmp_path / "palace")
    _seed_drawers(palace)
    monkeypatch.setenv("MEMPALACE_HYBRID_FUSION", "rff")

    result = search_memories("Kafka rebalance timeout", palace, n_results=3)

    assert result["results"] == []
    assert result["error"] == (
        "MEMPALACE_HYBRID_FUSION='rff' is not a hybrid-rank fusion strategy; "
        "use one of: rrf, weighted_linear"
    )
    assert "weighted_linear" in result["hint"]


def test_cli_search_reports_an_unknown_fusion(tmp_path, monkeypatch, capsys):
    palace = str(tmp_path / "palace")
    _seed_drawers(palace)
    monkeypatch.setenv("MEMPALACE_HYBRID_FUSION", "rff")

    with pytest.raises(searcher_mod.SearchError, match="MEMPALACE_HYBRID_FUSION='rff'"):
        searcher_mod.search("Kafka rebalance timeout", palace, n_results=3)
    assert "MEMPALACE_HYBRID_FUSION='rff'" in capsys.readouterr().err


@pytest.mark.parametrize("fusion", ["weighted_linear", "rrf"])
def test_search_memories_ranks_with_each_strategy(tmp_path, monkeypatch, fusion):
    palace = str(tmp_path / "palace")
    _seed_drawers(palace)
    monkeypatch.setenv("MEMPALACE_HYBRID_FUSION", fusion)
    seen = []
    real_hybrid_rank = searcher_mod._hybrid_rank

    def _spy(*args, **kwargs):
        seen.append(kwargs.get("fusion"))
        return real_hybrid_rank(*args, **kwargs)

    monkeypatch.setattr(searcher_mod, "_hybrid_rank", _spy)
    result = _search("Kafka rebalance timeout", palace, n_results=3)

    assert "error" not in result
    assert "fixture_D4.md" in [h["source_file"] for h in result["results"]]
    assert seen and set(seen) == {fusion}
