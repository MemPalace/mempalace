"""A project mine that changes nothing does not read the whole wing again."""

import contextlib
import os
import sqlite3

import pytest
import yaml

from mempalace import hallways, miner
from mempalace.config import MempalaceConfig
from mempalace.migrate import migrate_wing_names
from mempalace.palace import get_collection

TEXT = "Alice met Bob in Paris. Alice and Bob said Alice trusts Bob. Bob told Alice.\n"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    for i in range(3):
        (root / f"f{i}.md").write_text(f"Note {i}. " + TEXT * 8, encoding="utf-8")
    (root / "mempalace.yaml").write_text(
        yaml.dump({"wing": "w", "rooms": [{"name": "general", "description": "all"}]}),
        encoding="utf-8",
    )
    return root


@pytest.fixture
def palace(tmp_path):
    return str(tmp_path / "state" / "palace")


@pytest.fixture
def wing_reads(monkeypatch):
    """Every whole-wing drawer read of the hallway recompute."""
    reads = []
    real = hallways._wing_metadata_from_sqlite

    def counting(col, wing, max_drawers=None):
        reads.append(wing)
        return real(col, wing, max_drawers)

    monkeypatch.setattr(hallways, "_wing_metadata_from_sqlite", counting)
    return reads


def _mine(project, palace, reads):
    """Mine once and return how many times the wing was read."""
    reads.clear()
    miner.mine(str(project), palace)
    return len(reads)


def _records(palace):
    return hallways.list_hallways("w", config=MempalaceConfig(palace_path=palace))


def test_unchanged_project_is_not_read_again(project, palace, wing_reads):
    assert _mine(project, palace, wing_reads) == 1
    before = _records(palace)
    assert before

    assert _mine(project, palace, wing_reads) == 0
    assert _records(palace) == before


def test_changed_file_recomputes(project, palace, wing_reads):
    _mine(project, palace, wing_reads)
    (project / "f0.md").write_text("Carol met Dave. Dave thanked Carol. " * 12, encoding="utf-8")

    assert _mine(project, palace, wing_reads) == 1
    assert _mine(project, palace, wing_reads) == 0


def test_mine_interrupted_before_the_hallways_catches_up(project, palace, wing_reads, monkeypatch):
    """The drawers of the killed mine are filed, so the next mine files nothing."""
    _mine(project, palace, wing_reads)
    (project / "new.md").write_text("Carol met Dave. Dave thanked Carol. " * 40, encoding="utf-8")

    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(miner, "_compute_hallways_after_mine", killed)
        with pytest.raises(SystemExit):
            miner.mine(str(project), palace)
    assert not any("Carol" in (h["entity_a"], h["entity_b"]) for h in _records(palace))

    assert _mine(project, palace, wing_reads) == 1
    assert any("Carol" in (h["entity_a"], h["entity_b"]) for h in _records(palace))


