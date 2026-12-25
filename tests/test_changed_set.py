"""Contract tests for changed-set project sync."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mempalace.changed_set import (
    load_changed_set_manifest,
    normalize_changed_set,
    sync_changed_sources,
)
from mempalace.miner import mine
from mempalace.palace import get_closets_collection, get_collection


def _write_project_yaml(project: Path, *, wing: str = "demo", exclude_patterns=None) -> None:
    lines = [
        f"wing: {wing}",
        "rooms:",
        "  - name: general",
        "    description: General project files",
    ]
    if exclude_patterns:
        lines.append("exclude_patterns:")
        for pattern in exclude_patterns:
            lines.append(f'  - "{pattern}"')
    (project / "mempalace.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _drawers_for_source(palace: Path, source: Path, *, wing: str | None = None) -> list[tuple]:
    col = get_collection(str(palace), create=False)
    res = col.get(where={"source_file": str(source)}, include=["documents", "metadatas"])
    rows = list(zip(res.get("ids") or [], res.get("documents") or [], res.get("metadatas") or []))
    if wing is not None:
        rows = [row for row in rows if (row[2] or {}).get("wing") == wing]
    return rows


def _closets_for_source(palace: Path, source: Path, *, wing: str | None = None) -> list[tuple]:
    closets = get_closets_collection(str(palace), create=False)
    res = closets.get(where={"source_file": str(source)}, include=["metadatas"])
    rows = list(zip(res.get("ids") or [], res.get("metadatas") or []))
    if wing is not None:
        rows = [row for row in rows if (row[1] or {}).get("wing") == wing]
    return rows


@pytest.mark.parametrize(
    ("changed", "deleted", "match"),
    [
        (["../outside.py"], [], "escapes project root"),
        ([], ["../outside.py"], "escapes project root"),
        (["sub/../../outside.py"], [], "escapes project root"),
        (["/abs/path.py"], [], "project-relative"),
        (["."], [], "not project root"),
        ([""], [], "non-empty strings"),
        (["a.py"], ["a.py"], "both changed and deleted"),
        (["missing.py"], [], "must exist as files"),
        (["sub"], [], "must exist as files"),
        ("a.py", [], "changed must be an array"),
        ([], "a.py", "deleted must be an array"),
    ],
)
def test_normalize_changed_set_validation_matrix(tmp_path, changed, deleted, match):
    (tmp_path / "a.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    with pytest.raises(ValueError, match=match):
        normalize_changed_set(tmp_path, changed, deleted)


@pytest.mark.skipif(
    sys.platform == "win32", reason="symlink creation requires privileges on Windows"
)
def test_normalize_changed_set_rejects_symlink_escaping_root(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret outside content " * 10, encoding="utf-8")
    (project / "escape.md").symlink_to(outside)

    with pytest.raises(ValueError, match="escapes project root"):
        normalize_changed_set(project, ["escape.md"], [])


def test_load_changed_set_manifest_validates_shape(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"changed": ["a.md"]}), encoding="utf-8")
    assert load_changed_set_manifest(good) == {"changed": ["a.md"], "deleted": []}

    for name, body, match in [
        ("list.json", "[]", "JSON object"),
        ("bad_changed.json", '{"changed": "a.md"}', "'changed'"),
        ("bad_deleted.json", '{"deleted": [123]}', "'deleted'"),
    ]:
        bad = tmp_path / name
        bad.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            load_changed_set_manifest(bad)


def test_changed_set_dry_run_parity_and_scoped_apply(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="alpha")

    keep_file = project / "keep.md"
    edit_file = project / "edit.md"
    del_file = project / "remove.md"
    keep_file.write_text(
        "Stable documentation that stays untouched in the palace.\n" * 4, encoding="utf-8"
    )
    edit_file.write_text("Original architecture decision before update.\n" * 4, encoding="utf-8")
    del_file.write_text("Obsolete design notes scheduled for deletion.\n" * 4, encoding="utf-8")

    mine(str(project), str(palace), wing_override="alpha")
    # Also seed the same project into an unrelated wing to verify wing-scoped updates/deletions.
    sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["keep.md", "edit.md", "remove.md"],
        deleted=[],
        wing="beta",
        dry_run=False,
    )

    edit_file.write_text(
        "Updated architecture decision with brand new rationale.\n" * 4, encoding="utf-8"
    )
    del_file.unlink()

    preview = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["edit.md"],
        deleted=["remove.md"],
        wing="alpha",
        dry_run=True,
    )
    assert preview == {
        "changed": 1,
        "deleted": 1,
        "ignored": 0,
        "reindexed": 0,
        "drawers_added": 0,
        "removed_drawers": 0,
        "removed_closets": 0,
        "preserved": 0,
        "chunk_cap_skipped": 0,
        "dry_run": True,
    }
    # Preview must not mutate the palace.
    assert len(_drawers_for_source(palace, del_file, wing="alpha")) >= 1
    assert any(
        "Original architecture" in doc
        for _, doc, _ in _drawers_for_source(palace, edit_file, wing="alpha")
    )

    applied = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["edit.md"],
        deleted=["remove.md"],
        wing="alpha",
        dry_run=False,
    )
    assert applied["changed"] == preview["changed"]
    assert applied["deleted"] == preview["deleted"]
    assert applied["ignored"] == preview["ignored"]
    assert applied["reindexed"] == 1
    assert applied["drawers_added"] >= 1
    assert applied["removed_drawers"] >= 1
    assert applied["removed_closets"] >= 1
    assert applied["dry_run"] is False

    # Target wing reflects the update and deletion.
    alpha_edit = _drawers_for_source(palace, edit_file, wing="alpha")
    assert alpha_edit and all("Updated architecture" in doc for _, doc, _ in alpha_edit)
    assert _drawers_for_source(palace, del_file, wing="alpha") == []
    assert _closets_for_source(palace, del_file, wing="alpha") == []
    assert len(_drawers_for_source(palace, keep_file, wing="alpha")) >= 1

    # Unrelated wing keeps its own drawers and closets untouched.
    beta_edit = _drawers_for_source(palace, edit_file, wing="beta")
    assert any("Original architecture" in doc for _, doc, _ in beta_edit)
    assert len(_drawers_for_source(palace, del_file, wing="beta")) >= 1
    assert len(_closets_for_source(palace, del_file, wing="beta")) >= 1


def test_changed_set_purges_shrunk_and_emptied_files(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="demo")

    shrunk = project / "shrunk.md"
    emptied = project / "emptied.md"
    shrunk.write_text("Long initial content that gets mined into drawers.\n" * 4, encoding="utf-8")
    emptied.write_text(
        "Another mined file that will later be truncated to empty.\n" * 4, encoding="utf-8"
    )

    mine(str(project), str(palace), wing_override="demo")
    assert len(_drawers_for_source(palace, shrunk, wing="demo")) >= 1
    assert len(_drawers_for_source(palace, emptied, wing="demo")) >= 1

    # Add a manual note referencing shrunk.md to prove short-file purge keeps preserved memory.
    col = get_collection(str(palace), create=False)
    col.upsert(
        ids=["manual_note_shrunk"],
        documents=["Hand-written note about shrunk.md"],
        metadatas=[
            {"wing": "demo", "room": "general", "source_file": str(shrunk), "id_recipe": "v1"}
        ],
    )

    shrunk.write_text("tiny", encoding="utf-8")
    emptied.write_text("", encoding="utf-8")

    report = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["shrunk.md", "emptied.md"],
        deleted=[],
        wing="demo",
        dry_run=False,
    )
    assert report["reindexed"] == 0
    assert report["drawers_added"] == 0
    assert report["removed_drawers"] >= 2
    assert report["removed_closets"] >= 2

    # Old project drawers and closets are gone; the manual note survives.
    remaining_shrunk = _drawers_for_source(palace, shrunk, wing="demo")
    assert [row[0] for row in remaining_shrunk] == ["manual_note_shrunk"]
    assert _closets_for_source(palace, shrunk, wing="demo") == []
    assert _drawers_for_source(palace, emptied, wing="demo") == []
    assert _closets_for_source(palace, emptied, wing="demo") == []


def test_changed_set_applies_mine_filters_and_chunking_settings(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="demo", exclude_patterns=["secret_*.md", "excluded_dir/"])
    (project / ".gitignore").write_text("generated/\n", encoding="utf-8")
    (project / ".git" / "info").mkdir(parents=True)
    (project / ".git" / "info" / "exclude").write_text("local_only.md\n", encoding="utf-8")

    # Initial valid file plus one that will later become gitignored.
    keep = project / "keep.md"
    keep.write_text("Initial indexable project note for baseline mine.\n" * 4, encoding="utf-8")
    newly_ignored = project / "generated" / "old.md"
    newly_ignored.parent.mkdir()
    newly_ignored.write_text(
        "Initially not ignored content before rule update.\n" * 4, encoding="utf-8"
    )

    # Mine once without gitignore on generated/ so newly_ignored has stored drawers.
    mine(str(project), str(palace), wing_override="demo", respect_gitignore=False)
    assert len(_drawers_for_source(palace, newly_ignored, wing="demo")) >= 1

    # Add files that normal mine skips.
    (project / "package-lock.json").write_text(
        '{"lockfileVersion": 3, "name": "demo"}\n' * 10, encoding="utf-8"
    )
    (project / "data.bin").write_bytes(b"\x00\x01\x02binary payload" * 20)
    (project / "secret_notes.md").write_text(
        "Excluded by mempalace.yaml exclude_patterns.\n" * 4, encoding="utf-8"
    )
    (project / "excluded_dir").mkdir()
    (project / "excluded_dir" / "doc.md").write_text(
        "Inside excluded_dir pattern.\n" * 4, encoding="utf-8"
    )
    (project / "node_modules").mkdir()
    (project / "node_modules" / "pkg.md").write_text(
        "Inside skipped directory node_modules.\n" * 4, encoding="utf-8"
    )
    (project / "local_only.md").write_text("Excluded by .git/info/exclude.\n" * 4, encoding="utf-8")
    nested = project / "nested"
    nested.mkdir()
    (nested / ".gitignore").write_text("sub_ignored.md\n", encoding="utf-8")
    (nested / "sub_ignored.md").write_text(
        "Ignored by nested gitignore file.\n" * 4, encoding="utf-8"
    )

    changed_list = [
        "package-lock.json",
        "data.bin",
        "secret_notes.md",
        "excluded_dir/doc.md",
        "node_modules/pkg.md",
        "local_only.md",
        "nested/sub_ignored.md",
        "generated/old.md",
        "keep.md",
    ]
    if sys.platform != "win32":
        (project / "link_in_root.md").symlink_to(keep)
        (project / "dir_link").symlink_to(nested)
        changed_list.extend(["link_in_root.md", "dir_link"])

    # Configure explicit chunking parameters via real MempalaceConfig (~/.mempalace/config.json)
    # so changed-set sync produces the exact same chunking as mine().
    config_dir = tmp_path / "home_cfg" / ".mempalace"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps({"chunk_size": 120, "chunk_overlap": 20, "min_chunk_size": 30}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home_cfg"))
    keep.write_text(
        ("Paragraph about incremental changed-set chunking parity.\n\n") * 12, encoding="utf-8"
    )

    report = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=changed_list,
        deleted=[],
        wing="demo",
        dry_run=False,
    )

    expected_ignored = len(changed_list) - 1
    assert report["ignored"] == expected_ignored
    assert report["reindexed"] == 1
    assert (
        report["drawers_added"] >= 2
    )  # custom 120-char chunk size split keep.md into multiple chunks

    # Filtered files were never indexed; newly gitignored file was purged.
    for skipped_rel in changed_list:
        if skipped_rel == "keep.md":
            continue
        assert _drawers_for_source(palace, project / skipped_rel, wing="demo") == []
    assert _closets_for_source(palace, newly_ignored, wing="demo") == []


def test_changed_set_preserves_manual_convo_and_diary_drawers(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="demo")

    deleted_src = project / "a.md"
    remined_src = project / "b.md"
    deleted_src.write_text(
        "Project file a.md that will be deleted from disk.\n" * 4, encoding="utf-8"
    )
    remined_src.write_text("Project file b.md before an edit.\n" * 4, encoding="utf-8")

    mine(str(project), str(palace), wing_override="demo")

    col = get_collection(str(palace), create=False)
    col.upsert(
        ids=[
            "manual_a",
            "convo_a",
            "diary_a",
            "_reg_a",
            "manual_b",
            "convo_b",
        ],
        documents=[
            "Manual note attached to a.md",
            "Conversation excerpt referencing a.md",
            "Daily diary entry referencing a.md",
            "registry sentinel",
            "Manual note attached to b.md",
            "Conversation excerpt referencing b.md",
        ],
        metadatas=[
            {"wing": "demo", "room": "general", "source_file": str(deleted_src), "id_recipe": "v1"},
            {
                "wing": "demo",
                "room": "general",
                "source_file": str(deleted_src),
                "ingest_mode": "convos",
            },
            {
                "wing": "demo",
                "room": "general",
                "source_file": str(deleted_src),
                "source_session": "daily_diary",
            },
            {
                "wing": "demo",
                "room": "_registry",
                "source_file": str(deleted_src),
                "ingest_mode": "registry",
            },
            {"wing": "demo", "room": "general", "source_file": str(remined_src), "id_recipe": "v1"},
            {
                "wing": "demo",
                "room": "general",
                "source_file": str(remined_src),
                "ingest_mode": "convos",
            },
        ],
    )

    deleted_src.unlink()
    remined_src.write_text(
        "Project file b.md after an edit with new content.\n" * 4, encoding="utf-8"
    )

    report = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["b.md"],
        deleted=["a.md"],
        wing="demo",
        dry_run=False,
    )

    assert report["removed_drawers"] >= 1
    assert report["preserved"] == 3
    assert report["reindexed"] == 1

    # On deleted a.md: project drawers are gone; manual, convo, diary, and registry survive.
    surviving_a = {row[0] for row in _drawers_for_source(palace, deleted_src, wing="demo")}
    assert surviving_a == {"manual_a", "convo_a", "diary_a", "_reg_a"}

    # On re-mined b.md: new project drawer is present AND manual/convo rows survive untouched.
    rows_b = _drawers_for_source(palace, remined_src, wing="demo")
    ids_b = {row[0] for row in rows_b}
    assert {"manual_b", "convo_b"}.issubset(ids_b)
    assert any("after an edit" in doc for _, doc, _ in rows_b)
    assert not any("before an edit" in doc for _, doc, _ in rows_b)


def test_cli_sync_manifest_and_daemon_service_wiring(tmp_path, monkeypatch, capsys):
    from mempalace import cli, service

    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="demo")

    doc = project / "notes.md"
    doc.write_text("Initial CLI manifest note content.\n" * 4, encoding="utf-8")
    mine(str(project), str(palace), wing_override="demo")

    doc.write_text("Updated CLI manifest note content.\n" * 4, encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"changed": ["notes.md"], "deleted": []}), encoding="utf-8")

    # Manifest sync (including empty --manifest "") must never be forwarded to an HTTP hub.
    assert (
        cli._sync_args_forwardable(
            SimpleNamespace(backend=None, manifest=str(manifest), dir=str(project), root=[])
        )
        is False
    )
    assert (
        cli._sync_args_forwardable(
            SimpleNamespace(backend=None, manifest="", dir=str(project), root=[])
        )
        is False
    )

    # Missing project root, empty --manifest, --include-ignored without --manifest, or combining --root fails closed with exit 2.
    for bad_argv in [
        ["mempalace", "--palace", str(palace), "sync", "--manifest", str(manifest)],
        ["mempalace", "--palace", str(palace), "sync", str(project), "--manifest", ""],
        [
            "mempalace",
            "--palace",
            str(palace),
            "sync",
            str(project),
            "--include-ignored",
            "Dockerfile",
        ],
        [
            "mempalace",
            "--palace",
            str(palace),
            "sync",
            str(project),
            "--root",
            str(project),
            "--manifest",
            str(manifest),
        ],
    ]:
        monkeypatch.setattr(sys, "argv", bad_argv)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2

    # Direct CLI --manifest --apply updates the real palace.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mempalace",
            "--palace",
            str(palace),
            "sync",
            str(project),
            "--manifest",
            str(manifest),
            "--wing",
            "demo",
            "--apply",
            "--direct",
        ],
    )
    cli.main()
    out = capsys.readouterr().out
    assert "Reindexed:" in out
    assert any(
        "Updated CLI manifest" in text
        for _, text, _ in _drawers_for_source(palace, doc, wing="demo")
    )

    # Daemon service run_sync also supports changed_set payloads end-to-end.
    doc.write_text("Updated via daemon service run_sync payload.\n" * 4, encoding="utf-8")
    result = service.run_sync(
        {
            "palace_path": str(palace),
            "dir": str(project),
            "wing": "demo",
            "dry_run": False,
            "changed_set": {"changed": ["notes.md"], "deleted": []},
        }
    )
    assert result["success"] is True
    assert result["exit_code"] == 0
    assert result["report"]["reindexed"] == 1
    assert any(
        "daemon service" in text for _, text, _ in _drawers_for_source(palace, doc, wing="demo")
    )

    # Invalid daemon changed_set payload fails closed with exit_code 2.
    bad_result = service.run_sync(
        {
            "palace_path": str(palace),
            "dir": str(project),
            "wing": "demo",
            "dry_run": False,
            "changed_set": {"changed": "", "deleted": []},
        }
    )
    assert bad_result["success"] is False
    assert bad_result["exit_code"] == 2


def test_changed_set_keeps_force_included_extension_and_orphaned_closet_safety(
    tmp_path, monkeypatch
):
    """Non-ignore skips keep existing drawers; include_ignored re-indexes; retry purges orphaned closets."""
    from mempalace import changed_set as changed_set_mod

    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="demo")

    dockerfile = project / "Dockerfile"
    dockerfile.write_text(
        "FROM python:3.12-slim\nRUN echo initial build image layer\n" * 3, encoding="utf-8"
    )
    orphan_src = project / "orphan.md"
    orphan_src.write_text(
        "Content whose drawers will vanish before closet purge retry.\n" * 4, encoding="utf-8"
    )

    # Mine Dockerfile via explicit --include-ignored alongside normal orphan.md.
    mine(str(project), str(palace), wing_override="demo", include_ignored=["Dockerfile"])
    assert len(_drawers_for_source(palace, dockerfile, wing="demo")) >= 1
    assert len(_closets_for_source(palace, orphan_src, wing="demo")) >= 1

    # Simulate an interrupted prior purge: drawers for orphan.md are already gone, closets remain.
    col = get_collection(str(palace), create=False)
    orphan_drawer_ids = [row[0] for row in _drawers_for_source(palace, orphan_src, wing="demo")]
    col.delete(ids=orphan_drawer_ids)
    orphan_src.unlink()

    # Editing Dockerfile without include_ignored must NOT purge its existing force-included drawers.
    dockerfile.write_text(
        "FROM python:3.12-slim\nRUN echo updated build layer\n" * 3, encoding="utf-8"
    )
    report = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["Dockerfile"],
        deleted=["orphan.md"],
        wing="demo",
        dry_run=False,
    )
    assert report["ignored"] == 1
    assert len(_drawers_for_source(palace, dockerfile, wing="demo")) >= 1
    # Retry purged the orphaned closet even with 0 removable drawers.
    assert report["removed_closets"] >= 1
    assert _closets_for_source(palace, orphan_src, wing="demo") == []

    # With include_ignored=["Dockerfile"], changed-set re-indexes Dockerfile with updated content.
    reindexed = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["Dockerfile"],
        deleted=[],
        wing="demo",
        include_ignored=["Dockerfile"],
        dry_run=False,
    )
    assert reindexed["reindexed"] == 1
    assert any(
        "updated build layer" in text
        for _, text, _ in _drawers_for_source(palace, dockerfile, wing="demo")
    )

    # Project-only exclusions (exclude_patterns) must keep format/adapter drawers intact.
    _write_project_yaml(project, wing="demo", exclude_patterns=["excluded_dir/"])
    excl_dir = project / "excluded_dir"
    excl_dir.mkdir()
    excl_doc = excl_dir / "report.md"
    excl_doc.write_text("Format-mined document living in an excluded_dir.\n" * 4, encoding="utf-8")
    col.upsert(
        ids=["format_drawer_excl"],
        documents=["Extracted PDF text stored under excluded_dir/report.md"],
        metadatas=[
            {
                "wing": "demo",
                "room": "documents",
                "source_file": str(excl_doc),
                "ingest_mode": "extract",
            }
        ],
    )
    excl_report = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["excluded_dir/report.md"],
        deleted=[],
        wing="demo",
        dry_run=False,
    )
    assert excl_report["ignored"] == 1
    assert [row[0] for row in _drawers_for_source(palace, excl_doc, wing="demo")] == [
        "format_drawer_excl"
    ]

    # Transient stat_error must not purge existing drawers either.
    keep = project / "keep.md"
    keep.write_text("Keep me even if stat temporarily fails.\n" * 4, encoding="utf-8")
    mine(str(project), str(palace), wing_override="demo")
    monkeypatch.setattr(changed_set_mod, "classify_project_file", lambda *_a, **_k: "stat_error")
    stat_report = sync_changed_sources(
        palace_path=str(palace),
        project_root=project,
        changed=["keep.md"],
        deleted=[],
        wing="demo",
        dry_run=False,
    )
    assert stat_report["ignored"] == 1
    assert len(_drawers_for_source(palace, keep, wing="demo")) >= 1


def test_changed_set_raises_mine_file_errors_on_purge_failure(tmp_path, monkeypatch):
    """Per-file purge_failed must fail the run (never exit 0 / success: True)."""
    from mempalace import changed_set as changed_set_mod, cli, service
    from mempalace.palace import MineFileErrors

    project = tmp_path / "project"
    project.mkdir()
    palace = tmp_path / "palace"
    _write_project_yaml(project, wing="demo")

    doc = project / "doc.md"
    doc.write_text("Initial content before simulated purge failure.\n" * 4, encoding="utf-8")
    mine(str(project), str(palace), wing_override="demo")

    monkeypatch.setattr(
        changed_set_mod, "process_file", lambda *_a, **_k: (0, "general", "purge_failed")
    )

    with pytest.raises(MineFileErrors):
        sync_changed_sources(
            palace_path=str(palace),
            project_root=project,
            changed=["doc.md"],
            deleted=[],
            wing="demo",
            dry_run=False,
        )

    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"changed": ["doc.md"], "deleted": []}), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mempalace",
            "--palace",
            str(palace),
            "sync",
            str(project),
            "--manifest",
            str(manifest),
            "--apply",
            "--direct",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1

    svc_res = service.run_sync(
        {
            "palace_path": str(palace),
            "dir": str(project),
            "wing": "demo",
            "dry_run": False,
            "changed_set": {"changed": ["doc.md"], "deleted": []},
        }
    )
    assert svc_res["success"] is False
    assert svc_res["error_class"] == "MineFileErrors"
    assert svc_res["exit_code"] == 1
