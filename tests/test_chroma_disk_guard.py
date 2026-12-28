"""Write-time guard against runaway HNSW growth filling the disk.

Regression cover for #1091 (also #1046 / #1092): ``link_lists.bin`` grew to
hundreds of GB after a successful write and filled the palace volume, with
nothing in MemPalace checking free space or segment growth. The guard runs
before every Chroma add/upsert/update and refuses the write, leaving the
palace as it was.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from mempalace.backends import chroma_disk_guard as guard
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.chroma_disk_guard import (
    HnswDiskGuardError,
    allocated_size,
    check_palace_disk_guard,
)
from mempalace.config import MempalaceConfig

_SEGMENT = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _fresh_guard(monkeypatch):
    guard.reset_disk_guard_cache()
    monkeypatch.delenv("MEMPALACE_MIN_FREE_DISK_MB", raising=False)
    monkeypatch.delenv("MEMPALACE_HNSW_MAX_LINK_RATIO", raising=False)
    # Real files, but small: let a 4 KB link_lists.bin count as "large".
    monkeypatch.setattr(guard, "LINK_LISTS_MIN_BYTES", 1024)
    yield
    guard.reset_disk_guard_cache()


def _write_segment(palace: Path, *, data_size: int, link_size: int, name: str = _SEGMENT) -> Path:
    seg = palace / name
    seg.mkdir(parents=True, exist_ok=True)
    (seg / "data_level0.bin").write_bytes(os.urandom(data_size))
    (seg / "link_lists.bin").write_bytes(os.urandom(link_size))
    return seg


# ---------------------------------------------------------------------------
# check_palace_disk_guard
# ---------------------------------------------------------------------------


def test_healthy_palace_passes(tmp_path):
    _write_segment(tmp_path, data_size=8192, link_size=4096)
    check_palace_disk_guard(str(tmp_path))


def test_oversized_link_lists_is_refused_with_actionable_message(tmp_path):
    _write_segment(tmp_path, data_size=1024, link_size=64 * 1024)

    with pytest.raises(HnswDiskGuardError) as excinfo:
        check_palace_disk_guard(str(tmp_path))

    message = str(excinfo.value)
    assert _SEGMENT in message
    assert "link_lists.bin" in message
    assert "mempalace repair rebuild-index" in message
    assert "MEMPALACE_HNSW_MAX_LINK_RATIO" in message


def test_small_link_lists_never_trips_ratio(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "LINK_LISTS_MIN_BYTES", 1024 * 1024)
    _write_segment(tmp_path, data_size=100, link_size=64 * 1024)

    check_palace_disk_guard(str(tmp_path))


def test_quarantined_segment_is_ignored(tmp_path):
    _write_segment(
        tmp_path,
        data_size=1024,
        link_size=64 * 1024,
        name=f"{_SEGMENT}.drift-20260101-000000",
    )

    check_palace_disk_guard(str(tmp_path))


def test_ratio_limit_overridable_by_env(tmp_path, monkeypatch):
    _write_segment(tmp_path, data_size=1024, link_size=16 * 1024)  # 16x

    with pytest.raises(HnswDiskGuardError):
        check_palace_disk_guard(str(tmp_path))

    guard.reset_disk_guard_cache()
    monkeypatch.setenv("MEMPALACE_HNSW_MAX_LINK_RATIO", "20")
    check_palace_disk_guard(str(tmp_path))

    guard.reset_disk_guard_cache()
    monkeypatch.setenv("MEMPALACE_HNSW_MAX_LINK_RATIO", "0")
    _write_segment(tmp_path, data_size=1024, link_size=256 * 1024)
    check_palace_disk_guard(str(tmp_path))


def test_free_disk_floor_refuses_write(tmp_path, monkeypatch):
    # No real volume has an exabyte free.
    monkeypatch.setenv("MEMPALACE_MIN_FREE_DISK_MB", str(1024**4))

    with pytest.raises(HnswDiskGuardError) as excinfo:
        check_palace_disk_guard(str(tmp_path))

    assert "MEMPALACE_MIN_FREE_DISK_MB" in str(excinfo.value)
    assert "free on its volume" in str(excinfo.value)


def test_free_disk_floor_zero_disables(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMPALACE_MIN_FREE_DISK_MB", "0")
    check_palace_disk_guard(str(tmp_path))


def test_pass_is_remembered_briefly_but_failure_is_not(tmp_path):
    check_palace_disk_guard(str(tmp_path), now=100.0)
    _write_segment(tmp_path, data_size=1024, link_size=64 * 1024)

    # Within the interval the remembered pass skips the scan.
    check_palace_disk_guard(str(tmp_path), now=100.0 + guard.CHECK_INTERVAL_SECONDS / 2)

    # Past it the scan runs again and catches the growth...
    later = 100.0 + guard.CHECK_INTERVAL_SECONDS + 0.1
    with pytest.raises(HnswDiskGuardError):
        check_palace_disk_guard(str(tmp_path), now=later)
    # ...and a refusal is not remembered as a pass.
    with pytest.raises(HnswDiskGuardError):
        check_palace_disk_guard(str(tmp_path), now=later)


# ---------------------------------------------------------------------------
# allocated_size
# ---------------------------------------------------------------------------


def test_allocated_size_of_ordinary_file_covers_its_bytes(tmp_path):
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(5000))
    size = allocated_size(str(path))
    if sys.platform == "win32":
        # GetCompressedFileSizeW reports the logical size of an ordinary file.
        assert size == 5000
    else:
        assert size >= 5000


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sparse files only")
def test_allocated_size_reports_sparse_file_below_logical_size(tmp_path):
    path = tmp_path / "sparse.bin"
    with open(path, "wb") as f:
        f.seek(64 * 1024 * 1024)
        f.write(b"x")
    logical = os.path.getsize(path)
    if os.stat(path).st_blocks * 512 >= logical:
        pytest.skip("filesystem does not create sparse files")
    assert allocated_size(str(path)) < logical


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_file_thresholds_and_env_precedence(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(
        '{"min_free_disk_mb": 50, "hnsw_max_link_ratio": 25}', encoding="utf-8"
    )
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.min_free_disk_mb == 50
    assert cfg.hnsw_max_link_ratio == 25

    monkeypatch.setenv("MEMPALACE_HNSW_MAX_LINK_RATIO", "7")
    assert cfg.hnsw_max_link_ratio == 7

    monkeypatch.setenv("MEMPALACE_MIN_FREE_DISK_MB", "not-a-number")
    assert cfg.min_free_disk_mb == 50


def test_config_defaults(tmp_path):
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.min_free_disk_mb == guard.DEFAULT_MIN_FREE_DISK_MB
    assert cfg.hnsw_max_link_ratio == guard.DEFAULT_HNSW_MAX_LINK_RATIO == 10.0


# ---------------------------------------------------------------------------
# End to end through ChromaCollection
# ---------------------------------------------------------------------------


def test_refused_write_leaves_palace_readable_and_delete_still_works(palace_path):
    backend = ChromaBackend()
    try:
        col = backend.get_collection(palace_path, "mempalace_drawers", create=True)
        col.upsert(
            ids=["a", "b"],
            documents=["first drawer", "second drawer"],
            metadatas=[{"wing": "w", "room": "r"}, {"wing": "w", "room": "r"}],
        )
        assert col.count() == 2

        # A runaway segment appears next to the real ones.
        _write_segment(
            Path(palace_path),
            data_size=1024,
            link_size=64 * 1024,
            name="99999999-8888-7777-6666-555555555555",
        )
        guard.reset_disk_guard_cache()

        for write in (
            lambda: col.upsert(ids=["c"], documents=["third"], metadatas=[{"wing": "w"}]),
            lambda: col.add(ids=["d"], documents=["fourth"], metadatas=[{"wing": "w"}]),
            lambda: col.update(ids=["a"], documents=["changed"]),
        ):
            with pytest.raises(HnswDiskGuardError):
                write()

        # Nothing from the refused writes landed; existing rows still read.
        assert col.count() == 2
        got = col.get(ids=["a", "b", "c", "d"], include=["documents"])
        assert sorted(zip(got.ids, got.documents)) == [
            ("a", "first drawer"),
            ("b", "second drawer"),
        ]

        # Deletes free space and are never blocked.
        col.delete(ids=["b"])
        assert col.count() == 1
    finally:
        backend.close()
