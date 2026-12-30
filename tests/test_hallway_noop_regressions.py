"""Legacy hallway no-op operations must preserve the original JSON."""

import json
import sqlite3
from pathlib import Path

import pytest

from mempalace import hallways
from mempalace.config import MempalaceConfig


@pytest.mark.parametrize("with_json", [False, True])
@pytest.mark.parametrize("corruption", ["invalid-file", "invalid-meta-schema"])
def test_missing_delete_does_not_hide_unreadable_sqlite(tmp_path, with_json, corruption):
    cfg = MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")
    db = Path(hallways._get_hallway_db(cfg))
    db.parent.mkdir(parents=True, exist_ok=True)
    if corruption == "invalid-file":
        db.write_bytes(b"not a SQLite database\x00private record")
    else:
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE meta (wrong_column TEXT)")
    legacy = Path(cfg.hallway_file)
    if with_json:
        legacy.write_text(json.dumps({"hallways": [{"id": "kept", "wing": "alpha"}]}))
    before = db.read_bytes()
    json_before = legacy.read_bytes() if with_json else None
    with pytest.raises(sqlite3.DatabaseError):
        hallways.delete_hallway("missing", config=cfg)
    assert db.read_bytes() == before
    assert (legacy.read_bytes() if legacy.exists() else None) == json_before
    assert not Path(str(db) + "-wal").exists()
    assert not Path(str(db) + "-shm").exists()


def test_missing_hallway_delete_keeps_original_json_in_place(tmp_path):
    cfg = MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")
    path = Path(cfg.hallway_file)
    path.write_text(json.dumps({"hallways": [None, {"id": "kept", "wing": "alpha"}]}))
    before = path.read_bytes()
    assert hallways.delete_hallway("missing", config=cfg) is False
    assert path.exists() and path.read_bytes() == before


@pytest.mark.parametrize("apply", [False, True])
def test_partial_duplicate_records_are_not_invented_or_pruned(tmp_path, apply):
    from mempalace.palace_audit import _analyze_hallways

    cfg = MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")
    path = Path(cfg.hallway_file)
    records = [
        {"id": "a", "entity_a": "car", "entity_b": "wheel", "co_occurrence_count": "many"},
        {"id": "b", "entity_a": "car", "entity_b": "wheel", "co_occurrence_count": 2},
        {"id": "c", "entity_a": "car", "entity_b": "car", "co_occurrence_count": 3},
    ]
    path.write_text(json.dumps({"hallways": records}))
    before = path.read_bytes()
    result = hallways.prune_spelling_hallways(config=cfg, apply=apply)
    assert result["duplicates"] == 0
    assert result["self_links"] == 0
    assert hallways.association_groups(records) == [[record] for record in records]
    audit = _analyze_hallways(records)
    # Audit may report the wingless self-link without authorizing its deletion.
    assert audit["duplicates"] == 0
    assert audit["self_links"] == 1
    if apply:
        # An explicit apply keeps the established first-write import contract:
        # records become SQLite-backed and the original bytes are kept aside.
        assert not path.exists()
        assert next(path.parent.glob("hallways.json.imported-*")).read_bytes() == before
    else:
        assert path.read_bytes() == before
    assert hallways.list_hallways(config=cfg) == records


def test_text_count_does_not_crash_preimport_page(tmp_path):
    cfg = MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")
    path = Path(cfg.hallway_file)
    path.write_text(
        json.dumps({"hallways": [{"id": "kept", "wing": "alpha", "co_occurrence_count": "many"}]})
    )
    assert hallways.list_hallways_page(config=cfg)[1] == 1
