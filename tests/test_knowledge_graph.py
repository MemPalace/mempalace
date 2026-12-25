"""
test_knowledge_graph.py — Tests for the temporal knowledge graph.

Covers: entity CRUD, triple CRUD, temporal queries, invalidation,
timeline, stats, and edge cases (duplicate triples, ID collisions),
multi-process locking, the SQLite retry decorator, and connection pragmas.
"""

import gc
import json
import multiprocessing
import sqlite3
import weakref

import pytest

from mempalace.knowledge_graph import KnowledgeGraph, _sqlite_retry


class TestEntityOperations:
    def test_add_entity(self, kg):
        eid = kg.add_entity("Alice", entity_type="person")
        assert eid == "alice"

    def test_add_entity_normalizes_id(self, kg):
        eid = kg.add_entity("Dr. Chen", entity_type="person")
        assert eid == "dr._chen"

    def test_add_entity_upsert(self, kg):
        kg.add_entity("Alice", entity_type="person")
        kg.add_entity("Alice", entity_type="engineer")
        stats = kg.stats()
        assert stats["entities"] == 1

    def test_readd_entity_merges_properties(self, kg):
        kg.add_entity("alice", entity_type="person", properties={"birthday": "1990-01-01"})
        kg.add_entity("Alice", entity_type="pet", properties={"team": "a", "birthday": None})
        kg.add_entity("Alice")
        row = (
            sqlite3.connect(kg.db_path)
            .execute("SELECT name, type, properties FROM entities WHERE id = 'alice'")
            .fetchone()
        )
        assert row[:2] == ("Alice", "pet")
        assert json.loads(row[2]) == {"birthday": "1990-01-01", "team": "a"}

    def test_punctuation_keeps_names_distinct(self, kg):
        assert kg.add_entity("O'Brien") == "o'brien"
        assert kg.add_entity("OBrien") == "obrien"
        assert kg.add_entity("my_project") == "my%5Fproject"
        assert kg.add_entity("my project") == "my_project"
        assert kg.add_entity("Straße") != kg.add_entity("Strasse")
        assert kg.stats()["entities"] == 6


class TestLegacyEntityIds:
    """Rows written before ids kept punctuation stay reachable and keep their ids."""

    @staticmethod
    def _legacy_row(kg, eid, name):
        with kg._lock:
            conn = kg._conn()
            with conn:
                conn.execute("INSERT INTO entities (id, name) VALUES (?, ?)", (eid, name))
                conn.execute(
                    "INSERT INTO triples (id, subject, predicate, object) VALUES (?, ?, 'uses', ?)",
                    (f"t_{eid}", eid, eid),
                )

    def test_every_spelling_that_used_to_map_to_a_row_still_reaches_it(self, kg):
        self._legacy_row(kg, "my_project", "my_project")
        self._legacy_row(kg, "obrien", "O'Brien")
        for name in ("my project", "my_project", "My Project"):
            assert kg.query_entity(name, direction="outgoing"), name
        assert kg.query_entity("O'Brien", direction="outgoing")
        assert kg.add_triple("O'Brien", "knows", "my_project").startswith(
            "t_obrien_knows_my_project_"
        )
        assert kg.stats()["entities"] == 2

    def test_distinct_rows_are_not_merged_by_folding(self, kg):
        self._legacy_row(kg, "straße", "Straße")
        self._legacy_row(kg, "strasse", "Strasse")
        assert kg.query_entity("Straße", direction="outgoing")[0]["subject"] == "Straße"
        assert kg.query_entity("Strasse", direction="outgoing")[0]["subject"] == "Strasse"

    def test_legacy_row_keeps_its_name_and_is_reported(self, kg):
        self._legacy_row(kg, "obrien", "O'Brien")
        # Before this change "OBrien" and "O'Brien" shared the id; the row is reused, not split.
        assert kg.add_entity("OBrien", properties={"role": "editor"}) == "obrien"
        assert kg.query_entity("O'Brien", direction="outgoing")
        assert kg.report_entity_id_collisions() == [
            {
                "id": "obrien",
                "name": "O'Brien",
                "current_id": "o'brien",
                "legacy_id": "obrien",
                "detail": "stored id left unchanged",
            }
        ]


