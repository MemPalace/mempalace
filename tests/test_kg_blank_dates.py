"""A blank date in the knowledge graph means no date, in every reader and writer.

Releases up to 3.12.1 stored ``""`` when a client sent a blank ``valid_from`` or
``valid_to`` for an optional field, so existing graphs can hold such rows.
"""

import logging
import sqlite3

import pytest
from _mcp_server_helpers import _patch_mcp_server

from mempalace.kg_normalize import off_vocabulary_facts
from mempalace.knowledge_graph import KnowledgeGraph, import_graph_rows
from mempalace.palace_audit import _read_kg


def _store_blank_dates(path):
    """Give every row the blank dates an older release wrote."""
    conn = sqlite3.connect(path)
    conn.execute("UPDATE triples SET valid_from = '', valid_to = ''")
    conn.commit()
    conn.close()


def _dates(path):
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT o.name, t.valid_from, t.valid_to FROM triples t "
        "JOIN entities o ON o.id = t.object ORDER BY t.rowid"
    ).fetchall()
    conn.close()
    return rows


@pytest.fixture
def blank_path(tmp_path):
    """A graph written by an older release: one open fact with blank dates."""
    path = str(tmp_path / "old.sqlite3")
    with KnowledgeGraph(path) as graph:
        graph.add_triple("Ann", "works_at", "Acme")
    _store_blank_dates(path)
    return path


@pytest.fixture
def blank_kg(blank_path):
    with KnowledgeGraph(blank_path) as graph:
        yield graph


def test_every_reader_sees_a_stored_blank_end_as_open(blank_kg):
    assert [f["current"] for f in blank_kg.query_entity("Ann")] == [True]
    assert [f["current"] for f in blank_kg.query_entity("Acme", direction="incoming")] == [True]
    assert [f["current"] for f in blank_kg.query_relationship("works_at")] == [True]
    assert [f["current"] for f in blank_kg.timeline("Ann")] == [True]
    assert len(blank_kg.query_entity("Ann", as_of="2024-01-01")) == 1
    assert len(blank_kg.query_relationship("works_at", as_of="2024-01-01")) == 1
    assert blank_kg.stats()["current_facts"] == 1
    assert blank_kg.stats()["expired_facts"] == 0
    assert [f["object"] for f in off_vocabulary_facts(blank_kg, ["status"])] == ["Acme"]


def test_a_stored_blank_end_can_be_ended(blank_kg):
    assert blank_kg.invalidate("Ann", "works_at", "Acme", ended="2025-01-01") == 1
    assert _dates(blank_kg.db_path) == [("Acme", None, "2025-01-01")]


def test_a_stored_blank_end_can_be_superseded(blank_kg):
    at = "2025-01-01T00:00:00Z"
    blank_kg.supersede("Ann", "works_at", "Acme", "Globex", at=at)
    assert _dates(blank_kg.db_path) == [("Acme", None, at), ("Globex", at, None)]


def test_a_stored_blank_end_can_be_rewritten(blank_kg):
    fact = off_vocabulary_facts(blank_kg, ["status"])[0]
    at = "2025-01-01T00:00:00Z"
    assert blank_kg.rewrite(fact["id"], "status", "works at Acme", at=at)
    assert _dates(blank_kg.db_path) == [("Acme", None, at), ("works at Acme", at, None)]


def test_adding_a_stored_blank_fact_again_reuses_it(blank_kg):
    blank_kg.add_triple("Ann", "works_at", "Acme", valid_from="2020-01-01")
    assert _dates(blank_kg.db_path) == [("Acme", "2020-01-01", None)]


def test_opening_changes_only_blank_dates(tmp_path, caplog):
    path = str(tmp_path / "old.sqlite3")
    with KnowledgeGraph(path) as graph:
        graph.add_triple("Ann", "works_at", "Acme")
        _store_blank_dates(path)
        graph.add_triple("Ann", "lived_in", "Oslo", valid_from="2010-01-01", valid_to="2012-12-31")
        graph.add_triple("Ann", "likes", "tea", valid_from="2020-01-01")
    before = [r for r in _dates(path) if r[0] != "Acme"]
    with caplog.at_level(logging.INFO, logger="mempalace.knowledge_graph"):
        KnowledgeGraph(path).close()
        assert "1 fact(s)" in caplog.text
        caplog.clear()
        KnowledgeGraph(path).close()
        assert caplog.text == ""
    assert _dates(path) == [("Acme", None, None)] + before


def test_a_graph_that_cannot_be_written_still_opens(blank_path, caplog):
    class ReadOnlyGraph(KnowledgeGraph):
        def _conn(self):
            conn = super()._conn()
            conn.execute("PRAGMA query_only = ON")
            return conn

    with ReadOnlyGraph(blank_path) as graph:
        assert [f["object"] for f in graph.query_entity("Ann")] == ["Acme"]
    assert "blank date" in caplog.text
    assert _dates(blank_path) == [("Acme", "", "")]


