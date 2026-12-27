"""Count interpretation and no-op deletion must preserve stored records."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

from mempalace import hallways, palace_graph
from mempalace.config import MempalaceConfig

COUNTS = [
    None,
    True,
    False,
    0,
    -7,
    4.9,
    -4.9,
    "7",
    "many",
    "1e2",
    "2.9",
    ".9",
    "-12xyz",
    " +04rest",
    "0x10",
    "１２",
    "\u00a03",
    "\x003",
    "6\x009",
    "",
    "-0",
    "9" * 100,
    "-" + "9" * 100,
    [],
    {"n": 9},
]


def config(tmp_path):
    return MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")


@pytest.mark.parametrize(
    "value", COUNTS + [float("nan"), float("inf"), -float("inf"), 1e200, -1e200, "0" * 5000 + "9"]
)
@pytest.mark.parametrize("default", [0, 7])
def test_count_matches_sqlite_cast_without_mutation(value, default):
    record = {"co_occurrence_count": value, "unknown": {"keep": True}}
    before = json.dumps(record)
    with closing(sqlite3.connect(":memory:")) as conn:
        expected = conn.execute(
            "SELECT CAST(COALESCE(?, ?) AS INTEGER)", (hallways._scalar(value), default)
        ).fetchone()[0]
    assert hallways.hallway_count(record, default=default) == expected
    assert json.dumps(record) == before


@given(
    st.one_of(
        st.text(max_size=60),
        st.floats(allow_nan=True, allow_infinity=True),
        st.integers(min_value=-(1 << 63), max_value=(1 << 63) - 1),
    )
)
@settings(max_examples=100, deadline=None)
def test_sqlite_count_parity_generated(value):
    with closing(sqlite3.connect(":memory:")) as conn:
        expected = conn.execute("SELECT CAST(COALESCE(?, 0) AS INTEGER)", (value,)).fetchone()[0]
    assert hallways.hallway_count({"co_occurrence_count": value}) == expected


def test_page_order_and_entities_match_before_after_import(tmp_path):
    cfg = config(tmp_path)
    path = Path(cfg.hallway_file)
    records = [
        {
            "id": f"{wing}-{i}",
            "wing": wing,
            "entity_a": f"Project{i}",
            "entity_b": f"Task{i}",
            "co_occurrence_count": value,
            "unknown": {"exact": " preserve me "},
        }
        for wing in ("alpha", "beta")
        for i, value in enumerate(COUNTS)
    ]
    path.write_text(json.dumps({"hallways": records}, indent=2))
    before = path.read_bytes()
    pre = hallways.list_hallways_page(limit=1000, config=cfg)
    entities = palace_graph.entity_tunnel_candidates(hallways.entity_strength_records(cfg))
    assert path.read_bytes() == before
    assert not Path(hallways._get_hallway_db(cfg)).exists()
    with hallways._writing(cfg):
        pass
    assert hallways.list_hallways_page(limit=1000, config=cfg) == pre
    assert palace_graph.entity_tunnel_candidates(hallways.entity_strength_records(cfg)) == entities
    assert hallways.list_hallways(config=cfg) == records
    assert next(tmp_path.glob("hallways.json.imported-*")).read_bytes() == before


def test_missing_delete_keeps_sqlite_and_late_json_bytes(tmp_path):
    cfg = config(tmp_path)
    records = [{"id": "present", "wing": "alpha", "unknown": {"keep": "exact"}}]
    hallways._save_hallways(records, cfg)
    db = Path(hallways._get_hallway_db(cfg))
    late = Path(cfg.hallway_file)
    late.write_bytes(b'{"hallways": [{"id": "late"}], "unknown": "keep"}\n')
    before = db.read_bytes(), late.read_bytes()
    assert hallways.delete_hallway("absent", config=cfg) is False
    assert (db.read_bytes(), late.read_bytes()) == before
    assert hallways.list_hallways(config=cfg) == records


def test_partial_derived_id_is_still_deletable(tmp_path):
    cfg = config(tmp_path)
    record = {"wing": "alpha", "entity_a": "X", "entity_b": "Y", "unknown": [3, 4]}
    path = Path(cfg.hallway_file)
    path.write_text(json.dumps({"hallways": [record]}))
    before = path.read_bytes()
    assert hallways.delete_hallway(hallways._row(record)[0], config=cfg) is True
    assert hallways.list_hallways(config=cfg) == []
    assert next(tmp_path.glob("hallways.json.imported-*")).read_bytes() == before


def test_count_consumers_do_not_rewrite_original_records(tmp_path, monkeypatch, capsys):
    import mempalace.cli as cmd_query
    from mempalace.palace_audit import _analyze_hallways

    cfg = config(tmp_path)
    records = [
        {
            "id": "a",
            "wing": "alpha",
            "entity_a": "src/main.py",
            "entity_b": "Thing",
            "co_occurrence_count": "many",
            "label": "bad",
            "extra": "keep",
        },
        {
            "id": "b",
            "wing": "alpha",
            "entity_a": "main.py",
            "entity_b": "Thing",
            "co_occurrence_count": "9e2",
            "label": "prefix",
            "extra": "keep",
        },
        {
            "id": "c",
            "wing": "alpha",
            "entity_a": "Other",
            "entity_b": "Third",
            "co_occurrence_count": 10,
            "label": "highest",
            "extra": "keep",
        },
    ]
    path = Path(cfg.hallway_file)
    path.write_text(json.dumps({"hallways": records}, indent=2))
    before = path.read_bytes()
    assert _analyze_hallways(records)["total"] == 3
    assert hallways.prune_spelling_hallways(config=cfg, apply=False)["removed"] == 0
    monkeypatch.setattr(cmd_query, "MempalaceConfig", lambda **kwargs: cfg)
    cmd_query.cmd_hallways(SimpleNamespace(palace=None, wing=None, limit=10))
    out = capsys.readouterr().out
    assert out.index("highest") < out.index("prefix") < out.index("bad")
    assert path.read_bytes() == before
    assert hallways.list_hallways(config=cfg) == records


def test_selected_palace_read_noop_and_delete_do_not_touch_another_palace(tmp_path):
    first = config(tmp_path / "first")
    second = config(tmp_path / "second")
    first_path, second_path = Path(first.hallway_file), Path(second.hallway_file)
    first_path.parent.mkdir(parents=True, exist_ok=True)
    second_path.parent.mkdir(parents=True, exist_ok=True)
    first_record = {
        "id": "first-only",
        "wing": "alpha",
        "entity_a": "Project",
        "entity_b": "Task",
        "co_occurrence_count": "1e2",
        "extra": {"keep": "first"},
    }
    second_record = dict(first_record, id="second-only", co_occurrence_count="7")
    first_path.write_text(json.dumps({"hallways": [None, first_record]}), encoding="utf-8")
    second_path.write_text(json.dumps([second_record]), encoding="utf-8")
    before = first_path.read_bytes(), second_path.read_bytes()
    assert hallways.list_hallways_page(config=first) == ([first_record], 1)
    assert hallways.list_hallways_page(config=second) == ([second_record], 1)
    assert hallways.delete_hallway("second-only", config=first) is False
    assert (first_path.read_bytes(), second_path.read_bytes()) == before
    assert not Path(hallways._get_hallway_db(first)).exists()
    assert not Path(hallways._get_hallway_db(second)).exists()

    assert hallways.delete_hallway("first-only", config=first) is True
    assert hallways.list_hallways(config=first) == []
    assert next(first_path.parent.glob("hallways.json.imported-*")).read_bytes() == before[0]
    assert hallways.list_hallways(config=second) == [second_record]
    assert second_path.read_bytes() == before[1]
    assert not Path(hallways._get_hallway_db(second)).exists()


def test_corrupt_sqlite_does_not_overwrite_legacy_json_on_delete(tmp_path):
    cfg = config(tmp_path)
    path = Path(cfg.hallway_file)
    db = Path(hallways._get_hallway_db(cfg))
    record = {"id": "present", "wing": "alpha", "entity_a": "X", "entity_b": "Y"}
    path.write_text(json.dumps({"hallways": [record]}), encoding="utf-8")
    db.write_bytes(b"not a SQLite database")
    before = path.read_bytes(), db.read_bytes()
    with pytest.raises(sqlite3.DatabaseError):
        hallways.delete_hallway("present", config=cfg)
    assert (path.read_bytes(), db.read_bytes()) == before
    assert not list(path.parent.glob("hallways.json.imported-*"))


def test_cli_count_sort_respects_selected_palace_over_ambient(tmp_path, monkeypatch, capsys):
    import mempalace.cli as cli

    first, second = config(tmp_path / "first"), config(tmp_path / "second")
    selected, ambient = Path(first.hallway_file), Path(second.hallway_file)
    selected.parent.mkdir(parents=True, exist_ok=True)
    ambient.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "id": f"selected-{i}",
            "wing": "alpha",
            "entity_a": "Project",
            "entity_b": "Task",
            "co_occurrence_count": count,
            "label": label,
        }
        for i, (count, label) in enumerate(
            [("2e1", "selected-two"), (None, "selected-zero"), ("7", "selected-seven")]
        )
    ]
    selected.write_text(json.dumps({"hallways": records}), encoding="utf-8")
    ambient.write_text(
        json.dumps({"hallways": [dict(records[0], label="ambient-only")]}),
        encoding="utf-8",
    )
    before = selected.read_bytes(), ambient.read_bytes()
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(second.palace_path))

    cli.cmd_hallways(SimpleNamespace(palace=str(first.palace_path), wing="alpha", limit=10))

    out = capsys.readouterr().out
    assert out.index("selected-seven") < out.index("selected-two") < out.index("selected-zero")
    assert "ambient-only" not in out
    assert (selected.read_bytes(), ambient.read_bytes()) == before
    assert not Path(hallways._get_hallway_db(first)).exists()
    assert not Path(hallways._get_hallway_db(second)).exists()


@pytest.mark.parametrize("count_fields", [{}, {"co_occurrence_count": None}])
def test_entity_count_missing_default_matches_reduced_sqlite_records(tmp_path, count_fields):
    cfg = config(tmp_path)
    path = Path(cfg.hallway_file)
    records = [
        {
            "id": wing,
            "wing": wing,
            "entity_a": "AuroraLibrary",
            "entity_b": "MercuryTask",
            **count_fields,
        }
        for wing in ("alpha", "beta")
    ]
    path.write_text(json.dumps({"hallways": records}), encoding="utf-8")
    before = path.read_bytes()
    expected = {
        entity: {"alpha": ("alpha", 7), "beta": ("beta", 7)}
        for entity in ("AuroraLibrary", "MercuryTask")
    }
    assert (
        palace_graph.entity_tunnel_candidates(hallways.entity_strength_records(cfg), 7) == expected
    )
    assert path.read_bytes() == before
    assert not Path(hallways._get_hallway_db(cfg)).exists()
    with hallways._writing(cfg):
        pass
    assert (
        palace_graph.entity_tunnel_candidates(hallways.entity_strength_records(cfg), 7) == expected
    )
    assert hallways.list_hallways(config=cfg) == records


@pytest.mark.parametrize(
    ("source_fields", "target_fields", "expected"),
    [
        ({"co_occurrence_count": "7"}, {"co_occurrence_count": "3"}, 10),
        ({}, {}, 0),
        ({"co_occurrence_count": 2.9}, {"co_occurrence_count": " +4 "}, 6),
        (
            {"co_occurrence_count": "999999999999999999999"},
            {"co_occurrence_count": 0},
            (1 << 63) - 1,
        ),
    ],
)
def test_rekey_collision_uses_count_reader_without_changing_other_rows(
    tmp_path, source_fields, target_fields, expected
):
    cfg = config(tmp_path)
    path = Path(cfg.hallway_file)
    source = {
        "id": "source",
        "wing": "old",
        "entity_a": "AuroraLibrary",
        "entity_b": "MercuryTask",
        "rooms": ["source-room"],
        **source_fields,
    }
    target = {
        **source,
        "id": "target",
        "wing": "new",
        "rooms": ["target-room"],
        "extra": {"keep": "destination metadata"},
    }
    target.pop("co_occurrence_count", None)
    target.update(target_fields)
    untouched = dict(source, id="untouched", wing="other", co_occurrence_count="many")
    path.write_text(json.dumps({"hallways": [source, target, untouched]}), encoding="utf-8")
    before = path.read_bytes()

    assert hallways.rekey_hallway_wings({"old": "new"}, cfg) == 1

    [merged] = hallways.list_hallways("new", cfg)
    assert merged["co_occurrence_count"] == expected
    assert merged["rooms"] == ["source-room", "target-room"]
    assert merged["extra"] == target["extra"]
    assert merged["id"] == hallways._hallway_id("new", "AuroraLibrary", "MercuryTask")
    assert hallways.list_hallways("other", cfg) == [untouched]
    assert next(path.parent.glob("hallways.json.imported-*")).read_bytes() == before
    assert hallways.rekey_hallway_wings({"old": "new"}, cfg) == 0


def test_rekey_invalid_count_still_refuses_and_preserves_original_json(tmp_path):
    cfg = config(tmp_path)
    path = Path(cfg.hallway_file)
    source = {
        "id": "source",
        "wing": "old",
        "entity_a": "AuroraLibrary",
        "entity_b": "MercuryTask",
        "co_occurrence_count": 2,
    }
    target = dict(source, id="target", wing="new", co_occurrence_count="invalid")
    path.write_text(json.dumps([source, target]), encoding="utf-8")
    before = path.read_bytes()
    for _ in range(2):
        with pytest.raises(ValueError):
            hallways.rekey_hallway_wings({"old": "new"}, cfg)
        assert path.read_bytes() == before
        assert hallways.list_hallways(config=cfg) == [source, target]
    with closing(sqlite3.connect(hallways._get_hallway_db(cfg))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM hallways").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0
    assert not list(path.parent.glob("hallways.json.imported-*"))
