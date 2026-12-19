"""Tests for metadata_filter (#3168) and matches_where <-> ChromaDB parity."""

from __future__ import annotations

import random
import uuid

import chromadb
import pytest

from mempalace.backends._filters import matches_where
from mempalace.search_util import build_where_filter
from mempalace.searcher import search_memories


class TestBuildWhereFilterMetadataFilter:
    def test_none_and_empty_are_noop(self):
        assert build_where_filter(metadata_filter=None) == {}
        assert build_where_filter(metadata_filter={}) == {}
        assert build_where_filter(room="r1", metadata_filter=None) == {"room": "r1"}
        assert build_where_filter(room="r1", metadata_filter={}) == {"room": "r1"}

    def test_single_metadata_clause_no_singleton_and(self):
        w = build_where_filter(metadata_filter={"corridor": "release-v1"})
        assert w == {"corridor": "release-v1"}
        assert "$and" not in w

    def test_single_operator_clause(self):
        w = build_where_filter(metadata_filter={"status": {"$ne": "retired"}})
        assert w == {"status": {"$ne": "retired"}}

    def test_multi_key_metadata_splits_into_and(self):
        w = build_where_filter(metadata_filter={"corridor": "release-v1", "status": "active"})
        assert "$and" in w
        assert {"corridor": "release-v1"} in w["$and"]
        assert {"status": "active"} in w["$and"]
        assert len(w["$and"]) == 2

    def test_merges_with_structural_filters(self):
        w = build_where_filter(
            wing="alpha",
            room="decisions",
            metadata_filter={"corridor": "c1", "status": {"$ne": "retired"}},
            known=frozenset({"alpha"}),
        )
        assert "$and" in w
        assert {"room": "decisions"} in w["$and"]
        assert {"corridor": "c1"} in w["$and"]
        assert {"status": {"$ne": "retired"}} in w["$and"]
        assert any("wing" in c for c in w["$and"])

    def test_collision_with_explicit_structural_arg_raises(self):
        with pytest.raises(ValueError):
            build_where_filter(wing="alpha", metadata_filter={"wing": "beta"})
        with pytest.raises(ValueError):
            build_where_filter(room="r1", metadata_filter={"room": "r2"})
        with pytest.raises(ValueError):
            build_where_filter(source_file="a.md", metadata_filter={"source_file": "b.md"})

    def test_empty_in_or_nin_raises_value_error(self):
        with pytest.raises(ValueError):
            build_where_filter(metadata_filter={"status": {"$in": []}})
        with pytest.raises(ValueError):
            build_where_filter(metadata_filter={"status": {"$nin": []}})

    def test_non_list_in_or_nin_raises_value_error(self):
        with pytest.raises(ValueError):
            build_where_filter(metadata_filter={"status": {"$in": "active"}})

    def test_invalid_metadata_filter_shapes_raise(self):
        with pytest.raises(ValueError):
            build_where_filter(metadata_filter={"$and": [{"a": 1}]})
        with pytest.raises(ValueError):
            build_where_filter(metadata_filter={"status": {}})
        with pytest.raises(ValueError):
            build_where_filter(metadata_filter={"year": {"$gte": 2020, "$lte": 2025}})


