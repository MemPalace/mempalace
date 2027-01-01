"""Current text and explicitly requested historical text must not be confused."""

import io
import json
import sys
from contextlib import redirect_stdout
from unittest.mock import patch

from mempalace import cli, revisions


def archive(monkeypatch, path, *args):
    monkeypatch.setattr(
        sys, "argv", ["mempalace", "--palace", str(path), "archive", "--json", *args]
    )
    output = io.StringIO()
    with redirect_stdout(output):
        cli.main()
    return json.loads(output.getvalue())


def test_explicit_archive_filter_and_old_journal(tmp_path, monkeypatch):
    p = str(tmp_path)
    assert archive(monkeypatch, p) == []
    assert not revisions.revisions_path(p).exists()
    first = revisions.append_drawer_revision(p, "book", "Dragon\r\n🥝", {"room": "one"})
    revisions.append_drawer_revision(p, "other", "dragon", {})
    with revisions.revisions_path(p).open("ab") as stream:
        stream.write(b'{"revision_id":')
    [old] = archive(monkeypatch, p, "DRAGON", "--drawer", "book")
    assert old["content"] == "Dragon\r\n🥝" and old["revision_id"] == first
    assert old["status"] == "archived"
    assert archive(monkeypatch, p, "--revision", first) == [old]
    assert archive(monkeypatch, p, "absent") == []
    assert archive(monkeypatch, p, "--limit", "1")[0]["drawer_id"] == "other"


def test_update_then_find_original_only_in_archive(config, kg, palace_path, monkeypatch):
    from mempalace import mcp_server
    from mempalace.palace import get_collection

    col = get_collection(palace_path)
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_get_kg", lambda: kg)
    col.upsert(ids=["book"], documents=["Dragon"], metadatas=[{"wing": "w", "room": "r"}])
    result = mcp_server.tool_update_drawer("book", content="Moon")
    assert result["success"]
    [old] = archive(monkeypatch, palace_path, "dragon")
    assert old["status"] == "superseded" and old["revision_id"] == result["revision_id"]
    assert old["content"] == "Dragon"
    assert col.get(ids=["book"], include=["documents"])["documents"] == ["Moon"]
    assert not col.get(where_document={"$contains": "Dragon"}, include=[])["ids"]
    assert len(revisions.load_drawer_revisions(palace_path)) == 1
    assert revisions.purge_drawer_revisions(palace_path, ["book"]) == 1
    assert archive(monkeypatch, palace_path) == []
    assert not revisions.revisions_path(palace_path).exists()


def test_failed_update_does_not_supersede_live_text(config, kg, palace_path, monkeypatch):
    from mempalace import mcp_server
    from mempalace.palace import get_collection

    col = get_collection(palace_path)
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_get_kg", lambda: kg)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda: col)
    col.upsert(ids=["book"], documents=["Dragon"], metadatas=[{"wing": "w", "room": "r"}])
    with patch.object(col, "update", side_effect=OSError("before write")):
        assert not mcp_server.tool_update_drawer("book", content="Moon")["success"]
    assert col.get(ids=["book"], include=["documents"])["documents"] == ["Dragon"]
    [backup] = archive(monkeypatch, palace_path)
    assert backup["status"] == "archived"


def test_remine_confirm_and_purge_one_source(monkeypatch, tmp_path):
    from mempalace.palace import get_collection, write_file_drawers

    p = str(tmp_path / "palace")
    col = get_collection(p)

    def write(text):
        rows = [
            (k, text, {"wing": "w", "room": "r", "source_file": "chat", "ingest_mode": "convos"})
            for k in ("a", "b")
        ]
        write_file_drawers(col, "chat", rows, owner="convo", palace_path=p, prune=False)

    write("dragon")
    write("moon")
    saved = archive(monkeypatch, p, "dragon")
    assert len(saved) == 2 and all(row["status"] == "superseded" for row in saved)
    assert revisions.count_source_revisions(p, "chat") == 2
    assert revisions.purge_drawer_revisions(p, source_file="chat") == 2
    assert not revisions.revisions_path(p).exists()


def test_batch_receipts_are_not_revisions_and_survive_partial_purge(tmp_path, monkeypatch):
    p = str(tmp_path)
    a, b = revisions.append_drawer_revisions(p, [("a", "first", None), ("b", "second", None)])
    assert revisions.mark_superseded(p, [a, b])
    assert revisions.purge_drawer_revisions(p, ["a"]) == 1
    assert a not in revisions.revisions_path(p).read_text()
    [item] = archive(monkeypatch, p, "--revision", b)
    assert item["status"] == "superseded"
    assert revisions.purge_drawer_revisions(p, ["b"]) == 1
    assert not revisions.revisions_path(p).exists()


def test_no_confirmation_on_partial_or_missing_receipt(tmp_path, monkeypatch):
    p = str(tmp_path)
    rid = revisions.append_drawer_revision(p, "a", "first")
    with revisions.revisions_path(p).open("ab") as stream:
        stream.write(b'{"superseded":[')
    with patch("mempalace.revisions._append", side_effect=OSError("disk full")):
        assert not revisions.mark_superseded(p, [rid])
    [row] = archive(monkeypatch, p)
    assert row["status"] == "archived" and row["content"] == "first"
    assert revisions.mark_superseded(p, [rid])
    assert archive(monkeypatch, p)[0]["status"] == "superseded"


def test_local_cli_displays_the_right_archived_version(tmp_path):
    import subprocess

    p = str(tmp_path)
    rid = revisions.append_drawer_revision(p, "book", "Old dragon")
    revisions.mark_superseded(p, [rid])
    revisions.append_drawer_revision(p, "book", "Newer dragon")
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "mempalace",
            "--palace",
            p,
            "archive",
            "dragon",
            "--limit",
            "1",
            "--offset",
            "1",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "[SUPERSEDED] book" in run.stdout and "Old dragon" in run.stdout
    assert "Newer dragon" not in run.stdout


def test_history_does_not_enter_normal_search(tmp_path, monkeypatch):
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    p = str(tmp_path)
    backend = SQLiteExactBackend()
    try:
        col = backend.get_collection(p, "drawers", create=True)
        col.add(
            ids=["book"],
            documents=["moon"],
            metadatas=[{"wing": "w", "room": "r"}],
            embeddings=[[1, 0]],
        )
        rid = revisions.append_drawer_revision(p, "book", "dragon")
        revisions.mark_superseded(p, [rid])
        assert not col.lexical_search(query="dragon", n_results=5).hits
        assert col.lexical_search(query="moon", n_results=5).hits
        assert archive(monkeypatch, p, "dragon")[0]["content"] == "dragon"
    finally:
        backend.close()


def test_format_replacement_preserves_text_and_only_the_current_passage_is_live(
    palace_path, monkeypatch
):
    from mempalace import format_miner
    from mempalace.palace import get_collection

    col = get_collection(palace_path)
    for word in ("dragon", "moon"):
        format_miner._file_chunks_locked(
            col,
            "/src/book.docx",
            [{"content": f"The {word} in the story.", "chunk_index": 0}],
            "family",
            "stories",
            "mempalace",
            palace_path=palace_path,
        )
    [item] = archive(monkeypatch, palace_path, "dragon")
    assert item["status"] == "superseded"
    assert item["content"] == "The dragon in the story."
    assert archive(monkeypatch, palace_path, "--source", "/src/book.docx") == [item]
    assert archive(monkeypatch, palace_path, "--source", "/src/other.docx") == []
    assert col.get(ids=[item["drawer_id"]], include=["documents"])["documents"] == [
        "The moon in the story."
    ]
