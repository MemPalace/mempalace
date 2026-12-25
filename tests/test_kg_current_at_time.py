"""One rule for "current at time t": start <= t and (no end or t < end)."""

import pytest
from _mcp_server_helpers import _patch_mcp_server

from mempalace import knowledge_graph
from mempalace.fact_checker import _kg_issues

NOON = "2026-06-02T12:00:00Z"
# 08:00 on 2 June in UTC+9, and 20:00 on 1 June in UTC-7.
EAST_2_JUNE = "2026-06-01T23:00:00Z"
WEST_1_JUNE = "2026-06-02T03:00:00Z"

# valid_from, valid_to, now, period
PERIODS = [
    pytest.param(None, None, NOON, "active", id="undated"),
    pytest.param("2020-01-01", None, NOON, "active", id="open"),
    pytest.param("2099-01-01", None, NOON, "future", id="future-start"),
    pytest.param("2020-01-01", "2099-01-01", NOON, "active", id="future-end"),
    pytest.param("2098-01-01", "2099-01-01", NOON, "future", id="future-period"),
    pytest.param("2020-01-01", "2021-01-01", NOON, "historical", id="past-period"),
    pytest.param(None, "2021-01-01", NOON, "historical", id="undated-start-past-end"),
    pytest.param(NOON, None, NOON, "active", id="starts-now"),
    pytest.param("2026-06-02T12:00:01Z", None, NOON, "future", id="starts-next-second"),
    pytest.param("2020-01-01", NOON, NOON, "historical", id="ends-now"),
    pytest.param("2020-01-01", "2026-06-02T12:00:01Z", NOON, "active", id="ends-next-second"),
    pytest.param(NOON, NOON, NOON, "historical", id="empty-period"),
    # A date-only value is a whole UTC day, whatever the caller's local date is.
    pytest.param("2026-06-02", None, NOON, "active", id="date-starts-today"),
    pytest.param("2020-01-01", "2026-06-02", NOON, "active", id="date-ends-today"),
    pytest.param("2020-01-01", "2026-06-01", NOON, "historical", id="date-ended-yesterday"),
    pytest.param("2026-06-02", None, EAST_2_JUNE, "future", id="east-starts-local-today"),
    pytest.param("2020-01-01", "2026-06-02", EAST_2_JUNE, "active", id="east-ends-local-today"),
    pytest.param("2020-01-01", "2026-06-01", EAST_2_JUNE, "active", id="east-ended-yesterday"),
    pytest.param("2026-06-02", None, WEST_1_JUNE, "active", id="west-starts-local-tomorrow"),
    pytest.param("2020-01-01", "2026-06-01", WEST_1_JUNE, "historical", id="west-ends-local-today"),
    pytest.param("2020-01-01", "2026-06-02", WEST_1_JUNE, "active", id="west-ends-local-tomorrow"),
]


@pytest.fixture
def at(monkeypatch, config, kg):
    """Point the MCP tools at ``kg`` and return a function that sets the clock."""
    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)

    def set_clock(now):
        monkeypatch.setattr(knowledge_graph, "utc_now_z", lambda: now)
        monkeypatch.setattr(mcp_server, "utc_now_z", lambda: now)
        return mcp_server

    return set_clock


def _windows(kg, obj):
    return sorted(
        ((f["valid_from"], f["valid_to"]) for f in kg.query_entity("Ann") if f["object"] == obj),
        key=str,
    )


def _current(kg):
    return [f["object"] for f in kg.query_entity("Ann") if f["current"]]


