"""Best-effort Chroma count-drop warnings for the two CLI status commands.

Only the observation sidecar is written. Internal/MCP status APIs do not use
this module, and the independent observation lock never leases the palace.
"""

import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from ..fsio import atomic_write_json, open_source_file
from ..paths import DIRNAME

_CLOSETS = "mempalace_closets"
_MAX_STATE_BYTES = 64 * 1024


def _read_counts(palace_path, collection_names):
    from ..backends.chroma_sqlite import _read_db, _sqlite_ready_metadata_segment

    def read(conn):
        # All identities, recovery probes and counts share one SQLite snapshot.
        # A missing/ambiguous collection or pending recovery is unknown, not 0.
        conn.execute("BEGIN")
        counts = {}
        for name in collection_names:
            ready = _sqlite_ready_metadata_segment(conn, name)
            counts[name] = (
                None
                if ready is None
                else conn.execute(
                    "SELECT COUNT(*) FROM embeddings WHERE segment_id = ?", (ready[1],)
                ).fetchone()[0]
            )
        return counts

    return _read_db(palace_path, read)


@contextmanager
def _observation_lock(directory):
    from ..palace import (
        _lock_mine_lock_file,
        _mine_lock_file_is_current,
        _unlock_mine_lock_file,
    )

    # Do not follow pre-placed metadata links, including the parent directory.
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise OSError("not a metadata directory")
    lock_path = directory / "status_counts.lock"
    try:
        if not stat.S_ISREG(lock_path.lstat().st_mode):
            raise OSError("not a regular lock file")
    except FileNotFoundError:
        pass
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(lock_path, flags, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("not a regular lock file")
        acquired = _lock_mine_lock_file(handle, blocking=False)
        try:
            current = acquired and _mine_lock_file_is_current(handle, str(lock_path))
            yield current and stat.S_ISREG(lock_path.lstat().st_mode)
        finally:
            if acquired:
                _unlock_mine_lock_file(handle)
    # Keep the lock inode: unlinking would split concurrent observers' locks.


def _read_baseline(path):
    try:
        fd, info = open_source_file(path)
    except FileNotFoundError:
        # A dangling link is rejected by open_source_file, never initialized.
        if path.is_symlink():
            raise OSError("symlinked metadata") from None
        return {}
    with os.fdopen(fd, "rb") as handle:
        if info.st_size > _MAX_STATE_BYTES:
            raise ValueError("oversized metadata")
        raw = handle.read(_MAX_STATE_BYTES + 1)
    if len(raw) > _MAX_STATE_BYTES:
        raise ValueError("oversized metadata")
    state = json.loads(raw)
    if (
        not isinstance(state, dict)
        or set(state) != {"version", "collections"}
        or type(state["version"]) is not int
        or state["version"] != 1
        or not isinstance(state["collections"], dict)
    ):
        raise ValueError("unsupported metadata")
    counts = state["collections"]
    if any(
        not name
        or len(name) > 512
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or type(count) is not int
        or not 0 <= count <= (1 << 63) - 1
        for name, count in counts.items()
    ):
        raise ValueError("invalid metadata counts")
    return counts


def warn_on_count_drop(palace_path):
    """Observe under a nonblocking sidecar lock; failures leave CLI exits alone."""
    try:
        from ..config import get_configured_collection_name
        from ..palace import resolve_backend_name

        if resolve_backend_name(palace_path) != "chroma":
            return
        if not (Path(palace_path) / "chroma.sqlite3").is_file():
            return
        path = Path(palace_path) / DIRNAME / "status_counts.json"
        with _observation_lock(path.parent) as acquired:
            if not acquired:
                return
            previous = _read_baseline(path)
            # Read *after* acquiring the lock. A loser must not later publish
            # a snapshot older than another status command's saved baseline.
            counts = _read_counts(palace_path, (get_configured_collection_name(), _CLOSETS))
            if counts is None:
                return
            updated = dict(previous)
            warnings = []
            for name, current in counts.items():
                if current is None:
                    continue  # Unknown never overwrites a successful observation.
                before = previous.get(name)
                if before is not None and before > current:
                    drop = before - current
                    if current == 0 or (drop > 1000 and drop * 100 > before):
                        warnings.append(f"{name}: {before} -> {current}")
                updated[name] = current
            if updated != previous:
                # No in-place fallback: failed publication preserves the baseline.
                atomic_write_json(
                    path, {"version": 1, "collections": updated}, follow_symlinks=False
                )
            for change in warnings:
                print(
                    f"  Warning: count drop since the previous successful CLI observation: {change}. "
                    "This reports a count change and does not establish corruption or its cause; "
                    "no automatic remediation was performed.",
                    file=sys.stderr,
                )
    except Exception:  # noqa: BLE001 - optional metadata must never break status
        return
