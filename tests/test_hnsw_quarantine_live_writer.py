"""HNSW quarantine preserves segments held by a process or palace writer."""

import json
import mmap
import multiprocessing
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

import mempalace.palace as palace_ops
from mempalace.backends import chroma as chroma_backend
from mempalace.backends.chroma import (
    _CORRUPT_SUFFIX,
    _DRIFT_SUFFIX,
    _HNSW_LINK_TO_DATA_MAX_RATIO,
    ChromaBackend,
    HNSWReplayIncompleteError,
    _unreplayable_embedding_count,
    quarantine_invalid_hnsw_metadata,
    quarantine_stale_hnsw,
)
from mempalace.palace import MineAlreadyRunning, mine_palace_lock

DATA_BYTES = 100
BLOATED_LINK_BYTES = int(DATA_BYTES * (_HNSW_LINK_TO_DATA_MAX_RATIO + 1))
HELD_SEGMENT_NAME = "seg-held"
HOLDER_TIMEOUT_SECONDS = 10

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="holder detection reads /proc"
)


def _close_segment_descriptors(held_file: Path) -> None:
    # mmap duplicates its descriptor; leave only the mapping alive.
    segment_path = str(held_file)
    for descriptor in os.listdir("/proc/self/fd"):
        try:
            open_file = os.readlink(f"/proc/self/fd/{descriptor}")
        except OSError:
            continue

        if open_file == segment_path:
            os.close(int(descriptor))


def _open_or_map_segment_file(held_file: Path, mode: str):
    if mode == "open":
        return held_file.open("rb")

    with held_file.open("rb") as segment_file:
        mapping = mmap.mmap(segment_file.fileno(), 0, access=mmap.ACCESS_READ)

    _close_segment_descriptors(held_file)
    return mapping


def _hold_segment_file(held_file, mode, ready, release):
    with _open_or_map_segment_file(held_file, mode):
        ready.set()
        release.wait()


def _release_holder(holder, release):
    release.set()
    holder.join(timeout=HOLDER_TIMEOUT_SECONDS)

    if holder.is_alive():
        holder.terminate()
        holder.join(timeout=HOLDER_TIMEOUT_SECONDS)

    assert not holder.is_alive()


@contextmanager
def _holding_in_child(target, *arguments):
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    holder = context.Process(target=target, args=(*arguments, ready, release))
    holder.start()

    try:
        assert ready.wait(timeout=HOLDER_TIMEOUT_SECONDS), "The child did not acquire its holder."
        yield holder
    finally:
        _release_holder(holder, release)

    assert holder.exitcode == 0


def _assert_file_holding_mode(holder, held_file, mode):
    descriptor_directory = Path(f"/proc/{holder.pid}/fd")
    open_files = []
    for descriptor_path in descriptor_directory.iterdir():
        open_files.append(descriptor_path.readlink())

    if mode == "mmap":
        assert held_file not in open_files
    else:
        assert held_file in open_files


def _assert_segment_retained(held_segment, moved_dirs):
    assert moved_dirs == []
    assert held_segment.is_dir()


def _assert_segment_quarantined(held_segment, moved_dirs, quarantine_suffix):
    assert len(moved_dirs) == 1
    assert not held_segment.exists()

    quarantined_segment = Path(moved_dirs[0])
    assert quarantined_segment.is_dir()
    assert quarantined_segment.name.startswith(f"{held_segment.name}{quarantine_suffix}")