class TestTripleOperations:
    def test_add_triple_creates_entities(self, kg):
        tid = kg.add_triple("Alice", "knows", "Bob")
        assert tid.startswith("t_alice_knows_bob_")
        stats = kg.stats()
        assert stats["entities"] == 2  # auto-created

    def test_add_triple_with_dates(self, kg):
        tid = kg.add_triple("Max", "does", "swimming", valid_from="2025-01-01")
        assert tid.startswith("t_max_does_swimming_")

    def test_duplicate_triple_returns_existing_id(self, kg):
        tid1 = kg.add_triple("Alice", "knows", "Bob")
        tid2 = kg.add_triple("Alice", "knows", "Bob")
        assert tid1 == tid2

    def test_identical_closed_interval_replay_returns_existing_id(self, kg):
        # A retried historical assertion after an interruption must not create
        # a second logical assertion (#2598).
        kwargs = dict(
            valid_from="2025-01-01T00:00:00Z",
            valid_to="2025-02-01T00:00:00Z",
            source_closet="synthetic-replay-fixture",
        )
        tid1 = kg.add_triple("Pilot History", "was", "Archived", **kwargs)
        tid2 = kg.add_triple("Pilot History", "was", "Archived", **kwargs)
        assert tid1 == tid2
        rows = kg.query_entity("Pilot History", as_of="2025-01-15T00:00:00Z")
        assert len(rows) == 1

    def test_import_closed_interval_after_current_fact(self, kg):
        fact = ("MemPalace", "uses", "SQLite")
        current = kg.add_triple(*fact, valid_from="2026-12-19", confidence=0.5)
        history = dict(valid_from="2026-10-12", valid_to="2026-11-12", source_file=__file__)

        past = kg.add_triple(*fact, **history)
        assert past != current
        assert kg.add_triple(*fact, **history) == past

        (earlier,) = kg.query_entity("MemPalace", as_of="2026-10-12")
        assert earlier["source_file"] == __file__
        assert not earlier["current"]
        assert kg.query_entity("MemPalace", as_of="2026-12-01") == []
        (latest,) = kg.query_entity("MemPalace", as_of="2026-12-19")
        assert latest["current"]
        assert latest["source_file"] is None
        assert latest["confidence"] == 0.5

    def test_distinct_closed_intervals_stay_separate(self, kg):
        # Recurring historical facts are genuinely different assertions.
        tid1 = kg.add_triple(
            "Alice",
            "lived_in",
            "Rome",
            valid_from="2020-01-01T00:00:00Z",
            valid_to="2020-12-31T00:00:00Z",
        )
        tid2 = kg.add_triple(
            "Alice",
            "lived_in",
            "Rome",
            valid_from="2023-01-01T00:00:00Z",
            valid_to="2023-12-31T00:00:00Z",
        )
        assert tid1 != tid2

    def test_closed_replay_with_different_provenance_stays_separate(self, kg, monkeypatch):
        # Independently sourced assertions of the same interval are distinct,
        # also when one clock tick covers both writes.
        monkeypatch.setattr(
            "mempalace.knowledge_graph.utc_now_iso", lambda: "2026-01-01T00:00:00.000000+00:00"
        )
        tid1 = kg.add_triple(
            "Alice",
            "lived_in",
            "Rome",
            valid_from="2020-01-01T00:00:00Z",
            valid_to="2020-12-31T00:00:00Z",
            source_closet="notebook-a",
        )
        tid2 = kg.add_triple(
            "Alice",
            "lived_in",
            "Rome",
            valid_from="2020-01-01T00:00:00Z",
            valid_to="2020-12-31T00:00:00Z",
            source_closet="notebook-b",
        )
        assert tid1 != tid2

    @pytest.mark.parametrize("open_from", [None, "2020-01-01"], ids=["undated", "dated"])
    @pytest.mark.parametrize(
        "closed",
        [
            ("2010-01-01", "2012-12-31"),  # apart from the open row
            ("2010-01-01", "2019-12-31"),  # ends the day before it starts
            ("2010-01-01", "2020-01-01"),  # shares its first day
            ("2010-01-01", "2020-01-01T00:00:00Z"),  # ends on its first instant
            ("2018-01-01", "2022-12-31"),  # overlaps it
            ("2020-01-01", "2022-12-31"),  # starts with it
            (None, "2012-12-31"),  # end known, start unknown
        ],
        ids=["apart", "adjacent", "same-day", "same-instant", "overlap", "same-start", "no-start"],
    )
    def test_closed_period_is_stored_beside_the_open_row(self, kg, monkeypatch, open_from, closed):
        # One clock tick can cover both writes (15 ms on some Windows builds).
        monkeypatch.setattr(
            "mempalace.knowledge_graph.utc_now_iso", lambda: "2026-01-01T00:00:00.000000+00:00"
        )
        start, end = closed
        open_id = kg.add_triple("Ann", "works_at", "Acme", valid_from=open_from)
        closed_id = kg.add_triple("Ann", "works_at", "Acme", valid_from=start, valid_to=end)
        replay_id = kg.add_triple("Ann", "works_at", "Acme", valid_from=start, valid_to=end)

        assert closed_id != open_id
        assert replay_id == closed_id
        rows = {(f["valid_from"], f["valid_to"]) for f in kg.query_entity("Ann")}
        assert rows == {(open_from, None), (start, end)}
        assert kg.stats()["triples"] == 2

    def test_same_periods_are_stored_in_either_order(self, kg):
        open_period = dict(valid_from="2020-01-01")
        closed_period = dict(valid_from="2010-01-01", valid_to="2012-12-31")
        kg.add_triple("Ann", "works_at", "Acme", **open_period)
        kg.add_triple("Ann", "works_at", "Acme", **closed_period)
        kg.add_triple("Bob", "works_at", "Acme", **closed_period)
        kg.add_triple("Bob", "works_at", "Acme", **open_period)

        def periods(name):
            return {(f["valid_from"], f["valid_to"]) for f in kg.query_entity(name)}

        assert periods("Ann") == periods("Bob")
        assert len(kg.query_entity("Ann", as_of="2011-06-01")) == 1
        assert len(kg.query_entity("Ann", as_of="2015-06-01")) == 0

    def test_blank_dates_mean_no_date(self, kg):
        """A client can send "" for an optional field; that is not a closed period."""
        open_id = kg.add_triple("Ann", "works_at", "Acme", valid_from="", valid_to="")
        (stored,) = kg.query_entity("Ann")
        assert (stored["valid_from"], stored["valid_to"]) == (None, None)
        assert stored["current"] is True

        again = kg.add_triple("Ann", "works_at", "Acme", valid_to="", return_not_applied=True)
        assert again == (open_id, [])
        dated = kg.add_triple("Ann", "works_at", "Acme", valid_from="2020-01-01", valid_to="")
        assert dated == open_id
        (stored,) = kg.query_entity("Ann")
        assert (stored["valid_from"], stored["valid_to"]) == ("2020-01-01", None)

    def test_return_not_applied_tells_a_new_row_from_a_reused_one(self, kg):
        def add(**kwargs):
            return kg.add_triple("Ann", "works_at", "Acme", return_not_applied=True, **kwargs)

        open_id, not_applied = add(source_closet="cap_1", confidence=0.9)
        assert not_applied is None
        assert add(source_closet="cap_1", confidence=0.9) == (open_id, [])
        # A blank start is filled in, so nothing was dropped.
        assert add(valid_from="2020-01-01", confidence=0.9) == (open_id, [])
        assert add(
            valid_from="2018-01-01", source_closet="cap_2", source_file="a.md", confidence=0.4
        ) == (open_id, ["valid_from", "source_closet", "confidence"])

        closed_id, not_applied = add(valid_from="2010-01-01", valid_to="2012-12-31")
        assert closed_id != open_id
        assert not_applied is None
        assert add(valid_from="2010-01-01", valid_to="2012-12-31") == (closed_id, [])

    def test_invalidated_triple_allows_re_add(self, kg):
        tid1 = kg.add_triple("Alice", "works_at", "Acme")
        kg.invalidate("Alice", "works_at", "Acme", ended="2025-01-01")
        tid2 = kg.add_triple("Alice", "works_at", "Acme")
        assert tid1 != tid2  # new triple since old one was closed

    def test_add_triple_rejects_inverted_interval(self, kg):
        # valid_to before valid_from would never satisfy
        # `valid_from <= as_of AND valid_to >= as_of` — silently invisible
        # to every query. Reject at write time instead.
        with pytest.raises(ValueError, match="before valid_from"):
            kg.add_triple(
                "Alice",
                "worked_at",
                "Acme",
                valid_from="2026-03-01",
                valid_to="2026-02-01",
            )

    def test_add_triple_accepts_equal_dates(self, kg):
        # Same-day intervals are valid (point-in-time facts).
        tid = kg.add_triple(
            "Alice",
            "joined",
            "Acme",
            valid_from="2026-03-15",
            valid_to="2026-03-15",
        )
        assert tid.startswith("t_alice_joined_acme_")

    def test_add_triple_allows_only_one_bound(self, kg):
        # The guard only fires when BOTH bounds are set.
        tid1 = kg.add_triple("Alice", "knows", "Bob", valid_from="2026-01-01")
        assert tid1.startswith("t_alice_knows_bob_")
        kg.invalidate("Alice", "knows", "Bob", ended="2026-02-01")
        tid2 = kg.add_triple("Alice", "knew", "Bob", valid_to="2026-03-01")
        assert tid2.startswith("t_alice_knew_bob_")

    def test_duplicate_add_backfills_null_valid_from(self, kg):
        """Re-adding an existing triple with a new valid_from must populate it.

        Common adapter pattern: a bare ingest establishes the relationship,
        a later adapter discovers the start date. The second call previously
        returned the existing id and silently dropped the new valid_from.
        """
        kg.add_triple("Max", "child_of", "Alice")
        kg.add_triple("Max", "child_of", "Alice", valid_from="2015-04-01")
        facts = [
            f for f in kg.query_entity("Max", direction="outgoing") if f["predicate"] == "child_of"
        ]
        assert len(facts) == 1
        assert facts[0]["valid_from"] == "2015-04-01"

    def test_duplicate_add_backfills_null_provenance(self, kg):
        """corpus-origin provenance fields backfill when supplied on a later add_triple call."""
        tid = kg.add_triple("Alice", "works_at", "Acme")
        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            source_closet="projects/acme.md",
            source_file="projects/acme.md",
            source_drawer_id="d_abc123",
            adapter_name="project-miner",
        )
        conn = kg._conn()
        row = conn.execute(
            "SELECT source_closet, source_file, source_drawer_id, adapter_name "
            "FROM triples WHERE id = ?",
            (tid,),
        ).fetchone()
        assert row["source_closet"] == "projects/acme.md"
        assert row["source_file"] == "projects/acme.md"
        assert row["source_drawer_id"] == "d_abc123"
        assert row["adapter_name"] == "project-miner"

    def test_duplicate_add_does_not_overwrite_existing_metadata(self, kg):
        """Backfill must never clobber data that is already populated.

        If the first write set valid_from=2015 and a later call passes
        valid_from=2020, we keep 2015 — explicit invalidation is the only
        path to change an existing start date.
        """
        tid = kg.add_triple("Max", "child_of", "Alice", valid_from="2015-04-01")
        kg.add_triple("Max", "child_of", "Alice", valid_from="2020-01-01")
        conn = kg._conn()
        row = conn.execute("SELECT valid_from FROM triples WHERE id = ?", (tid,)).fetchone()
        assert row["valid_from"] == "2015-04-01"

    def test_duplicate_add_upgrades_confidence_only_when_higher(self, kg):
        """Confidence is monotonically non-decreasing — later evidence that
        is at least as strong wins, weaker evidence never downgrades."""
        tid = kg.add_triple("Max", "does", "swimming", confidence=0.6)
        kg.add_triple("Max", "does", "swimming", confidence=0.4)  # weaker, ignored
        conn = kg._conn()
        row = conn.execute("SELECT confidence FROM triples WHERE id = ?", (tid,)).fetchone()
        assert row["confidence"] == 0.6
        kg.add_triple("Max", "does", "swimming", confidence=0.9)  # stronger, wins
        row = conn.execute("SELECT confidence FROM triples WHERE id = ?", (tid,)).fetchone()
        assert row["confidence"] == 0.9


