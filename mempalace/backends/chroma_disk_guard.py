"""Write-time guard against runaway HNSW growth filling the palace disk.

ChromaDB's HNSW writer has been seen to grow a segment's ``link_lists.bin``
to hundreds of gigabytes after an otherwise successful write, until the
volume is full. Nothing in Chroma stops that, so every MemPalace write
through :class:`~mempalace.backends.chroma.ChromaCollection` (add, upsert,
update; never delete, which only frees space) first runs
:func:`check_palace_disk_guard`. It raises :class:`HnswDiskGuardError`
before the write reaches Chroma when either:

* a segment's ``link_lists.bin`` is more than ``hnsw_max_link_ratio``
  times the size of its ``data_level0.bin`` (and larger than
  :data:`LINK_LISTS_MIN_BYTES`, so small segments never trip it), or
* free space on the palace volume is below ``min_free_disk_mb``.

The check runs before the write, so a refusal leaves the palace exactly as
it was: rows already written stay readable and nothing half-written is
added. It cannot stop a Chroma write that is already in progress, in this
process or another one; it stops MemPalace from feeding more batches into a
segment that is running away, and from writing at all once the disk is
nearly full.

Cost: one directory listing of the palace root, two ``stat`` calls per
segment directory and one free-space query. A passing result is remembered
per palace for :data:`CHECK_INTERVAL_SECONDS`, so a writer that files one
drawer per call (conversation mining, MCP ``add_drawer``) does not pay it
on every call. A failing result is never remembered.

Sizes: both files are measured by their logical size, the same yardstick the
open-time check uses. A runaway ``link_lists.bin`` is mostly holes: it can be
hundreds of gigabytes long while its bytes on disk are still under the floor,
so counting only those would keep feeding a segment already known to be
broken. The refusal also names the bytes on disk (see :func:`allocated_size`),
because that is what ``du`` shows.

Thresholds resolve env var > ``config.json`` > default, see
``MempalaceConfig.min_free_disk_mb`` and
``MempalaceConfig.hnsw_max_link_ratio``. ``0`` disables either check.
"""

from __future__ import annotations

import os
import shlex
import shutil
import sys
import threading
import time
from typing import Optional

from .base import BackendError
from .chroma import _HNSW_LINK_TO_DATA_MAX_RATIO, _is_quarantined_name, _is_segment_dir_name

# Defaults for the two thresholds. The ratio matches the open-time check, so
# a segment the guard refuses to write to is one the next open would not load
# either.
DEFAULT_HNSW_MAX_LINK_RATIO = _HNSW_LINK_TO_DATA_MAX_RATIO
DEFAULT_MIN_FREE_DISK_MB = 1024.0

# Healthy link_lists.bin files stay far below data_level0.bin; this floor
# keeps the ratio from tripping on tiny segments whose files are a few KB.
LINK_LISTS_MIN_BYTES = 64 * 1024 * 1024

CHECK_INTERVAL_SECONDS = 1.0

_MIB = 1024 * 1024

_last_pass: dict[str, float] = {}
_last_pass_lock = threading.Lock()


class HnswDiskGuardError(BackendError):
    """A write was refused because the palace disk or an HNSW segment looks unsafe."""


def reset_disk_guard_cache() -> None:
    """Forget remembered passing checks, so the next write checks again."""
    with _last_pass_lock:
        _last_pass.clear()


def _windows_allocated_size(path: str) -> Optional[int]:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        func = kernel32.GetCompressedFileSizeW
        func.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        func.restype = wintypes.DWORD
        high = wintypes.DWORD(0)
        low = func(path, ctypes.byref(high))
        if low == 0xFFFFFFFF and ctypes.get_last_error() != 0:
            return None
        return (high.value << 32) + low
    except Exception:
        return None


def allocated_size(path: str) -> int:
    """Bytes ``path`` occupies on disk; the logical size where that is unknown.

    On Windows ``os.stat`` exposes no block count, so this asks
    ``GetCompressedFileSizeW``, which reports the allocated size of sparse and
    compressed files and the logical size of ordinary ones.

    Raises ``OSError`` when the file cannot be statted.
    """
    st = os.stat(path)
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return int(blocks) * 512
    if sys.platform == "win32":
        size = _windows_allocated_size(path)
        if size is not None:
            return size
    return int(st.st_size)


