"""Recovery contract of the write-ahead log: pairing, durability and replay."""

import json
import multiprocessing
import os
import subprocess
import sys
import textwrap

import pytest

from mempalace import wal
from mempalace.knowledge_graph import KnowledgeGraph
from mempalace.wal_replay import replay


@pytest.fixture
def wal_file(tmp_path, monkeypatch):
    path = tmp_path / "wal" / "write_log.jsonl"
    monkeypatch.setattr(wal, "_WAL_FILE", path)
    monkeypatch.setattr(wal, "_WAL_INITIALIZED_DIR", None)
    return path


@pytest.fixture
def palace(tmp_path):
    path = tmp_path / "palace"
    path.mkdir()
    return str(path)


@pytest.fixture
def kg_path(palace):
    return os.path.join(palace, "knowledge_graph.sqlite3")


def _entries(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _intent(kg_path, operation="kg_add", **params):
    params = {"subject": "Alice", "predicate": "likes", **params}
    return wal._wal_log(operation, params, target=kg_path)


def _states(report):
    return [w["state"] for w in report["writes"]]


def _open_objects(kg_path, subject="Alice"):
    with KnowledgeGraph(db_path=kg_path) as kg:
        return sorted(f["object"] for f in kg.query_entity(subject) if f["current"])


# ── the log ───────────────────────────────────────────────────────────────


def _log_in_process(path, count):
    from pathlib import Path

    wal._WAL_FILE = Path(path)
    for i in range(count):
        wal_id = wal._wal_log("kg_add", {"pid": os.getpid(), "i": i, "pad": "x" * 20_000})
        wal._wal_result("kg_add", {"pid": os.getpid(), "i": i}, wal_id)


def test_outcomes_pair_by_id_when_processes_interleave(wal_file):
    ctx = multiprocessing.get_context("spawn")
    workers = [ctx.Process(target=_log_in_process, args=(str(wal_file), 25)) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0

    entries = list(wal.read_entries())
    assert None not in entries
    intents = {e["wal_id"]: e["params"] for e in entries if "params" in e}
    outcomes = {e["wal_id"]: e["result"] for e in entries if "params" not in e}
    assert len(intents) == len(outcomes) == 75
    for wal_id, result in outcomes.items():
        assert (intents[wal_id]["pid"], intents[wal_id]["i"]) == (result["pid"], result["i"])


def test_intent_is_fsynced_and_outcome_is_not(wal_file, monkeypatch):
    synced = []
    monkeypatch.setattr(wal, "_fsync_file", lambda fd: synced.append(wal_file.read_bytes()))
    wal_id = wal._wal_log("kg_add", {"subject": "Alice"})
    # The whole line was in the file when it was flushed.
    assert len(synced) == 1 and json.loads(synced[0])["wal_id"] == wal_id
    wal._wal_result("kg_add", {"success": True}, wal_id)
    wal._wal_log("sync_prune", {"first_id": "d"}, {"removed_count": 1})
    assert len(synced) == 1


def test_fsync_can_be_turned_off(wal_file, monkeypatch):
    synced = []
    monkeypatch.setattr(wal, "_fsync_file", synced.append)
    monkeypatch.setenv("MEMPALACE_WAL_FSYNC", "0")
    wal._wal_log("kg_add", {"subject": "Alice"})
    assert not synced and len(_entries(wal_file)) == 1


def test_torn_line_does_not_swallow_the_next_entry(wal_file):
    wal._wal_log("kg_add", {"n": 1})
    with open(wal_file, "ab") as f:
        f.write(b'{"wal_id": "torn", "par')
    second = wal._wal_log("kg_add", {"n": 2})
    entries = list(wal.read_entries())
    assert entries[1] is None
    assert entries[2]["wal_id"] == second


# ── knowledge graph ───────────────────────────────────────────────────────


def test_process_killed_between_intent_and_write_is_recovered(tmp_path, palace, kg_path):
    """The real tool, killed for real, recovered through the real CLI."""
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "MEMPALACE_PALACE_PATH": palace,
    }
    env.pop("MEMPALACE_CONFIG_DIR", None)
    crash = textwrap.dedent(
        """
        import os
        from mempalace import mcp_server
        from mempalace.knowledge_graph import KnowledgeGraph
        KnowledgeGraph.add_triple = lambda *a, **k: os._exit(9)
        mcp_server.tool_kg_add("Alice", "likes", "tea", valid_from="2026-01-01")
        """
    )
    assert subprocess.run([sys.executable, "-c", crash], env=env).returncode == 9
    assert _open_objects(kg_path) == []

    def cli(*args):
        command = [sys.executable, "-m", "mempalace", "wal", "replay", "--json", *args]
        done = subprocess.run(command, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    assert _states(cli()) == ["redo"]
    assert _open_objects(kg_path) == []
    assert _states(cli("--apply")) == ["redo"]
    assert _open_objects(kg_path) == ["tea"]
    assert _states(cli("--apply")) == []


def test_dry_run_changes_nothing(wal_file, palace, kg_path):
    _intent(kg_path, object="tea")
    before = wal_file.read_bytes()
    assert _states(replay(palace, kg_path)) == ["redo"]
    assert wal_file.read_bytes() == before
    assert not os.path.exists(kg_path)


def test_dry_run_reports_what_apply_does_for_dependent_writes(wal_file, palace, kg_path):
    _intent(kg_path, object="tea")
    _intent(kg_path, "kg_invalidate", object="tea", ended="2099-01-01")
    expected = ["redo", "redo"]
    assert _states(replay(palace, kg_path)) == expected
    assert _states(replay(palace, kg_path, apply=True)) == expected
    with KnowledgeGraph(db_path=kg_path) as kg:
        (row,) = kg.fact_rows("Alice", "likes", "tea")
    assert row["valid_to"] == "2099-01-01"


def test_write_that_landed_is_settled_not_repeated(wal_file, palace, kg_path):
    _intent(kg_path, object="tea", valid_from="2026-01-01")
    with KnowledgeGraph(db_path=kg_path) as kg:
        kg.add_triple("Alice", "likes", "tea", valid_from="2026-01-01")
        # Ended outside the log; adding it again would bring it back.
        kg.invalidate("Alice", "likes", "tea", ended="2026-02-01")
    assert _states(replay(palace, kg_path, apply=True)) == ["landed"]
    assert _open_objects(kg_path) == []
    assert _states(replay(palace, kg_path)) == []


def test_later_write_wins_over_an_interrupted_one(wal_file, palace, kg_path):
    _intent(kg_path, object="tea")
    done = _intent(kg_path, "kg_supersede", old_object="tea", new_object="mate", at=None)
    wal._wal_result("kg_supersede", {"success": True}, done)
    with KnowledgeGraph(db_path=kg_path) as kg:
        kg.supersede("Alice", "likes", "tea", "mate")
    _states_applied = _states(replay(palace, kg_path, apply=True))
    assert _states_applied == ["outdated"]
    assert _open_objects(kg_path) == ["mate"]


def test_later_write_of_another_fact_does_not_block_replay(wal_file, palace, kg_path):
    _intent(kg_path, object="tea")
    done = _intent(kg_path, object="mate")
    wal._wal_result("kg_add", {"success": True}, done)
    assert _states(replay(palace, kg_path)) == ["redo"]


def test_supersede_is_redone_at_the_time_it_was_asked_for(wal_file, palace, kg_path):
    with KnowledgeGraph(db_path=kg_path) as kg:
        kg.add_triple("Alice", "likes", "tea", valid_from="2020-01-01")
    _intent(kg_path, "kg_supersede", old_object="tea", new_object="mate", at=None)
    asked = _entries(wal_file)[0]["timestamp"][:19] + "Z"
    assert _states(replay(palace, kg_path, apply=True)) == ["redo"]
    with KnowledgeGraph(db_path=kg_path) as kg:
        assert kg.fact_rows("Alice", "likes", "tea")[0]["valid_to"] == asked
        assert kg.fact_rows("Alice", "likes", "mate")[0]["valid_from"] == asked


def test_failed_redo_stays_pending_and_does_not_stop_the_rest(wal_file, palace, kg_path):
    _intent(kg_path, object="bad", valid_from="2026-02-01", valid_to="2026-01-01")
    _intent(kg_path, object="tea")
    assert _states(replay(palace, kg_path, apply=True)) == ["failed", "redo"]
    assert _states(replay(palace, kg_path)) == ["failed"]


def test_other_palace_and_entries_without_ids_are_never_replayed(
    wal_file, palace, kg_path, tmp_path
):
    _intent(str(tmp_path / "other" / "knowledge_graph.sqlite3"), object="tea")
    old = {"timestamp": "2026-01-01T00:00:00+00:00", "operation": "kg_add", "result": None}
    with open(wal_file, "a") as f:
        for _ in range(2):
            f.write(json.dumps({**old, "params": {"subject": "Alice"}}) + "\n")
        f.write(json.dumps({**old, "result": {"success": True}}) + "\n")
    report = replay(palace, kg_path, apply=True)
    assert report["writes"] == []
    assert (report["other_target"], report["legacy"]) == (1, 1)


# ── drawers ───────────────────────────────────────────────────────────────


class _FakeCollection:
    def __init__(self, ids=(), sources=()):
        self.ids, self.sources = set(ids), set(sources)

    def get(self, ids=None, where=None, limit=None, include=None):
        if ids is not None:
            return {"ids": [i for i in ids if i in self.ids]}
        return {"ids": ["x"] if where["source_file"] in self.sources else []}


def test_drawer_writes_are_checked_but_never_redone(wal_file, palace, kg_path, monkeypatch):
    def log(operation, **params):
        return wal._wal_log(operation, params, target=palace)

    log("add_drawer", drawer_id="d_here")
    log("add_drawer", drawer_id="d_gone")
    log("add_drawer", drawer_id="d_deleted")
    wal._wal_result("delete_drawer", {"success": True}, log("delete_drawer", drawer_id="d_deleted"))
    log("diary_write", entry_id="e_chunked")
    log("delete_drawer", drawer_id="d_here", deleted_ids=["d_here"])
    log("delete_by_source", source_file="/gone.md")
    log("update_drawer", drawer_id="d_here")
    col = _FakeCollection(ids={"d_here", "e_chunked_chunk_000000"})
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)

    expected = ["landed", "lost", "landed", "landed", "review", "landed", "review"]
    assert _states(replay(palace, kg_path, apply=True)) == expected
    # What the user still has to look at is listed again.
    assert _states(replay(palace, kg_path)) == ["lost", "review", "review"]


def test_unreadable_drawers_do_not_block_the_graph(wal_file, palace, kg_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("index refused")

    monkeypatch.setattr("mempalace.palace.get_collection", refuse)
    wal._wal_log("add_drawer", {"drawer_id": "d"}, target=palace)
    _intent(kg_path, object="tea")
    assert _states(replay(palace, kg_path, apply=True)) == ["unverified", "redo"]


def test_every_mcp_write_logs_a_paired_outcome(
    wal_file, monkeypatch, config, palace_path, collection, kg
):
    from _mcp_server_helpers import _patch_mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace import mcp_server as mcp

    drawer = mcp.tool_add_drawer("w", "r", "some text to file")
    assert drawer["success"], drawer
    assert mcp.tool_update_drawer(drawer["drawer_id"], room="r2")["success"]
    assert mcp.tool_delete_drawer(drawer["drawer_id"])["success"]
    assert mcp.tool_add_drawer("w", "r", "from a file", source_file="/a.md")["success"]
    assert mcp.tool_delete_by_source("/a.md", dry_run=False)["success"]
    assert mcp.tool_diary_write("agent", "dear diary")["success"]
    assert mcp.tool_kg_add("Alice", "likes", "tea")["success"]
    assert mcp.tool_kg_supersede("Alice", "likes", "tea", "mate")["success"]
    assert mcp.tool_kg_invalidate("Alice", "likes", "mate", ended="2099-01-01")["success"]
    with pytest.raises(ValueError):
        mcp.tool_kg_add("A", "b", "c", valid_from="2026-02-01", valid_to="2026-01-01")

    entries = _entries(wal_file)
    intents = {e["wal_id"]: e for e in entries if "params" in e}
    outcomes = {e["wal_id"]: e for e in entries if "params" not in e}
    assert len(intents) == 10
    assert intents.keys() == outcomes.keys()
    assert all(outcomes[i]["operation"] == e["operation"] for i, e in intents.items())
    assert all(e["target"] for e in intents.values())