class TestQueries:
    def test_query_outgoing(self, seeded_kg):
        results = seeded_kg.query_entity("Alice", direction="outgoing")
        predicates = {r["predicate"] for r in results}
        assert "parent_of" in predicates
        assert "works_at" in predicates

    def test_query_incoming(self, seeded_kg):
        results = seeded_kg.query_entity("Max", direction="incoming")
        assert any(r["subject"] == "Alice" and r["predicate"] == "parent_of" for r in results)

    def test_query_both_directions(self, seeded_kg):
        results = seeded_kg.query_entity("Max", direction="both")
        directions = {r["direction"] for r in results}
        assert "outgoing" in directions
        assert "incoming" in directions

    def test_query_as_of_filters_expired(self, seeded_kg):
        results = seeded_kg.query_entity("Alice", as_of="2023-06-01", direction="outgoing")
        employers = [r["object"] for r in results if r["predicate"] == "works_at"]
        assert "Acme Corp" in employers
        assert "NewCo" not in employers

    def test_query_as_of_shows_current(self, seeded_kg):
        results = seeded_kg.query_entity("Alice", as_of="2025-06-01", direction="outgoing")
        employers = [r["object"] for r in results if r["predicate"] == "works_at"]
        assert "NewCo" in employers
        assert "Acme Corp" not in employers

    def test_query_relationship(self, seeded_kg):
        results = seeded_kg.query_relationship("does")
        assert len(results) == 2  # swimming + chess


