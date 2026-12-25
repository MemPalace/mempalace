"""``mempalace.index_load`` and its use by ``repair`` and ``repair-status --deep``.

The palaces here are real and the check runs in a real child process; conftest
stubs it for every other module.
"""

import contextlib
import glob
import os
import random
import shutil
import sqlite3
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import chromadb
import pytest

from mempalace import cli, index_load, repair
from mempalace.backends.chroma import ChromaBackend
from mempalace.index_load import IndexLoad

DRAWERS = "mempalace_drawers"
ROWS = 1200  # more than hnsw:sync_threshold, so the index is flushed to disk


def _damage_links(palace, rows=None):
    """Point the neighbour links of ``rows`` (default: all) at elements that do not exist.

    ``header.bin`` and every count stay as they were.
    """
    (data,) = glob.glob(os.path.join(str(palace), "*", "data_level0.bin"))
    header = Path(data).with_name("header.bin").read_bytes()
    (element_size,) = struct.unpack_from("<Q", header, 28)
    content = bytearray(Path(data).read_bytes())
    links = b"".join(struct.pack("<I", 0x7FFFFF00 + k) for k in range(1, 33))
    for row in range(ROWS) if rows is None else rows:
        start = row * element_size + 4
        content[start : start + len(links)] = links
    Path(data).write_bytes(content)


def _lose_vectors(palace):
    """Remove the flushed id map: Chroma then answers from the pending writes alone."""
    (metadata,) = glob.glob(os.path.join(str(palace), "*", "index_metadata.pickle"))
    os.remove(metadata)


def _add_rows_without_vectors(palace):
    """Five more drawers whose vectors are in neither the index nor the write log."""
    with contextlib.closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn, conn:
        (segment,) = conn.execute("SELECT id FROM segments WHERE scope = 'METADATA'").fetchone()
        conn.executemany(
            "INSERT INTO embeddings (segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
            [(segment, f"lost{i}", i) for i in range(5)],
        )


@pytest.fixture(scope="module")
def built_palace(tmp_path_factory):
    path = tmp_path_factory.mktemp("index-load") / "palace"
    path.mkdir()
    client = chromadb.PersistentClient(path=str(path))
    collection = client.create_collection(
        DRAWERS,
        metadata={"hnsw:space": "cosine", "hnsw:sync_threshold": 1000},
        embedding_function=None,
    )
    rng = random.Random(7)
    collection.add(
        ids=[f"d{i}" for i in range(ROWS)],
        documents=[f"drawer {i}" for i in range(ROWS)],
        metadatas=[{"wing": "w", "room": "r"}] * ROWS,
        embeddings=[[rng.uniform(-1, 1) for _ in range(16)] for _ in range(ROWS)],
    )
    assert collection.count() == ROWS
    client.close()
    return path


@pytest.fixture
def palace(built_palace, tmp_path):
    return shutil.copytree(built_palace, tmp_path / "palace")


def _status_cli(palace, *, deep):
    cli.cmd_repair_status(SimpleNamespace(palace=str(palace), deep=deep))


# ── The check itself ──────────────────────────────────────────────────


def test_healthy_index_loads(palace):
    assert index_load.check_index_load(str(palace), DRAWERS) == IndexLoad("ok")


@pytest.mark.parametrize("rows", [None, range(0, ROWS, 120)], ids=["all-rows", "ten-rows"])
def test_damaged_graph_is_a_crash(palace, rows):
    _damage_links(palace, rows)

    load = index_load.check_index_load(str(palace), DRAWERS)

    assert load.status == "crashed", load
    assert "crashed while searching" in load.detail


def test_ordinary_error_is_not_a_crash(palace):
    (palace / "chroma.sqlite3").write_bytes(b"this is not a database" * 100)

    load = index_load.check_index_load(str(palace), DRAWERS)

    assert load.status == "error", load
    assert "not a database" in load.detail


def test_missing_collection_is_absent(palace):
    assert index_load.check_index_load(str(palace), "mempalace_closets").status == "absent"


def test_timeout_is_not_a_verdict(palace, monkeypatch):
    monkeypatch.setattr(
        index_load,
        "safe_module_argv",
        lambda *_: [sys.executable, "-c", "import time; time.sleep(60)"],
    )

    load = index_load.check_index_load(str(palace), DRAWERS, timeout=0.2)

    assert load.status == "unverified"
    assert "no answer within 0.2 s" in load.detail


