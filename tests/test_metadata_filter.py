"""Tests for metadata_filter (#3168) and matches_where <-> ChromaDB parity."""

from __future__ import annotations

import random
import sqlite3
import uuid

import chromadb
import pytest

from mempalace.backends import PalaceRef, chroma_sqlite, sqlite_exact
from mempalace.backends._filters import matches_where
from mempalace.metadata_types import BOOKKEEPING_WHERE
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
        """Fuzz matches_where against ChromaDB's own col.get(where=...) (250 filters/seed)."""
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
        compared = 0
        for _ in range(250):
            w = rand_where()
            try:
                chroma_ids = set(col.get(where=w)["ids"])
            except Exception:
                continue
            compared += 1
            local_ids = {rid for rid, meta in rows.items() if matches_where(meta, w)}
            if chroma_ids != local_ids:
                mismatches.append((w, chroma_ids, local_ids))

        # Filters Chroma rejects are skipped; most must still be compared.
        assert compared >= 125, f"only {compared} of 250 filters were compared"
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


# Shapes ChromaDB rejects, or answers differently from ``matches_where``.
INVALID_OPERANDS = [
    {"date": {"$gte": "2026-01-01"}},
    {"pinned": {"$gte": True}},
    {"y": {"$gt": None}},
    {"status": None},
    {"status": {"$eq": None}},
    {"status": {"$ne": None}},
    {"status": ["a"]},
    {"status": {"$eq": ["a"]}},
    {"status": {"$in": ["active", 1]}},
    {"status": {"$in": ["active", None]}},
    {"y": {"$in": [1, 2024.5]}},
    {"pinned": {"$in": [True, 1]}},
    {"y": {"$foo": 1}},
    {"y": {"$lt": float("inf")}},
    {"y": {"$gt": float("nan")}},
    {"y": float("inf")},
    {"y": {"$in": [1.5, float("nan")]}},
    {"y": 2**63},
    {"status": {"$contains": "act"}},
    {"status": {"$not_contains": "act"}},
]


@pytest.fixture(scope="module")
def invalid_palace(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("invalid") / "palace")
    col = chromadb.PersistentClient(path=path).create_collection("mempalace_drawers")
    col.add(
        ids=["d1"],
        documents=["quantum lattice"],
        embeddings=[[1.0, 0.0]],
        metadatas=[{"wing": "proj", "status": "active", "y": 2024, "date": "2026-02-01"}],
    )
    return path


class TestInvalidOperandsRaise:
    @pytest.mark.parametrize("vector_disabled", [False, True])
    @pytest.mark.parametrize("bad", INVALID_OPERANDS, ids=repr)
    def test_rejected_on_every_path(self, invalid_palace, bad, vector_disabled):
        with pytest.raises(ValueError, match="metadata_filter"):
            search_memories(
                "quantum",
                palace_path=invalid_palace,
                metadata_filter=bad,
                vector_disabled=vector_disabled,
            )

    @pytest.mark.parametrize(
        "good",
        [
            {"status": "active"},
            {"pinned": True},
            {"y": 2024.5},
            {"y": {"$gte": 2024}},
            {"y": {"$lt": 2024.5}},
            {"y": {"$in": [2023, 2024]}},
            {"pinned": {"$in": [True, False]}},
            {"status": {"$nin": ["a", "b"]}},
        ],
        ids=repr,
    )
    def test_accepted_shapes_are_passed_through(self, good):
        assert build_where_filter(metadata_filter=good) == good

    def test_non_finite_operand_does_not_crash_matches_where(self):
        assert matches_where({"y": 1}, {"y": {"$lt": float("inf")}}) is True
        assert matches_where({"y": 1}, {"y": float("nan")}) is False


SELECTIVE_ROWS = 700


@pytest.fixture(scope="module")
def selective_palace(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("selective") / "palace")
    col = chromadb.PersistentClient(path=path).create_collection("mempalace_drawers")
    col.add(
        ids=[f"d{i:04d}" for i in range(SELECTIVE_ROWS)],
        documents=[f"quantum lattice calibration {i}" for i in range(SELECTIVE_ROWS)],
        embeddings=[[1.0, float(i)] for i in range(SELECTIVE_ROWS)],
        # The matching drawers are the oldest: last in every candidate order.
        metadatas=[
            {
                "wing": "proj",
                "status": "active" if i < 5 else "retired",
                "filed_at": "2026-03-01T12:00:00",
            }
            for i in range(SELECTIVE_ROWS)
        ],
    )
    return path


