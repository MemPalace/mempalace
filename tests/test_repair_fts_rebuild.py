"""``mempalace repair --mode fts-rebuild``: rebuild only the FTS5 index.

Residual of #1599 (see also #2240, #1606, #1586): a resolution comment listed
``repair --mode fts-rebuild`` as implemented, but the mode never landed. These
tests pin the explicit mode on top of the automatic heal it shares its write
with.
"""

import argparse
import hashlib
import sqlite3
from contextlib import closing, contextmanager
from unittest.mock import patch

import pytest

from mempalace import repair
from mempalace.cli import cmd_repair, main
from tests.test_repair import (
    _corrupt_fts5_index,
    _fts5_content_fingerprint,
    _fts5_match_count,
    _make_fts5_palace,
)


def _quiet(*_a, **_k):
    return None


def _file_digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _drawer_rows(sqlite_path) -> list[tuple]:
    """embeddings + embedding_metadata: the rows the mode must never write."""
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        return conn.execute(
            "SELECT e.id, e.embedding_id, m.key, m.string_value FROM embeddings e"
            " JOIN embedding_metadata m ON m.id = e.id ORDER BY e.id, m.key"
        ).fetchall()


def _fts5_integrity_errors(sqlite_path) -> list[str]:
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        return repair._fts5_integrity_check_errors(conn)


# ── library: rebuild_fts5_index ─────────────────────────────────────────


