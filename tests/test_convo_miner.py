import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import chromadb
import pytest

from mempalace import palace
from mempalace.convo_miner import (
    _is_ai_tool_path,
    _register_file,
    _resolve_wing,
    mine_convos,
)
from mempalace.palace import (
    CONVO_CHUNKER_VERSION,
    GENERAL_EXTRACTOR_VERSION,
    NORMALIZE_VERSION,
    MineAlreadyRunning,
    file_already_mined,
    prefetch_mined_set,
)

_PREFETCH_SCOPE_THRESHOLD = palace._PREFETCH_SCOPE_THRESHOLD


@pytest.mark.parametrize("earlier", ["2026-09-09T10:00:00+09:00", "not-a-date"])
def test_mine_convos_stores_latest_valid_authored_time(tmp_path, earlier):
    transcript = tmp_path / "session.jsonl"
    latest = "2026-09-09T02:00:00Z"
    transcript.write_text(
        "\n".join(
            json.dumps(record)
            for record in [
                {
                    "type": "user",
                    "timestamp": earlier,
                    "message": {"role": "user", "content": "Which database did we choose?"},
                },
                {
                    "type": "assistant",
                    "timestamp": latest,
                    "message": {
                        "role": "assistant",
                        "content": "We chose SQLite for local storage.",
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    palace_path = str(tmp_path / "palace")

    mine_convos(str(transcript), palace_path, wing="test")

    collection = palace.get_collection(palace_path)
    stored = collection.get(
        where={"source_file": str(transcript.resolve())}, include=["documents", "metadatas"]
    )
    assert stored["ids"]
    assert all(meta["authored_at"] == latest for meta in stored["metadatas"])
    assert "We chose SQLite for local storage." in "\n".join(stored["documents"])


def test_convo_mining():
    tmpdir = tempfile.mkdtemp()
    with open(os.path.join(tmpdir, "chat.txt"), "w") as f:
        f.write(
            "> What is memory?\nMemory is persistence.\n\n> Why does it matter?\nIt enables continuity.\n\n> How do we build it?\nWith structured storage.\n"
        )

    palace_path = os.path.join(tmpdir, "palace")
    mine_convos(tmpdir, palace_path, wing="test_convos")

    client = chromadb.PersistentClient(path=palace_path)
    col = client.get_collection("mempalace_drawers")
    assert col.count() >= 2

    # Verify search works
    results = col.query(query_texts=["memory persistence"], n_results=1)
    assert len(results["documents"][0]) > 0

    shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_does_not_reprocess_short_files(capsys):
    """A file shorter than MIN_CHUNK_SIZE is filed, not dropped, and skipped on re-run."""
    tmpdir = tempfile.mkdtemp()
    try:
        # A file too short to produce any chunks
        with open(os.path.join(tmpdir, "tiny.txt"), "w") as f:
            f.write("hi")

        palace_path = os.path.join(tmpdir, "palace")

        # First run -- file is processed (sentinel written)
        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()  # drain output

        # Verify sentinel was written (resolve path -- macOS /var -> /private/var)
        resolved_file = str(Path(tmpdir).resolve() / "tiny.txt")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        assert file_already_mined(col, resolved_file)
        stored = col.get(where={"source_file": resolved_file}, include=["documents"])
        assert "hi" in stored["documents"]

        # Second run -- file should be skipped
        mine_convos(tmpdir, palace_path, wing="test")
        out2 = capsys.readouterr().out
        assert "Files skipped (already filed): 1" in out2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_does_not_reprocess_empty_chunk_files(capsys):
    """Files that normalize but produce 0 exchange chunks get a sentinel."""
    tmpdir = tempfile.mkdtemp()
    try:
        # Content long enough to pass MIN_CHUNK_SIZE but with no exchange markers
        # (no "> " lines), so chunk_exchanges returns []
        with open(os.path.join(tmpdir, "no_exchanges.txt"), "w") as f:
            f.write("This is a plain paragraph without any exchange markers. " * 5)

        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test")
        mine_convos(tmpdir, palace_path, wing="test")
        out2 = capsys.readouterr().out
        assert "Files skipped (already filed): 1" in out2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_allows_general_after_exchange(capsys):
    """A transcript mined as exchange can later be mined as general memories."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "chat.txt"
        convo_path.write_text(
            "> What did we decide?\n"
            "We decided to use SQLite because it keeps the local setup simple.\n\n"
            "> What broke?\n"
            "The search failed because the old index was stale, and the fix was rebuild.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test", extract_mode="exchange")
        capsys.readouterr()
        mine_convos(tmpdir, palace_path, wing="test", extract_mode="general")
        out = capsys.readouterr().out

        assert "Files skipped (already filed): 0" in out

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        resolved = str(Path(tmpdir).resolve() / "chat.txt")
        rows = col.get(where={"source_file": resolved}, include=["metadatas"])
        modes = {meta.get("extract_mode") for meta in rows["metadatas"]}
        assert {"exchange", "general"} <= modes
        assert any(drawer_id.startswith("drawer_test_decision_") for drawer_id in rows["ids"])
        for meta in rows["metadatas"]:
            if meta.get("extract_mode") == "general":
                assert meta["general_extractor_version"] == GENERAL_EXTRACTOR_VERSION
        del col, client
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_rebuilds_stale_drawers_after_schema_bump(capsys):
    """When stored drawers have an older normalize_version, the next mine
    silently purges them and refiles — no manual erase required.

    This is what makes the strip_noise upgrade apply to existing corpora:
    users just run `mempalace mine` again and old noise-filled drawers get
    replaced with clean ones."""
    from mempalace.palace import NORMALIZE_VERSION

    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "chat.txt"
        convo_path.write_text(
            "> What is memory?\nMemory is persistence.\n\n"
            "> Why does it matter?\nIt enables continuity.\n\n"
            "> How do we build it?\nWith structured storage.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        # First mine — stamps drawers with NORMALIZE_VERSION
        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        resolved = str(Path(tmpdir).resolve() / "chat.txt")
        first_pass = col.get(where={"source_file": resolved})
        first_ids = set(first_pass["ids"])
        assert first_ids, "first mine should produce drawers"
        for meta in first_pass["metadatas"]:
            assert meta.get("normalize_version") == NORMALIZE_VERSION

        # Simulate pre-v2 drawers: rewrite metadata to an older version,
        # and replace content with "noise" so we can see it get cleaned up.
        stale_metas = []
        for meta in first_pass["metadatas"]:
            stale = dict(meta)
            stale["normalize_version"] = 1
            stale_metas.append(stale)
        col.update(
            ids=list(first_pass["ids"]),
            documents=["STALE NOISE"] * len(first_pass["ids"]),
            metadatas=stale_metas,
        )
        # Add an extra orphan drawer that should also be purged.
        col.add(
            ids=["orphan_drawer"],
            documents=["OLD ORPHAN"],
            metadatas=[
                {
                    "wing": "test",
                    "room": "default",
                    "source_file": resolved,
                    "chunk_index": 999,
                    "normalize_version": 1,
                    "ingest_mode": "convos",
                    "extract_mode": "exchange",
                }
            ],
        )
        del col, client

        # Second mine — version gate should trigger rebuild
        mine_convos(tmpdir, palace_path, wing="test")
        out = capsys.readouterr().out
        assert "Files skipped (already filed): 0" in out, (
            "stale drawers should force a rebuild, not a skip"
        )

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        rebuilt = col.get(where={"source_file": resolved})
        # Orphan is gone
        assert "orphan_drawer" not in rebuilt["ids"]
        # No stale content survived
        assert all("STALE NOISE" not in d for d in rebuilt["documents"])
        assert all("OLD ORPHAN" not in d for d in rebuilt["documents"])
        # All rebuilt drawers carry the current version
        for meta in rebuilt["metadatas"]:
            assert meta.get("normalize_version") == NORMALIZE_VERSION
        del col, client
        # The rebuild replaced conversation text, so it journaled every word first.
        from mempalace.revisions import load_drawer_revisions

        journaled = load_drawer_revisions(palace_path)
        # The transcript's registry row holds no conversation text to journal.
        drawer_ids = {i for i in first_ids if not i.startswith("_reg_")}
        assert {r["drawer_id"] for r in journaled} == drawer_ids | {"orphan_drawer"}
        assert {r["content"] for r in journaled} == {"STALE NOISE", "OLD ORPHAN"}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_rebuilds_drawers_from_older_chunker(capsys):
    """Exchange drawers from an older chunker revision are rebuilt on the next
    mine, which recovers text the old chunker discarded (here: everything
    after a ``---`` rule inside a response)."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "chat.txt"
        convo_path.write_text(
            "> How do we release?\nFreeze the branch.\n\n---\n\n"
            "AFTER_RULE_MARKER tag and publish.\n\n"
            "> Rollback?\nYank the release and repoint latest.\n\n"
            "> Changelog?\nCurate it by theme.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        resolved = str(convo_path.resolve())
        first_pass = col.get(where={"source_file": resolved})
        for meta in first_pass["metadatas"]:
            assert meta["convo_chunker_version"] == CONVO_CHUNKER_VERSION

        # Simulate drawers written by the v1 chunker, which lost the marker.
        col.update(
            ids=list(first_pass["ids"]),
            documents=["V1 CHUNK"] * len(first_pass["ids"]),
            metadatas=[{**m, "convo_chunker_version": 1} for m in first_pass["metadatas"]],
        )
        del col, client

        mine_convos(tmpdir, palace_path, wing="test")
        out = capsys.readouterr().out
        assert "Files skipped (already filed): 0" in out

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        rebuilt = col.get(where={"source_file": resolved})
        assert all("V1 CHUNK" not in d for d in rebuilt["documents"])
        assert any("AFTER_RULE_MARKER" in d for d in rebuilt["documents"])
        for meta in rebuilt["metadatas"]:
            assert meta["convo_chunker_version"] == CONVO_CHUNKER_VERSION
        del col, client

        # Current drawers are skipped again (only mined files are listed).
        mine_convos(tmpdir, palace_path, wing="test")
        assert "chat.txt" not in capsys.readouterr().out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _hold_palace_lock_in_child(palace_path, ready_flag, release_flag):
    """Acquire mine_palace_lock in a child process and hold until signalled.

    Cannot use threads because mine_palace_lock is intentionally re-entrant
    within a single thread (so ChromaCollection write methods can compose
    with miner.mine() without self-deadlock). The convos concurrency
    guarantee is across processes / threads, so the test has to mirror that.
    """
    import os as _os
    import time as _time

    from mempalace.palace import mine_palace_lock as _mpl

    with _mpl(palace_path):
        open(ready_flag, "w").close()
        for _ in range(500):
            if _os.path.exists(release_flag):
                return
            _time.sleep(0.01)


def test_mine_convos_refuses_concurrent_run_against_same_palace(tmp_path, monkeypatch):
    """A second `mine_convos` against a palace currently being mined must
    raise MineAlreadyRunning, not stack up as a waiter that drives parallel
    ChromaDB writes. Mirrors the guarantee already given by `miner.mine`
    (see test_palace_locks.py) for the convos code path.
    """
    import multiprocessing
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    (convo_dir / "chat.txt").write_text("> q1\nshort answer.\n\n> q2\nanother short answer.\n")
    palace_path = str(tmp_path / "palace")
    ready_flag = str(tmp_path / "ready")
    release_flag = str(tmp_path / "release")

    ctx = multiprocessing.get_context("spawn")
    holder = ctx.Process(
        target=_hold_palace_lock_in_child,
        args=(palace_path, ready_flag, release_flag),
    )
    holder.start()
    try:
        # Wait for the child to actually hold the lock before we attempt
        # to acquire from this process.
        for _ in range(500):
            if os.path.exists(ready_flag):
                break
            time.sleep(0.01)
        assert os.path.exists(ready_flag), "child never acquired palace lock"

        with pytest.raises(MineAlreadyRunning):
            mine_convos(str(convo_dir), palace_path, wing="test")
    finally:
        open(release_flag, "w").close()
        holder.join(timeout=10)
        if holder.is_alive():
            holder.terminate()
            holder.join(timeout=5)


def test_mine_convos_dry_run_bypasses_palace_lock(tmp_path, monkeypatch):
    """Dry-run never writes to the palace, so it must coexist with a live
    mine instead of being blocked by the per-palace flock.
    """
    import multiprocessing
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    (convo_dir / "chat.txt").write_text("> q1\nshort answer.\n\n> q2\nanother short answer.\n")
    palace_path = str(tmp_path / "palace")
    ready_flag = str(tmp_path / "ready_dry")
    release_flag = str(tmp_path / "release_dry")

    ctx = multiprocessing.get_context("spawn")
    holder = ctx.Process(
        target=_hold_palace_lock_in_child,
        args=(palace_path, ready_flag, release_flag),
    )
    holder.start()
    try:
        for _ in range(500):
            if os.path.exists(ready_flag):
                break
            time.sleep(0.01)
        assert os.path.exists(ready_flag), "child never acquired palace lock"

        # Must not raise — dry-run skips the lock entirely.
        mine_convos(str(convo_dir), palace_path, wing="test", dry_run=True)
    finally:
        open(release_flag, "w").close()
        holder.join(timeout=10)
        if holder.is_alive():
            holder.terminate()
            holder.join(timeout=5)


# ── _is_ai_tool_path / _resolve_wing — wing_api auto-routing ───────────
#
# When a user runs `mempalace mine --mode convos` against a directory
# inside a known AI-tool storage path (Claude Code's
# ~/.claude/projects/, OpenAI Codex's ~/.codex/, Google Gemini CLI's
# ~/.gemini/), the wing auto-defaults to "wing_api" rather than the
# directory basename. This keeps API-sourced conversations grouped
# under a single dedicated wing for visibility and privacy isolation.
#
# Explicit user-passed --wing always wins. Unrelated directories use
# the existing basename fallback unchanged.


def test_is_ai_tool_path_claude_projects_subdir(tmp_path):
    """A subdirectory inside ~/.claude/projects/ is an AI tool path."""
    target = tmp_path / ".claude" / "projects" / "-Users-test-myapp"
    target.mkdir(parents=True)
    assert _is_ai_tool_path(target) is True


def test_is_ai_tool_path_claude_projects_root(tmp_path):
    """The ~/.claude/projects/ directory itself is an AI tool path."""
    target = tmp_path / ".claude" / "projects"
    target.mkdir(parents=True)
    assert _is_ai_tool_path(target) is True


def test_is_ai_tool_path_codex_root(tmp_path):
    target = tmp_path / ".codex"
    target.mkdir()
    assert _is_ai_tool_path(target) is True


def test_is_ai_tool_path_codex_sessions(tmp_path):
    """Codex stores sessions under ~/.codex/sessions/YYYY/MM/DD/."""
    target = tmp_path / ".codex" / "sessions" / "2026" / "04" / "26"
    target.mkdir(parents=True)
    assert _is_ai_tool_path(target) is True


def test_is_ai_tool_path_gemini_root(tmp_path):
    target = tmp_path / ".gemini"
    target.mkdir()
    assert _is_ai_tool_path(target) is True


def test_is_ai_tool_path_gemini_chats(tmp_path):
    """Gemini stores sessions under ~/.gemini/tmp/<hash>/chats/."""
    target = tmp_path / ".gemini" / "tmp" / "abc123" / "chats"
    target.mkdir(parents=True)
    assert _is_ai_tool_path(target) is True


def test_is_ai_tool_path_dotclaude_without_projects_not_matched(tmp_path):
    """`.claude/` alone (without `/projects`) is the settings dir, not a
    conversation source — it MUST NOT auto-route to wing_api."""
    target = tmp_path / ".claude"
    target.mkdir()
    assert _is_ai_tool_path(target) is False


def test_is_ai_tool_path_unrelated_directory(tmp_path):
    target = tmp_path / "Documents" / "myproject"
    target.mkdir(parents=True)
    assert _is_ai_tool_path(target) is False


def test_is_ai_tool_path_substring_no_false_positive(tmp_path):
    """A directory NAMED like `.gemini-backup` or `.codex-archive` is NOT
    a real AI tool path. We use exact-segment match, not substring."""
    a = tmp_path / ".gemini-backup"
    a.mkdir()
    b = tmp_path / ".codex-archive"
    b.mkdir()
    assert _is_ai_tool_path(a) is False
    assert _is_ai_tool_path(b) is False


def test_resolve_wing_explicit_wins_over_auto_detection(tmp_path):
    """User-passed --wing always wins, even on an AI tool path."""
    target = tmp_path / ".claude" / "projects" / "-Users-x"
    target.mkdir(parents=True)
    assert _resolve_wing(target, wing="my_custom_wing") == "my_custom_wing"


@pytest.mark.parametrize("explicit", ["A B", "a-b"])
def test_resolve_wing_canonicalizes_explicit_name(tmp_path, explicit):
    assert _resolve_wing(tmp_path, wing=explicit) == "a_b"


@pytest.mark.parametrize("invalid", ["../other", "a/b", "a\\b", "bad\x00wing", "x" * 129])
def test_resolve_wing_rejects_invalid_explicit_name(tmp_path, invalid):
    with pytest.raises(ValueError, match="wing"):
        _resolve_wing(tmp_path, wing=invalid)


def test_resolve_wing_canonical_explicit_name_precedes_ai_tool_default(tmp_path):
    target = tmp_path / ".claude" / "projects" / "project"
    target.mkdir(parents=True)
    assert _resolve_wing(target, wing="A B") == "a_b"


def test_resolve_wing_claude_projects_auto_routes_to_wing_api(tmp_path):
    target = tmp_path / ".claude" / "projects" / "-Users-test-myapp"
    target.mkdir(parents=True)
    assert _resolve_wing(target, wing=None) == "wing_api"


def test_resolve_wing_codex_auto_routes_to_wing_api(tmp_path):
    target = tmp_path / ".codex" / "sessions" / "2026"
    target.mkdir(parents=True)
    assert _resolve_wing(target, wing=None) == "wing_api"


def test_resolve_wing_gemini_auto_routes_to_wing_api(tmp_path):
    target = tmp_path / ".gemini" / "tmp" / "abc" / "chats"
    target.mkdir(parents=True)
    assert _resolve_wing(target, wing=None) == "wing_api"


def test_resolve_wing_unrelated_dir_uses_basename_fallback(tmp_path):
    """Existing behavior preserved: arbitrary directories use the
    sanitized basename as the wing."""
    target = tmp_path / "MyProject Folder"
    target.mkdir()
    # Spaces become underscores, hyphens become underscores, lowercased.
    assert _resolve_wing(target, wing=None) == "myproject_folder"


def test_resolve_wing_empty_string_treated_as_no_wing(tmp_path):
    """An empty string for wing should behave like None — fall through to
    auto-detection / basename. Mirrors the original `if not wing:` guard."""
    target = tmp_path / ".gemini" / "tmp"
    target.mkdir(parents=True)
    assert _resolve_wing(target, wing="") == "wing_api"


def test_mine_convos_limit_skips_already_mined(capsys):
    """--limit N counts only new work, not already-mined skips (#1535)."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_text = (
            "> What is topic {i}?\n"
            "Topic {i} is about something important and interesting enough "
            "to produce at least one exchange chunk for the test.\n\n"
            "> Tell me more about topic {i}.\n"
            "Sure, topic {i} has many facets worth exploring in detail.\n"
        )
        for i in range(4):
            with open(os.path.join(tmpdir, f"chat_{i}.txt"), "w") as f:
                f.write(convo_text.format(i=i))

        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        for i in range(4, 7):
            with open(os.path.join(tmpdir, f"chat_{i}.txt"), "w") as f:
                f.write(convo_text.format(i=i))

        mine_convos(tmpdir, palace_path, wing="test", limit=2)
        out = capsys.readouterr().out

        assert "Files processed: 2" in out
        assert "Drawers filed:" in out
        for line in out.split("\n"):
            if "Drawers filed:" in line:
                filed = int(line.split(":")[1].strip())
                assert filed > 0, f"limit=2 should mine new files, got {filed}"
                break
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── mtime-aware re-mining ────────────────────────────────────────────
#
# Conversation transcripts are NOT immutable: a Claude Code session keeps
# appending to its own file while active, and /compact or /clear can
# rewrite one in place. These tests cover the fix -- convo mining used to
# treat "we've seen this source_file before" as sufficient to skip it
# forever (transcripts were assumed immutable), silently missing content
# appended after the first mine.


def test_mine_convos_reprocesses_when_file_grows(capsys):
    """A session file that grows after being mined must be picked up on
    the next mine, not skipped forever."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "session.txt"
        convo_path.write_text(
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        # Simulate the session being extended: real content added, mtime
        # bumped forward (avoids same-second mtime resolution flakiness).
        convo_path.write_text(
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n\n"
            "> UNIQUE_GROWN_SESSION_MARKER, did we resolve it?\n"
            "Yes, resolved by locking the migration order explicitly.\n"
        )
        future = time.time() + 60
        os.utime(convo_path, (future, future))

        mine_convos(tmpdir, palace_path, wing="test")
        out = capsys.readouterr().out
        assert "Files skipped (already filed): 1" not in out

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        docs = col.get(include=["documents"])["documents"]
        assert any("UNIQUE_GROWN_SESSION_MARKER" in d for d in docs), (
            "grown session content was not picked up on re-mine"
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_unchanged_file_still_skipped(capsys):
    """A file whose content and mtime are unchanged must still be skipped
    -- the mtime check must not defeat the existing skip-on-unchanged
    optimization."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "session.txt"
        convo_path.write_text(
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        mine_convos(tmpdir, palace_path, wing="test")
        out = capsys.readouterr().out
        assert "Files skipped (already filed): 1" in out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_grown_file_purges_stale_drawers_not_additive(capsys):
    """Re-mining a grown file must not leave duplicate/stale drawers behind
    -- purge-then-insert, not additive accumulation. Checks content
    directly (a drawer count comparison is fragile: ChromaDB collections
    can carry non-drawer bookkeeping rows unrelated to this behavior)."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "session.txt"
        convo_path.write_text(
            "> What is the plan?\nUNIQUE_ORIGINAL_EXCHANGE_MARKER here.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        convo_path.write_text(
            "> What is the plan?\nUNIQUE_ORIGINAL_EXCHANGE_MARKER here.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n\n"
            "> One more exchange?\nUNIQUE_NEW_EXCHANGE_MARKER here.\n"
        )
        future = time.time() + 60
        os.utime(convo_path, (future, future))
        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        docs = col.get(include=["documents"])["documents"]

        original_hits = sum(1 for d in docs if "UNIQUE_ORIGINAL_EXCHANGE_MARKER" in d)
        new_hits = sum(1 for d in docs if "UNIQUE_NEW_EXCHANGE_MARKER" in d)
        assert original_hits == 1, (
            f"original exchange duplicated across re-mine: {original_hits} copies"
        )
        assert new_hits == 1, f"new exchange should appear exactly once, got {new_hits}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _drawer_sources(palace_path, marker):
    """source_file of every real (non-sentinel) drawer whose text holds marker."""
    col = chromadb.PersistentClient(path=palace_path).get_collection("mempalace_drawers")
    rows = col.get(include=["documents", "metadatas"])
    return sorted(
        Path(m["source_file"]).name
        for d, m in zip(rows["documents"], rows["metadatas"])
        if marker in d and m.get("ingest_mode") != "registry"
    )


def test_mine_convos_files_the_same_conversation_under_each_filename():
    """The same conversation exported twice under two filenames is filed under
    both (D-09): dropping the second copy hid it from anything scoped to that
    source. Re-mining files nothing new."""
    tmpdir = tempfile.mkdtemp()
    try:
        transcript = (
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        convo_dir = Path(tmpdir) / "convos"
        convo_dir.mkdir()
        (convo_dir / "export_2026-01-01.txt").write_text(transcript)
        (convo_dir / "export_2026-02-01.txt").write_text(transcript)
        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(str(convo_dir), palace_path, wing="test")

        sources = _drawer_sources(palace_path, "Migration ordering is the main one")
        assert sources == ["export_2026-01-01.txt", "export_2026-02-01.txt"]

        col = chromadb.PersistentClient(path=palace_path).get_collection("mempalace_drawers")
        count = col.count()
        mine_convos(str(convo_dir), palace_path, wing="test")
        assert col.count() == count
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _privacy_export_bundle(conversations):
    """Build a Claude.ai privacy-export-shaped JSON payload: an array of
    conversation objects, each with its own chat_messages list."""
    return [
        {
            "chat_messages": [
                {"sender": "human", "text": turn}
                if i % 2 == 0
                else {"sender": "assistant", "text": turn}
                for i, turn in enumerate(turns)
            ]
        }
        for turns in conversations
    ]


def test_re_exported_bundle_files_every_conversation_under_its_own_source():
    """A re-exported privacy bundle keeps all of its conversations, including
    the ones an earlier export already filed, under the new file's name."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_a = ["What is the plan?", "CONVO_A_MARKER: start with the schema."]
        convo_b = ["Any risks?", "CONVO_B_MARKER: migration ordering is the main one."]
        convo_c = ["What's next?", "CONVO_C_MARKER: covers the new work."]
        old, new = "export_2026-01-01.json", "export_2026-02-01.json"
        (Path(tmpdir) / old).write_text(json.dumps(_privacy_export_bundle([convo_a, convo_b])))
        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(tmpdir, palace_path, wing="test")

        bundle2 = _privacy_export_bundle([convo_a, convo_b, convo_c])
        (Path(tmpdir) / new).write_text(json.dumps(bundle2))
        mine_convos(tmpdir, palace_path, wing="test")

        assert _drawer_sources(palace_path, "CONVO_A_MARKER") == [old, new]
        assert _drawer_sources(palace_path, "CONVO_B_MARKER") == [old, new]
        assert _drawer_sources(palace_path, "CONVO_C_MARKER") == [new]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_a_copy_registered_as_a_duplicate_by_an_older_palace_is_mined():
    """Older palaces registered a copy of an already-filed conversation as a
    bare sentinel. A sentinel from an older NORMALIZE_VERSION reads as not
    mined, so the copy gets its own drawers on the next mine."""
    from mempalace.convo_miner import _register_file
    from mempalace.palace import NORMALIZE_VERSION, get_collection

    tmpdir = tempfile.mkdtemp()
    try:
        transcript = "> What is the plan?\nCOPY_MARKER start with the schema.\n"
        first, copy = Path(tmpdir) / "first.txt", Path(tmpdir) / "copy.txt"
        first.write_text(transcript)
        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(tmpdir, palace_path, wing="test")

        copy.write_text(transcript)
        col = get_collection(palace_path)
        _register_file(col, str(copy.resolve()), "test", "mempalace", "exchange")
        sentinel = col.get(where={"source_file": str(copy.resolve())}, include=["metadatas"])
        meta = dict(sentinel["metadatas"][0], normalize_version=NORMALIZE_VERSION - 1)
        col.update(ids=sentinel["ids"], metadatas=[meta])

        mine_convos(tmpdir, palace_path, wing="test")
        assert _drawer_sources(palace_path, "COPY_MARKER") == ["copy.txt", "first.txt"]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_same_content_mined_into_a_second_wing_files_real_drawers():
    """Mining the same transcript content into a second wing files real
    drawers there, not just the registry sentinel."""
    tmpdir = tempfile.mkdtemp()
    try:
        transcript = (
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        dir_a = Path(tmpdir) / "wing_a_src"
        dir_b = Path(tmpdir) / "wing_b_src"
        dir_a.mkdir()
        dir_b.mkdir()
        (dir_a / "session.txt").write_text(transcript)
        (dir_b / "session.txt").write_text(transcript)

        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(str(dir_a), palace_path, wing="wing_a")
        mine_convos(str(dir_b), palace_path, wing="wing_b")

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        wing_b_docs = col.get(where={"wing": "wing_b"}, include=["documents", "metadatas"])
        real_drawers = [
            d
            for d, m in zip(wing_b_docs["documents"], wing_b_docs["metadatas"])
            if m.get("room") != "_registry"
        ]
        assert real_drawers, "wing_b holds only the registry sentinel"
        assert any("Migration ordering is the main one" in d for d in real_drawers)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_mined_set_returns_stored_mtime():
    """prefetch_mined_set's dict carries each source_file's stored mtime,
    not just membership."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "session.txt"
        convo_path.write_text(
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(tmpdir, palace_path, wing="test")

        resolved_file = str(convo_path.resolve())
        actual_mtime = os.path.getmtime(resolved_file)

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        mined = prefetch_mined_set(col, extract_mode="exchange")

        assert resolved_file in mined
        assert mined[resolved_file] is not None
        assert abs(mined[resolved_file] - actual_mtime) < 0.001
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_mined_set_none_for_drawer_without_stored_mtime():
    """A drawer written before source_mtime existed (or with getmtime
    failure at write time) must surface as None, not be silently absent --
    None must be treated as stale by callers, not as 'unknown, assume ok'."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        col.upsert(
            ids=["drawer_legacy_1"],
            documents=["legacy content with no source_mtime field"],
            metadatas=[
                {
                    "wing": "test",
                    "room": "general",
                    "source_file": "/fake/legacy/file.txt",
                    "chunk_index": 0,
                    "extract_mode": "exchange",
                    "normalize_version": 999,  # force >= current version
                    "convo_chunker_version": 999,
                }
            ],
        )
        mined = prefetch_mined_set(col, extract_mode="exchange")
        assert "/fake/legacy/file.txt" in mined
        assert mined["/fake/legacy/file.txt"] is None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_mined_set_omits_incomplete_chunk_total_group():
    """Mid-file partials with chunk_total must not bulk-skip the source (#2183)."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        mtime = 1_700_000_000.0
        source = "/fake/session.jsonl"
        # Only 2 of 3 expected chunks landed before a crash.
        col.upsert(
            ids=["d0", "d1"],
            documents=["chunk 0", "chunk 1"],
            metadatas=[
                {
                    "wing": "test",
                    "room": "general",
                    "source_file": source,
                    "chunk_index": 0,
                    "extract_mode": "exchange",
                    "normalize_version": NORMALIZE_VERSION,
                    "convo_chunker_version": CONVO_CHUNKER_VERSION,
                    "source_mtime": mtime,
                    "chunk_total": 3,
                },
                {
                    "wing": "test",
                    "room": "general",
                    "source_file": source,
                    "chunk_index": 1,
                    "extract_mode": "exchange",
                    "normalize_version": NORMALIZE_VERSION,
                    "convo_chunker_version": CONVO_CHUNKER_VERSION,
                    "source_mtime": mtime,
                    "chunk_total": 3,
                },
            ],
        )
        mined = prefetch_mined_set(col, extract_mode="exchange")
        assert source not in mined, (
            "prefetch_mined_set treated 2/3 chunks as fully filed — the bulk "
            "skip path would permanently strand the missing exchange (#2183)"
        )

        col.upsert(
            ids=["d2"],
            documents=["chunk 2"],
            metadatas=[
                {
                    "wing": "test",
                    "room": "general",
                    "source_file": source,
                    "chunk_index": 2,
                    "extract_mode": "exchange",
                    "normalize_version": NORMALIZE_VERSION,
                    "convo_chunker_version": CONVO_CHUNKER_VERSION,
                    "source_mtime": mtime,
                    "chunk_total": 3,
                }
            ],
        )
        mined = prefetch_mined_set(col, extract_mode="exchange")
        assert source in mined
        assert abs(mined[source] - mtime) < 0.001
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_reprocesses_legacy_drawer_without_stored_mtime(capsys):
    """A file mined before source_mtime was tracked (simulated: drawer
    written directly, no source_mtime field) must be re-mined on the next
    run, not skipped forever -- this is the one-time backfill behavior."""
    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "session.txt"
        convo_path.write_text(
            "> What is the plan?\nUNIQUE_LEGACY_BACKFILL_MARKER here.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        resolved_file = str(convo_path.resolve())
        palace_path = os.path.join(tmpdir, "palace")

        # Simulate a pre-existing drawer from before source_mtime existed.
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        from mempalace.palace import NORMALIZE_VERSION

        col.upsert(
            ids=["drawer_legacy_session_1"],
            documents=["stale legacy content, no mtime field"],
            metadatas=[
                {
                    "wing": "test",
                    "room": "general",
                    "source_file": resolved_file,
                    "chunk_index": 0,
                    "extract_mode": "exchange",
                    "normalize_version": NORMALIZE_VERSION,
                }
            ],
        )
        del col, client

        mine_convos(tmpdir, palace_path, wing="test")
        out = capsys.readouterr().out
        assert "Files skipped (already filed): 1" not in out

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        docs = col.get(include=["documents"])["documents"]
        assert any("UNIQUE_LEGACY_BACKFILL_MARKER" in d for d in docs)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_register_file_sentinel_includes_source_mtime():
    """The 0-chunk sentinel must stamp source_mtime too, so a file that
    later grows past the min-chunk-size floor is detected as changed
    instead of being skipped forever by the sentinel."""
    tmpdir = tempfile.mkdtemp()
    try:
        tiny_file = Path(tmpdir) / "tiny.txt"
        tiny_file.write_text("hi")
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")

        _register_file(
            col,
            str(tiny_file),
            "test",
            "mempalace",
            "exchange",
            source_metadata={"source_mtime": tiny_file.stat().st_mtime},
        )

        mined = prefetch_mined_set(col, extract_mode="exchange")
        assert str(tiny_file) in mined
        assert mined[str(tiny_file)] is not None
        assert abs(mined[str(tiny_file)] - os.path.getmtime(tiny_file)) < 0.001
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# prefetch_mined_set, source_files scoping
# ---------------------------------------------------------------------------


def _seed_two_source_drawer(col, source, mtime):
    meta = {
        "wing": "test",
        "room": "general",
        "source_file": source,
        "chunk_index": 0,
        "extract_mode": "exchange",
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "source_mtime": mtime,
    }
    col.upsert(
        ids=[f"drawer_{abs(hash(source))}"],
        documents=[f"content for {source}"],
        metadatas=[meta],
    )


def test_prefetch_mined_set_scoped_matches_unscoped_for_a_named_file():
    """Below the threshold, passing source_files must return the exact same
    entry a full unscoped scan would for a file the caller actually names.
    The scoped where-query must not silently drop or alter what it does see."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        _seed_two_source_drawer(col, "/fake/a.txt", 1_700_000_000.0)
        _seed_two_source_drawer(col, "/fake/b.txt", 1_700_000_100.0)

        unscoped = prefetch_mined_set(col, extract_mode="exchange")
        scoped = prefetch_mined_set(col, extract_mode="exchange", source_files=["/fake/a.txt"])

        assert scoped == {"/fake/a.txt": unscoped["/fake/a.txt"]}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_mined_set_scoped_omits_files_outside_source_files():
    """The scoped where-query must actually narrow the result, not just
    accept the parameter and still scan everything."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        _seed_two_source_drawer(col, "/fake/only.txt", 1_700_000_000.0)
        _seed_two_source_drawer(col, "/fake/other.txt", 1_700_000_100.0)

        scoped = prefetch_mined_set(col, extract_mode="exchange", source_files=["/fake/only.txt"])

        assert "/fake/only.txt" in scoped
        assert "/fake/other.txt" not in scoped
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_mined_set_falls_back_to_full_scan_above_threshold():
    """A source_files list longer than the scoping threshold must still
    find a drawer whose path is not even in that list. The fallback to a
    full unscoped scan must actually run, not just skip the scoped path."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        _seed_two_source_drawer(col, "/fake/not_in_list.txt", 1_700_000_000.0)

        oversized_list = [f"/fake/other_{i}.txt" for i in range(_PREFETCH_SCOPE_THRESHOLD + 1)]
        mined = prefetch_mined_set(col, extract_mode="exchange", source_files=oversized_list)

        assert "/fake/not_in_list.txt" in mined
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_mined_set_scoped_with_no_candidates_returns_empty_without_error():
    """An empty source_files list (e.g. a dry run over zero new files) must
    short-circuit to an empty dict rather than issue a where={"$in": []}
    query or fall through to a full scan."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")
        _seed_two_source_drawer(col, "/fake/a.txt", 1_700_000_000.0)

        mined = prefetch_mined_set(col, extract_mode="exchange", source_files=[])
        assert mined == {}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_scopes_mined_set_prefetch_to_candidate_files(monkeypatch):
    """The convo miner must actually pass the candidate file list through to
    prefetch_mined_set, not just leave the new parameter unused."""
    import mempalace.convo_miner as convo_miner_module

    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "session.txt"
        convo_path.write_text(
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        seen = {}
        real_prefetch_mined_set = convo_miner_module.prefetch_mined_set

        def _spy_mined_set(
            collection,
            extract_mode=None,
            source_files=None,
            *,
            source_fingerprints=False,
            wing=None,
            tool_output=None,
        ):
            seen["mined_set_source_files"] = source_files
            seen["mined_set_source_fingerprints"] = source_fingerprints
            seen["mined_set_wing"] = wing
            return real_prefetch_mined_set(
                collection,
                extract_mode=extract_mode,
                source_files=source_files,
                source_fingerprints=source_fingerprints,
                wing=wing,
                tool_output=tool_output,
            )

        monkeypatch.setattr(convo_miner_module, "prefetch_mined_set", _spy_mined_set)

        mine_convos(tmpdir, palace_path, wing="test")

        resolved = str(convo_path.resolve())
        assert seen["mined_set_source_files"] == [resolved]
        assert seen["mined_set_source_fingerprints"] is True
        assert seen["mined_set_wing"] == "test"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# file_conversation_exchange — canonical single-exchange write path
# ---------------------------------------------------------------------------


class _RecordingCollection:
    """Captures upsert kwargs without a real ChromaDB behind it."""

    def __init__(self):
        self.upserts = []

    def upsert(self, *, ids, documents, metadatas):
        self.upserts.append({"ids": ids, "documents": documents, "metadatas": metadatas})


def _exchange_kwargs(**overrides):
    kwargs = {
        "wing": "wing_dev",
        "room": "conversations",
        "text": "User: hi\n\nAssistant: hello",
        "source_file": "hermes-session:s1",
        "agent": "hermes",
    }
    kwargs.update(overrides)
    return kwargs


def test_file_conversation_exchange_extra_metadata_cannot_clobber_canonical():
    """The docstring promises extras are append-only — colliding keys lose.

    PR #1915 review: ``metadata.update(extra_metadata)`` let a caller
    silently overwrite ``wing`` / ``filed_at`` / etc.
    """
    from mempalace.convo_miner import file_conversation_exchange

    col = _RecordingCollection()
    file_conversation_exchange(
        col,
        **_exchange_kwargs(),
        extra_metadata={"wing": "wing_evil", "filed_at": "1970-01-01", "source": "hermes"},
    )
    meta = col.upserts[0]["metadatas"][0]
    assert meta["wing"] == "wing_dev"
    assert meta["filed_at"] != "1970-01-01"
    # Non-colliding extras still land.
    assert meta["source"] == "hermes"


def test_file_conversation_exchange_stamps_current_chunker_version():
    """A live exchange must read as current to the mined-set check, or a
    later mine of the same source would purge it as stale."""
    from mempalace.convo_miner import file_conversation_exchange

    col = _RecordingCollection()
    file_conversation_exchange(col, **_exchange_kwargs())
    meta = col.upserts[0]["metadatas"][0]
    assert meta["convo_chunker_version"] == CONVO_CHUNKER_VERSION


def test_file_conversation_exchange_invalid_wing_falls_back_to_wing_general():
    """A bad configured wing must not drop the turn — verbatim first.

    Same validation the MCP write tools apply (sanitize_name), but with a
    wing_general fallback instead of an error: live filing losing turns
    over a config typo would violate the 100%-recall promise.
    """
    from mempalace.convo_miner import file_conversation_exchange

    col = _RecordingCollection()
    file_conversation_exchange(col, **_exchange_kwargs(wing="../escape"))
    meta = col.upserts[0]["metadatas"][0]
    assert meta["wing"] == "wing_general"
    assert col.upserts[0]["documents"] == ["User: hi\n\nAssistant: hello"]


def test_file_conversation_exchange_invalid_room_falls_back_to_conversations():
    from mempalace.convo_miner import file_conversation_exchange

    col = _RecordingCollection()
    file_conversation_exchange(col, **_exchange_kwargs(room="a/b"))
    meta = col.upserts[0]["metadatas"][0]
    assert meta["room"] == "conversations"


def _write_dry_run_transcript(path: Path) -> None:
    path.write_text(
        "> What is the plan?\n"
        "Start with the schema, then the API.\n\n"
        "> Are there any risks?\n"
        "Migration ordering is the main one.\n\n"
        "> What comes next?\n"
        "Run focused tests before the full suite.\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("explicit", ["A B", "a-b"])
def test_mine_convos_files_explicit_wing_under_canonical_name(tmp_path, explicit, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "session.txt"
    _write_dry_run_transcript(source)
    palace_path = str(tmp_path / "palace")

    mine_convos(str(source), palace_path, wing=explicit)

    col = chromadb.PersistentClient(path=palace_path).get_collection("mempalace_drawers")
    stored = col.get(include=["metadatas"])
    assert stored["ids"]
    assert {meta["wing"] for meta in stored["metadatas"]} == {"a_b"}


@pytest.mark.parametrize("invalid", ["../other", "a/b", "a\\b", "bad\x00wing", "x" * 129])
def test_mine_convos_invalid_explicit_wing_does_not_write_drawers(tmp_path, invalid, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "session.txt"
    _write_dry_run_transcript(source)
    palace_path = str(tmp_path / "palace")
    mine_convos(str(source), palace_path, wing="original")
    col = chromadb.PersistentClient(path=palace_path).get_collection("mempalace_drawers")
    before = col.get(include=["metadatas"])

    with pytest.raises(ValueError, match="wing"):
        mine_convos(str(source), palace_path, wing=invalid)

    after = col.get(include=["metadatas"])
    assert after == before


def test_mine_convos_dry_run_prints_canonical_explicit_wing(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "session.txt"
    _write_dry_run_transcript(source)
    palace_path = tmp_path / "palace"

    mine_convos(str(source), str(palace_path), wing="A B", dry_run=True)

    output = capsys.readouterr().out
    assert "Wing:    a_b" in output
    assert "[DRY RUN] session.txt" in output
    assert not palace_path.exists()


@pytest.mark.parametrize("wing", ["original", "target"])
def test_mine_convos_dry_run_skips_only_the_unchanged_destination(
    tmp_path,
    capsys,
    monkeypatch,
    wing,
):
    monkeypatch.setenv("HOME", str(tmp_path))

    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    transcript = convo_dir / "session.txt"
    _write_dry_run_transcript(transcript)
    palace_path = str(tmp_path / "palace")

    mine_convos(
        str(convo_dir),
        palace_path,
        wing="original",
    )
    capsys.readouterr()

    mine_convos(
        str(convo_dir),
        palace_path,
        wing=wing,
        dry_run=True,
    )
    output = capsys.readouterr().out

    skipped = wing == "original"
    assert ("[DRY RUN] session.txt" not in output) == skipped
    assert f"Files processed: {0 if skipped else 1}" in output
    assert f"Files skipped (already filed): {1 if skipped else 0}" in output
    assert f"Drawers filed: {0 if skipped else 3}" in output
    rows = palace.get_collection(palace_path).get(include=["metadatas"])
    assert rows["ids"]
    assert all(meta["wing"] == "original" for meta in rows["metadatas"])


def test_mine_convos_dry_run_keeps_modified_file_as_work(
    tmp_path,
    capsys,
    monkeypatch,
):
    monkeypatch.setenv("HOME", str(tmp_path))

    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    transcript = convo_dir / "session.txt"
    _write_dry_run_transcript(transcript)
    palace_path = str(tmp_path / "palace")

    mine_convos(
        str(convo_dir),
        palace_path,
        wing="original",
    )
    capsys.readouterr()

    transcript.write_text(
        transcript.read_text(encoding="utf-8")
        + "\n> Did the plan change?\n"
        + "Yes, add a migration rollback test.\n",
        encoding="utf-8",
    )

    future = time.time() + 60
    os.utime(transcript, (future, future))

    mine_convos(
        str(convo_dir),
        palace_path,
        wing="target",
        dry_run=True,
    )
    output = capsys.readouterr().out

    assert "[DRY RUN] session.txt" in output
    assert "Files processed: 1" in output
    assert "Files skipped (already filed): 0" in output


def test_mine_convos_dry_run_missing_palace_does_not_create_it(
    tmp_path,
    capsys,
    monkeypatch,
):
    monkeypatch.setenv("HOME", str(tmp_path))

    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    transcript = convo_dir / "session.txt"
    _write_dry_run_transcript(transcript)
    palace_path = tmp_path / "palace"

    mine_convos(
        str(convo_dir),
        str(palace_path),
        wing="target",
        dry_run=True,
    )
    output = capsys.readouterr().out

    assert "[DRY RUN] session.txt" in output
    assert "Files processed: 1" in output
    assert "Files skipped (already filed): 0" in output
    assert not palace_path.exists()


def test_mine_convos_dry_run_single_file_does_not_scan_siblings(
    tmp_path,
    capsys,
):
    selected = tmp_path / "selected.txt"
    sibling = tmp_path / "sibling.txt"

    selected.write_text(
        "> Which transcript should be mined?\n"
        "SELECTED_ONLY_MARKER belongs to the active transcript.\n\n"
        "> Should sibling files be included?\n"
        "No. Only the selected transcript should be scanned.\n",
        encoding="utf-8",
    )
    sibling.write_text(
        "> Should this sibling be mined?\n"
        "SIBLING_SHOULD_NOT_BE_MINED by the single-file invocation.\n\n"
        "> Is that important?\n"
        "Yes. It keeps hook-triggered mining narrowly scoped.\n",
        encoding="utf-8",
    )

    palace_path = tmp_path / "palace"

    mine_convos(
        str(selected),
        str(palace_path),
        wing="sessions",
        dry_run=True,
    )
    output = capsys.readouterr().out

    assert "Files:   1" in output
    assert "[DRY RUN] selected.txt" in output
    assert "sibling.txt" not in output
    assert not palace_path.exists()


def test_mine_convos_reaches_a_yield_point_before_each_file(tmp_path, capsys):
    """The hub hands its lock to waiting requests at these points (between
    files), so a long mine no longer blocks every read until it ends."""
    from mempalace.palace import mine_yield_hook

    src = tmp_path / "convos"
    src.mkdir()
    for n in range(3):
        (src / f"chat{n}.txt").write_text(f"> question {n}?\nanswer {n} with enough words.\n" * 3)
    calls: list = []
    with mine_yield_hook(lambda: calls.append(1)):
        mine_convos(str(src), str(tmp_path / "palace"), wing="test")
    assert len(calls) == 3


_THREE_TURNS = (
    "> What is memory?\nMemory is persistence of the read.\n\n"
    "> Why does it matter?\nIt enables continuity of the read.\n\n"
    "> How do we build it?\nWith structured storage of the read.\n"
)


def test_drawer_source_mtime_is_the_read_not_a_later_stat(tmp_path, monkeypatch):
    """An append between the read and a later stat must not be skipped forever.

    The stored source_mtime is the one from the same fstat as the bytes that
    were chunked. A getmtime() after that read can already see the append.
    """
    convo = tmp_path / "chat.txt"
    convo.write_text(_THREE_TURNS, encoding="utf-8")
    real_mtime = convo.stat().st_mtime
    monkeypatch.setattr(os.path, "getmtime", lambda _path: real_mtime + 5000)

    palace = tmp_path / "palace"
    mine_convos(str(tmp_path), str(palace), wing="test")

    client = chromadb.PersistentClient(path=str(palace))
    col = client.get_collection("mempalace_drawers")
    metas = col.get(include=["metadatas"])["metadatas"]
    assert metas
    for meta in metas:
        assert abs(float(meta["source_mtime"]) - real_mtime) < 0.001
        assert abs(float(meta["source_mtime"]) - (real_mtime + 5000)) > 1


def test_empty_file_sentinel_uses_the_read_mtime(tmp_path, monkeypatch):
    blank = tmp_path / "blank.txt"
    blank.write_text("   \n", encoding="utf-8")
    real_mtime = blank.stat().st_mtime
    monkeypatch.setattr(os.path, "getmtime", lambda _path: real_mtime + 5000)

    palace = tmp_path / "palace"
    mine_convos(str(tmp_path), str(palace), wing="test")

    client = chromadb.PersistentClient(path=str(palace))
    col = client.get_collection("mempalace_drawers")
    metas = col.get(where={"source_file": str(blank.resolve())}, include=["metadatas"])["metadatas"]
    assert len(metas) == 1
    assert abs(float(metas[0]["source_mtime"]) - real_mtime) < 0.001


def test_one_bad_transcript_does_not_abort_the_mine(tmp_path, monkeypatch):
    """A TypeError in one export is a file error. The rest of the mine still runs."""
    from mempalace import convo_miner
    from mempalace.palace import MineFileErrors

    good = tmp_path / "good.txt"
    good.write_text(
        "> What stayed?\nUNIQUE_GOOD_MARKER is still here.\n\n"
        "> And the other file?\nIt failed on its own.\n\n"
        "> Will the mine stop?\nNo, it records the error and continues.\n",
        encoding="utf-8",
    )
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    real = convo_miner.normalize_conversations_with_mtime

    def flaky(filepath, **kwargs):
        if filepath.endswith("bad.json"):
            raise TypeError("expected string or bytes-like object, got 'NoneType'")
        return real(filepath, **kwargs)

    monkeypatch.setattr(convo_miner, "normalize_conversations_with_mtime", flaky)
    palace = tmp_path / "palace"
    with pytest.raises(MineFileErrors) as exc_info:
        mine_convos(str(tmp_path), str(palace), wing="test")

    assert any(str(path).endswith("bad.json") for path in exc_info.value.failed_files)
    client = chromadb.PersistentClient(path=str(palace))
    col = client.get_collection("mempalace_drawers")
    stored = col.get(include=["documents", "metadatas"])
    assert any("UNIQUE_GOOD_MARKER" in doc for doc in stored["documents"])
    assert not any(
        meta and str(meta.get("source_file", "")).endswith("bad.json")
        for meta in stored["metadatas"]
    )


def test_a_collision_aborts_the_mine_instead_of_failing_one_file(tmp_path, monkeypatch):
    """CollisionError means the palace is unsafe to write, not that one file is bad."""
    from mempalace import convo_miner
    from mempalace.collision_scan import CollisionError

    (tmp_path / "chat.txt").write_text(_THREE_TURNS, encoding="utf-8")

    def collide(*_args, **_kwargs):
        raise CollisionError("drawer_x maps to two sources")

    monkeypatch.setattr(convo_miner, "_file_chunks_locked", collide)
    with pytest.raises(CollisionError):
        mine_convos(str(tmp_path), str(tmp_path / "palace"), wing="test")


# ---------------------------------------------------------------------------
# Regression tests for #2917: convo_miner PID-slot cleanup & shutdown watchdog
# ---------------------------------------------------------------------------


def test_mine_convos_cleans_up_pid_file_on_clean_exit(tmp_path, monkeypatch):
    """Hook-spawned `mine --mode convos` must remove its MEMPALACE_MINE_PID_FILE slot."""
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    (convo_dir / "chat.txt").write_text(_THREE_TURNS, encoding="utf-8")

    pid_file = tmp_path / "mine_slot.pid"
    pid_file.write_text(f"{os.getpid()} 1700000000", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(pid_file))

    mine_convos(str(convo_dir), str(tmp_path / "palace"), wing="test")

    assert not pid_file.exists(), "mine_convos must remove its own PID slot on completion"


def test_mine_convos_cleans_up_pid_file_on_dry_run_and_error(tmp_path, monkeypatch):
    """Dry-run and raised errors in mine_convos also release our own PID slot."""
    from mempalace import convo_miner
    from mempalace.collision_scan import CollisionError

    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    (convo_dir / "chat.txt").write_text(_THREE_TURNS, encoding="utf-8")

    pid_file = tmp_path / "mine_slot.pid"
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(pid_file))

    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    mine_convos(str(convo_dir), str(tmp_path / "palace"), wing="test", dry_run=True)
    assert not pid_file.exists()

    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    monkeypatch.setattr(
        convo_miner,
        "_file_chunks_locked",
        lambda *_a, **_kw: (_ for _ in ()).throw(CollisionError("boom")),
    )
    with pytest.raises(CollisionError):
        mine_convos(str(convo_dir), str(tmp_path / "palace"), wing="test")
    assert not pid_file.exists()


def test_mine_convos_preserves_other_process_pid_file(tmp_path, monkeypatch):
    """A PID slot belonging to a different process must never be unlinked."""
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    (convo_dir / "chat.txt").write_text(_THREE_TURNS, encoding="utf-8")

    other_pid = os.getpid() + 999_999
    pid_file = tmp_path / "mine_slot.pid"
    pid_file.write_text(f"{other_pid} 1700000000", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(pid_file))

    mine_convos(str(convo_dir), str(tmp_path / "palace"), wing="test", dry_run=True)

    assert pid_file.exists()
    assert pid_file.read_text(encoding="utf-8").split()[0] == str(other_pid)


def test_hook_mine_exit_watchdog_noop_without_pid_file_env(monkeypatch):
    """Manual `mempalace mine` (no MEMPALACE_MINE_PID_FILE) never starts a watchdog."""
    from mempalace.miner import _arm_hook_mine_exit_watchdog

    monkeypatch.delenv("MEMPALACE_MINE_PID_FILE", raising=False)
    assert _arm_hook_mine_exit_watchdog() is None


def _run_hook_mine_shutdown_probe(tmp_path, *, watchdog_fault=None):
    """Give CLI startup its own budget; time termination from actual shutdown."""
    import subprocess
    import sys

    import mempalace.convo_miner as cm

    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    (convo_dir / "chat.txt").write_text(_THREE_TURNS, encoding="utf-8")
    palace_dir = tmp_path / "palace"
    pid_file = tmp_path / "mine_slot.pid"
    armed_file = tmp_path / "armed.json"
    shutdown_file = tmp_path / "shutdown.json"
    # An isolated interpreter must exercise the same source as this test.
    source_root = Path(cm.__file__).resolve().parents[1]
    script = (
        "import json, os, pathlib, sys, threading, time\n"
        f"sys.path.insert(0, {str(source_root)!r})\n"
        "from unittest.mock import patch\n"
        "import mempalace.convo_miner as cm\n"
        "import mempalace.miner as miner\n"
        "import mempalace._mine_exit_watchdog as watchdog\n"
        "from mempalace.cli import main\n"
        f"source_root = pathlib.Path({str(source_root)!r})\n"
        "for module in (cm, miner, watchdog):\n"
        "    assert pathlib.Path(module.__file__).resolve().parent == source_root / 'mempalace'\n"
        "pathlib.Path(os.environ['MEMPALACE_MINE_PID_FILE']).write_text(f'{os.getpid()} 1')\n"
        "orig = cm.mine_convos\n"
        "def hung_mine_convos(*a, **kw):\n"
        "    res = orig(*a, **kw)\n"
        "    global hanging_thread\n"
        "    hanging_thread = threading.Thread(target=time.sleep, args=(30,), daemon=False)\n"
        "    hanging_thread.start()\n"
        "    return res\n"
        "real_arm = miner._arm_hook_mine_exit_watchdog\n"
        "def observed_arm(*a, **kw):\n"
        f"    handle = None if {watchdog_fault!r} == 'missing' else real_arm(*a, **kw)\n"
        f"    if {watchdog_fault!r} == 'cancelled' and handle is not None:\n"
        "        handle.cancel()\n"
        f"    pathlib.Path({str(armed_file)!r}).write_text(json.dumps({{'armed': handle is not None, 'source': str(source_root)}}))\n"
        "    return handle\n"
        "real_shutdown = threading._shutdown\n"
        "def observed_shutdown():\n"
        "    assert hanging_thread.is_alive() and not hanging_thread.daemon\n"
        f"    pathlib.Path({str(shutdown_file)!r}).write_text(json.dumps(time.monotonic()))\n"
        "    return real_shutdown()\n"
        "threading._shutdown = observed_shutdown\n"
        f"sys.argv = ['mempalace', '--palace', {str(palace_dir)!r}, 'mine', {str(convo_dir)!r}, '--mode', 'convos', '--dry-run', '--direct']\n"
        "with patch.object(cm, 'mine_convos', side_effect=hung_mine_convos), patch.object(miner, '_arm_hook_mine_exit_watchdog', side_effect=observed_arm):\n"
        "    main()\n"
    )
    env = os.environ.copy()
    env["MEMPALACE_MINE_PID_FILE"] = str(pid_file)
    env["MEMPALACE_HOOK_MINE_EXIT_GRACE_SECONDS"] = "0.1"
    # This subprocess does not inherit pytest's in-process path isolation.
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    env["HOME"] = str(isolated_home)
    env["USERPROFILE"] = str(isolated_home)
    env["MEMPALACE_CONFIG_DIR"] = str(isolated_home / "config")

    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        startup_deadline = time.monotonic() + 30
        while True:
            try:
                shutdown_at = json.loads(shutdown_file.read_text())
                break
            except (FileNotFoundError, json.JSONDecodeError):
                if proc.poll() is not None:
                    stdout, stderr = proc.communicate(timeout=5)
                    pytest.fail(
                        f"CLI exited before shutdown boundary: {proc.returncode}; "
                        f"stdout={stdout!r}; stderr={stderr!r}"
                    )
                assert time.monotonic() < startup_deadline, (
                    "CLI did not reach shutdown boundary within startup budget"
                )
                time.sleep(0.01)
        armed = json.loads(armed_file.read_text())
        assert armed["source"] == str(source_root)
        assert armed["armed"], "CLI did not arm the watchdog"
        # Keep the original five-second shutdown limit, excluding imports/mine.
        shutdown_deadline = shutdown_at + 5
        remaining = shutdown_deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail("watchdog completion was not observed within shutdown budget")
        try:
            stdout, stderr = proc.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            pytest.fail("watchdog did not terminate the hung process within shutdown budget")
        if time.monotonic() > shutdown_deadline:
            pytest.fail("watchdog completion was not observed within shutdown budget")
        assert proc.returncode == (0 if os.name == "nt" else -9), f"stderr={stderr!r}"
        assert not pid_file.exists(), "PID slot must be removed before/on forced exit"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)


def test_hook_mine_exit_watchdog_terminates_hung_non_daemon_thread(tmp_path):
    """The real CLI watchdog bounds a non-daemon hang after shutdown begins."""
    _run_hook_mine_shutdown_probe(tmp_path)


@pytest.mark.parametrize(
    ("watchdog_fault", "message"),
    [
        ("missing", "CLI did not arm the watchdog"),
        ("cancelled", "watchdog did not terminate the hung process within shutdown budget"),
    ],
)
def test_hook_mine_shutdown_probe_rejects_broken_watchdog(tmp_path, watchdog_fault, message):
    """A missing or cancelled helper must not pass the termination discriminator."""
    expected = pytest.fail.Exception if watchdog_fault == "cancelled" else AssertionError
    with pytest.raises(expected, match=message):
        _run_hook_mine_shutdown_probe(tmp_path, watchdog_fault=watchdog_fault)


@pytest.mark.parametrize("observation_delay", ["before_wait", "after_wait"])
def test_hook_mine_shutdown_probe_rejects_late_observation(
    tmp_path, monkeypatch, observation_delay
):
    """Neither an expired wait nor late completion observation can pass."""
    import subprocess
    from types import SimpleNamespace

    real_popen = subprocess.Popen

    def launch(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        if observation_delay == "before_wait":
            # Let the actual cancelled-helper child finish its real30s hang.
            # Model only the Windows expected-zero branch, never Windows APIs.
            try:
                proc.wait(timeout=60)
            except BaseException:
                proc.kill()
                proc.communicate(timeout=5)
                raise
        else:
            real_communicate = proc.communicate
            delayed = False

            def observe_late(*a, **kw):
                nonlocal delayed
                result = real_communicate(*a, **kw)
                if not delayed:
                    delayed = True
                    time.sleep(5.1)
                return result

            proc.communicate = observe_late
        return proc

    monkeypatch.setattr(subprocess, "Popen", launch)
    fault = None
    if observation_delay == "before_wait":
        fault = "cancelled"
        monkeypatch.setitem(
            _run_hook_mine_shutdown_probe.__globals__,
            "os",
            SimpleNamespace(name="nt", environ=os.environ),
        )
    with pytest.raises(
        pytest.fail.Exception,
        match="watchdog completion was not observed within shutdown budget",
    ):
        _run_hook_mine_shutdown_probe(tmp_path, watchdog_fault=fault)


def test_hook_mine_exit_watchdog_preserves_nonzero_exit_code_on_atexit_hang(tmp_path):
    """If cmd_mine fails AND an atexit handler hangs, watchdog exits with the failure code."""
    import subprocess
    import sys

    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    palace_dir = tmp_path / "palace"
    pid_file = tmp_path / "mine_slot.pid"

    script = (
        "import atexit, os, pathlib, sys, time\n"
        "from unittest.mock import patch\n"
        "import mempalace.convo_miner as cm\n"
        "from mempalace.palace import MineFileErrors\n"
        "from mempalace.cli import main\n"
        "pathlib.Path(os.environ['MEMPALACE_MINE_PID_FILE']).write_text(f'{os.getpid()} 1')\n"
        "def failing_mine_convos(*a, **kw):\n"
        "    atexit.register(time.sleep, 30)\n"
        "    raise MineFileErrors(['bad.jsonl'], 1)\n"
        f"sys.argv = ['mempalace', '--palace', {str(palace_dir)!r}, 'mine', {str(convo_dir)!r}, '--mode', 'convos', '--dry-run', '--direct']\n"
        "with patch.object(cm, 'mine_convos', side_effect=failing_mine_convos):\n"
        "    main()\n"
    )
    env = os.environ.copy()
    env["MEMPALACE_MINE_PID_FILE"] = str(pid_file)
    env["MEMPALACE_HOOK_MINE_EXIT_GRACE_SECONDS"] = "0.1"

    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == (1 if os.name == "nt" else -9), (
        f"Expected a failure status, got {proc.returncode}; stderr={proc.stderr!r}"
    )
    assert not pid_file.exists()


# ---------------------------------------------------------------------------
# Regression tests for #2300: per-chunk room classification & noise routing
# ---------------------------------------------------------------------------


def test_mine_convos_classifies_each_exchange_chunk_independently(tmp_path, capsys):
    """#2300: exchange mode must score each chunk rather than collapsing the
    entire transcript (including chunks past char 3000) into the first chunk's room,
    and terminal dumps must land in 'logs' without dropping verbatim content."""
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()

    # Make chunk 0 pad well past the old 3000-char file prefix so later chunks
    # would never even have been inspected by per-file content[:3000] scoring.
    tech_padding = "We refactored the python function and database server query. " * 55
    transcript = convo_dir / "multi_topic.txt"
    transcript.write_text(
        f"> Can we debug this python function and database server error?\n{tech_padding}\n\n"
        "> How should we structure the service architecture and module interface?\n"
        "Let's design a clean component layer and schema pattern for the service.\n\n"
        "> What is the sprint roadmap and milestone deadline for the backlog?\n"
        "Our priority plan sets the spec scope and requirements for next week.\n\n"
        "> Why did we switch storage engines in git?\n"
        "We decided and chose to migrate after weighing the trade-off and alternatives.\n\n"
        "> Can you share the README documentation and tutorial guide for the API?\n"
        "Yes, I updated the docs walkthrough and changelog docstring examples.\n\n"
        "> What did the terminal print during deploy?\n"
        "\x1b[32mDeploying Metadata...\x1b[0m\n"
        "\x1b[36mDeploy ID: 0Af8c00000\x1b[0m\n"
        "-rw-r--r--  1 dev staff  4096 Nov 11 10:00 app.py\n"
        "drwxr-xr-x  5 dev staff   160 Nov 11 10:00 tests\n",
        encoding="utf-8",
    )

    palace_path = str(tmp_path / "palace")

    # Dry-run reports per-chunk room breakdown without mutating disk.
    mine_convos(str(convo_dir), palace_path, wing="proj", dry_run=True)
    dry_out = capsys.readouterr().out
    assert "[DRY RUN] multi_topic.txt ->" in dry_out
    for expected_room in (
        "technical",
        "architecture",
        "planning",
        "decisions",
        "documentation",
        "logs",
    ):
        assert f"{expected_room}:" in dry_out

    # Real mine files every chunk verbatim under its own classified room.
    mine_convos(str(convo_dir), palace_path, wing="proj")
    capsys.readouterr()

    col = palace.get_collection(palace_path)
    stored = col.get(
        where={"source_file": str(transcript.resolve())},
        include=["documents", "metadatas"],
    )
    drawers = sorted(
        [
            (meta["chunk_index"], meta["room"], doc)
            for doc, meta in zip(stored["documents"], stored["metadatas"])
            if meta.get("room") != "_registry"
        ],
        key=lambda row: row[0],
    )
    rooms_in_order = [room for _, room, _ in drawers]
    assert rooms_in_order[0] == "technical"
    assert rooms_in_order[-5:] == [
        "architecture",
        "planning",
        "decisions",
        "documentation",
        "logs",
    ]
    # Verbatim terminal text is preserved inside the 'logs' drawer, never dropped.
    assert any(
        room == "logs" and "Deploying Metadata..." in doc and "drwxr-xr-x" in doc
        for _, room, doc in drawers
    )


# ── tool_output: switching the setting re-mines ────────────────────────


def _claude_code_session(path: Path) -> None:
    records = [
        {"type": "user", "message": {"role": "user", "content": "Which port does the API use?"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking the config for the API port."},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": "grep TOOL_CALL_MARKER config.yaml"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "TOOL_RESULT_MARKER"},
                ],
            },
        },
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": "The API listens on port 8080."},
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")


def _stored(palace_path):
    col = chromadb.PersistentClient(path=palace_path).get_collection("mempalace_drawers")
    rows = col.get(include=["documents", "metadatas"])
    return rows["documents"], rows["metadatas"]


def test_mine_convos_switching_tool_output_re_mines_instead_of_skipping(tmp_path, capsys):
    convos = tmp_path / "convos"
    convos.mkdir()
    _claude_code_session(convos / "session.jsonl")
    palace_path = str(tmp_path / "palace")

    mine_convos(str(convos), palace_path, wing="test")
    capsys.readouterr()
    docs, metas = _stored(palace_path)
    assert any("TOOL_RESULT_MARKER" in d for d in docs)
    # The default adds no metadata key, so existing drawers stay as they are.
    assert all("convo_tool_output" not in m for m in metas)

    # Unchanged file, new setting: re-mined, and the tool traffic is gone.
    mine_convos(str(convos), palace_path, wing="test", tool_output="omit")
    out = capsys.readouterr().out
    assert "Files skipped (already filed): 0" in out
    docs, metas = _stored(palace_path)
    assert not any("TOOL_CALL_MARKER" in d or "TOOL_RESULT_MARKER" in d for d in docs)
    assert any("port 8080" in d for d in docs)
    assert metas and all(m["convo_tool_output"] == "omit" for m in metas)

    # Same setting again: skipped as usual.
    mine_convos(str(convos), palace_path, wing="test", tool_output="omit")
    assert "Files skipped (already filed): 1" in capsys.readouterr().out

    # And back to the default.
    mine_convos(str(convos), palace_path, wing="test", tool_output="capped")
    assert "Files skipped (already filed): 0" in capsys.readouterr().out
    docs, metas = _stored(palace_path)
    assert any("TOOL_RESULT_MARKER" in d for d in docs)
    assert all("convo_tool_output" not in m for m in metas)


@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
def test_tool_output_stamp_covers_exchanges_whose_text_did_not_change(
    tmp_path, monkeypatch, capsys, backend
):
    """A switch restamps exchanges without tool traffic, whose text is the
    same under both settings, along with the registry row; an appended
    transcript keeps the stamp and is skipped once filed."""
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend)
    convos = tmp_path / "convos"
    convos.mkdir()
    session = convos / "session.jsonl"
    _claude_code_session(session)

    def append(question, answer):
        with session.open("a", encoding="utf-8") as f:
            for role, text in (("user", question), ("assistant", answer)):
                record = {"type": role, "message": {"role": role, "content": text}}
                f.write("\n" + json.dumps(record))

    append("Which database does it use?", "It uses PostgreSQL for all the stored records.")
    append("Who owns the deploy script?", "The platform team owns the deploy script today.")
    palace_path = str(tmp_path / "palace")

    def mine(setting):
        mine_convos(str(convos), palace_path, wing="test", tool_output=setting)
        out = capsys.readouterr().out
        rows = palace.get_collection(palace_path).get(include=["documents", "metadatas"])
        assert any(m["ingest_mode"] == "registry" for m in rows["metadatas"])
        stamps = {m.get("convo_tool_output") for m in rows["metadatas"]}
        return "Files skipped (already filed): 1" in out, stamps, "\n".join(rows["documents"])

    skipped, stamps, text = mine("capped")
    assert (skipped, stamps) == (False, {None})
    assert "TOOL_RESULT_MARKER" in text

    skipped, stamps, text = mine("omit")
    assert (skipped, stamps) == (False, {"omit"})
    assert "TOOL_RESULT_MARKER" not in text and "PostgreSQL" in text

    append("When is the next release?", "The next release is planned for early March.")
    skipped, stamps, text = mine("omit")
    assert (skipped, stamps) == (False, {"omit"})
    assert "early March" in text
    assert mine("omit")[0] is True

    skipped, stamps, text = mine("capped")
    assert (skipped, stamps) == (False, {None})
    assert "TOOL_RESULT_MARKER" in text and "early March" in text


def test_mine_convos_tool_output_switch_re_mines_a_registered_empty_file(tmp_path, capsys):
    """A file filed only as a registry sentinel is re-mined on a switch too."""
    convos = tmp_path / "convos"
    convos.mkdir()
    (convos / "empty.jsonl").write_text("   \n", encoding="utf-8")
    palace_path = str(tmp_path / "palace")

    mine_convos(str(convos), palace_path, wing="test", tool_output="omit")
    mine_convos(str(convos), palace_path, wing="test", tool_output="omit")
    assert "Files skipped (already filed): 1" in capsys.readouterr().out
    _, metas = _stored(palace_path)
    assert [m.get("convo_tool_output") for m in metas] == ["omit"]

    mine_convos(str(convos), palace_path, wing="test")
    assert "Files skipped (already filed): 0" in capsys.readouterr().out


def test_mine_convos_reads_tool_output_from_config_and_the_argument_wins(
    tmp_path, monkeypatch, capsys
):
    convos = tmp_path / "convos"
    convos.mkdir()
    _claude_code_session(convos / "session.jsonl")
    palace_path = str(tmp_path / "palace")
    monkeypatch.setenv("MEMPALACE_CONVO_TOOL_OUTPUT", "omit")

    mine_convos(str(convos), palace_path, wing="test")
    docs, _ = _stored(palace_path)
    assert not any("TOOL_RESULT_MARKER" in d for d in docs)

    mine_convos(str(convos), palace_path, wing="test", tool_output="capped")
    docs, _ = _stored(palace_path)
    assert any("TOOL_RESULT_MARKER" in d for d in docs)


def test_mine_convos_rejects_an_unknown_tool_output(tmp_path):
    with pytest.raises(ValueError, match="tool_output"):
        mine_convos(str(tmp_path), str(tmp_path / "palace"), dry_run=True, tool_output="all")


def test_file_already_mined_scopes_to_tool_output(tmp_path):
    convos = tmp_path / "convos"
    convos.mkdir()
    session = convos / "session.jsonl"
    _claude_code_session(session)
    palace_path = str(tmp_path / "palace")
    mine_convos(str(convos), palace_path, wing="test", tool_output="omit")
    col = palace.get_collection(palace_path)
    kwargs = dict(extract_mode="exchange", check_source_fingerprint=True, wing="test")

    assert file_already_mined(col, str(session), **kwargs)
    assert file_already_mined(col, str(session), tool_output="omit", **kwargs)
    assert not file_already_mined(col, str(session), tool_output="capped", **kwargs)
    assert str(session) in prefetch_mined_set(col, "exchange", tool_output="omit", wing="test")
    assert str(session) not in prefetch_mined_set(
        col, "exchange", tool_output="capped", wing="test"
    )


def test_hook_style_mine_reads_tool_output_from_the_config_file(tmp_path, monkeypatch):
    """The save hooks mine without CLI flags (a daemon job or a bare
    ``mempalace mine --mode convos``), so the config file has to carry the
    setting on its own."""
    from mempalace import service

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps({"convo": {"tool_output": "omit"}}), encoding="utf-8"
    )
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("MEMPALACE_CONVO_TOOL_OUTPUT", raising=False)
    convos = tmp_path / "convos"
    convos.mkdir()
    _claude_code_session(convos / "session.jsonl")
    palace_path = str(tmp_path / "palace")

    result = service.run_mine(
        {"palace_path": palace_path, "source": str(convos), "mode": "convos", "wing": "test"}
    )

    assert result["success"] is True
    docs, metas = _stored(palace_path)
    assert any("port 8080" in d for d in docs)
    assert not any("TOOL_RESULT_MARKER" in d for d in docs)
    assert all(m["convo_tool_output"] == "omit" for m in metas)


@pytest.mark.parametrize(("first", "second"), [("capped", "omit"), ("omit", "capped")])
def test_interrupted_tool_output_switch_is_re_mined_on_switching_back(
    tmp_path, capsys, first, second
):
    """A switch interrupted after the drawers are rewritten but before the
    registry row is leaves a row that still names the old setting. Switching
    back must not trust that row over the drawers it no longer describes."""
    convos = tmp_path / "convos"
    convos.mkdir()
    session = convos / "session.jsonl"
    _claude_code_session(session)
    palace_path = str(tmp_path / "palace")

    mine_convos(str(convos), palace_path, wing="test", tool_output=first)
    col = palace.get_collection(palace_path)
    before = col.get(where={"ingest_mode": "registry"}, include=["documents", "metadatas"])
    assert len(before["ids"]) == 1

    # The switch files every drawer, then is cut off before its registry row.
    mine_convos(str(convos), palace_path, wing="test", tool_output=second)
    col.delete(ids=before["ids"])
    col.upsert(ids=before["ids"], documents=before["documents"], metadatas=before["metadatas"])
    capsys.readouterr()

    kwargs = dict(extract_mode="exchange", check_source_fingerprint=True, wing="test")
    assert not file_already_mined(col, str(session), tool_output=first, **kwargs)
    assert str(session) not in prefetch_mined_set(
        col, "exchange", tool_output=first, wing="test", source_fingerprints=True
    )

    mine_convos(str(convos), palace_path, wing="test", tool_output=first)
    assert "Files skipped (already filed): 0" in capsys.readouterr().out
    docs, metas = _stored(palace_path)
    assert ("TOOL_RESULT_MARKER" in "\n".join(docs)) == (first == "capped")
    expected = None if first == "capped" else first
    assert {m.get("convo_tool_output") for m in metas} == {expected}