@pytest.mark.parametrize("valid_from, valid_to, now, period", PERIODS)
def test_every_reader_agrees_on_the_period(at, kg, valid_from, valid_to, now, period):
    mcp_server = at(now)
    kg.add_triple("Ann", "has", "Licence", valid_from=valid_from, valid_to=valid_to)
    is_current = period == "active"

    result = mcp_server.tool_kg_query("Ann")
    buckets = {name: len(result[f"{name}_facts"]) for name in ("active", "historical", "future")}
    assert buckets == {name: int(name == period) for name in buckets}

    rows = [
        *result["facts"],
        *kg.query_entity("Licence", direction="incoming"),
        *kg.query_entity("Ann", direction="both"),
        *kg.query_relationship("has"),
        *kg.timeline("Ann"),
        *kg.timeline(),
    ]
    assert [row["current"] for row in rows] == [is_current] * 6
    assert len(kg.query_entity("Ann", as_of=now)) == int(is_current)

    stats = kg.stats()
    assert stats["current_facts"] == buckets["active"]
    assert stats["expired_facts"] == buckets["historical"]
    assert stats["future_facts"] == buckets["future"]


def test_current_flag_when_the_entity_is_found_by_partial_name(at, kg):
    at(NOON)
    kg.add_triple("Ann Smith", "has", "Red Licence", valid_to="2099-01-01")
    kg.add_triple("Ann Smith", "has", "Blue Licence", valid_from="2099-01-01")
    flags = {f["object"]: f["current"] for f in kg.query_entity("Ann")}
    assert flags == {"Red Licence": True, "Blue Licence": False}


def test_blank_end_stored_by_an_older_version_is_an_open_fact(at, kg):
    mcp_server = at(NOON)
    kg.add_triple("Ann", "has", "Licence", valid_from="2020-01-01")
    kg._conn().execute("UPDATE triples SET valid_to=''")
    assert _current(kg) == ["Licence"]
    assert len(kg.query_entity("Ann", as_of=NOON)) == 1
    assert len(mcp_server.tool_kg_query("Ann")["active_facts"]) == 1
    assert kg.invalidate("Ann", "has", "Licence", ended=NOON) == 1


# --- ending a fact that has a known future end ---


@pytest.mark.parametrize("ended", ["2026-06-01", NOON, "2030-01-01"])
def test_invalidate_ends_a_fact_before_its_known_end(at, kg, ended):
    mcp_server = at(NOON)
    kg.add_triple("Ann", "has", "Licence", valid_from="2020-01-01", valid_to="2099-01-01")

    result = mcp_server.tool_kg_invalidate("Ann", "has", "Licence", ended=ended)
    assert (result["success"], result["matched"], result["ended"]) == (True, 1, ended)
    assert _windows(kg, "Licence") == [("2020-01-01", ended)]

    again = mcp_server.tool_kg_invalidate("Ann", "has", "Licence", ended=ended)
    assert (again["success"], again["matched"]) == (False, 0)


@pytest.mark.parametrize("now", [NOON, EAST_2_JUNE, WEST_1_JUNE])
@pytest.mark.parametrize("known_end", [None, "2099-01-01"])
@pytest.mark.parametrize("caller", ["python", "mcp", "hermes"])
def test_a_fact_ended_without_a_date_stops_being_current_at_once(
    at, kg, tmp_path, monkeypatch, now, known_end, caller
):
    mcp_server = at(now)
    kg.add_triple("Ann", "husband", "Bob", valid_from="2020-01-01", valid_to=known_end)

    if caller == "python":
        assert kg.invalidate("Ann", "husband", "Bob") == 1
    elif caller == "mcp":
        result = mcp_server.tool_kg_invalidate("Ann", "husband", "Bob")
        assert (result["matched"], result["ended"]) == (1, now)
    else:
        from mempalace.integrations import hermes

        monkeypatch.setattr(hermes, "utc_now_z", lambda: now)
        provider = hermes.MempalaceProvider()
        monkeypatch.setattr(provider, "_kg_db_path", lambda: kg.db_path)
        result = provider._tool_kg_invalidate("Ann", "husband", "Bob")
        assert (result["matched"], result["ended"]) == (1, now)

    assert _windows(kg, "Bob") == [("2020-01-01", now)]
    result = mcp_server.tool_kg_query("Ann")
    assert result["active_facts"] == []
    assert [f["current"] for f in result["historical_facts"]] == [False]
    assert [f["current"] for f in kg.timeline("Ann")] == [False]
    stats = kg.stats()
    assert (stats["current_facts"], stats["expired_facts"]) == (0, 1)
    claim = {"subject": "Ann", "predicate": "brother", "object": "Bob", "span": "Ann is ..."}
    assert _kg_issues(kg, [claim]) == []