def _write_bloated_segment(palace: Path) -> Path:
    palace.mkdir()
    # The pre-open path requires proof that this exact segment can be replayed.
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.executescript(
            """
            CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT);
            CREATE TABLE segments (id TEXT PRIMARY KEY, scope TEXT, collection TEXT);
            CREATE TABLE embeddings (
                id INTEGER PRIMARY KEY, segment_id TEXT, embedding_id TEXT, seq_id INTEGER
            );
            CREATE TABLE embeddings_queue (
                seq_id INTEGER PRIMARY KEY, topic TEXT, id TEXT, operation INTEGER, vector BLOB
            );
            """
        )
        conn.execute(
            "INSERT INTO collections VALUES (?, ?)",
            ("collection-held", '{"_type":"CollectionConfigurationInternal"}'),
        )
        conn.executemany(
            "INSERT INTO segments VALUES (?, ?, ?)",
            [
                (HELD_SEGMENT_NAME, "VECTOR", "collection-held"),
                ("metadata-held", "METADATA", "collection-held"),
            ],
        )
        conn.execute("INSERT INTO embeddings VALUES (1, 'metadata-held', 'drawer-held', 1)")
        conn.execute(
            "INSERT INTO embeddings_queue VALUES (1, ?, 'drawer-held', 0, ?)",
            ("persistent://default/default/collection-held", b"\0" * 16),
        )
        conn.commit()

    held_segment = palace / HELD_SEGMENT_NAME
    held_segment.mkdir()
    (held_segment / "data_level0.bin").write_bytes(b"\0" * DATA_BYTES)
    (held_segment / "link_lists.bin").write_bytes(b"\0" * BLOATED_LINK_BYTES)
    (held_segment / "index_metadata.pickle").write_bytes(b"\x80" + b"x" * 16 + b"\x2e")

    return held_segment


def _write_invalid_segment(palace):
    held_segment = _write_bloated_segment(palace)
    (held_segment / "index_metadata.pickle").write_bytes(b"not a pickle")

    return held_segment


@pytest.mark.parametrize("mode", ("open", "mmap"))
def test_stale_scan_skips_held(tmp_path, mode):
    """Stale quarantine preserves held segments and retries after release."""
    palace = tmp_path / "palace"
    held_segment = _write_bloated_segment(palace)
    held_file = held_segment / "data_level0.bin"

    with _holding_in_child(_hold_segment_file, held_file, mode) as holder:
        _assert_file_holding_mode(holder, held_file, mode)
        moved_dirs = quarantine_stale_hnsw(palace)
        _assert_segment_retained(held_segment, moved_dirs)

    moved_dirs = quarantine_stale_hnsw(palace)
    _assert_segment_quarantined(held_segment, moved_dirs, _DRIFT_SUFFIX)


@pytest.mark.parametrize("mode", ("open", "mmap"))
def test_metadata_scan_skips_held(tmp_path, mode):
    """Metadata quarantine preserves held segments and retries after release."""
    palace = tmp_path / "palace"
    held_segment = _write_invalid_segment(palace)
    held_file = held_segment / "link_lists.bin"

    with _holding_in_child(_hold_segment_file, held_file, mode) as holder:
        _assert_file_holding_mode(holder, held_file, mode)
        moved_dirs = quarantine_invalid_hnsw_metadata(palace)
        _assert_segment_retained(held_segment, moved_dirs)

    moved_dirs = quarantine_invalid_hnsw_metadata(palace)
    _assert_segment_quarantined(held_segment, moved_dirs, _CORRUPT_SUFFIX)


def _hold_palace_lock(palace_path, ready, release):
    with mine_palace_lock(palace_path):
        ready.set()
        release.wait()


def _assert_quarantine_deferred(palace_path, held_segment):
    assert ChromaBackend._prepare_palace_for_open(palace_path) is None

    assert held_segment.is_dir()
    assert palace_path not in ChromaBackend._quarantined_paths


def _assert_quarantine_completed(palace_path, held_segment):
    assert ChromaBackend._prepare_palace_for_open(palace_path) is None

    assert not held_segment.exists()
    assert palace_path in ChromaBackend._quarantined_paths


def _palace_snapshot(palace):
    return {p.relative_to(palace): p.read_bytes() for p in palace.rglob("*") if p.is_file()}


def _observe_upgrades(monkeypatch):
    calls = []
    for name in ("_fix_missing_collection_type", "_fix_blob_seq_ids"):
        original = getattr(chroma_backend, name)

        def observed(*args, _name=name, _original=original):
            calls.append(_name)
            return _original(*args)

        monkeypatch.setattr(chroma_backend, name, observed)
    return calls