class TestSelectiveFilterWithVectorDisabled:
    """The filter must run before the candidate cut, not on what survives it."""

    ACTIVE = {f"d{i:04d}" for i in range(5)}

    def _search(self, selective_palace, query="quantum lattice", **kwargs):
        kwargs.setdefault("metadata_filter", {"status": "active"})
        kwargs.setdefault("n_results", 10)
        return search_memories(query, palace_path=selective_palace, vector_disabled=True, **kwargs)

    # "is a" has no usable full-text token, so it takes the recency branch.
    @pytest.mark.parametrize("query", ["quantum lattice", "is a"])
    @pytest.mark.parametrize("wing", ["proj", None])
    def test_finds_matches_outside_the_first_500(self, selective_palace, query, wing):
        out = self._search(selective_palace, query, wing=wing)
        assert {r["drawer_id"] for r in out["results"]} == self.ACTIVE
        assert "candidates_truncated" not in out

    def test_recency_fallback_when_full_text_fails(self, selective_palace, monkeypatch):
        import mempalace.searcher as searcher

        def broken(*args, **kwargs):
            raise sqlite3.OperationalError("fts unavailable")

        monkeypatch.setattr(searcher, "_pick_fts_candidates", broken)
        out = self._search(selective_palace)
        assert {r["drawer_id"] for r in out["results"]} == self.ACTIVE

    def test_pool_stays_capped_when_many_rows_match(self, selective_palace):
        out = self._search(selective_palace, metadata_filter={"status": "retired"})
        assert out["total_before_filter"] == 500
        assert len(out["results"]) == 10

    def test_window_truncation_describes_the_filtered_pool(self, selective_palace):
        few = self._search(selective_palace, since="2026-01-01")
        assert {r["drawer_id"] for r in few["results"]} == self.ACTIVE
        assert "date_filter_pool_truncated" not in few
        many = self._search(
            selective_palace, since="2026-01-01", metadata_filter={"status": "retired"}
        )
        assert many["date_filter_pool_truncated"] is True

    def test_exhausted_read_budget_is_reported(self, selective_palace, monkeypatch):
        monkeypatch.setattr(chroma_sqlite, "_FTS_SCAN_CAP", 50)
        monkeypatch.setattr(chroma_sqlite, "_FTS_CONTINUATION_BUDGET", 60)
        out = self._search(selective_palace, metadata_filter={"status": "missing"})
        assert out["results"] == []
        assert out["candidates_truncated"] is True

    def test_substring_matches_past_the_ranked_window_are_reported(
        self, selective_palace, monkeypatch
    ):
        # "quant" only matches inside "quantum", so the whole-word continuation
        # skips every row past the ranked window without exhausting its budget.
        monkeypatch.setattr(chroma_sqlite, "_FTS_SCAN_CAP", 50)
        out = self._search(selective_palace, "quant", metadata_filter={"status": "missing"})
        assert out["results"] == []
        assert out["candidates_truncated"] is True


class TestSqliteExactParity:
    ROWS = {
        "true": {"source_file": "a", "v": True},
        "false": {"source_file": "a", "v": False},
        "one": {"source_file": "a", "v": 1},
        "zero": {"source_file": "a", "v": 0},
        "one_f": {"source_file": "b", "v": 1.0},
        "y2024": {"source_file": "b", "v": 2024},
        "y2024_5": {"source_file": "b", "v": 2024.5},
        "text": {"source_file": "b", "v": "1"},
        "none": {"source_file": "b"},
    }

    @pytest.fixture
    def col(self, tmp_path):
        backend = sqlite_exact.SQLiteExactBackend()
        col = backend.get_collection(
            palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
            collection_name="mempalace_drawers",
            create=True,
        )
        col.add(
            ids=list(self.ROWS),
            documents=list(self.ROWS),
            metadatas=list(self.ROWS.values()),
            embeddings=[[1.0, 0.0]] * len(self.ROWS),
        )
        yield col
        backend.close_palace(str(tmp_path))

    @pytest.mark.parametrize(
        "clause",
        [
            *[
                {"v": v}
                for v in (True, False, 1, 0, 1.0, 0.0, 2024, 2024.0, 2024.5, 0.5, -0.5, "1")
            ],
            {"v": {"$eq": True}},
            {"v": {"$eq": 2024.5}},
            {"v": {"$in": [True, False]}},
            {"v": {"$in": [0, 1]}},
            {"v": {"$in": [1, 2024]}},
            {"v": {"$in": [2024.5, 7.5]}},
            {"v": {"$ne": True}},
        ],
        ids=repr,
    )
    def test_get_agrees_with_chroma(self, col, clause):
        chroma = chromadb.EphemeralClient().create_collection(f"exact_{uuid.uuid4().hex[:8]}")
        chroma.add(
            ids=list(self.ROWS),
            documents=list(self.ROWS),
            metadatas=list(self.ROWS.values()),
            embeddings=[[1.0, 0.0]] * len(self.ROWS),
        )
        for where in (clause, {"$and": [{"source_file": "b"}, clause]}):
            assert set(col.get(where=where).ids) == set(chroma.get(where=where)["ids"]), where

    def test_mixed_type_list_and_oversized_int(self, col):
        assert set(col.get(where={"v": {"$in": [True, 0, "1"]}}).ids) == {"true", "zero", "text"}
        assert col.get(where={"v": 2**70}).ids == []

    @pytest.mark.parametrize(
        "where",
        [
            {"$and": [{"source_file": "a"}, {"v": True}]},
            {"$and": [{"source_file": "a"}, {"v": 0}]},
            {"$and": [{"source_file": "a"}, {"v": {"$in": [0, 1]}}]},
            BOOKKEEPING_WHERE,
        ],
        ids=repr,
    )
    def test_bool_and_zero_one_filters_stay_in_sql(self, col, monkeypatch, where):
        decoded = []
        original = sqlite_exact.decode_record

        def counted(document, metadata):
            decoded.append(1)
            return original(document, metadata)

        monkeypatch.setattr(sqlite_exact, "decode_record", counted)
        ids = col.get(where=where, include=["metadatas"]).ids
        assert len(decoded) == len(ids)

    def test_flag_clause_keeps_the_source_file_index(self, tmp_path, col):
        sql, params = sqlite_exact._equality_where_sql(
            {"$and": [{"source_file": "a"}, {"v": 0}]}, locus_columns=True
        )
        (db,) = [p for p in tmp_path.rglob("*.sqlite3")]
        conn = sqlite3.connect(db)
        try:
            plan = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM documents WHERE collection_id = ? AND {sql}",
                [1, *params],
            ).fetchall()
        finally:
            conn.close()
        assert any(sqlite_exact._SOURCE_FILE_INDEX in row[-1] for row in plan), plan
