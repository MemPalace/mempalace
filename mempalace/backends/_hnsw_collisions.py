"""Conservative recovery of one small allocation race in a native Chroma index."""

import ctypes
import os
import pickle
import shutil
import struct
import sys
from pathlib import Path
from typing import Callable

from ..fsio import make_new_temp_dir

# chroma-hnswlib v1, little-endian 64-bit: version, level-0 offset, capacity,
# count, stride, label offset, vector offset, level, entry, maxM, maxM0, M,
# level multiplier, construction ef.
_HEADER = struct.Struct("<I6QiI3QdQ")
_FILES = {"header.bin", "length.bin", "data_level0.bin", "link_lists.bin", "index_metadata.pickle"}


def prune_collisions(state: object) -> dict[int, list[str]] | None:
    """Remove both sides of tiny, contiguous label collisions from a private snapshot."""
    if not isinstance(state, dict) or state.get("dimensionality") is not None:
        return None
    if set(state) != {
        "dimensionality",
        "id_to_label",
        "label_to_id",
        "total_elements_added",
        "id_to_seq_id",
        "max_seq_id",
    }:
        return None
    forward, reverse = state.get("id_to_label"), state.get("label_to_id")
    total = state.get("total_elements_added")
    if not isinstance(forward, dict) or not isinstance(reverse, dict):
        return None
    excess = len(forward) - len(reverse)
    if not (0 < excess <= 8 and excess * 10_000 < len(forward)):
        return None
    if type(total) is not int or not len(reverse) <= total <= 0xFFFFFFFF:
        return None
    if state.get("id_to_seq_id") != {} or state.get("max_seq_id") is not None:
        return None
    for label, key in reverse.items():
        if type(label) is not int or not 0 < label <= total or not isinstance(key, str):
            return None
        if forward.get(key) != label:
            return None
    dropped = {}
    for key, label in forward.items():
        if not isinstance(key, str) or not key or type(label) is not int or label not in reverse:
            return None
        if reverse[label] != key:
            if label in dropped:
                return None
            dropped[label] = [reverse[label], key]
    if len(dropped) != excess or max(dropped) - min(dropped) + 1 != excess:
        return None
    for label, keys in dropped.items():
        del reverse[label]
        for key in keys:
            del forward[key]
    return dropped


def _mark_deleted(segment: Path, state: dict, dropped: dict) -> bool:
    """Check every live physical label and tombstone ambiguous vectors in the copy.

    A metadata-only fix leaves searchable orphan vectors. Chroma then fails
    the entire nearest-neighbor query with 'Error finding id'.
    """
    with (segment / "header.bin").open("rb") as header:
        raw = header.read(_HEADER.size + 1)
    if len(raw) != _HEADER.size:
        return False
    version, offset, capacity, count, stride, label_at, vector_at, _, entry, m, m0, degree, *_ = (
        _HEADER.unpack(raw)
    )
    data = segment / "data_level0.bin"
    slots = (segment / "length.bin").stat().st_size // 4
    if not (
        version == 1
        and offset == 0
        and entry < count <= capacity <= 50_000_000
        and 0 < degree == m
        and m0 == 2 * m
        and vector_at == 4 + 4 * m0
        and vector_at < label_at == stride - 8
        and stride % 4 == 0
        and data.stat().st_size == slots * stride
        and count <= slots <= capacity
        and (segment / "length.bin").stat().st_size == slots * 4
    ):
        return False

    # Upper-layer lists are length-prefixed per physical row, including
    # deleted rows. Reject a torn flush even when its size ratio looks sane.
    links = segment / "link_lists.bin"
    with links.open("rb") as upper:
        for _ in range(count):
            prefix = upper.read(4)
            if len(prefix) != 4:
                return False
            size = int.from_bytes(prefix, "little")
            if size % (4 + 4 * m):
                return False
            upper.seek(size, os.SEEK_CUR)
        if upper.tell() != links.stat().st_size:
            return False

    remaining = set(state["label_to_id"]).union(dropped)
    marks = []
    with data.open("r+b") as stream:
        for i in range(count):
            start = i * stride
            stream.seek(start)
            neighbors, flags = struct.unpack("<HH", stream.read(4))
            if neighbors > m0 or flags > 1:
                return False
            if flags:
                continue
            stream.seek(start + label_at)
            (label,) = struct.unpack("<Q", stream.read(8))
            if label not in remaining:
                return False
            remaining.remove(label)
            if label in dropped:
                marks.append(start + 2)
        if remaining:
            return False
        for pos in marks:
            stream.seek(pos)
            stream.write(b"\x01")
    return True


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_repair(
    segment: Path, state: dict, dropped: dict, unchanged: Callable[[], bool]
) -> Path | None:
    """Atomically exchange whole directories, retaining the original as a backup."""
    if sys.platform != "linux" or sys.byteorder != "little" or segment.is_symlink():
        return None
    exchange = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if exchange is None:
        return None
    files = list(segment.iterdir())
    if {f.name for f in files} != _FILES or any(f.is_symlink() or not f.is_file() for f in files):
        return None
    backup = Path(make_new_temp_dir(segment.parent, f".{segment.name}.collision-"))
    staged = backup.stat()
    try:
        for source in files:
            target = backup / source.name
            if source.name == "index_metadata.pickle":
                with target.open("wb") as stream:
                    pickle.dump(state, stream, protocol=3)
            else:
                shutil.copy2(source, target)
        if not _mark_deleted(backup, state, dropped):
            return None
        for name in _FILES:
            _sync(backup / name)
        _sync(backup)
        if not unchanged():
            raise OSError("HNSW segment changed during collision repair")
        # AT_FDCWD, RENAME_EXCHANGE. Never emulate this with two renames:
        # a crash between them would leave the live index missing.
        if exchange(-100, os.fsencode(segment), -100, os.fsencode(backup), 2):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        _sync(segment.parent)
        return backup
    finally:
        # Even an interrupt immediately after the syscall must never
        # remove the original segment now occupying the backup path.
        if backup.exists() and os.path.samestat(staged, backup.stat()):
            shutil.rmtree(backup)