class TestMatchesWhereChromaParity:
    def test_bool_and_int_stay_distinct(self):
        assert matches_where({"pinned": True}, {"pinned": True}) is True
        assert matches_where({"pinned": 1}, {"pinned": True}) is False
        assert matches_where({"pinned": True}, {"pinned": 1}) is False
        assert matches_where({"pinned": 1}, {"pinned": 1}) is True
        assert matches_where({"pinned": 1}, {"pinned": {"$ne": True}}) is True
        assert matches_where({"pinned": True}, {"pinned": {"$ne": True}}) is False
        assert matches_where({"pinned": 1}, {"pinned": {"$in": [True]}}) is False
        assert matches_where({"pinned": True}, {"pinned": {"$in": [1]}}) is False

    def test_bool_never_matches_range_ops(self):
        assert matches_where({"pinned": True}, {"pinned": {"$gte": 0}}) is False
        assert matches_where({"pinned": 1}, {"pinned": {"$gte": True}}) is False

    def test_float_operand_against_stored_int_matches_chroma_truncation(self):
        assert matches_where({"y": 2024}, {"y": {"$gte": 2024.5}}) is True
        assert matches_where({"y": 2024}, {"y": {"$gte": 2024.99}}) is True
        assert matches_where({"y": 2024}, {"y": {"$eq": 2024.5}}) is True
        # Int operand against stored float compares normally
        assert matches_where({"y": 2024.5}, {"y": {"$gte": 2025}}) is False
        assert matches_where({"y": 2024.5}, {"y": {"$gte": 2024}}) is True

    def test_missing_key_semantics_for_ne_and_nin(self):
        assert matches_where({}, {"status": {"$ne": "retired"}}) is True
        assert matches_where({}, {"status": {"$nin": ["retired"]}}) is True
        assert matches_where({}, {"status": "active"}) is False
        assert matches_where({}, {"status": {"$in": ["active"]}}) is False

    @pytest.mark.parametrize("seed", [7, 11])
    def test_randomized_parity_against_chroma_ephemeral_client(self, seed):
        """Fuzz matches_where against ChromaDB's own col.get(where=...) (500 filters/seed)."""
        rng = random.Random(seed)
        client = chromadb.EphemeralClient()
        col = client.create_collection(name=f"parity_{seed}_{uuid.uuid4().hex[:8]}")

        rows = {
            "T": {"pinned": True, "y": 2024, "tag": "alpha", "score": 1.5},
            "F": {"pinned": False, "y": 2023, "tag": "beta", "score": 0.5},
            "one": {"pinned": 1, "y": 2025, "tag": "alpha", "score": 2.0},
            "zero": {"pinned": 0, "y": 2024, "tag": "gamma", "score": 0.0},
            "y2024": {"y": 2024, "tag": "delta"},
            "floaty": {"y": 2024.5, "score": 1.25, "tag": "beta"},
            "sparse": {"tag": "only"},
        }
        col.add(
            ids=list(rows.keys()),
            documents=[f"doc {k}" for k in rows],
            embeddings=[[float(i + 1), 0.1, 0.2] for i in range(len(rows))],
            metadatas=list(rows.values()),
        )

        keys = ["pinned", "y", "tag", "score", "missing_key"]
        scalars = [True, False, 0, 1, 2024, 2024.5, 2024.99, 2025, 1.5, "alpha", "beta", "only"]
        num_scalars = [0, 1, 2023, 2024, 2024.5, 2024.99, 2025, 0.5, 1.5]

        def rand_leaf():
            k = rng.choice(keys)
            mode = rng.choice(["bare", "$eq", "$ne", "$in", "$nin", "$gt", "$gte", "$lt", "$lte"])
            if mode == "bare":
                return {k: rng.choice(scalars)}
            if mode in ("$eq", "$ne"):
                return {k: {mode: rng.choice(scalars)}}
            if mode in ("$in", "$nin"):
                pool = rng.sample(scalars, k=rng.randint(1, 3))
                return {k: {mode: pool}}
            return {k: {mode: rng.choice(num_scalars)}}

        def rand_where(depth=0):
            if depth >= 2 or rng.random() < 0.55:
                return rand_leaf()
            op = rng.choice(["$and", "$or"])
            return {op: [rand_where(depth + 1) for _ in range(rng.randint(2, 3))]}

        mismatches = []
        for _ in range(250):
            w = rand_where()
            try:
                chroma_ids = set(col.get(where=w)["ids"])
            except Exception:
                continue
            local_ids = {rid for rid, meta in rows.items() if matches_where(meta, w)}
            if chroma_ids != local_ids:
                mismatches.append((w, chroma_ids, local_ids))

        assert not mismatches, f"Found {len(mismatches)} Chroma parity mismatches: {mismatches[:3]}"