class TestInvalidation:
    def test_invalidate_sets_valid_to(self, seeded_kg):
        seeded_kg.invalidate("Max", "does", "chess", ended="2026-01-01")
        results = seeded_kg.query_entity("Max", direction="outgoing")
        chess = [r for r in results if r["object"] == "chess"]
        assert len(chess) == 1
        assert chess[0]["valid_to"] == "2026-01-01"
        assert chess[0]["current"] is False

    def test_invalidate_rejects_ended_before_valid_from(self, kg):
        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-01-01",
        )

        with pytest.raises(
            ValueError,
            match=r"valid_to='2020-01-01'.*valid_from='2026-01-01'",
        ):
            kg.invalidate("Alice", "works_at", "Acme", ended="2020-01-01")

        results = kg.query_entity("Alice", direction="outgoing")
        assert len(results) == 1
        assert results[0]["valid_from"] == "2026-01-01"
        assert results[0]["valid_to"] is None
        assert results[0]["current"] is True

    def test_invalidate_accepts_ended_equal_to_valid_from(self, kg):
        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-01-01",
        )

        kg.invalidate("Alice", "works_at", "Acme", ended="2026-01-01")

        results = kg.query_entity("Alice", direction="outgoing")
        assert len(results) == 1
        assert results[0]["valid_to"] == "2026-01-01"
        assert results[0]["current"] is False

    def test_invalidate_allows_open_start_interval(self, kg):
        kg.add_triple("Alice", "works_at", "Acme")

        kg.invalidate("Alice", "works_at", "Acme", ended="2020-01-01")

        results = kg.query_entity("Alice", direction="outgoing")
        assert len(results) == 1
        assert results[0]["valid_from"] is None
        assert results[0]["valid_to"] == "2020-01-01"
        assert results[0]["current"] is False


class TestInvalidateMatchCount:
    def test_returns_one_when_a_fact_is_ended(self, seeded_kg):
        assert seeded_kg.invalidate("Max", "does", "chess", ended="2026-01-01") == 1

    def test_returns_zero_when_no_active_fact_matches(self, seeded_kg):
        assert seeded_kg.invalidate("Max", "loves", "Chess", ended="2026-01-01") == 0
        assert seeded_kg.invalidate("Nobody", "does", "chess", ended="2026-01-01") == 0
        # Nothing changed: the real fact is still open.
        chess = [
            r for r in seeded_kg.query_entity("Max", direction="outgoing") if r["object"] == "chess"
        ]
        assert len(chess) == 1 and chess[0]["current"] is True

    def test_second_invalidate_of_the_same_fact_matches_nothing(self, seeded_kg):
        assert seeded_kg.invalidate("Max", "does", "chess", ended="2026-01-01") == 1
        assert seeded_kg.invalidate("Max", "does", "chess", ended="2026-02-01") == 0

    def test_counts_every_active_row_it_ends(self, seeded_kg):
        conn = seeded_kg._conn()
        with conn:
            conn.execute(
                "INSERT INTO triples (id, subject, predicate, object, valid_from, valid_to) "
                "SELECT 'dup-active-row', subject, predicate, object, '2024-07-01', NULL "
                "FROM triples WHERE predicate='does' AND valid_to IS NULL "
                "AND valid_from='2024-06-01'"
            )
        assert seeded_kg.invalidate("Max", "does", "chess", ended="2026-01-01") == 2


class TestTimeline:
    def test_timeline_all(self, seeded_kg):
        tl = seeded_kg.timeline()
        assert len(tl) >= 4

    def test_timeline_entity(self, seeded_kg):
        tl = seeded_kg.timeline("Max")
        subjects_and_objects = {t["subject"] for t in tl} | {t["object"] for t in tl}
        assert "Max" in subjects_and_objects

    def test_timeline_global_has_limit(self, kg):
        # Add > 100 triples
        for i in range(105):
            kg.add_triple(f"entity_{i}", "relates_to", f"entity_{i + 1}")
        tl = kg.timeline()
        assert len(tl) == 100  # LIMIT 100

    def test_timeline_entity_has_limit(self, kg):
        # Add > 100 triples all connected to a single entity
        for i in range(105):
            kg.add_triple(
                "hub", "connects_to", f"spoke_{i}", valid_from=f"2025-01-{(i % 28) + 1:02d}"
            )
        tl = kg.timeline("hub")
        assert len(tl) == 100  # default limit preserves historical behavior

    def test_timeline_pagination_walks_all_facts(self, kg):
        for i in range(105):
            kg.add_triple(f"entity_{i}", "relates_to", f"entity_{i + 1}")
        pages = [kg.timeline(limit=50, offset=o) for o in (0, 50, 100)]
        assert [len(p) for p in pages] == [50, 50, 5]
        seen = [(t["subject"], t["predicate"], t["object"]) for page in pages for t in page]
        assert len(seen) == len(set(seen)) == 105  # disjoint pages, full coverage

    def test_timeline_entity_pagination(self, kg):
        for i in range(105):
            kg.add_triple(
                "hub", "connects_to", f"spoke_{i}", valid_from=f"2025-01-{(i % 28) + 1:02d}"
            )
        page = kg.timeline("hub", limit=10, offset=100)
        assert len(page) == 5

    def test_timeline_total(self, kg):
        for i in range(105):
            kg.add_triple(f"entity_{i}", "relates_to", f"entity_{i + 1}")
        kg.add_triple("hub", "connects_to", "entity_0")
        assert kg.timeline_total() == 106
        assert kg.timeline_total("hub") == 1

    def test_timeline_pagination_stable_under_tied_valid_from(self, kg):
        # All facts share one valid_from; without a unique ORDER BY tiebreaker
        # SQLite gives no ordering guarantee and pages could overlap or skip.
        for i in range(30):
            kg.add_triple(f"e{i}", "relates_to", f"e{i + 1}", valid_from="2026-01-01")
        pages = [kg.timeline(limit=7, offset=o) for o in range(0, 30, 7)]
        seen = [(t["subject"], t["object"]) for page in pages for t in page]
        assert len(seen) == len(set(seen)) == 30  # disjoint pages, full coverage
        assert seen == [(t["subject"], t["object"]) for t in kg.timeline(limit=30)]

    def test_timeline_clamps_bad_pagination_args(self, kg):
        kg.add_triple("a", "relates_to", "b")
        assert len(kg.timeline(limit=0, offset=-5)) == 1  # clamped to limit=1, offset=0