def test_failed_recompute_is_retried(project, palace, wing_reads, monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("disk went away")

    with monkeypatch.context() as patch:
        patch.setattr(hallways, "_wing_metadata_from_sqlite", broken)
        miner.mine(str(project), palace)
    assert _records(palace) == []

    assert _mine(project, palace, wing_reads) == 1
    assert _records(palace)


@pytest.mark.parametrize("change", ["delete", "update"])
def test_drawers_changed_outside_a_mine_recompute(project, palace, wing_reads, change):
    """``sync``, the delete tools and an edit change the wing without a mine."""
    _mine(project, palace, wing_reads)
    col = get_collection(palace)
    ids = col.get(where={"wing": "w"})["ids"]
    if change == "delete":
        # A drawer other than the newest, so only the count tells.
        col.delete(ids=[ids[0]])
        # Its file is gone too, or the mine would file it again.
        (project / "f0.md").unlink()
    else:
        # Same drawers, same count: only the write position tells.
        col.update(ids=[ids[0]], metadatas=[{"entities": "Erin;Frank"}])

    assert _mine(project, palace, wing_reads) == 1
    assert _mine(project, palace, wing_reads) == 0


def test_writes_to_another_wing_do_not_recompute(project, palace, wing_reads):
    _mine(project, palace, wing_reads)
    get_collection(palace).add(
        ids=["x"], documents=["other"], metadatas=[{"wing": "other", "room": "r"}]
    )
    assert _mine(project, palace, wing_reads) == 0


def test_changed_threshold_recomputes(project, palace, wing_reads, monkeypatch):
    _mine(project, palace, wing_reads)
    monkeypatch.setenv("MEMPALACE_KG_HALLWAY_MIN_COUNT", "50")
    assert _mine(project, palace, wing_reads) == 1
    assert _records(palace) == []


def test_new_release_recomputes(project, palace, wing_reads, monkeypatch):
    _mine(project, palace, wing_reads)
    monkeypatch.setattr(hallways, "__version__", "0.0.0-next")
    assert _mine(project, palace, wing_reads) == 1


def test_dropped_hallways_are_rebuilt(project, palace, wing_reads):
    _mine(project, palace, wing_reads)
    hallways.drop_wing_hallways("w", config=MempalaceConfig(palace_path=palace))
    assert _mine(project, palace, wing_reads) == 1
    assert _records(palace)


def test_hallways_merged_by_a_resumed_wing_migration_are_recomputed(
    project, palace, wing_reads, monkeypatch
):
    """The re-key adds up the counts of both wings, so its result is not a recompute."""
    config = MempalaceConfig(palace_path=palace)
    _mine(project, palace, wing_reads)
    computed = {h["id"]: h["co_occurrence_count"] for h in _records(palace)}
    # The palace as an older release left it: everything under ``_w``.
    col = get_collection(palace)
    ids = col.get(where={"wing": "w"})["ids"]
    col.update(ids=ids, metadatas=[{"wing": "_w"}] * len(ids))
    assert hallways.rekey_hallway_wings({"w": "_w"}, config) == len(computed)

    def broken(*_args, **_kwargs):
        raise OSError("disk went away")

    with monkeypatch.context() as patch:
        patch.setattr(hallways, "rekey_hallway_wings", broken)
        assert migrate_wing_names(palace, confirm=True)
    # The drawers have moved to ``w`` and its hallways are computed from them.
    assert _mine(project, palace, wing_reads) == 1
    # The resumed migration adds the ones still under ``_w`` on top.
    assert migrate_wing_names(palace, confirm=True)
    assert {h["id"]: h["co_occurrence_count"] for h in _records(palace)} != computed

    assert _mine(project, palace, wing_reads) == 1
    assert {h["id"]: h["co_occurrence_count"] for h in _records(palace)} == computed
    assert _mine(project, palace, wing_reads) == 0


def test_pruned_spellings_are_recomputed(project, palace, wing_reads):
    """``hallways --prune-spellings`` picks among stored records; it reads no drawers."""
    config = MempalaceConfig(palace_path=palace)
    _mine(project, palace, wing_reads)
    computed = _records(palace)
    loop = {**computed[0], "id": "loop", "entity_b": computed[0]["entity_a"]}
    with hallways._writing(config) as conn:
        conn.execute(hallways._UPSERT, hallways._row(loop))
    # A dry run changes nothing, so the wing stays current.
    assert hallways.prune_spelling_hallways(config)["self_links"] == 1
    assert _mine(project, palace, wing_reads) == 0

    assert hallways.prune_spelling_hallways(config, apply=True)["removed"] == 1
    assert _mine(project, palace, wing_reads) == 1
    assert _records(palace) == computed


def test_wing_with_a_blob_seq_id_recomputes(project, palace, wing_reads):
    """A BLOB sorts after every integer, so the newest write position says nothing."""
    _mine(project, palace, wing_reads)
    col = get_collection(palace)
    ids = col.get(where={"wing": "w"})["ids"]
    with contextlib.closing(sqlite3.connect(os.path.join(palace, "chroma.sqlite3"))) as conn:
        with conn:
            changed = conn.execute(
                "UPDATE embeddings SET seq_id = ? WHERE embedding_id = ?",
                (b"\x11\x11000001", ids[0]),
            ).rowcount
    assert changed == 1
    assert _mine(project, palace, wing_reads) == 1

    col.update(ids=ids[1:], metadatas=[{"entities": "Erin;Frank"}] * (len(ids) - 1))
    assert _mine(project, palace, wing_reads) == 1
    assert any({"Erin", "Frank"} == {h["entity_a"], h["entity_b"]} for h in _records(palace))


def test_wing_over_the_cap_is_reported_without_reading_it(
    project, palace, wing_reads, monkeypatch, capsys
):
    monkeypatch.setenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", "1")
    assert _mine(project, palace, wing_reads) == 0
    assert "Hallways not recomputed for wing 'w'" in capsys.readouterr().out
    # Not computed is not current: the notice repeats and a raised cap is used.
    assert _mine(project, palace, wing_reads) == 0
    assert "Hallways not recomputed for wing 'w'" in capsys.readouterr().out
    monkeypatch.setenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", "0")
    assert _mine(project, palace, wing_reads) == 1


def test_wing_without_a_note_recomputes(project, palace, wing_reads):
    _mine(project, palace, wing_reads)
    db = hallways._get_hallway_db(MempalaceConfig(palace_path=palace))
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("DELETE FROM meta WHERE key LIKE 'computed:%'")
    conn.close()
    assert _mine(project, palace, wing_reads) == 1


def test_backend_without_a_wing_state_recomputes(project, palace, wing_reads, monkeypatch):
    """Other backends cannot say cheaply whether a wing changed, so they keep recomputing."""
    monkeypatch.setenv("MEMPALACE_BACKEND", "sqlite_exact")
    assert _mine(project, palace, wing_reads) == 1
    assert _mine(project, palace, wing_reads) == 1