def _thresholds() -> tuple[float, float]:
    from ..config import MempalaceConfig

    cfg = MempalaceConfig()
    return cfg.min_free_disk_mb, cfg.hnsw_max_link_ratio


def _format_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


def _quote_path(path: str) -> str:
    """Quote ``path`` for a printed command; cmd.exe only knows double quotes."""
    return f'"{path}"' if sys.platform == "win32" else shlex.quote(path)


def _check_free_disk(palace_path: str, min_free_mb: float) -> None:
    if min_free_mb <= 0:
        return
    try:
        free = shutil.disk_usage(palace_path).free
    except OSError:
        return
    floor = min_free_mb * _MIB
    if free < floor:
        raise HnswDiskGuardError(
            f"Refusing to write to the palace at {palace_path}: only "
            f"{_format_bytes(free)} free on its volume, below the "
            f"{_format_bytes(floor)} floor. Nothing from this write was stored "
            "and the palace is unchanged and still readable. Free disk space, "
            "and check the palace's segment directories for an oversized "
            "link_lists.bin. To change the floor set MEMPALACE_MIN_FREE_DISK_MB "
            "or min_free_disk_mb in config.json (0 turns the check off)."
        )


def _check_segments(palace_path: str, max_ratio: float) -> None:
    if max_ratio <= 0:
        return
    try:
        entries = os.listdir(palace_path)
    except OSError:
        return
    for name in entries:
        if not _is_segment_dir_name(name) or _is_quarantined_name(name):
            continue
        seg_dir = os.path.join(palace_path, name)
        link_path = os.path.join(seg_dir, "link_lists.bin")
        data_path = os.path.join(seg_dir, "data_level0.bin")
        try:
            link_bytes = os.path.getsize(link_path)
        except OSError:
            continue
        if link_bytes <= LINK_LISTS_MIN_BYTES:
            continue
        try:
            data_bytes = os.path.getsize(data_path)
        except OSError:
            data_bytes = 0
        ratio = link_bytes / data_bytes if data_bytes > 0 else float("inf")
        if ratio <= max_ratio:
            continue
        try:
            on_disk = _format_bytes(allocated_size(link_path))
        except OSError:
            on_disk = "unknown size"
        ratio_text = "no data_level0.bin" if data_bytes <= 0 else f"{ratio:.1f}x data_level0.bin"
        raise HnswDiskGuardError(
            f"Refusing to write to the palace at {palace_path}: HNSW segment "
            f"{name} has a link_lists.bin of {_format_bytes(link_bytes)} "
            f"({ratio_text}, limit {max_ratio:g}x; {on_disk} on disk). That is "
            "the runaway index growth that can fill the disk. Nothing from this write was stored "
            "and the rows already in chroma.sqlite3 are intact. Stop every "
            "MemPalace process using this palace (MCP server, hub, mine), then "
            f"run `mempalace --palace {_quote_path(palace_path)} repair --mode "
            "from-sqlite --archive-existing` to rebuild the palace from "
            "chroma.sqlite3; the current one is kept as an archive beside it. "
            "To change the limit set "
            "MEMPALACE_HNSW_MAX_LINK_RATIO or hnsw_max_link_ratio in "
            "config.json (0 turns the check off)."
        )


def check_palace_disk_guard(palace_path: str, *, now: Optional[float] = None) -> None:
    """Raise :class:`HnswDiskGuardError` when writing to ``palace_path`` is unsafe.

    A pass is remembered per palace for :data:`CHECK_INTERVAL_SECONDS`.
    """
    key = os.path.abspath(palace_path)
    clock = time.monotonic() if now is None else now
    with _last_pass_lock:
        last = _last_pass.get(key)
    if last is not None and 0 <= clock - last < CHECK_INTERVAL_SECONDS:
        return

    min_free_mb, max_ratio = _thresholds()
    _check_free_disk(key, min_free_mb)
    _check_segments(key, max_ratio)

    with _last_pass_lock:
        _last_pass[key] = clock