class TestWALMode:
    def test_wal_mode_enabled(self, kg):
        conn = kg._conn()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        assert mode == "wal"

    def test_busy_timeout_survives_a_peer_checkpoint(self, kg):
        """10s (sqlite3's ``timeout=10``) is not enough to sit out a
        concurrent CLI mine's WAL checkpoint; the write then fails with
        "database is locked"."""
        conn = kg._conn()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 60000

    def test_init_retry_after_locked_wal_pragma_starts_clean(self, tmp_path, monkeypatch):
        """A lock on the first ``PRAGMA journal_mode=WAL`` must not leave a
        half-configured connection behind. The ``_init_db`` retry used to
        reuse it, without ``row_factory``, and ``_migrate_schema`` then failed
        on ``row["name"]`` with a tuple-index TypeError."""
        failed = []
        opened = []

        class LockedOnce(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == "PRAGMA journal_mode=WAL" and not failed:
                    failed.append(self)
                    raise sqlite3.OperationalError("database is locked")
                return super().execute(sql, *args)

        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            conn = real_connect(*args, factory=LockedOnce, **kwargs)
            opened.append(conn)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)
        kg = KnowledgeGraph(db_path=str(tmp_path / "locked_once.sqlite3"))
        try:
            assert len(failed) == 1
            assert len(opened) == 2
            with pytest.raises(sqlite3.ProgrammingError):
                failed[0].execute("SELECT 1")
            conn = kg._conn()
            assert conn is opened[1]
            assert conn.row_factory is sqlite3.Row
            assert conn.isolation_level is None
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            kg.add_triple("alice", "knows", "bob")
            assert kg.stats()["triples"] == 1
        finally:
            kg.close()

    def test_wal_growth_is_bounded(self, kg):
        """An unbounded WAL forces peer readers to walk every uncheckpointed
        frame, so both the checkpoint threshold and the -wal size cap must be
        set on the connection."""
        conn = kg._conn()
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 1000
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 67108864

    def _trace(self, kg, fn):
        conn = kg._conn()
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            fn()
        finally:
            conn.set_trace_callback(None)
        return statements

    def test_writes_open_an_immediate_transaction(self, kg):
        """Writes must take the write lock up front.

        SQLite raises SQLITE_BUSY immediately, without consulting
        busy_timeout, when a read transaction fails to upgrade to a write, so
        a DEFERRED transaction defeats the timeout entirely. Assert on the
        statement SQLite actually receives — ``isolation_level`` being set is
        not proof the emitted BEGIN changed.
        """
        statements = self._trace(kg, lambda: kg.add_entity("Alice", entity_type="person"))
        assert statements[0] == "BEGIN IMMEDIATE"
        assert not any(st.strip() == "BEGIN" for st in statements), statements

    def test_validating_read_happens_inside_the_write_lock(self, kg):
        """``invalidate`` checks ``valid_from`` before it writes ``valid_to``.

        sqlite3 opens an implicit transaction only on the first DML statement,
        so with implicit transactions that SELECT ran *before* BEGIN — outside
        the write lock. A peer process could then open a fact between the check
        and the UPDATE and end up with valid_to < valid_from, an interval
        invisible to every KG query. The BEGIN must precede the SELECT.
        """
        kg.add_triple("Max", "does", "swimming", valid_from="2025-01-01")
        statements = self._trace(
            kg, lambda: kg.invalidate("Max", "does", "swimming", ended="2026-02-15")
        )
        assert statements[0] == "BEGIN IMMEDIATE", statements
        select_at = next(i for i, st in enumerate(statements) if st.startswith("SELECT"))
        update_at = next(i for i, st in enumerate(statements) if st.startswith("UPDATE"))
        assert 0 < select_at < update_at, statements

    def test_failed_write_rolls_back(self, kg):
        """The rejected-interval path must leave no partial write behind."""
        kg.add_triple("Max", "does", "swimming", valid_from="2025-01-01")
        with pytest.raises(ValueError):
            kg.invalidate("Max", "does", "swimming", ended="2020-01-01")
        assert not kg._conn().in_transaction
        facts = kg.query_entity("Max")
        assert [f["current"] for f in facts] == [True]

    def test_failed_commit_does_not_leave_the_transaction_open(self, kg):
        """A COMMIT that raises must still close the transaction.

        COMMIT can fail in its own right — SQLITE_BUSY during a WAL
        checkpoint — and a raising commit leaves the transaction open. The
        next ``_sqlite_retry`` attempt then hits "cannot start a transaction
        within a transaction", which is not a lock error, so the retry gives
        up and reports that instead of the contention it exists to absorb.
        Assert on ``in_transaction`` rather than on a message, so the guard
        survives a reworded error.
        """
        real = kg._conn()

        class CommitFails:
            """Delegating proxy — ``sqlite3.Connection.commit`` is read-only."""

            def __getattr__(self, name):
                return getattr(real, name)

            def commit(self):
                raise sqlite3.OperationalError("database is locked")

        kg._connection = CommitFails()
        try:
            with pytest.raises(sqlite3.OperationalError):
                kg.add_entity("Alice", entity_type="person")
        finally:
            kg._connection = real

        assert not real.in_transaction, "a failed commit left the transaction open"
        # The connection must still be usable: a retry has to be able to BEGIN.
        kg.add_entity("Bob", entity_type="person")
        assert kg.stats()["entities"] >= 1