def test_pre_open_waits_for_lock(tmp_path, monkeypatch):
    """Pre-open quarantine retries after another process releases the lock."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())
    palace = tmp_path / "palace"
    palace_path = str(palace)
    held_segment = _write_bloated_segment(palace)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute("UPDATE collections SET config_json_str = '{}'")
        conn.commit()
    before = _palace_snapshot(palace)
    upgrades = _observe_upgrades(monkeypatch)

    assert _unreplayable_embedding_count(palace_path, HELD_SEGMENT_NAME) == 0
    with _holding_in_child(_hold_palace_lock, palace_path):
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock(palace_path):
                pytest.fail("a second writer acquired the held palace lock")
        _assert_quarantine_deferred(palace_path, held_segment)
        assert upgrades == []
        assert _palace_snapshot(palace) == before

    _assert_quarantine_completed(palace_path, held_segment)
    assert upgrades == ["_fix_missing_collection_type", "_fix_blob_seq_ids"]
    assert (palace / chroma_backend._COLLECTION_TYPE_MARKER).is_file()
    assert (palace / chroma_backend._BLOB_FIX_MARKER).is_file()
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        config = conn.execute("SELECT config_json_str FROM collections").fetchone()[0]
    assert json.loads(config)["_type"] == "CollectionConfigurationInternal"
    moved = list(palace.glob(f"{HELD_SEGMENT_NAME}.corrupt-*"))
    assert len(moved) == 1
    for relative, contents in before.items():
        if relative.parts[0] == HELD_SEGMENT_NAME:
            assert moved[0].joinpath(*relative.parts[1:]).read_bytes() == contents


def test_pre_open_defers_upgrades_when_lock_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())
    palace = tmp_path / "palace"
    held_segment = _write_bloated_segment(palace)
    before = _palace_snapshot(palace)
    upgrades = _observe_upgrades(monkeypatch)

    def unavailable(*args, **kwargs):
        raise OSError("synthetic lock unavailable")

    monkeypatch.setattr(palace_ops, "mine_palace_lock", unavailable)
    _assert_quarantine_deferred(str(palace), held_segment)
    assert upgrades == []
    assert _palace_snapshot(palace) == before


def test_pre_open_cached_admission_keeps_legacy_upgrades(tmp_path, monkeypatch):
    palace_path = str(tmp_path / "palace")
    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", {palace_path})
    calls = []

    def unexpected_quarantine(*args):
        pytest.fail("cached admission must not rerun cold quarantine")

    monkeypatch.setattr(chroma_backend, "_quarantine_hnsw_under_palace_lock", unexpected_quarantine)
    monkeypatch.setattr(
        chroma_backend, "_fix_missing_collection_type", lambda path: calls.append(("type", path))
    )
    monkeypatch.setattr(
        chroma_backend, "_fix_blob_seq_ids", lambda path: calls.append(("blob", path))
    )
    assert ChromaBackend._prepare_palace_for_open(palace_path) is None
    assert calls == [("type", palace_path), ("blob", palace_path)]
    assert palace_path in ChromaBackend._quarantined_paths


@pytest.mark.parametrize("missing_table", (False, True))
def test_pre_open_refuses_incomplete_replay_without_mutation(tmp_path, monkeypatch, missing_table):
    """Absent or purged replay evidence cannot authorize moving source bytes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())
    palace = tmp_path / "palace"
    palace_path = str(palace)
    held_segment = _write_bloated_segment(palace)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute(
            "DROP TABLE embeddings_queue" if missing_table else "DELETE FROM embeddings_queue"
        )
        conn.commit()
    expected = None if missing_table else 1
    assert _unreplayable_embedding_count(palace_path, HELD_SEGMENT_NAME) == expected
    before = {p.relative_to(palace): p.read_bytes() for p in palace.rglob("*") if p.is_file()}

    for _ in range(2):
        with pytest.raises(HNSWReplayIncompleteError, match="Cannot automatically quarantine"):
            ChromaBackend._prepare_palace_for_open(palace_path)
        assert held_segment.is_dir()
        assert palace_path not in ChromaBackend._quarantined_paths
        assert {
            p.relative_to(palace): p.read_bytes() for p in palace.rglob("*") if p.is_file()
        } == before