def test_audit_counts_a_blank_end_as_current_before_the_graph_is_opened(blank_path):
    out = _read_kg(blank_path)
    assert (out["current_facts"], out["expired_facts"]) == (1, 0)
    assert out["distinct_predicates"] == 1
    assert _dates(blank_path) == [("Acme", "", "")]  # an audit never writes


@pytest.mark.parametrize("apply", [False, True])
def test_import_reads_a_blank_end_as_open(tmp_path, blank_path, apply):
    same = str(tmp_path / "same.sqlite3")
    with KnowledgeGraph(same) as graph:
        graph.add_triple("Ann", "works_at", "Acme")
    assert import_graph_rows(blank_path, same, apply=apply)["triples"]["present"] == 1

    other = str(tmp_path / "other.sqlite3")
    with KnowledgeGraph(other) as graph:
        graph.add_triple("Ann", "works_at", "Globex")
    counts = import_graph_rows(blank_path, other, apply=apply)["triples"]
    assert (counts["added"], len(counts["conflicts"])) == (0, 1)

    empty = str(tmp_path / "empty.sqlite3")
    KnowledgeGraph(empty).close()
    assert import_graph_rows(blank_path, empty, apply=apply)["triples"]["added"] == 1
    assert _dates(empty) == ([("Acme", None, None)] if apply else [])
    assert _dates(blank_path) == [("Acme", "", "")]  # the source is only read


def test_a_replicated_blank_end_is_stored_as_open(blank_path, kg):
    conn = sqlite3.connect(blank_path)
    conn.row_factory = sqlite3.Row
    for table in ("entities", "triples"):
        for row in conn.execute(f"SELECT * FROM {table}").fetchall():
            kg.apply_row(table, dict(row))
    conn.close()
    assert _dates(kg.db_path) == [("Acme", None, None)]


def test_a_blank_boundary_ends_the_old_fact_now(monkeypatch, config, kg):
    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace.mcp_server import tool_kg_supersede

    kg.add_triple("Ann", "works_at", "Acme")
    assert tool_kg_supersede("Ann", "works_at", "Acme", "Globex", at="")["success"] is True
    (_, _, ended), (_, started, end) = _dates(kg.db_path)
    assert ended and ended == started
    assert end is None

    fact = off_vocabulary_facts(kg, ["status"])[0]
    assert kg.rewrite(fact["id"], "status", "works at Globex", at="")
    assert _dates(kg.db_path)[1][2]


def test_blank_dates_from_a_client(monkeypatch, config, kg):
    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace.mcp_server import tool_kg_add, tool_kg_query

    first = tool_kg_add("Ann", "works_at", "Acme", valid_from="", valid_to="")
    again = tool_kg_add("Ann", "works_at", "Acme", valid_from="2020-01-01", valid_to="")
    assert again["triple_id"] == first["triple_id"]
    assert _dates(kg.db_path) == [("Acme", "2020-01-01", None)]

    # A blank as_of is no date either: ended facts must not be listed as active.
    kg.add_triple("Ann", "lived_in", "Oslo", valid_from="2010-01-01", valid_to="2012-12-31")
    result = tool_kg_query("Ann", as_of="")
    assert [f["object"] for f in result["active_facts"]] == ["Acme"]
    assert [f["object"] for f in result["historical_facts"]] == ["Oslo"]


BLANK_SOURCE = {"source_closet": "", "source_file": "", "source_drawer_id": "", "adapter_name": ""}


def test_provenance_can_be_added_after_blank_strings(kg):
    source = {
        "source_closet": "c1",
        "source_file": "notes.md",
        "source_drawer_id": "d1",
        "adapter_name": "git",
    }
    kg.add_triple("Ann", "works_at", "Acme", **BLANK_SOURCE)
    kg.add_triple("Ann", "works_at", "Acme", **source)
    row = kg._conn().execute(f"SELECT {', '.join(source)} FROM triples").fetchall()
    assert [dict(r) for r in row] == [source]


def test_a_closed_fact_repeated_with_and_without_blank_provenance_is_one_fact(kg):
    period = {"valid_from": "2010-01-01", "valid_to": "2012-12-31"}
    first = kg.add_triple("Ann", "works_at", "Acme", **period, **BLANK_SOURCE)
    assert kg.add_triple("Ann", "works_at", "Acme", **period) == first
    assert kg.add_triple("Ann", "works_at", "Acme", **period, **BLANK_SOURCE) == first
    assert kg.add_triple("Ann", "works_at", "Acme", **period, source_file="notes.md") != first