class TestStats:
    def test_stats_empty(self, kg):
        stats = kg.stats()
        assert stats["entities"] == 0
        assert stats["triples"] == 0

    def test_stats_seeded(self, seeded_kg):
        stats = seeded_kg.stats()
        assert stats["entities"] >= 4
        assert stats["triples"] == 5
        assert stats["current_facts"] == 4  # 1 expired (Acme Corp)
        assert stats["expired_facts"] == 1


class TestTemporalDateTimeCompatibility:
    def test_datetime_query_matches_legacy_date_only_fact(self, kg):
        kg.add_triple(
            "Alice",
            "ate_at",
            "Cafe",
            valid_from="2026-05-06",
            valid_to="2026-05-06",
        )

        result = kg.query_entity("Alice", as_of="2026-05-06T15:00:00Z")

        assert len(result) == 1
        assert result[0]["object"] == "Cafe"

    def test_datetime_query_before_legacy_date_only_fact_does_not_match(self, kg):
        kg.add_triple(
            "Alice",
            "ate_at",
            "Cafe",
            valid_from="2026-05-06",
            valid_to="2026-05-06",
        )

        result = kg.query_entity("Alice", as_of="2026-05-05T23:59:59Z")

        assert result == []

    def test_datetime_query_after_legacy_date_only_fact_does_not_match(self, kg):
        kg.add_triple(
            "Alice",
            "ate_at",
            "Cafe",
            valid_from="2026-05-06",
            valid_to="2026-05-06",
        )

        result = kg.query_entity("Alice", as_of="2026-05-07T00:00:00Z")

        assert result == []

    def test_rejects_timezone_offset_datetime_at_kg_layer(self, kg):
        with pytest.raises(ValueError):
            kg.add_triple(
                "Bob",
                "works_at",
                "Globex",
                valid_from="2026-05-06T20:30:00-05:00",
            )

    def test_rejects_naive_datetime_at_kg_layer(self, kg):
        with pytest.raises(ValueError):
            kg.add_triple(
                "Carol",
                "is_in",
                "NYC",
                valid_from="2026-05-07T01:23:00",
            )

    def test_rejects_space_separated_datetime_at_kg_layer(self, kg):
        with pytest.raises(ValueError):
            kg.add_triple(
                "Eve",
                "is_in",
                "London",
                valid_from="2026-05-06T15:00:00Z",
                valid_to="2026-05-06 20:00:00",
            )

    def test_date_only_valid_to_is_end_of_day_for_interval_check(self, kg):
        kg.add_triple(
            "Eve",
            "is_in",
            "London",
            valid_from="2026-05-06T15:00:00Z",
            valid_to="2026-05-06",
        )

        result = kg.query_entity("Eve", as_of="2026-05-06T20:00:00Z")

        assert len(result) == 1
        assert result[0]["object"] == "London"

    def test_rejects_interval_when_date_only_end_is_before_datetime_start(self, kg):
        with pytest.raises(
            ValueError,
            match=r"valid_to='2026-05-06'.*valid_from='2026-05-07T01:00:00Z'",
        ):
            kg.add_triple(
                "Eve",
                "is_in",
                "London",
                valid_from="2026-05-07T01:00:00Z",
                valid_to="2026-05-06",
            )

    def test_query_relationship_uses_safe_temporal_comparison(self, kg):
        kg.add_triple(
            "Alice",
            "visited",
            "Cafe",
            valid_from="2026-05-06",
            valid_to="2026-05-06",
        )

        result = kg.query_relationship("visited", as_of="2026-05-06T15:00:00Z")

        assert len(result) == 1
        assert result[0]["subject"] == "Alice"
        assert result[0]["object"] == "Cafe"

    def test_invalidate_rejects_timezone_offset_ended(self, kg):
        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-05-06T14:00:00Z",
        )

        with pytest.raises(ValueError):
            kg.invalidate(
                "Alice",
                "works_at",
                "Acme",
                ended="2026-05-06T20:30:00-05:00",
            )


class TestKnowledgeGraphConnectionCleanup:
    def test_close_closes_connection_and_resets_handle(self, tmp_path):
        kg = KnowledgeGraph(str(tmp_path / "kg.sqlite3"))
        conn = kg._conn()

        kg.close()

        assert kg._connection is None
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_context_manager_closes_connection(self, tmp_path):
        with KnowledgeGraph(str(tmp_path / "kg.sqlite3")) as kg:
            conn = kg._conn()
            kg.add_entity("Alice")

        assert kg._connection is None
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_instance_is_garbage_collected_after_close(self, tmp_path):
        """Regression: registering ``close`` with ``atexit`` in ``__init__``
        held a strong reference to every instance, so short-lived callers
        (fact_checker) pinned a SQLite handle open until process exit. A
        dropped, closed instance must be reclaimable."""
        kg = KnowledgeGraph(str(tmp_path / "gc.sqlite3"))
        kg.add_triple("alice", "knows", "bob")
        ref = weakref.ref(kg)
        kg.close()
        del kg
        gc.collect()
        assert ref() is None, (
            "KnowledgeGraph was retained after close() — something "
            "(likely atexit) is still holding a strong reference."
        )