def test_invalidate_without_a_date_refuses_a_fact_whose_utc_day_has_not_begun(at, kg):
    # In UTC+9 the local date is already 2 June, but in UTC it is still 1 June.
    at(EAST_2_JUNE)
    kg.add_triple("Ann", "has", "Licence", valid_from="2026-06-02")
    with pytest.raises(ValueError, match="is before valid_from='2026-06-02'"):
        kg.invalidate("Ann", "has", "Licence")
    assert kg.invalidate("Ann", "has", "Licence", ended="2026-06-02") == 1


@pytest.mark.parametrize(
    "now, local_date, still_current",
    [(EAST_2_JUNE, "2026-06-02", True), (WEST_1_JUNE, "2026-06-01", False)],
)
def test_invalidate_with_the_local_date(at, kg, now, local_date, still_current):
    at(now)
    kg.add_triple("Ann", "has", "Licence", valid_from="2020-01-01", valid_to="2099-01-01")
    assert kg.invalidate("Ann", "has", "Licence", ended=local_date) == 1
    assert kg.invalidate("Ann", "has", "Licence", ended=local_date) == 0
    assert _windows(kg, "Licence") == [("2020-01-01", local_date)]
    assert bool(_current(kg)) is still_current


@pytest.mark.parametrize(
    "valid_to, ended",
    [
        pytest.param("2024-01-01", "2022-01-01", id="already-ended"),
        pytest.param(NOON, "2022-01-01", id="ended-this-second"),
        pytest.param("2030-01-01", "2031-01-01", id="would-extend"),
    ],
)
def test_invalidate_never_rewrites_a_past_end_or_extends_a_fact(at, kg, valid_to, ended):
    at(NOON)
    kg.add_triple("Ann", "has", "Licence", valid_from="2020-01-01", valid_to=valid_to)
    assert kg.invalidate("Ann", "has", "Licence", ended=ended) == 0
    assert _windows(kg, "Licence") == [("2020-01-01", valid_to)]


@pytest.mark.parametrize("planned_end", [None, "2099-12-31"])
def test_invalidate_leaves_a_planned_period_alone(at, kg, planned_end):
    at(NOON)
    kg.add_triple("Ann", "has", "Licence", valid_from="2020-01-01", valid_to="2030-01-01")
    kg.add_triple("Ann", "has", "Licence", valid_from="2099-01-01", valid_to=planned_end)
    assert len(_windows(kg, "Licence")) == 2
    assert kg.invalidate("Ann", "has", "Licence", ended=NOON) == 1
    assert _windows(kg, "Licence") == [("2020-01-01", NOON), ("2099-01-01", planned_end)]


def test_invalidate_before_an_open_fact_starts_is_still_refused(at, kg):
    at(NOON)
    kg.add_triple("Ann", "has", "Licence", valid_from="2099-01-01")
    with pytest.raises(ValueError, match="is before valid_from='2099-01-01'"):
        kg.invalidate("Ann", "has", "Licence", ended=NOON)
    assert _windows(kg, "Licence") == [("2099-01-01", None)]


# --- replacing a fact ---


def test_supersede_replaces_a_fact_before_its_known_end(at, kg):
    mcp_server = at(NOON)
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01", valid_to="2099-01-01")

    assert mcp_server.tool_kg_supersede("Ann", "works_at", "Old", "New")["success"] is True
    assert _windows(kg, "Old") == [("2020-01-01", NOON)]
    assert _windows(kg, "New") == [(NOON, None)]

    # Queried within the same second.
    result = mcp_server.tool_kg_query("Ann")
    assert [f["object"] for f in result["active_facts"]] == ["New"]
    assert [f["object"] for f in result["historical_facts"]] == ["Old"]


