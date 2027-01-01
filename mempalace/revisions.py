"""Append-only prior text for drawer updates.

The write-ahead log redacts content. This log lives in the palace directory,
the same privacy domain as the drawers, and keeps the verbatim document
``update_drawer`` is about to replace, and the project, format, conversation and diary text a
re-mine is about to replace or remove, as well as that of a drawer someone
moved to another wing or room (``write_file_drawers``). Nothing caps
the file. Deleting a drawer removes its revisions too, except the re-mine
history of its position, which goes when its source is deleted
(``purge_drawer_revisions``).
"""

from __future__ import annotations

import errno
import json
import logging
import os
from collections import deque
from pathlib import Path
from uuid import uuid4

from .fsio import atomic_write_bytes, make_private_dir
from .stored_text import dumps_internal
from .timeutil import utc_now_iso

_REVISION_FILENAME = "drawer_revisions.jsonl"


def revisions_path(palace_path: str) -> Path:
    return Path(palace_path) / _REVISION_FILENAME


def append_drawer_revision(
    palace_path: str,
    drawer_id: str,
    content: str,
    metadata: dict | None = None,
) -> str:
    """Append one prior drawer and return its revision id.

    Raises ``OSError`` when the palace directory cannot take the append.
    Callers that are about to overwrite a drawer must not continue after that.
    """
    return append_drawer_revisions(palace_path, [(drawer_id, content, metadata)])[0]


def append_drawer_revisions(palace_path: str, revisions) -> list[str]:
    """Append prior drawers ``(drawer_id, content, metadata)`` in one fsync.

    Every line goes out in one locked append and one ``fsync``, so a re-mine
    that is about to replace many drawers pays for one sync, not one per row.
    Returns the revision ids in order. Raises ``OSError`` when the palace
    directory cannot take the append; a failure can leave the earlier lines
    of the batch written, and callers must not overwrite anything after it.
    """
    if not palace_path:
        raise OSError("no palace path for drawer revision")
    revisions = list(revisions)
    if not revisions:
        return []
    path = revisions_path(palace_path)
    # A remote backend keeps no drawers on disk, so the directory may not exist
    # yet. It holds verbatim text either way, so it is private to its owner.
    make_private_dir(path.parent)
    revision_ids = []
    lines = []
    recorded_at = utc_now_iso()
    for drawer_id, content, metadata in revisions:
        revision_id = uuid4().hex
        revision_ids.append(revision_id)
        record = {
            "revision_id": revision_id,
            "drawer_id": drawer_id,
            "content": content,
            "metadata": metadata or {},
            "recorded_at": recorded_at,
        }
        lines.append(dumps_internal(record, default=str) + "\n")
    _append(path, "".join(lines))
    return revision_ids


def mark_superseded(palace_path: str, revision_ids: list[str]) -> bool:
    """Acknowledge the completed write, never infer success from a pre-write backup.

    The original is already durable. If this optional receipt fails after the
    write, never ask the caller to repeat the edit or claim the backup is gone.
    """
    if not revision_ids:
        return True
    try:
        _append(
            revisions_path(palace_path),
            json.dumps({"superseded": revision_ids}) + "\n",
            create=False,
        )
    except OSError as exc:
        logging.getLogger(__name__).warning("Could not confirm archive status: %s", exc)
        return False
    return True


def _append(path: Path, payload: str, *, create: bool = True) -> None:
    with _revisions_lock(path):
        if _ends_mid_line(path):
            payload = "\n" + payload  # a crash tore the last append; start a fresh line
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
        if create:
            flags |= os.O_CREAT
        fd = os.open(str(path), flags, 0o600)
        try:
            remaining = memoryview(payload.encode("utf-8"))
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise OSError(errno.EIO, "drawer revision write made no progress")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)


def _revisions_lock(path: Path):
    """The cross-process lock every append and purge of ``path`` holds.

    A purge rewrites the whole file, so an append landing between its read and
    its ``os.replace`` would be lost without it.
    """
    from .palace import mine_lock

    return mine_lock(os.path.abspath(str(path)))