class TestSupersessionBoundary:
    """Regression coverage for the as-of boundary double-count (issue #1913):
    an as-of query at the instant one fact ends and its successor begins must
    return only the successor for a single-valued predicate."""

    def _models(self, kg, as_of):
        return sorted(
            f["object"]
            for f in kg.query_entity("Bot", as_of=as_of, direction="outgoing")
            if f["predicate"] == "uses_model"
        )

    def test_exact_datetime_boundary_returns_only_successor(self, kg):
        # Two facts sharing a precise instant: half-open upper bound (strict >)
        # means the fact ending at T no longer matches at T.
        kg.add_triple(
            "Bot",
            "uses_model",
            "A",
            valid_from="2026-05-01T00:00:00Z",
            valid_to="2026-06-02T12:00:00Z",
        )
        kg.add_triple("Bot", "uses_model", "B", valid_from="2026-06-02T12:00:00Z")

        assert self._models(kg, "2026-06-02T11:59:59Z") == ["A"]
        assert self._models(kg, "2026-06-02T12:00:00Z") == ["B"]
        assert self._models(kg, "2026-06-02T12:00:01Z") == ["B"]

    def test_supersede_date_only_resolves_to_successor(self, kg):
        kg.add_triple("Bot", "uses_model", "claude-opus-4-7", valid_from="2026-05-01")
        kg.supersede("Bot", "uses_model", "claude-opus-4-7", "claude-opus-4-8", at="2026-06-02")

        assert self._models(kg, "2026-06-01") == ["claude-opus-4-7"]
        assert self._models(kg, "2026-06-02") == ["claude-opus-4-8"]
        assert self._models(kg, "2026-06-03") == ["claude-opus-4-8"]

    def test_supersede_datetime_boundary_resolves_to_successor(self, kg):
        kg.add_triple("Bot", "uses_model", "A", valid_from="2026-05-01T00:00:00Z")
        kg.supersede("Bot", "uses_model", "A", "B", at="2026-06-02T12:00:00Z")

        assert self._models(kg, "2026-06-02T11:59:59Z") == ["A"]
        assert self._models(kg, "2026-06-02T12:00:00Z") == ["B"]

    def test_supersede_default_now_closes_old_and_opens_new(self, kg):
        kg.add_triple("Bot", "uses_model", "A", valid_from="2026-05-01")
        kg.supersede("Bot", "uses_model", "A", "B")
        # A far-future as-of sees only the successor; the old fact was closed.
        assert self._models(kg, "2099-01-01") == ["B"]

    def test_supersede_degrades_to_add_when_no_open_old(self, kg):
        tid = kg.supersede("Bot", "uses_model", "missing", "B", at="2026-01-01")
        assert tid.startswith("t_bot_uses_model_b_")
        assert self._models(kg, "2099-01-01") == ["B"]

    def test_supersede_rejects_boundary_before_valid_from(self, kg):
        kg.add_triple("Bot", "uses_model", "A", valid_from="2026-06-01")
        with pytest.raises(ValueError, match="before valid_from"):
            kg.supersede("Bot", "uses_model", "A", "B", at="2026-05-01")

    def test_standalone_date_only_end_stays_valid_all_day(self, kg):
        # Half-open change must NOT shrink a standalone date-only fact: it stays
        # valid through the end of its final day (whole-day expansion retained).
        kg.add_triple("Bot", "uses_model", "A", valid_from="2026-05-01", valid_to="2026-06-02")
        assert self._models(kg, "2026-06-02") == ["A"]
        assert self._models(kg, "2026-06-02T23:00:00Z") == ["A"]
        assert self._models(kg, "2026-06-03") == []


class TestCandidateResolution:
    def test_exact_entity_existence_prevents_fuzzy_fallback(self, kg):
        # Add Alice Smith with a relationship
        kg.add_triple("Alice Smith", "works_at", "Acme")
        # Add exact entity Alice with NO triples
        kg.add_entity("Alice", entity_type="person")

        # Querying exact entity "Alice" should return empty, NOT attribute Alice Smith's facts
        res = kg.query_entity("Alice")
        assert res == []

    def test_nonexistent_entity_uses_candidate_fallback(self, kg):
        # Add Alice Smith with a relationship
        kg.add_triple("Alice Smith", "works_at", "Acme")

        # Querying nonexistent entity "Smith" should resolve candidate Alice Smith
        res = kg.query_entity("Smith")
        assert len(res) >= 1
        assert res[0]["subject"] == "Alice Smith"
        assert res[0]["object"] == "Acme"

    def test_short_token_does_not_merge_entities(self, kg):
        kg.add_triple("Alice", "knows", "Bob")
        kg.add_triple("Albert", "knows", "Carol")
        assert kg.query_entity("a") == []
        assert kg.query_entity("al") == []

    def test_multiple_candidates_do_not_mix_facts(self, kg):
        kg.add_triple("Alice Smith", "works_at", "Acme")
        kg.add_triple("Bob Smith", "works_at", "Globex")
        res = kg.query_entity("Smith")
        assert res == []
        names = {c["name"] for c in kg.find_entity_candidates("Smith")}
        assert names == {"Alice Smith", "Bob Smith"}

    def test_like_metacharacters_are_literal(self, kg):
        kg.add_triple("100_percent", "rated", "high")
        kg.add_triple("Alice", "knows", "Bob")
        assert kg.query_entity("%") == []
        assert kg.query_entity("_") == []
        assert kg.query_entity("100%") == []