@pytest.mark.parametrize("starts", ["2099-01-01", "2026-06-02T12:00:01Z"])
def test_supersede_does_not_reuse_a_successor_that_has_not_started(at, kg, starts):
    at(NOON)
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01")
    planned = kg.add_triple("Ann", "works_at", "New", valid_from=starts)

    new = kg.supersede("Ann", "works_at", "Old", "New")
    assert new != planned
    assert _current(kg) == ["New"]
    assert _windows(kg, "New") == sorted([(NOON, None), (starts, None)], key=str)

    # A retry finds the fact it opened and adds nothing.
    assert kg.supersede("Ann", "works_at", "Old", "New") == new
    assert len(kg.query_entity("Ann")) == 3


@pytest.mark.parametrize("starts", [None, "2020-01-01", "2026-06-02", NOON])
def test_supersede_still_reuses_a_successor_that_covers_the_boundary(at, kg, starts):
    at(NOON)
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01")
    existing = kg.add_triple("Ann", "works_at", "New", valid_from=starts)
    assert kg.supersede("Ann", "works_at", "Old", "New") == existing
    assert len(kg.query_entity("Ann")) == 2


def test_supersede_reuses_an_open_successor_with_a_blank_end(at, kg):
    at(NOON)
    existing = kg.add_triple("Ann", "works_at", "New", valid_from="2020-01-01")
    kg._conn().execute("UPDATE triples SET valid_to=''")
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01")
    assert kg.supersede("Ann", "works_at", "Old", "New") == existing
    assert _current(kg) == ["New"]


def test_ending_a_successor_leaves_its_planned_later_period(at, kg):
    at(NOON)
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01")
    kg.add_triple("Ann", "works_at", "New", valid_from="2099-01-01")
    kg.supersede("Ann", "works_at", "Old", "New")
    assert kg.invalidate("Ann", "works_at", "New") == 1
    assert _current(kg) == []
    assert _windows(kg, "New") == [(NOON, NOON), ("2099-01-01", None)]
    assert [f["object"] for f in kg.query_entity("Ann", as_of="2100-01-01")] == ["New"]


def test_supersede_at_a_future_date_can_be_brought_forward(at, kg):
    at(NOON)
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01")
    kg.supersede("Ann", "works_at", "Old", "New", at="2099-01-01")
    assert _current(kg) == ["Old"]

    kg.supersede("Ann", "works_at", "Old", "New")
    assert _current(kg) == ["New"]
    assert _windows(kg, "Old") == [("2020-01-01", NOON)]


def test_supersede_leaves_an_already_ended_old_fact_alone(at, kg):
    at(NOON)
    kg.add_triple("Ann", "works_at", "Old", valid_from="2020-01-01", valid_to="2024-01-01")
    kg.supersede("Ann", "works_at", "Old", "New", at="2022-01-01")
    assert _windows(kg, "Old") == [("2020-01-01", "2024-01-01")]


# --- a caller of the ``current`` flag ---


@pytest.mark.parametrize(
    "valid_from, valid_to, issues",
    [
        ("2020-01-01", "2099-01-01", ["relationship_mismatch"]),
        ("2099-01-01", None, []),
    ],
)
def test_fact_checker_compares_with_current_facts_only(at, kg, valid_from, valid_to, issues):
    at(NOON)
    kg.add_triple("Bob", "husband", "Alice", valid_from=valid_from, valid_to=valid_to)
    claim = {"subject": "Bob", "predicate": "brother", "object": "Alice", "span": "Bob is ..."}
    assert [issue["type"] for issue in _kg_issues(kg, [claim])] == issues
