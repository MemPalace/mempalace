"""Fact transitions in the temporal graph, independent of write order."""

import pytest

from mempalace.knowledge_graph import KnowledgeGraph

AT = "2026-04-16T12:00:00Z"
START = "2026-04-16"
STOP = "2026-04-17"


def test_diff_uses_half_open_windows_and_stored_date_semantics(kg):
    old = kg.add_triple("App", "uses", "A", valid_from="2025-01-01", valid_to=START)
    new = kg.add_triple("App", "uses", "B", valid_from=START)
    kg.add_triple("App", "uses", "C", valid_from=STOP)

    page = kg.diff(START, before=STOP)
    assert page["count"] == 2
    assert page["updated"] == []
    [addition] = page["added"]
    [ending] = page["invalidated"]
    assert (addition["triple_id"], addition["at"]) == (new, "2026-04-16T00:00:00Z")
    assert (ending["triple_id"], ending["at"]) == (old, "2026-04-16T23:59:59Z")
    assert ending["old_object"] == "A"
    assert kg.diff(AT, before=ending["at"])["count"] == 0
    assert kg.diff(ending["at"], before=STOP)["invalidated"] == [ending]


def test_shared_boundary_survives_replay_and_pagination(kg):
    old = kg.add_triple("App", "uses", "A", valid_from="2025-01-01")
    new = kg.supersede("App", "uses", "A", "B", at=AT)
    assert kg.supersede("App", "uses", "A", "B", at=AT) == new
    other = kg.add_triple("Other", "uses", "C", valid_from=AT)
    kg.add_entity("APP")

    pages = [kg.diff(AT, before=STOP, limit=1, offset=i) for i in range(3)]
    assert [p["count"] for p in pages] == [1, 1, 0]
    assert [p["has_more"] for p in pages] == [True, False, False]
    assert not any(p["invalidated"] for p in pages)
    [change] = [u for p in pages for u in p["updated"]]
    assert change == {
        "at": AT,
        "basis": "shared_boundary",
        "subject": "APP",
        "predicate": "uses",
        "old_object": "A",
        "new_object": "B",
        "old_triple_id": old,
        "new_triple_id": new,
    }
    [addition] = [a for p in pages for a in p["added"]]
    assert addition["triple_id"] == other
    assert pages == [kg.diff(AT, before=STOP, limit=1, offset=i) for i in range(3)]


def test_concurrent_values_and_changed_predicates_never_guess_a_pair(kg):
    kg.add_triple("App", "uses", "A", valid_to=AT)
    kg.add_triple("App", "uses", "B", valid_from=AT)
    kg.add_triple("App", "uses", "C", valid_from=AT)
    kg.add_triple("App", "hosts", "D", valid_to=AT)
    kg.add_triple("App", "runs", "E", valid_from=AT)
    kg.add_triple("Site", "serves", "F", valid_to=AT)
    kg.add_triple("Site", "serves", "F", valid_from=AT)

    page = kg.diff(AT, before=STOP)
    assert page["updated"] == []
    assert sorted(a["object"] for a in page["added"]) == ["B", "C", "E", "F"]
    assert sorted(i["old_object"] for i in page["invalidated"]) == ["A", "D", "F"]


def test_unresolved_endpoints_count_toward_ambiguity_without_taking_page_slots(kg):
    kg.add_triple("App", "uses", "A", valid_to=AT)
    kg.add_triple("App", "uses", "B", valid_from=AT)
    kg.add_triple("Site", "uses", "C", valid_from=AT)
    for subject in ("app", "site"):
        # An incomplete replica can have the fact before the object entity.
        kg.apply_row(
            "triples",
            {
                "id": "000-" + subject,
                "subject": subject,
                "predicate": "uses",
                "object": "missing",
                "valid_to": AT,
            },
        )

    pages = [kg.diff(AT, before=STOP, limit=1, offset=i) for i in range(3)]
    assert [p["has_more"] for p in pages] == [True, True, False]
    assert not any(p["updated"] for p in pages)
    assert sorted(a["object"] for p in pages for a in p["added"]) == ["B", "C"]
    assert [i["old_object"] for p in pages for i in p["invalidated"]] == ["A"]


def test_legacy_utc_boundaries_are_precise_but_dates_are_not(kg):
    kg.add_triple("App", "uses", "A", valid_to=AT)
    kg.add_triple("App", "uses", "B", valid_from=AT)
    with kg._lock:
        kg._conn().execute("UPDATE triples SET valid_to = replace(valid_to, 'Z', '+00:00')")
    kg.add_triple("Site", "uses", "C", valid_to="2026-04-16T00:00:00Z")
    kg.add_triple("Site", "uses", "D", valid_from=START)
    kg.add_triple("Empty", "uses", "E", valid_from=AT, valid_to=AT)

    page = kg.diff(START, before=STOP)
    assert [u["subject"] for u in page["updated"]] == ["App"]
    assert [i["old_object"] for i in page["invalidated"]] == ["C"]
    assert [a["object"] for a in page["added"]] == ["D"]


def test_extraction_is_a_fallback_not_a_handover_or_write_log(kg):
    kg.add_triple("App", "uses", "A", valid_to=AT)
    tid = kg.add_triple("App", "uses", "B")
    kg.add_triple("Past", "uses", "C", valid_to="2025-01-01")
    kg.add_triple("Backfill", "uses", "D", valid_from="2025-01-01")
    kg.add_triple("Future", "uses", "E", valid_from=STOP)
    with kg._lock:
        kg._conn().execute("UPDATE triples SET extracted_at = '2026-04-16 12:00:00'")
    assert kg.add_triple("App", "uses", "B", source_file="more evidence") == tid

    page = kg.diff("2026-04-16T12:00:00.123456+00:00", before=STOP)
    assert page["since"] == AT
    assert page["before"] == "2026-04-17T00:00:00Z"
    assert page["updated"] == []
    [ending] = page["invalidated"]
    assert ending["old_object"] == "A"
    [addition] = page["added"]
    assert addition["at"] == AT
    assert addition["basis"] == "extracted_at"
    assert addition["valid_from"] is None
    assert addition["triple_id"] == tid


def test_default_bounds_include_a_fresh_undated_fact_but_not_scheduled_changes():
    with KnowledgeGraph.empty() as graph:
        graph.add_triple("App", "uses", "A")
        graph.add_triple("App", "uses", "B", valid_from="9999-01-01")
        page = graph.diff("1970-01-01")
        [addition] = page["added"]
        assert addition["object"] == "A"
        assert addition["at"] < page["before"]


def test_closed_handle_does_not_recreate_a_removed_graph(tmp_path):
    path = tmp_path / "graph.sqlite3"
    with KnowledgeGraph(str(path)) as graph:
        graph.add_triple("App", "uses", "A", valid_from=START)
    assert graph.diff(START, before=STOP)["count"] == 1
    graph.close()
    path.unlink()
    assert graph.diff(START, before=STOP)["count"] == 0
    assert not path.exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"since": ""},
        {"since": None},
        {"since": "2026-02-30"},
        {"since": "2026-04-16T12:00:00.123456+08:00"},
        {"since": START, "before": ""},
        {"since": START, "before": "2026-04-16T00:00:00+00:00"},
        {"since": STOP, "before": START},
        {"since": START, "limit": 101},
        {"since": START, "offset": 2**63},
    ],
)
def test_invalid_windows_are_rejected(kg, kwargs):
    with pytest.raises(ValueError, match="since|before|limit|offset"):
        kg.diff(**kwargs)