class TestSQLiteRetryDecorator:
    def test_retry_succeeds_on_second_attempt(self):
        call_count = 0

        @_sqlite_retry(max_retries=3, base_delay=0.01)
        def flaky():
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        assert flaky() == "ok"
        assert call_count == 2

    def test_retry_raises_after_max_retries(self):
        @_sqlite_retry(max_retries=2, base_delay=0.01)
        def always_locked():
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(sqlite3.OperationalError, match="locked"):
            always_locked()

    def test_retry_on_busy_error(self):
        """The "database is busy" variant must be retried too."""
        call_count = 0

        @_sqlite_retry(max_retries=3, base_delay=0.01)
        def busy_then_ok():
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise sqlite3.OperationalError("database is busy")
            return "ok"

        assert busy_then_ok() == "ok"
        assert call_count == 2

    def test_no_retry_on_non_lock_operational_error(self):
        """A corrupt DB or full disk must surface immediately, not after six
        sleeps that make the real fault look like contention."""
        call_count = 0

        @_sqlite_retry(max_retries=3, base_delay=0.01)
        def disk_error():
            nonlocal call_count
            call_count += 1
            raise sqlite3.OperationalError("disk I/O error")

        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            disk_error()
        assert call_count == 1

    def test_no_retry_on_other_exception_types(self):
        call_count = 0

        @_sqlite_retry(max_retries=3, base_delay=0.01)
        def value_error():
            nonlocal call_count
            call_count += 1
            raise ValueError("bad value")

        with pytest.raises(ValueError):
            value_error()
        assert call_count == 1

    def _fake_clock(self, monkeypatch, step):
        """Each call of the wrapped function advances a fake monotonic clock
        by ``step`` seconds; sleeps are recorded instead of taken."""
        import mempalace.knowledge_graph as kg_module

        now = [1000.0]
        sleeps = []
        monkeypatch.setattr(kg_module.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(kg_module.time, "sleep", sleeps.append)

        def locked_call():
            now[0] += step
            raise sqlite3.OperationalError("database is locked")

        return locked_call, sleeps

    def test_lock_after_full_busy_wait_is_not_retried(self, monkeypatch):
        """A peer that never releases the lock: the first attempt already
        waited out busy_timeout, so no second full wait is started. Without
        the budget six such attempts stalled one KG call for over six
        minutes."""
        import mempalace.knowledge_graph as kg_module

        locked_call, sleeps = self._fake_clock(monkeypatch, kg_module._BUSY_TIMEOUT_S)
        calls = []

        @_sqlite_retry()
        def stuck():
            calls.append(1)
            locked_call()

        with pytest.raises(sqlite3.OperationalError, match="locked"):
            stuck()
        assert len(calls) == 1
        assert sleeps == []

    def test_retry_stops_once_the_budget_is_spent(self, monkeypatch):
        """Attempts that each block 8s: retries start at 8s and 16s, then
        the 20s budget is spent and the third failure is raised."""
        locked_call, sleeps = self._fake_clock(monkeypatch, 8.0)
        calls = []

        @_sqlite_retry(max_retries=5, base_delay=0.01, max_elapsed=20.0)
        def slow_lock():
            calls.append(1)
            locked_call()

        with pytest.raises(sqlite3.OperationalError, match="locked"):
            slow_lock()
        assert len(calls) == 3
        assert len(sleeps) == 2

    def test_fast_lock_errors_still_use_every_retry(self, monkeypatch):
        """Immediate SQLITE_BUSY (no busy wait) is what the retry is for:
        the budget must not cut those short."""
        locked_call, sleeps = self._fake_clock(monkeypatch, 0.0)
        calls = []

        @_sqlite_retry(max_retries=5, base_delay=0.01)
        def fast_lock():
            calls.append(1)
            locked_call()

        with pytest.raises(sqlite3.OperationalError, match="locked"):
            fast_lock()
        assert len(calls) == 6
        assert len(sleeps) == 5

    def test_default_budget_is_read_at_call_time(self, monkeypatch):
        import mempalace.knowledge_graph as kg_module

        locked_call, _ = self._fake_clock(monkeypatch, 1.0)
        monkeypatch.setattr(kg_module, "_RETRY_BUDGET_S", 0.5)
        calls = []

        @_sqlite_retry(max_retries=5, base_delay=0.01)
        def lock():
            calls.append(1)
            locked_call()

        with pytest.raises(sqlite3.OperationalError):
            lock()
        assert len(calls) == 1

    def test_connection_uses_the_module_busy_timeout(self, tmp_path):
        import mempalace.knowledge_graph as kg_module

        kg = KnowledgeGraph(db_path=str(tmp_path / "kg.sqlite3"))
        try:
            (ms,) = kg._conn().execute("PRAGMA busy_timeout").fetchone()
            assert ms == kg_module._BUSY_TIMEOUT_S * 1000
        finally:
            kg.close()


def _worker_write_triples(db_path, worker_id, count, errors):
    """Write ``count`` triples from a separate process. Module level so the
    spawn start method (the default on macOS and Windows) can import it."""
    try:
        kg = KnowledgeGraph(db_path=db_path)
        for i in range(count):
            kg.add_triple(f"worker_{worker_id}", "wrote", f"item_{worker_id}_{i}")
        kg.close()
    except Exception as exc:  # pragma: no cover - only on a real lock failure
        errors.append(f"worker_{worker_id}: {exc!r}")


class TestMultiProcessLocking:
    def test_concurrent_process_writes(self, tmp_path):
        """Several processes writing the same KG file must all land their rows.

        Before the busy_timeout bump and BEGIN IMMEDIATE change this raised
        "database is locked" from whichever worker lost the write race.
        """
        db_path = str(tmp_path / "test_mp.sqlite3")
        num_workers = 4
        triples_per_worker = 20

        # spawn, not fork: matches the default on macOS/Windows and keeps the
        # test honest on the platforms where CI actually reported failures.
        ctx = multiprocessing.get_context("spawn")
        manager = ctx.Manager()
        errors = manager.list()

        processes = [
            ctx.Process(
                target=_worker_write_triples,
                args=(db_path, wid, triples_per_worker, errors),
            )
            for wid in range(num_workers)
        ]
        for p in processes:
            p.start()
        try:
            for p in processes:
                p.join(timeout=120)
        finally:
            for p in processes:
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=10)

        assert list(errors) == [], f"worker errors: {list(errors)}"
        assert [p.exitcode for p in processes] == [0] * num_workers

        with KnowledgeGraph(db_path=db_path) as kg:
            assert kg.stats()["triples"] == num_workers * triples_per_worker