@pytest.mark.parametrize(
    ("returncode", "stdout", "status", "detail"),
    [
        (3221225477, "", "crashed", "access violation, 0xC0000005"),
        (0xC0000017, "", "crashed", "native fault, 0xC0000017"),
        (-11, "", "crashed", "SIGSEGV"),
        (-9, "", "unverified", "stopped from outside"),
        # A crash counts even if the search had answered before it.
        (-11, '{"status": "ok", "detail": ""}', "crashed", "SIGSEGV"),
        (1, "", "unverified", "exit status 1): ImportError: no chromadb"),
        (0, "", "unverified", "without an answer"),
        (0, 'a library notice\n{"status": "ok", "detail": ""}\n', "ok", ""),
    ],
)
def test_exit_status_is_read_on_every_platform(returncode, stdout, status, detail):
    if returncode == -9 and sys.platform == "win32":
        pytest.skip("Windows has no SIGKILL and never reports a negative status")

    load = index_load._verdict(returncode, stdout, "Traceback:\nImportError: no chromadb\n")

    assert load.status == status
    assert detail in load.detail


# ── repair-status ─────────────────────────────────────────────────────


def test_status_opens_no_index_by_default(palace, monkeypatch, capsys):
    monkeypatch.setattr(
        index_load, "check_index_load", lambda *_, **__: pytest.fail("opened an index")
    )

    _status_cli(palace, deep=False)

    out = capsys.readouterr().out
    assert "status:         OK" in out
    assert "load check" not in out
    assert "mempalace repair-status --deep" in out


def test_deep_status_passes_a_healthy_palace_without_closets(palace, capsys):
    _status_cli(palace, deep=True)

    out = capsys.readouterr().out
    assert "status:         OK" in out
    assert "load check:     OK" in out
    assert "load check:     ABSENT" in out


def test_deep_status_does_not_say_ok_for_an_index_that_crashes(palace, capsys):
    _damage_links(palace)

    with pytest.raises(SystemExit) as exit_info:
        _status_cli(palace, deep=True)

    out = capsys.readouterr().out
    assert exit_info.value.code == 1
    assert "status:         OK" not in out
    assert "status:         UNUSABLE" in out
    assert "load check:     CRASHED" in out
    assert "repair --mode from-sqlite --archive-existing" in out


@pytest.mark.parametrize("lose", [_lose_vectors, _add_rows_without_vectors])
def test_deep_status_fails_an_index_that_answers_but_lost_vectors(palace, lose, capsys):
    lose(palace)

    with pytest.raises(SystemExit) as exit_info:
        _status_cli(palace, deep=True)

    out = capsys.readouterr().out
    assert exit_info.value.code == 1
    assert "load check:     OK" in out  # the search alone does not notice
    assert "status:         INCOMPLETE" in out
    assert "Vector search cannot return them" in out
    assert "repair --mode from-sqlite --archive-existing" in out


def test_deep_status_measures_the_index_after_the_search(palace, monkeypatch):
    """Opening a palace can quarantine a segment, so an earlier reading is stale."""

    def search(palace_path, _name):
        _lose_vectors(palace_path)
        return IndexLoad("ok")

    monkeypatch.setattr(index_load, "check_index_load", search)

    result = repair.status(str(palace), deep=True)

    assert result["drawers"]["searchable"]["unsearchable_count"] > 0
    assert result["drawers"]["passed"] is False


@pytest.mark.parametrize(("capacity", "passed"), [("ok", True), ("unknown", False)])
def test_deep_status_uses_the_counts_when_coverage_is_not_measured(
    palace, monkeypatch, capacity, passed
):
    unmeasured = dict.fromkeys(repair.searchable_coverage(str(palace), DRAWERS))
    counts = dict(repair.hnsw_capacity_status(str(palace), DRAWERS), status=capacity)
    monkeypatch.setattr(repair, "searchable_coverage", lambda *_: unmeasured)
    monkeypatch.setattr(repair, "hnsw_capacity_status", lambda *_: counts)
    monkeypatch.setattr(index_load, "check_index_load", lambda *_, **__: IndexLoad("ok"))

    assert repair.status(str(palace), deep=True)["drawers"]["passed"] is passed


def test_deep_status_does_not_blame_closets_that_do_not_exist(palace, monkeypatch, capsys):
    """A palace that cannot be opened fails the check of every collection."""
    monkeypatch.setattr(
        index_load, "check_index_load", lambda *_, **__: IndexLoad("error", "cannot open")
    )

    with pytest.raises(SystemExit):
        _status_cli(palace, deep=True)

    out = capsys.readouterr().out
    assert "Vector search on the drawers index does not work" in out
    assert out.count("UNUSABLE") == 1


def test_deep_status_without_a_verdict_does_not_advise_a_rebuild(palace, monkeypatch, capsys):
    monkeypatch.setattr(
        index_load, "check_index_load", lambda *_, **__: IndexLoad("unverified", "no answer")
    )

    with pytest.raises(SystemExit) as exit_info:
        _status_cli(palace, deep=True)

    out = capsys.readouterr().out
    assert exit_info.value.code == 1
    assert "load check:     UNVERIFIED - no answer" in out
    assert "UNUSABLE" not in out
    assert "from-sqlite" not in out