def _ends_mid_line(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except OSError:
        return False


def load_drawer_revisions(palace_path: str, drawer_id: str | None = None) -> list[dict]:
    """Return stored revisions, oldest first. Optionally one drawer's only.

    A line torn by a crash mid-append is skipped, not fatal.
    """
    return [
        row
        for row in _journal(palace_path)
        if "superseded" not in row and (drawer_id is None or row.get("drawer_id") == drawer_id)
    ]


def _journal(palace_path: str):
    try:
        handle = revisions_path(palace_path).open(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def archived_drawers(
    palace_path: str,
    *,
    query="",
    drawer_id=None,
    source_file=None,
    revision_id=None,
    limit=20,
    offset=0,
):
    """Read only the local journal. Never put old text into live search.

    Receipts follow their snapshots, possibly interleaved with other writers.
    Track only the latest requested matches and never assume old rows with
    no receipt represent successful changes.
    """
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("archive limit must be 1-100 and offset must be nonnegative")
    matches = deque()
    pending = {}
    needle = query.casefold()
    for row in _journal(palace_path):
        if "superseded" in row:
            receipt_ids = row["superseded"]
            if isinstance(receipt_ids, list):
                for rid in receipt_ids:
                    if isinstance(rid, str) and rid in pending:
                        pending[rid]["status"] = "superseded"
            continue
        rid, did, text = row.get("revision_id"), row.get("drawer_id"), row.get("content")
        if not all(isinstance(v, str) for v in (rid, did, text)):
            continue
        if drawer_id is not None and did != drawer_id:
            continue
        if revision_id is not None and rid != revision_id:
            continue
        metadata = row.get("metadata")
        source = metadata.get("source_file") if isinstance(metadata, dict) else None
        if source_file is not None and source != source_file:
            continue
        if needle and needle not in text.casefold():
            continue
        result = dict(
            status="archived",
            revision_id=rid,
            drawer_id=did,
            source_file=source if isinstance(source, str) else None,
            recorded_at=row.get("recorded_at"),
            content=text,
        )
        if len(matches) == limit + offset:
            pending.pop(matches.popleft()["revision_id"], None)
        matches.append(result)
        pending[rid] = result
    return list(reversed(matches))[offset:]


REMINE_REASONS = frozenset({"remine_overwrite", "remine_prune"})


def is_remine_revision(row: dict) -> bool:
    """Whether a journaled revision is text a re-mine replaced or dropped."""
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    return meta.get("revision_reason") in REMINE_REASONS


def count_source_revisions(palace_path: str, source_file: str) -> int:
    """How many journaled revisions record ``source_file`` (what deleting it would purge)."""
    if not palace_path:
        return 0
    return sum(
        1
        for row in load_drawer_revisions(palace_path)
        if isinstance(row.get("metadata"), dict)
        and row["metadata"].get("source_file") == source_file
    )


def purge_drawer_revisions(
    palace_path: str,
    drawer_ids=(),
    source_file: str | None = None,
) -> int:
    """Remove the revisions of deleted drawers and return how many went.

    A revision matches when its ``drawer_id`` is in ``drawer_ids`` or its
    recorded ``source_file`` equals ``source_file``. A re-mine revision
    (:func:`is_remine_revision`) matches by ``source_file`` only: its id is a
    position the current drawer reuses, not that drawer. The file is rewritten
    through ``fsio.atomic_write_bytes``, so a crash leaves either the old
    or the new file. Lines a crash tore are unreadable, so they are dropped
    too. The file is removed once nothing is left.
    """
    if not palace_path:
        return 0
    path = revisions_path(palace_path)
    if not path.exists():
        return 0
    with _revisions_lock(path):
        return _purge_locked(path, set(drawer_ids), source_file)


def _purge_locked(path: Path, ids: set, source_file: str | None) -> int:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return 0
    kept: list[bytes] = []
    retained_ids: set[str] = set()
    removed = 0
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if "superseded" in row:
            receipt_ids = row["superseded"]
            if isinstance(receipt_ids, list):
                remaining = [
                    rid for rid in receipt_ids if isinstance(rid, str) and rid in retained_ids
                ]
                if remaining:
                    kept.append(json.dumps({"superseded": remaining}).encode())
            continue
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        # A re-mine revision holds text an earlier version of the source kept
        # at a positional id the current drawer reuses; deleting the current
        # drawer is not a decision about that text. Deleting the source is.
        by_id = row.get("drawer_id") in ids and not is_remine_revision(row)
        if by_id or (source_file is not None and meta.get("source_file") == source_file):
            removed += 1
        else:
            kept.append(line)
            if isinstance(row.get("revision_id"), str):
                retained_ids.add(row["revision_id"])
    if not removed:
        return 0
    if not kept:
        path.unlink()
        return removed
    atomic_write_bytes(path, b"\n".join(kept) + b"\n")
    return removed