def test_rebuilds_a_malformed_index_and_reports_before_and_after(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    hnsw = tmp_path / "segment-uuid" / "data_level0.bin"
    hnsw.parent.mkdir()
    hnsw.write_bytes(b"hnsw bytes the mode must not touch")
    drawers_before = _drawer_rows(sqlite_path)
    content_before = _fts5_content_fingerprint(sqlite_path)
    assert _fts5_integrity_errors(sqlite_path), "fixture must start corrupt"

    messages = []
    result = repair.rebuild_fts5_index(palace, progress=messages.append)

    assert result["status"] == "rebuilt"
    assert result["before"]["fts5_errors"], "before-status must show the fault"
    assert result["after"] == {
        "quick_check": [],
        "has_fts5": True,
        "fts5_errors": [],
        "content_rows": 200,
    }
    assert _fts5_integrity_errors(sqlite_path) == []
    assert repair.sqlite_integrity_errors(palace) == []
    assert _fts5_match_count(sqlite_path, "gamma") == 200
    # Only the index was rebuilt: drawers, content and HNSW files are as they were.
    assert _drawer_rows(sqlite_path) == drawers_before
    assert _fts5_content_fingerprint(sqlite_path) == content_before
    assert hnsw.read_bytes() == b"hnsw bytes the mode must not touch"
    out = "\n".join(messages)
    assert "Before:" in out and "After:" in out
    assert sqlite3.sqlite_version in out


def test_rebuilds_when_only_fts5_integrity_check_sees_the_fault(tmp_path):
    """A SQLite whose quick_check is blind to FTS5 damage still gets a rebuild.

    That is the gap the automatic heal cannot close: it waits for quick_check
    to name the index. FTS5's own integrity-check is the gate here.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"

    with patch.object(repair, "_quick_check_errors", return_value=[]):
        result = repair.rebuild_fts5_index(palace, progress=_quiet)

    assert result["status"] == "rebuilt"
    assert result["before"]["quick_check"] == []
    assert result["before"]["fts5_errors"]
    assert _fts5_integrity_errors(sqlite_path) == []


def test_restores_content_rows_from_embedding_metadata_before_rebuilding(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("UPDATE embedding_fulltext_search_content SET c0 = 'scrambled' WHERE id <= 5")
        conn.commit()

    result = repair.rebuild_fts5_index(palace, progress=_quiet)

    assert result["status"] == "rebuilt"
    assert _fts5_match_count(sqlite_path, "scrambled") == 0
    assert _fts5_match_count(sqlite_path, "gamma") == 200


def test_refuses_when_the_base_database_is_corrupt(tmp_path, capsys):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    digest = _file_digest(sqlite_path)
    page_error = ["Page 4 of B-tree 12345: database disk image is malformed"]

    with (
        patch.object(repair, "_quick_check_errors", return_value=page_error),
        patch.object(repair, "_restore_and_rebuild_fts5_locked") as rebuild,
    ):
        result = repair.rebuild_fts5_index(palace)

    assert result["status"] == "refused"
    rebuild.assert_not_called()
    assert _file_digest(sqlite_path) == digest
    out = capsys.readouterr().out
    assert "Refusing to rebuild the FTS5 index" in out
    assert "ABORT: SQLite-layer corruption detected" in out


def test_holds_the_palace_writer_lease_while_it_runs(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    held = []
    events = []

    from mempalace import palace as palace_mod

    real_lock = palace_mod.mine_palace_lock

    @contextmanager
    def recording_lock(path):
        with real_lock(path):
            held.append(True)
            events.append("acquired")
            try:
                yield
            finally:
                held.pop()
                events.append("released")

    real_rebuild = repair._restore_and_rebuild_fts5_locked
    real_status = repair.fts5_index_status

    def rebuild_under_lease(path, **kw):
        assert held, "rebuild ran outside the palace writer lease"
        events.append("rebuild")
        return real_rebuild(path, **kw)

    def status_under_lease(path):
        assert held, "status probe ran outside the palace writer lease"
        events.append("status")
        return real_status(path)

    with (
        patch("mempalace.palace.mine_palace_lock", recording_lock),
        patch.object(repair, "_restore_and_rebuild_fts5_locked", rebuild_under_lease),
        patch.object(repair, "fts5_index_status", status_under_lease),
    ):
        result = repair.rebuild_fts5_index(palace, progress=_quiet)

    assert result["status"] == "rebuilt"
    assert events == ["acquired", "status", "rebuild", "status", "released"]


def test_stops_without_writing_when_another_writer_holds_the_palace(tmp_path):
    from mempalace.palace import MineAlreadyRunning

    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    digest = _file_digest(sqlite_path)

    def _raise(_path):
        raise MineAlreadyRunning("held by pid 999")

    with patch("mempalace.palace.mine_palace_lock", side_effect=_raise):
        result = repair.rebuild_fts5_index(palace, progress=_quiet)

    assert result == {"status": "writer-active", "reason": "writer-active"}
    assert _file_digest(sqlite_path) == digest


def test_dry_run_reports_status_and_writes_nothing(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    digest = _file_digest(sqlite_path)
    messages = []

    with patch("mempalace.palace.mine_palace_lock") as lock:
        result = repair.rebuild_fts5_index(palace, dry_run=True, progress=messages.append)

    assert result["status"] == "dry-run"
    assert result["before"]["fts5_errors"]
    lock.assert_not_called()
    assert _file_digest(sqlite_path) == digest
    assert _fts5_integrity_errors(sqlite_path), "dry run must leave the fault in place"
    assert "DRY RUN" in "\n".join(messages)


def test_rolls_back_and_fails_when_the_rebuild_raises(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    content_before = _fts5_content_fingerprint(sqlite_path)

    with patch.object(repair, "_FTS5_REBUILD_SQL", "SELECT no_such_function()"):
        result = repair.rebuild_fts5_index(palace, progress=_quiet)

    assert result["status"] == "failed"
    assert _fts5_content_fingerprint(sqlite_path) == content_before


def test_palace_without_an_fts5_table_has_nothing_to_rebuild(tmp_path):
    with closing(sqlite3.connect(str(tmp_path / "chroma.sqlite3"))) as conn:
        conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
        conn.commit()

    result = repair.rebuild_fts5_index(str(tmp_path), progress=_quiet)

    assert result["status"] == "no-fts5"


def test_missing_database_is_reported(tmp_path):
    assert repair.rebuild_fts5_index(str(tmp_path), progress=_quiet) == {"status": "missing"}


def test_shared_write_keeps_the_automatic_heal_working(tmp_path):
    """The heal now delegates its write; its contract must not move."""
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)

    assert repair.maybe_autoheal_fts5_index(palace, errors, progress=_quiet) == []
    assert _fts5_match_count(tmp_path / "chroma.sqlite3", "gamma") == 200


# ── CLI wiring ───────────────────────────────────────────────────────────


def test_parser_accepts_fts_rebuild_mode():
    with (
        patch("sys.argv", ["mempalace", "repair", "--mode", "fts-rebuild", "--dry-run"]),
        patch("mempalace.cli.cmd_repair") as mock_cmd,
    ):
        main()
    args = mock_cmd.call_args.args[0]
    assert args.mode == "fts-rebuild"
    assert args.dry_run is True


def _repair_args(palace, **kw):
    return argparse.Namespace(palace=str(palace), mode="fts-rebuild", dry_run=False, **kw)


def test_cmd_repair_fts_rebuild_heals_the_palace(tmp_path, capsys):
    palace = _make_fts5_palace(tmp_path, corrupt=True)

    cmd_repair(_repair_args(palace))

    assert _fts5_integrity_errors(tmp_path / "chroma.sqlite3") == []
    out = capsys.readouterr().out
    assert "FTS5 index rebuild" in out
    assert "quick_check and FTS5 integrity-check are clean" in out


def test_cmd_repair_fts_rebuild_never_reaches_the_embedding_model_gate(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    with patch("mempalace.cli._exit_on_misspelled_embedding_model") as gate:
        cmd_repair(_repair_args(palace))
    gate.assert_not_called()


@pytest.mark.parametrize(
    "status, code",
    [("refused", 1), ("failed", 1), ("declined", 1), ("missing", 1), ("writer-active", 2)],
)
def test_cmd_repair_fts_rebuild_exit_codes(tmp_path, status, code):
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    result = {"status": status}
    if status == "writer-active":
        result["reason"] = "writer-active"
    with patch("mempalace.repair.rebuild_fts5_index", return_value=result):
        with pytest.raises(SystemExit) as exc:
            cmd_repair(_repair_args(palace))
    assert exc.value.code == code


@pytest.mark.parametrize("status", ["rebuilt", "dry-run", "no-fts5"])
def test_cmd_repair_fts_rebuild_success_statuses_exit_zero(tmp_path, status):
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    with patch("mempalace.repair.rebuild_fts5_index", return_value={"status": status}):
        cmd_repair(_repair_args(palace))


def test_seeded_extra_rows_then_corruption_still_rebuilds(tmp_path):
    """Corruption applied after more writes, the shape a live mine leaves."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        for i in range(200, 260):
            document = f"alpha beta gamma row{i} delta epsilon"
            conn.execute(
                "INSERT INTO embeddings(id, segment_id, embedding_id, seq_id)"
                " VALUES(?, 'segment', ?, x'00')",
                (i + 1, f"drawer-{i}"),
            )
            conn.execute(
                "INSERT INTO embedding_metadata(id, key, string_value) VALUES(?, ?, ?)",
                (i + 1, "chroma:document", document),
            )
            conn.execute(
                "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES(?, ?)",
                (i + 1, document),
            )
        conn.commit()
    _corrupt_fts5_index(sqlite_path)

    result = repair.rebuild_fts5_index(palace, progress=_quiet)

    assert result["status"] == "rebuilt"
    assert _fts5_match_count(sqlite_path, "gamma") == 260