class TestSearchMemoriesMetadataFilter:
    @pytest.fixture
    def palace_dir(self, tmp_path):
        palace_path = str(tmp_path / "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection(name="mempalace_drawers")
        col.add(
            ids=["d_active_c1", "d_retired_c1", "d_active_c2", "d_legacy_c1"],
            documents=[
                "quantum lattice calibration procedure for release one",
                "quantum lattice calibration old retired notes for release one",
                "quantum lattice calibration procedure for release two",
                "quantum lattice calibration legacy archive without status field",
            ],
            metadatas=[
                {"wing": "proj", "room": "notes", "corridor": "c1", "status": "active"},
                {"wing": "proj", "room": "notes", "corridor": "c1", "status": "retired"},
                {"wing": "proj", "room": "notes", "corridor": "c2", "status": "active"},
                {"wing": "proj", "room": "notes", "corridor": "c1"},
            ],
        )
        # Add a closet without corridor/status metadata to verify closet boost doesn't break
        closets = client.get_or_create_collection(name="mempalace_closets")
        closets.add(
            ids=["cl_1"],
            documents=["quantum lattice calibration -> d_active_c1"],
            metadatas=[{"wing": "proj", "room": "notes"}],
        )
        return palace_path

    def test_vector_and_vector_disabled_parity_exact_match(self, palace_dir):
        vec = search_memories(
            "quantum lattice calibration",
            palace_path=palace_dir,
            wing="proj",
            metadata_filter={"corridor": "c1", "status": "active"},
            n_results=5,
        )
        bm25 = search_memories(
            "quantum lattice calibration",
            palace_path=palace_dir,
            wing="proj",
            metadata_filter={"corridor": "c1", "status": "active"},
            n_results=5,
            vector_disabled=True,
        )
        vec_ids = {r["drawer_id"] for r in vec["results"]}
        bm25_ids = {r["drawer_id"] for r in bm25["results"]}
        assert vec_ids == {"d_active_c1"}
        assert bm25_ids == {"d_active_c1"}

    def test_vector_and_vector_disabled_parity_ne_keeps_missing_key(self, palace_dir):
        vec = search_memories(
            "quantum lattice calibration",
            palace_path=palace_dir,
            wing="proj",
            metadata_filter={"corridor": "c1", "status": {"$ne": "retired"}},
            n_results=5,
        )
        bm25 = search_memories(
            "quantum lattice calibration",
            palace_path=palace_dir,
            wing="proj",
            metadata_filter={"corridor": "c1", "status": {"$ne": "retired"}},
            n_results=5,
            vector_disabled=True,
        )
        vec_ids = {r["drawer_id"] for r in vec["results"]}
        bm25_ids = {r["drawer_id"] for r in bm25["results"]}
        assert vec_ids == {"d_active_c1", "d_legacy_c1"}
        assert bm25_ids == {"d_active_c1", "d_legacy_c1"}

    def test_lexical_and_union_strategies_honor_metadata_filter(self, palace_dir):
        lex = search_memories(
            "quantum lattice calibration",
            palace_path=palace_dir,
            wing="proj",
            metadata_filter={"corridor": "c2"},
            n_results=5,
            candidate_strategy="lexical",
        )
        union = search_memories(
            "quantum lattice calibration",
            palace_path=palace_dir,
            wing="proj",
            metadata_filter={"corridor": "c2"},
            n_results=5,
            candidate_strategy="union",
        )
        assert {r["drawer_id"] for r in lex["results"]} == {"d_active_c2"}
        assert {r["drawer_id"] for r in union["results"]} == {"d_active_c2"}

    def test_invalid_metadata_filter_fails_equally_on_vector_and_bm25(self, palace_dir):
        with pytest.raises(ValueError):
            search_memories(
                "quantum",
                palace_path=palace_dir,
                metadata_filter={"status": {"$in": []}},
            )
        with pytest.raises(ValueError):
            search_memories(
                "quantum",
                palace_path=palace_dir,
                metadata_filter={"status": {"$in": []}},
                vector_disabled=True,
            )
