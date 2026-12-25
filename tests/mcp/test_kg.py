"""MCP server tests — knowledge-graph tools and tenant cache."""

import os
import subprocess
import sys

from _mcp_server_helpers import (
    _patch_mcp_server,
)


class TestKGTools:
    def test_kg_add(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="Alice",
            predicate="likes",
            object="coffee",
            valid_from="2025-01-01",
        )
        assert result["success"] is True

    def test_kg_query(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_query

        result = tool_kg_query(entity="Max")
        assert result["count"] > 0

    def test_kg_invalidate(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        result = tool_kg_invalidate(
            subject="Max",
            predicate="does",
            object="chess",
            ended="2026-03-01",
        )
        assert result["success"] is True
        # Regression #1314: response must echo the actual ended date,
        # not silently drop it and return the literal string "today".
        assert result["ended"] == "2026-03-01"

    def test_kg_supersede(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_supersede

        kg.add_triple("Bot", "uses_model", "old", valid_from="2026-05-01")
        result = tool_kg_supersede(
            subject="Bot",
            predicate="uses_model",
            old_object="old",
            new_object="new",
            at="2026-06-02",
        )
        assert result["success"] is True
        assert result["superseded"] == "old"
        models = [
            f["object"]
            for f in kg.query_entity("Bot", as_of="2026-06-02", direction="outgoing")
            if f["predicate"] == "uses_model"
        ]
        assert models == ["new"]

    def test_kg_add_forwards_valid_to(self, monkeypatch, config, palace_path, kg):
        """Regression #1314 case 1: valid_to must round-trip through kg_add."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="_test_temporal",
            predicate="had_value",
            object="probe",
            valid_from="2026-01-01",
            valid_to="2026-04-28",
        )
        assert result["success"] is True

        facts = kg.query_entity("_test_temporal")
        assert len(facts) == 1
        assert facts[0]["valid_from"] == "2026-01-01"
        assert facts[0]["valid_to"] == "2026-04-28"
        # An already-ended fact must not be reported as still current.
        assert facts[0]["current"] is False

    def test_kg_add_stores_a_closed_period_while_the_fact_is_open(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add, tool_kg_query

        fact = dict(subject="Ann", predicate="works_at", object="Acme")
        current = tool_kg_add(**fact, valid_from="2020-01-01")
        earlier = tool_kg_add(**fact, valid_from="2010-01-01", valid_to="2012-12-31")
        assert earlier["success"] is True
        assert earlier["triple_id"] != current["triple_id"]
        assert "reason" not in current and "reason" not in earlier

        replay = tool_kg_add(**fact, valid_from="2010-01-01", valid_to="2012-12-31")
        assert replay["triple_id"] == earlier["triple_id"]
        assert replay["reason"] == "already_exists"
        assert "not_applied" not in replay

        reply = tool_kg_query(entity="Ann")
        assert [f["valid_from"] for f in reply["active_facts"]] == ["2020-01-01"]
        assert [(f["valid_from"], f["valid_to"]) for f in reply["historical_facts"]] == [
            ("2010-01-01", "2012-12-31")
        ]

    def test_kg_add_reports_a_repeat_under_another_spelling(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        first = tool_kg_add(subject="Dax Rider", predicate="visits", object="Tea Shop")
        repeat = tool_kg_add(subject="dax rider", predicate="visits", object="tea shop")
        assert "reason" not in first
        assert repeat["reason"] == "already_exists"
        assert repeat["triple_id"] == first["triple_id"]

    def test_kg_add_after_invalidate_is_a_new_fact(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add, tool_kg_invalidate

        fact = dict(subject="Dax", predicate="likes", object="tea")
        first = tool_kg_add(**fact)
        assert tool_kg_invalidate(**fact, ended="2026-08-15")["success"]
        again = tool_kg_add(**fact, valid_from="2026-08-16")
        assert "reason" not in again
        assert again["triple_id"] != first["triple_id"]

    def test_kg_add_with_blank_optional_fields_repeats_the_open_fact(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        fact = dict(subject="Ann", predicate="works_at", object="Acme")
        first = tool_kg_add(**fact)
        repeat = tool_kg_add(**fact, valid_from="", valid_to="", source_file="x.md")
        assert repeat["triple_id"] == first["triple_id"]
        assert repeat["reason"] == "already_exists"
        assert "not_applied" not in repeat
        # A blank field was not supplied, so it is not listed as dropped.
        assert "not_applied" not in tool_kg_add(**fact, valid_to="", source_file="")

        (stored,) = kg.query_entity("Ann")
        assert stored["current"] is True
        assert stored["valid_to"] is None
        assert stored["source_file"] == "x.md"

    def test_kg_add_names_the_fields_a_reused_fact_did_not_store(
        self, monkeypatch, config, palace_path, kg, tmp_path
    ):
        """#2268: a repeat must not look like a fresh insert, in the reply or the log."""
        import json

        from mempalace import wal

        wal_file = tmp_path / "write_log.jsonl"
        monkeypatch.setattr(wal, "_WAL_FILE", wal_file)
        monkeypatch.setattr(wal, "_WAL_INITIALIZED_DIR", None)
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        fact = dict(subject="dax", predicate="likes", object="tea")
        first = tool_kg_add(**fact, source_closet="cap_1")
        assert set(first) == {"success", "triple_id", "fact"}

        second = tool_kg_add(**fact, source_closet="cap_2", source_file="notes.md")
        assert second["success"] is True
        assert second["triple_id"] == first["triple_id"]
        assert second["reason"] == "already_exists"
        # source_file was blank, so it is filled in; the closet was not.
        assert second["not_applied"] == ["source_closet"]
        (stored,) = kg.query_entity("dax")
        assert stored["source_closet"] == "cap_1"
        assert stored["source_file"] == "notes.md"

        logged = json.loads(wal_file.read_text(encoding="utf-8").splitlines()[-1])
        assert logged["result"]["not_applied"] == ["source_closet"]

    def test_kg_add_forwards_source_provenance(self, monkeypatch, config, palace_path, kg):
        """Regression #1314 case 3: source_file / source_drawer_id reach storage."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="operating-verb",
            predicate="candidate",
            object="husbandry",
            valid_from="2026-04-28",
            source_closet="closet-42",
            source_file="docs/decisions.md",
            source_drawer_id="drawer_abc123",
        )
        assert result["success"] is True

        triple_id = result["triple_id"]
        # Read raw row to verify all provenance columns persisted.
        with kg._lock:
            row = (
                kg._conn()
                .execute(
                    "SELECT source_closet, source_file, source_drawer_id FROM triples WHERE id = ?",
                    (triple_id,),
                )
                .fetchone()
            )
        assert row is not None
        assert row["source_closet"] == "closet-42"
        assert row["source_file"] == "docs/decisions.md"
        assert row["source_drawer_id"] == "drawer_abc123"

    def test_kg_invalidate_returns_actual_ended_date(
        self, monkeypatch, config, palace_path, seeded_kg
    ):
        """Regression #1314 case 2: response reports the resolved date, not 'today'."""
        from datetime import date as _date

        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        # Caller-supplied date round-trips into the response.
        explicit = tool_kg_invalidate(
            subject="Max",
            predicate="does",
            object="swimming",
            ended="2026-04-28",
        )
        assert explicit["ended"] == "2026-04-28"

        # Caller-omitted date resolves to today's ISO date — never the
        # literal string "today" the buggy implementation used to return.
        #
        # This used to target ("Max", "loves", "Chess"), a fact the seeded_kg
        # fixture never creates ("loves" is not seeded and the object is the
        # lowercase "chess"). It passed only because invalidate reported
        # success for an UPDATE that matched zero rows.
        implicit = tool_kg_invalidate(
            subject="Max",
            predicate="does",
            object="chess",
        )
        assert implicit["success"] is True, implicit
        assert implicit["matched"] == 1
        assert implicit["ended"] != "today"
        assert implicit["ended"] == _date.today().isoformat()

    def test_kg_invalidate_reports_matched_count(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        result = tool_kg_invalidate(
            subject="Max", predicate="does", object="swimming", ended="2026-04-28"
        )
        assert result["success"] is True
        assert result["matched"] == 1
        assert result["ended"] == "2026-04-28"

    def test_kg_invalidate_fails_when_no_active_fact_matches(
        self, monkeypatch, config, palace_path, seeded_kg
    ):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        # Unknown fact.
        missing = tool_kg_invalidate(subject="Max", predicate="loves", object="Chess")
        assert missing["success"] is False
        assert missing["matched"] == 0
        assert "no active fact matched" in missing["error"]
        assert "ended" not in missing

        # A fact that was already ended has no active row left to end.
        first = tool_kg_invalidate(subject="Max", predicate="does", object="swimming")
        assert first["success"] is True
        again = tool_kg_invalidate(subject="Max", predicate="does", object="swimming")
        assert again["success"] is False
        assert again["matched"] == 0

    def test_kg_invalidate_wal_records_the_outcome(
        self, monkeypatch, config, palace_path, seeded_kg, tmp_path
    ):
        # The intent entry is written before the graph knows whether anything
        # matches, so the outcome entry is what tells a WAL reader that a
        # mistyped invalidate changed nothing.
        import json

        from mempalace import wal

        wal_file = tmp_path / "write_log.jsonl"
        monkeypatch.setattr(wal, "_WAL_FILE", wal_file)
        monkeypatch.setattr(wal, "_WAL_INITIALIZED_DIR", None)
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        def entries():
            lines = wal_file.read_text().splitlines()
            return [e for e in map(json.loads, lines) if e["operation"] == "kg_invalidate"]

        missing = tool_kg_invalidate(subject="Max", predicate="loves", object="Chess")
        assert missing["success"] is False
        intent, outcome = entries()
        assert intent["result"] is None
        assert intent["params"]["object"] == "Chess"
        assert outcome["result"]["success"] is False
        assert outcome["result"]["matched"] == 0
        assert "params" not in outcome

        ended = tool_kg_invalidate(
            subject="Max", predicate="does", object="swimming", ended="2026-04-28"
        )
        assert ended["success"] is True
        outcome = entries()[-1]
        assert outcome["result"]["success"] is True
        assert outcome["result"]["matched"] == 1
        assert outcome["result"]["ended"] == "2026-04-28"

    def test_kg_timeline(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_timeline

        result = tool_kg_timeline(entity="Alice")
        assert result["count"] > 0
        assert result["total"] >= result["count"]
        assert result["offset"] == 0
        assert result["limit"] == 100

    def test_kg_timeline_paginates(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_timeline

        full = tool_kg_timeline()
        total = full["total"]
        assert total == full["count"]  # seeded KG fits in one default page

        page1 = tool_kg_timeline(limit=2, offset=0)
        page2 = tool_kg_timeline(limit=2, offset=2)
        assert page1["count"] == 2
        assert page1["total"] == total
        assert page1["offset"] == 0 and page1["limit"] == 2
        assert page2["offset"] == 2
        # pages are disjoint and in timeline order
        assert page1["timeline"] + page2["timeline"] == full["timeline"][: 2 + page2["count"]]

    def test_kg_timeline_clamps_pagination_args(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_timeline

        result = tool_kg_timeline(limit=10_000, offset=-3)
        assert result["limit"] == 100  # clamped to _MAX_RESULTS
        assert result["offset"] == 0

    def test_kg_stats(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_stats

        result = tool_kg_stats()
        assert result["entities"] >= 4

    # --- Date validation at the MCP boundary (issue #1164) ---

    def test_kg_add_rejects_invalid_valid_from(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="Alice",
            predicate="likes",
            object="coffee",
            valid_from="Jan 2025",
        )
        assert result["success"] is False
        assert "valid_from" in result["error"]
        assert "ISO-8601" in result["error"]

    def test_kg_query_rejects_invalid_as_of(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_query

        result = tool_kg_query(entity="Max", as_of="March 2026")
        assert "error" in result
        assert "as_of" in result["error"]

    def test_kg_invalidate_rejects_invalid_ended(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        result = tool_kg_invalidate(
            subject="Max",
            predicate="does",
            object="chess",
            ended="yesterday",
        )
        assert result["success"] is False
        assert "ended" in result["error"]

    def test_kg_query_rejects_partial_iso_dates(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_query

        # Partial ISO dates are rejected: KG queries compare TEXT dates
        # lexicographically, so "2026-01-01" <= "2026" is False, which
        # silently excludes facts. Reject at the boundary — only YYYY-MM-DD
        # produces correct results.
        for value in ("2026", "2026-03"):
            result = tool_kg_query(entity="Max", as_of=value)
            assert "error" in result, f"accepted partial date {value!r}: {result}"

        # Full ISO-8601 dates still pass.
        result = tool_kg_query(entity="Max", as_of="2026-03-15")
        assert "error" not in result, f"rejected valid date: {result}"

    def test_kg_add_accepts_datetime_valid_from(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        result = mcp_server.tool_kg_add(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-05-06T14:23:00Z",
        )

        assert result["success"] is True

        facts = kg.query_entity("Alice", direction="outgoing")
        fact = next(r for r in facts if r["predicate"] == "works_at" and r["object"] == "Acme")

        assert fact["valid_from"] == "2026-05-06T14:23:00Z"

    def test_kg_add_accepts_datetime_valid_to(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        result = mcp_server.tool_kg_add(
            "Alice",
            "worked_at",
            "OldCo",
            valid_from="2026-05-06T14:00:00Z",
            valid_to="2026-05-06T15:00:00Z",
        )

        assert result["success"] is True

        facts = kg.query_entity("Alice", direction="outgoing")
        fact = next(r for r in facts if r["predicate"] == "worked_at" and r["object"] == "OldCo")

        assert fact["valid_from"] == "2026-05-06T14:00:00Z"
        assert fact["valid_to"] == "2026-05-06T15:00:00Z"

    def test_kg_query_accepts_datetime_as_of(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-05-06T14:00:00Z",
        )

        from mempalace import mcp_server

        result = mcp_server.tool_kg_query(
            "Alice",
            as_of="2026-05-06T14:23:00Z",
            direction="outgoing",
        )

        assert "error" not in result
        assert result["as_of"] == "2026-05-06T14:23:00Z"
        assert result["count"] == 1
        assert result["facts"][0]["object"] == "Acme"

    def test_kg_query_as_of_does_not_duplicate_ended_facts(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-01-01",
            valid_to="2026-06-01",
        )
        result = mcp_server.tool_kg_query("Alice", as_of="2026-04-01", direction="outgoing")
        assert result["count"] == 1
        assert len(result["active_facts"]) == 1
        assert result["historical_facts"] == []

    def test_kg_query_excludes_future_valid_from_from_active(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        kg.add_triple("Alice", "starts", "school", valid_from="2099-01-01")
        kg.add_triple("Alice", "lives_in", "Town", valid_from="2020-01-01")
        result = mcp_server.tool_kg_query("Alice", direction="outgoing")
        active_preds = {r["predicate"] for r in result["active_facts"]}
        future_preds = {r["predicate"] for r in result["future_facts"]}
        assert "lives_in" in active_preds
        assert "starts" not in active_preds
        assert "starts" in future_preds

    def test_kg_query_keeps_bounded_future_end_as_active(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        kg.add_triple(
            "Alice",
            "on_med",
            "Empagliflozin",
            valid_from="2025-01-01",
            valid_to="2099-12-31",
        )
        kg.add_triple(
            "Alice",
            "on_med",
            "Metformin",
            valid_from="2020-01-01",
            valid_to="2025-01-01",
        )
        result = mcp_server.tool_kg_query("Alice", direction="outgoing")
        active_objs = {r["object"] for r in result["active_facts"]}
        historical_objs = {r["object"] for r in result["historical_facts"]}
        assert "Empagliflozin" in active_objs
        assert "Empagliflozin" not in historical_objs
        assert "Metformin" in historical_objs

    def test_kg_invalidate_accepts_datetime_ended(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-05-06T14:00:00Z",
        )

        from mempalace import mcp_server

        result = mcp_server.tool_kg_invalidate(
            "Alice",
            "works_at",
            "Acme",
            ended="2026-05-06T14:23:00Z",
        )

        assert result["success"] is True
        assert result["ended"] == "2026-05-06T14:23:00Z"

        facts = kg.query_entity("Alice", direction="outgoing")
        fact = next(r for r in facts if r["predicate"] == "works_at" and r["object"] == "Acme")

        assert fact["valid_to"] == "2026-05-06T14:23:00Z"

    def test_kg_add_rejects_non_canonical_datetimes(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        invalid_values = [
            "2026-05-06T14:23:00+02:00",
            "2026-05-06T14:23:00-05:30",
            "2026-05-06T14:23:00.123Z",
            "2026-05-06 14:23:00",
            "2026-05-06T14:23:00",
        ]

        for value in invalid_values:
            result = mcp_server.tool_kg_add(
                "Alice",
                "works_at",
                "Acme",
                valid_from=value,
            )

            assert result["success"] is False, value
            assert "valid_from" in result["error"]
            assert "YYYY-MM-DDTHH:MM:SSZ" in result["error"]

    def test_kg_query_rejects_non_canonical_datetime_as_of(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        invalid_values = [
            "2026-05-06T14:23:00+02:00",
            "2026-05-06T14:23:00-05:30",
            "2026-05-06T14:23:00.123Z",
            "2026-05-06 14:23:00",
            "2026-05-06T14:23:00",
        ]

        for value in invalid_values:
            result = mcp_server.tool_kg_query(
                "Alice",
                as_of=value,
                direction="outgoing",
            )

            assert "error" in result, value
            assert "as_of" in result["error"]
            assert "YYYY-MM-DDTHH:MM:SSZ" in result["error"]

    def test_kg_invalidate_rejects_non_canonical_ended(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        kg.add_triple(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-05-06T14:00:00Z",
        )

        from mempalace import mcp_server

        invalid_values = [
            "2026-05-06T14:23:00+02:00",
            "2026-05-06T14:23:00-05:30",
            "2026-05-06T14:23:00.123Z",
            "2026-05-06 14:23:00",
            "2026-05-06T14:23:00",
        ]

        for value in invalid_values:
            result = mcp_server.tool_kg_invalidate(
                "Alice",
                "works_at",
                "Acme",
                ended=value,
            )

            assert result["success"] is False, value
            assert "ended" in result["error"]
            assert "YYYY-MM-DDTHH:MM:SSZ" in result["error"]

    def test_kg_add_rejects_timezone_offset_datetime(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        result = mcp_server.tool_kg_add(
            "Alice",
            "works_at",
            "Acme",
            valid_from="2026-05-06T14:23:00+02:00",
        )

        assert result["success"] is False
        assert "valid_from" in result["error"]
        assert "YYYY-MM-DDTHH:MM:SSZ" in result["error"]


# ── Diary Tools ─────────────────────────────────────────────────────────


class TestKGLazyCache:
    """Lazy per-path KnowledgeGraph cache (issue #1136)."""

    def test_lazy_init_no_import_side_effect(self, tmp_path):
        """Importing mcp_server must not create knowledge_graph.sqlite3.

        Runs in a fresh subprocess with HOME pointed at tmp_path so the
        assertion targets a clean filesystem, independent of conftest's
        session-level HOME patch.
        """

        kg_file = tmp_path / ".mempalace" / "knowledge_graph.sqlite3"
        env = {k: v for k, v in os.environ.items() if not k.startswith("MEMPAL")}
        env["HOME"] = str(tmp_path)
        env["USERPROFILE"] = str(tmp_path)
        result = subprocess.run(
            [sys.executable, "-c", "import mempalace.mcp_server"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"import failed: {result.stderr}"
        assert not kg_file.exists(), f"import created sqlite file at {kg_file} as a side effect"

    def test_get_kg_returns_same_instance(self, tmp_path, monkeypatch):
        """Two calls with the same resolved path return the same KG."""
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_kg_by_path", {})
        monkeypatch.setattr(mcp_server, "_palace_flag_given", True)
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path))

        kg1 = mcp_server._get_kg()
        kg2 = mcp_server._get_kg()
        assert kg1 is kg2
        assert len(mcp_server._kg_by_path) == 1

    def test_get_kg_different_paths_different_instances(self, tmp_path, monkeypatch):
        """Different palace paths map to different KG instances."""
        from mempalace import mcp_server

        tmp_a = tmp_path / "a"
        tmp_b = tmp_path / "b"
        tmp_a.mkdir()
        tmp_b.mkdir()

        monkeypatch.setattr(mcp_server, "_kg_by_path", {})
        monkeypatch.setattr(mcp_server, "_palace_flag_given", True)

        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_a))
        kg_a = mcp_server._get_kg()
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_b))
        kg_b = mcp_server._get_kg()

        assert kg_a is not kg_b
        assert len(mcp_server._kg_by_path) == 2

    def test_multi_tenant_env_switch(self, tmp_path, monkeypatch):
        """The issue #1136 acceptance scenario.

        Rotating MEMPALACE_PALACE_PATH between MCP tool calls must route
        each call to the correct tenant's KG sqlite file.
        """
        from mempalace import mcp_server

        tmp_a = tmp_path / "tenant_a"
        tmp_b = tmp_path / "tenant_b"
        tmp_a.mkdir()
        tmp_b.mkdir()

        monkeypatch.setattr(mcp_server, "_kg_by_path", {})
        monkeypatch.setattr(mcp_server, "_palace_flag_given", True)

        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_a))
        add_result = mcp_server.tool_kg_add(
            subject="alice_secret",
            predicate="owns",
            object="repo_a",
        )
        assert add_result.get("success") is True, add_result

        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_b))
        query_b = mcp_server.tool_kg_query(entity="alice_secret")
        assert query_b.get("count", 0) == 0, f"tenant B leaked tenant A's fact: {query_b}"

        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_a))
        query_a = mcp_server.tool_kg_query(entity="alice_secret")
        assert query_a.get("count", 0) >= 1, f"tenant A lost its own fact: {query_a}"


class TestKGLookupLengthCap:
    """Tools that only look up a stored value must not cap its length.

    A fact whose object is longer than MAX_NAME_LENGTH can already be in the
    graph (written before the cap existed, or by a path that skips it). The
    tools have to stay able to end, supersede and query it, while new names
    are still capped.
    """

    LONG = "x" * 130

    def test_invalidate_long_object(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_invalidate

        kg.add_triple("Bot", "notes", self.LONG, valid_from="2026-05-01")
        result = tool_kg_invalidate(
            subject="Bot", predicate="notes", object=self.LONG, ended="2026-06-01"
        )
        assert result["success"] is True, result
        current = [
            f
            for f in kg.query_entity("Bot", as_of="2026-07-01", direction="outgoing")
            if f["predicate"] == "notes"
        ]
        assert current == []

    def test_supersede_long_old_object(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_supersede

        kg.add_triple("Bot", "notes", self.LONG, valid_from="2026-05-01")
        result = tool_kg_supersede(
            subject="Bot",
            predicate="notes",
            old_object=self.LONG,
            new_object="short",
            at="2026-06-02",
        )
        assert result["success"] is True, result
        notes = [
            f["object"]
            for f in kg.query_entity("Bot", as_of="2026-06-02", direction="outgoing")
            if f["predicate"] == "notes"
        ]
        assert notes == ["short"]
        before = [
            f["object"]
            for f in kg.query_entity("Bot", as_of="2026-05-15", direction="outgoing")
            if f["predicate"] == "notes"
        ]
        assert before == [self.LONG]

    def test_query_long_entity(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_query

        kg.add_triple("Bot", "notes", self.LONG, valid_from="2026-05-01")
        result = tool_kg_query(entity=self.LONG)
        assert "error" not in result, result
        assert result["count"] == 1

    def test_timeline_long_entity(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_timeline

        kg.add_triple("Bot", "notes", self.LONG, valid_from="2026-05-01")
        result = tool_kg_timeline(entity=self.LONG)
        assert "error" not in result, result
        assert len(result["timeline"]) == 1

    def test_add_still_caps_object(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(subject="Bot", predicate="notes", object="y" * 200)
        assert result["success"] is False
        assert "exceeds maximum length" in result["error"]

    def test_supersede_still_caps_new_object(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_supersede

        kg.add_triple("Bot", "notes", "old", valid_from="2026-05-01")
        result = tool_kg_supersede(
            subject="Bot", predicate="notes", old_object="old", new_object="y" * 200
        )
        assert result["success"] is False
        assert "new_object exceeds maximum length" in result["error"]
        assert [
            f["object"]
            for f in kg.query_entity("Bot", direction="outgoing")
            if f["predicate"] == "notes"
        ] == ["old"]


# ── Structured error codes + MineAlreadyRunning (#1552) ─────────────────
