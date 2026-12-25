"""End-to-end source-scoped deletion and CLI routing regressions."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import chromadb
import pytest

from mempalace.palace import get_aaak_collection, get_closets_collection, get_collection
from mempalace.revisions import append_drawer_revisions, load_drawer_revisions
from mempalace.sync import unmine_source


def _seed(palace_path, source):
    rows = [
        {"wing": "demo", "room": "notes", "source_file": source, "added_by": "miner"},
        {"wing": "wing_demo", "room": "notes", "source_file": source, "added_by": "mcp"},
        {"wing": "other", "room": "notes", "source_file": source, "added_by": "miner"},
        {"wing": "demo", "room": "notes", "source_file": source + ".other", "added_by": "miner"},
    ]
    ids = ["one", "alias", "other", "unrelated"]
    get_collection(palace_path, create=True).upsert(
        ids=ids,
        documents=["one text", "alias text", "other text", "unrelated text"],
        metadatas=rows,
    )
    get_closets_collection(palace_path, create=True).upsert(
        ids=["c-" + row_id for row_id in ids],
        documents=["one index", "alias index", "other index", "unrelated index"],
        metadatas=rows,
    )
    get_aaak_collection(palace_path, create=True).upsert(
        ids=ids,
        documents=["summary one", "summary alias", "summary other", "summary unrelated"],
        metadatas=[{**row, "kind": "aaak"} for row in rows],
    )
    append_drawer_revisions(
        palace_path,
        [(row_id, "earlier " + row_id, row) for row_id, row in zip(ids, rows)]
        + [("old_slot", "re-mine history", {**rows[0], "revision_reason": "remine_overwrite"})],
    )


def _remaining(palace_path):
    return (
        set(get_collection(palace_path, create=False).get(include=[])["ids"]),
        set(get_closets_collection(palace_path, create=False).get(include=[])["ids"]),
        set(get_aaak_collection(palace_path, create=False).get(include=[])["ids"]),
        {row["drawer_id"] for row in load_drawer_revisions(palace_path)},
    )


def test_unmine_wing_aliases_and_derived_data(palace_path):
    source = "notes/clients.md"
    _seed(palace_path, source)
    before = _remaining(palace_path)

    preview = unmine_source(palace_path, source, wing="demo")
    assert preview["match_count"] == 2
    assert preview["closet_match_count"] == 2
    assert preview["aaak_match_count"] == 2
    assert preview["revision_match_count"] == 2
    assert preview["by_class"]["preserve"] == 1
    assert set(preview["affected_wings"]) == {"demo", "wing_demo"}
    assert _remaining(palace_path) == before

    report = unmine_source(palace_path, source, wing="demo", dry_run=False)
    assert report["success"] and report["deleted"] == 2
    assert report["revisions_deleted"] == 2
    assert _remaining(palace_path) == (
        {"other", "unrelated"},
        {"c-other", "c-unrelated"},
        {"other", "unrelated"},
        {"other", "unrelated", "old_slot"},
    )

    # All-wings removal also removes the remaining positional history.
    report = unmine_source(palace_path, source, dry_run=False)
    assert report["success"] and report["deleted"] == 1
    assert _remaining(palace_path) == (
        {"unrelated"},
        {"c-unrelated"},
        {"unrelated"},
        {"unrelated"},
    )


def test_unmine_entire_source_cleans_summaries_and_revisions(palace_path):
    source = "notes/clients.md"
    _seed(palace_path, source)
    report = unmine_source(palace_path, source, dry_run=False)
    assert report["success"]
    assert report["deleted"] == 3
    assert report["closets_deleted"] == 3
    assert report["revisions_deleted"] == 4
    assert _remaining(palace_path) == (
        {"unrelated"}, {"c-unrelated"}, {"unrelated"}, {"unrelated"}
    )


def test_raw_source_wins_over_resolved_fallback(palace_path, tmp_path):
    raw = "notes/clients.md"
    fallback = str(tmp_path / raw)
    _seed(palace_path, raw)
    get_collection(palace_path, create=False).upsert(
        ids=["absolute"],
        documents=["absolute copy"],
        metadatas=[{"wing": "demo", "room": "notes", "source_file": fallback}],
    )
    report = unmine_source(palace_path, raw, fallback_source_file=fallback, dry_run=False)
    assert report["success"] and report["source_file"] == raw
    assert "absolute" in _remaining(palace_path)[0]
    report = unmine_source(palace_path, raw, fallback_source_file=fallback)
    assert report["source_file"] == fallback and report["match_count"] == 1


def test_mcp_wire_uses_same_scoped_deletion(monkeypatch, config, palace_path, kg):
    from _mcp_server_helpers import _patch_mcp_server

    from mempalace import mcp_server

    source = "notes/clients.md"
    _seed(palace_path, source)
    _patch_mcp_server(monkeypatch, config, kg)
    response = mcp_server.handle_request(
        {
            "method": "tools/call",
            "id": 1,
            "params": {
                "name": "mempalace_delete_by_source",
                "arguments": {"source_file": source, "wing": "demo", "dry_run": False},
            },
        }
    )
    result = json.loads(response["result"]["content"][0]["text"])
    assert result["success"] and result["deleted"] == 2
    assert _remaining(palace_path) == (
        {"other", "unrelated"},
        {"c-other", "c-unrelated"},
        {"other", "unrelated"},
        {"other", "unrelated", "old_slot"},
    )


def _args(palace_path, **overrides):
    return argparse.Namespace(
        **{
            "palace": palace_path,
            "source_file": "notes/clients.md",
            "wing": "demo",
            "dry_run": True,
            "direct": True,
            "daemon": False,
            "background": False,
            "backend": None,
            **overrides,
        }
    )


def test_cmd_unmine_previews_raw_stored_path(palace_path, monkeypatch, capsys):
    from mempalace import cli

    _seed(palace_path, "notes/clients.md")
    before = _remaining(palace_path)
    monkeypatch.setattr(cli, "_forward_unmine_to_hub", lambda *args: False)
    cli.cmd_unmine(_args(palace_path))
    out = capsys.readouterr().out
    assert "Source: notes/clients.md" in out
    assert "Preserved memory: 1" in out
    assert "DRY RUN" in out
    assert _remaining(palace_path) == before


def test_cmd_unmine_routes_to_daemon(palace_path, monkeypatch):
    from mempalace import cli

    submit = MagicMock()
    monkeypatch.setattr(cli, "_submit_daemon_cli_job", submit)
    monkeypatch.setattr(
        cli, "_forward_unmine_to_hub", lambda *args: pytest.fail("should use daemon")
    )
    cli.cmd_unmine(_args(palace_path, direct=False, daemon=True))
    kind, payload, _ = submit.call_args.args
    assert kind == "unmine"
    assert payload["source_file"] == "notes/clients.md"
    assert payload["wing"] == "demo"
    assert payload["dry_run"] is True


def test_daemon_job_preview(palace_path):
    from mempalace.service import execute_job

    _seed(palace_path, "notes/clients.md")
    before = _remaining(palace_path)
    reply = execute_job(
        "unmine", {"palace_path": palace_path, "source_file": "notes/clients.md", "wing": "demo"}
    )
    assert reply["success"] is True
    assert reply["report"]["match_count"] == 2
    assert "DRY RUN" in reply["stdout"]
    assert _remaining(palace_path) == before


def test_old_hub_never_receives_scoped_apply(palace_path, monkeypatch):
    from mempalace import cli

    call = MagicMock()
    hub = SimpleNamespace(
        read_only=False,
        healthy=lambda: True,
        post=lambda *args, **kwargs: {
            "result": {
                "tools": [
                    {
                        "name": "mempalace_delete_by_source",
                        "inputSchema": {"properties": {"source_file": {}, "dry_run": {}}},
                    }
                ]
            }
        },
        call_tool=call,
    )
    monkeypatch.setattr(cli.HubClient, "discover", lambda *args, **kwargs: hub)
    with pytest.raises(SystemExit) as exc:
        cli._forward_unmine_to_hub(
            palace_path, {"source_file": "notes/clients.md", "wing": "demo", "dry_run": False}
        )
    assert exc.value.code == 1
    call.assert_not_called()


class TestUnmineSource:
    def _seed(self, tmp_dir, palace_path):
        source = str((Path(tmp_dir) / "duplicate-export.md").resolve())
        other = str((Path(tmp_dir) / "keep.md").resolve())

        client = chromadb.PersistentClient(path=palace_path)
        drawers = client.get_or_create_collection(
            "mempalace_drawers", metadata={"hnsw:space": "cosine"}
        )
        drawers.add(
            ids=["dup_0", "dup_1", "dup_registry", "keep_0"],
            documents=["duplicate a", "duplicate b", "[registry] dup", "keep"],
            embeddings=[
                [1.0, 0.0, 0.0],
                [2.0, 0.0, 0.0],
                [3.0, 0.0, 0.0],
                [4.0, 0.0, 0.0],
            ],
            metadatas=[
                {"wing": "demo", "room": "notes", "source_file": source},
                {"wing": "demo", "room": "notes", "source_file": source},
                {
                    "wing": "demo",
                    "room": "_registry",
                    "source_file": source,
                    "ingest_mode": "registry",
                },
                {"wing": "demo", "room": "notes", "source_file": other},
            ],
        )
        closets = client.get_or_create_collection(
            "mempalace_closets", metadata={"hnsw:space": "cosine"}
        )
        closets.add(
            ids=["dup_closet", "keep_closet"],
            documents=["duplicate pointer", "keep pointer"],
            embeddings=[[1.0, 0.0, 0.0], [2.0, 0.0, 0.0]],
            metadatas=[
                {"wing": "demo", "room": "notes", "source_file": source},
                {"wing": "demo", "room": "notes", "source_file": other},
            ],
        )
        del client
        return source, other

    def test_dry_run_reports_exact_source_without_mutating(self, tmp_dir, palace_path):
        from mempalace.sync import unmine_source

        source, _ = self._seed(tmp_dir, palace_path)
        report = unmine_source(palace_path, source, dry_run=True)

        assert report["matched_drawers"] == 3
        assert report["matched_closets"] == 1
        assert report["removed_drawers"] == 0
        assert report["removed_closets"] == 0
        assert report["affected_wings"] == ["demo"]

        client = chromadb.PersistentClient(path=palace_path)
        try:
            drawers = client.get_collection("mempalace_drawers")
            closets = client.get_collection("mempalace_closets")
            assert set(drawers.get(include=[])["ids"]) == {
                "dup_0",
                "dup_1",
                "dup_registry",
                "keep_0",
            }
            assert set(closets.get(include=[])["ids"]) == {"dup_closet", "keep_closet"}
        finally:
            del client

    def test_apply_removes_drawers_registry_and_closets_for_source_only(self, tmp_dir, palace_path):
        from mempalace.sync import unmine_source

        source, _ = self._seed(tmp_dir, palace_path)
        wal_events = []

        report = unmine_source(
            palace_path,
            source,
            dry_run=False,
            wal_log=lambda *args: wal_events.append(args),
        )

        assert report["removed_drawers"] == 3
        assert report["removed_closets"] == 1
        assert wal_events
        assert wal_events[0][0] == "unmine_source"
        assert wal_events[0][1]["source_file"] == source

        client = chromadb.PersistentClient(path=palace_path)
        try:
            drawers = client.get_collection("mempalace_drawers")
            closets = client.get_collection("mempalace_closets")
            assert set(drawers.get(include=[])["ids"]) == {"keep_0"}
            assert set(closets.get(include=[])["ids"]) == {"keep_closet"}
        finally:
            del client

    def test_wing_scope_preserves_same_source_in_other_wing(self, tmp_dir, palace_path):
        from mempalace.sync import unmine_source

        source = str((Path(tmp_dir) / "shared.md").resolve())
        client = chromadb.PersistentClient(path=palace_path)
        drawers = client.get_or_create_collection(
            "mempalace_drawers", metadata={"hnsw:space": "cosine"}
        )
        drawers.add(
            ids=["demo_copy", "other_copy"],
            documents=["same", "same"],
            embeddings=[[1.0, 0.0, 0.0], [2.0, 0.0, 0.0]],
            metadatas=[
                {"wing": "demo", "room": "notes", "source_file": source},
                {"wing": "other", "room": "notes", "source_file": source},
            ],
        )
        del client

        report = unmine_source(palace_path, source, wing="demo", dry_run=False)
        assert report["removed_drawers"] == 1
        assert report["affected_wings"] == ["demo"]

        client = chromadb.PersistentClient(path=palace_path)
        try:
            drawers = client.get_collection("mempalace_drawers")
            assert set(drawers.get(include=[])["ids"]) == {"other_copy"}
        finally:
            del client
