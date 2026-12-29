"""Side-effect-free write-ahead log for MemPalace write operations.

This lives in its own module so callers that only need WAL audit logging — the
CLI ``sync`` path and the daemon's ``service`` layer — can obtain ``_wal_log``
without importing :mod:`mempalace.mcp_server`. Importing ``mcp_server`` runs its
module-level stdio protection (``os.dup2(2, 1)`` and ``sys.stdout = sys.stderr``,
required so the MCP stdio JSON stream isn't corrupted by C-level library
banners). In a non-MCP process — e.g. the daemon worker or ``mempalace sync`` —
that redirect is an unwanted import side effect that misroutes operator output,
so the WAL machinery is kept here, free of any such side effects.

Recovery contract
-----------------
Every write is two lines. The *intent* is appended before the mutation and
carries ``params``, a fresh ``wal_id`` and the ``target`` store it goes to. The
*outcome* follows the mutation and carries the same ``wal_id``. Several
processes append to one file, so the id, and not the line order, pairs them.

Guaranteed:

* An intent is fsynced before the mutation starts, so it survives power loss.
  ``MEMPALACE_WAL_FSYNC=0`` trades that for speed: the intent then survives a
  crash of the process, but not of the machine.
* A line torn by a crash costs only itself; the next append starts a new line.
* An intent with no outcome is a write that may not have landed.
  ``mempalace wal replay`` compares each one with the palace.

Not guaranteed:

* Outcomes are not fsynced. A lost outcome leaves a finished write looking
  pending; replay finds it in place and settles it.
* Drawer and diary text is redacted here, so replay can say that such a write
  was lost but cannot redo it. Knowledge-graph writes are logged in full and
  can be redone.
* A WAL failure (full disk, read-only home) is logged and never fails the write.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Iterator, Optional

from ._env import env_bool
from .fsio import _fsync_file, fsync_directory
from .paths import config_dir
from .timeutil import utc_now_iso

logger = logging.getLogger(__name__)

_WAL_FILE = config_dir() / "wal" / "write_log.jsonl"
_WAL_INITIALIZED_DIR = None

# Keys whose values should be redacted in WAL entries to avoid logging sensitive content
_WAL_REDACT_KEYS = frozenset(
    {"content", "content_preview", "document", "entry", "entry_preview", "query", "text"}
)


def _ensure_wal() -> None:
    """Create (and re-harden) the WAL directory lazily, on the first write.

    This must NOT run at import time: a user who removed ``~/.mempalace`` has
    engaged the documented kill-switch (``hooks_cli._palace_root_exists()``),
    and recreating the directory just by importing this module would silently
    re-arm the autosave/mining hooks they disabled. Creating it on the first
    real write keeps the kill-switch contract intact.

    It is deliberately not gated on ``_palace_root_exists()``: by the time a
    write reaches here the palace is already being recreated by the ChromaDB/KG
    layer regardless, so gating would only drop audit records, not prevent
    recreation.

    Hardening is attempted once per directory and the path cached in
    ``_WAL_INITIALIZED_DIR`` regardless of outcome (keyed on the path, so a
    test repointing ``_WAL_FILE`` re-initialises), so a persistent failure on a
    restricted filesystem does not retry on every write. ``mkdir`` runs only
    when the initial ``chmod`` raises ``FileNotFoundError`` (EAFP). The parent
    ``~/.mempalace`` keeps its umask mode, like the other palace directories;
    the WAL file is created atomically with mode 0o600 by ``_wal_log``.
    """
    global _WAL_INITIALIZED_DIR
    wal_dir = _WAL_FILE.parent
    if _WAL_INITIALIZED_DIR == wal_dir:
        return
    try:
        wal_dir.chmod(0o700)
    except FileNotFoundError:
        try:
            wal_dir.mkdir(parents=True, exist_ok=True)
            wal_dir.chmod(0o700)
        except (OSError, NotImplementedError):
            pass
    except (OSError, NotImplementedError):
        pass
    # Cache regardless of outcome: one attempt per directory, so a persistent
    # chmod/mkdir failure (restricted FS) is not retried on every write.
    _WAL_INITIALIZED_DIR = wal_dir


def _append(entry: dict, durable: bool = False) -> None:
    """Append one entry as one line, fsynced when ``durable``.

    The line goes out in a single ``write`` so that appends from other
    processes cannot land inside it.
    """
    _ensure_wal()
    line = (json.dumps(entry, default=str) + "\n").encode("utf-8")
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(str(_WAL_FILE), flags, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size:
            # A crash can leave the last line unfinished. Without a newline
            # first, this entry would be glued to it and lost as well.
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                line = b"\n" + line
        view = memoryview(line)
        while view:
            view = view[os.write(fd, view) :]
        if durable:
            _fsync_file(fd)
    finally:
        os.close(fd)
    if durable and not size:
        fsync_directory(_WAL_FILE.parent)


def read_entries() -> Iterator[Optional[dict]]:
    """Yield each WAL entry in file order, and ``None`` for an unreadable line."""
    try:
        handle = open(_WAL_FILE, "rb")
    except FileNotFoundError:
        return
    with handle:
        for raw in handle:
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                entry = None
            yield entry if isinstance(entry, dict) else None


def _wal_log(
    operation: str, params: dict, result: dict = None, target: Optional[str] = None
) -> str:
    """Append a write operation to the write-ahead log.

    Preserves the existing contract: callers write *before* the backend
    mutation so the intent entry survives a crash in the mutation itself. The
    ``result`` argument is kept for back-compat but is not expected to be
    supplied at the call site — tools that want to record the write outcome
    should follow up with :func:`_wal_result`, which appends a second entry
    carrying the actual outcome for that operation (success/error and any ids
    it produced). A WAL for a successful write therefore reads as two lines:
    the pre-mutation intent (``result: null``) and the post-mutation outcome
    (``result: {...success...}``). Consumers that select by
    ``result is None`` naturally pick up the intent entry; consumers that
    select by ``result == {"success": True, ...}`` pick up the outcome.

    ``target`` is the store the write goes to: the palace directory, or the
    graph file for a knowledge-graph write. One WAL serves every palace, so
    replay needs it to avoid redoing a write in the wrong one.

    Returns the ``wal_id`` to hand to :func:`_wal_result`.
    """
    # Redact sensitive content from params before logging
    safe_params = {}
    for k, v in params.items():
        if k in _WAL_REDACT_KEYS:
            safe_params[k] = f"[REDACTED {len(v)} chars]" if isinstance(v, str) else "[REDACTED]"
        else:
            safe_params[k] = v
    wal_id = uuid.uuid4().hex
    entry = {
        "wal_id": wal_id,
        "timestamp": utc_now_iso(),
        "operation": operation,
        "params": safe_params,
        "result": result,
    }
    if target:
        entry["target"] = os.path.realpath(os.path.expanduser(target))
    try:
        # Dir setup shares the append's exception handler below: any WAL
        # failure is logged and non-fatal, never crashing the tool call.
        # An entry that already has its result records a finished write, so
        # recovery does not depend on it.
        _append(entry, durable=result is None and env_bool("MEMPALACE_WAL_FSYNC", True))
    except Exception as e:
        logger.error(f"WAL write failed: {e}")
    return wal_id


def _wal_result(operation: str, result: dict, wal_id: Optional[str] = None):
    """Append an outcome entry to the write-ahead log for a prior intent.

    Called by write tools after the backend mutation completes — either on
    success or on the failure paths they catch. The resulting WAL line for a
    single logical write is then two entries: the pre-mutation intent from
    :func:`_wal_log` (``result: null``) followed by this outcome (``result``
    populated). The WAL answers "did this land?" with the tool's actual
    return value, so a replay script can distinguish completed writes (skip
    them) from pending ones (redo them) using ``wal_id``, the id
    :func:`_wal_log` returned for the intent, as the key.

    The entry deliberately carries no ``params`` (the intent line owns those);
    this line is outcome-only: timestamp, operation, result. Same file, same
    append-only discipline, same redaction of sensitive keys, same non-fatal
    error contract.
    """
    entry = {
        "timestamp": utc_now_iso(),
        "operation": operation,
        "result": result,
    }
    if wal_id:
        entry["wal_id"] = wal_id
    try:
        _append(entry)
    except Exception as e:
        logger.error(f"WAL result write failed: {e}")