def test_deep_status_does_not_open_a_diverged_index(palace, monkeypatch):
    monkeypatch.setattr(
        index_load, "check_index_load", lambda *_, **__: pytest.fail("opened an index")
    )
    capacity = {
        "sqlite_count": 5000,
        "hnsw_count": 10,
        "divergence": 4990,
        "diverged": True,
        "status": "diverged",
        "message": "",
    }
    monkeypatch.setattr(repair, "hnsw_capacity_status", lambda *_: dict(capacity))

    result = repair.status(str(palace), deep=True)

    assert result["drawers"]["load"]["status"] == "skipped"


@pytest.mark.parametrize("deep", [False, True])
def test_deep_status_fails_when_there_is_no_palace(tmp_path, deep):
    if deep:
        with pytest.raises(SystemExit) as exit_info:
            _status_cli(tmp_path / "nowhere", deep=True)
        assert exit_info.value.code == 1
    else:
        _status_cli(tmp_path / "nowhere", deep=False)


# ── The end of a rebuild ──────────────────────────────────────────────


def test_from_sqlite_rebuild_checks_the_new_index(palace, tmp_path, capsys):
    counts = repair.rebuild_from_sqlite(str(palace), str(tmp_path / "rebuilt"))

    out = capsys.readouterr().out
    assert counts[DRAWERS] == ROWS
    assert f"{DRAWERS}: the rebuilt index loads and answers a search." in out
    assert "Rebuild complete" in out


def test_from_sqlite_rebuild_with_a_damaged_index_is_not_complete(
    palace, tmp_path, monkeypatch, capsys
):
    rebuilt = tmp_path / "rebuilt"

    class TearingBackend(ChromaBackend):
        def close(self):
            super().close()
            _damage_links(rebuilt)

    monkeypatch.setattr(repair, "ChromaBackend", TearingBackend)

    with pytest.raises(repair.RebuildCleanupError) as error:
        repair.rebuild_from_sqlite(str(palace), str(rebuilt))

    out = capsys.readouterr().out
    assert "the rebuilt index is not usable" in error.value.message
    assert "crashed" in error.value.message
    assert f"Source palace is unchanged at: {palace}" in error.value.message
    assert error.value.counts[DRAWERS] == ROWS
    assert "Rebuild complete" not in out


@pytest.mark.parametrize("load", ["real", "unverified"])
def test_from_sqlite_rebuild_that_lost_vectors_is_not_complete(
    palace, tmp_path, monkeypatch, capsys, load
):
    rebuilt = tmp_path / "rebuilt"

    class ForgettingBackend(ChromaBackend):
        def close(self):
            super().close()
            _lose_vectors(rebuilt)

    monkeypatch.setattr(repair, "ChromaBackend", ForgettingBackend)
    if load == "unverified":
        monkeypatch.setattr(
            index_load, "check_index_load", lambda *_, **__: IndexLoad("unverified", "no answer")
        )

    with pytest.raises(repair.RebuildCleanupError) as error:
        repair.rebuild_from_sqlite(str(palace), str(rebuilt))

    out = capsys.readouterr().out
    assert "vector search cannot return" in error.value.message
    assert f"of {ROWS:,} rows" in error.value.message
    assert "loads and answers a search" not in out
    assert "Rebuild complete" not in out


def _legacy_cli(palace):
    cli.cmd_repair(SimpleNamespace(palace=str(palace), yes=True, mode="legacy"))


def test_legacy_rebuilds_with_an_unusable_index_fail(palace, monkeypatch, capsys):
    monkeypatch.setattr(
        index_load, "check_index_load", lambda *_, **__: IndexLoad("crashed", "it crashed")
    )

    with pytest.raises(repair.RebuildCollectionError, match="it crashed"):
        repair.rebuild_index(str(palace))
    with pytest.raises(SystemExit) as exit_info:
        _legacy_cli(palace)

    out = capsys.readouterr().out
    assert exit_info.value.code == 1
    assert "Repair complete" not in out
    assert "Backup saved at" in out


def test_legacy_rebuild_without_a_verdict_completes_with_a_warning(palace, monkeypatch, capsys):
    monkeypatch.setattr(
        index_load, "check_index_load", lambda *_, **__: IndexLoad("unverified", "no answer")
    )

    _legacy_cli(palace)

    out = capsys.readouterr().out
    assert "could not verify that the rebuilt index loads: no answer" in out
    assert "keep the backup" in out
    assert "Repair complete" in out
