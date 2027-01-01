#!/usr/bin/env python3
"""
backfill.py — Mine existing Hermes session history into MemPalace.

Current Hermes keeps every conversation in ``$HERMES_HOME/state.db``. Export
it first and pass the file in:

    hermes sessions export ~/hermes-sessions.jsonl
    python -m mempalace.integrations.hermes.backfill --export ~/hermes-sessions.jsonl

``mempalace hermes install`` runs that export for you. Older Hermes versions
wrote one file per session under ``$HERMES_HOME/sessions/``; those are read
too (``--sessions-dir``).

Each session is filed the way the live provider files it: the same palace,
collection and wing routing (``resolve_palace_target``), the same turn
segmentation, and the same ``hermes-session:<id>`` source. Before filing, the
session's stored drawers are scanned and only the exchanges none of them
covers are written, so a re-run, an export that grew, or a session the live
provider already filed adds only what is missing.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger("mempalace.backfill")

# Waits for a palace lock held by a running mine before an exchange counts as
# failed: about 30 seconds, like the live provider.
LOCK_RETRY_DELAYS = (1, 2, 4, 8, 16)

# Files in the sessions directory that are not conversations: the routing
# mirror and API request dumps.
_NOT_SESSIONS = ("sessions.json",)
_NOT_SESSION_PREFIXES = ("request_dump_",)


class Session:
    """One conversation to backfill: where it files and its raw messages."""

    def __init__(
        self,
        source_file: str,
        messages: List[Dict[str, Any]],
        *,
        session_id: str = "",
        authored_at: Optional[str] = None,
        origin: str = "",
    ) -> None:
        self.source_file = source_file
        self.messages = messages
        self.session_id = session_id
        self.authored_at = authored_at
        self.origin = origin or source_file


class BackfillResult:
    """What a backfill did. ``failed`` exchanges were not written."""

    def __init__(self) -> None:
        self.sessions = 0
        self.filed = 0
        self.already_filed = 0
        self.failed = 0
        self.empty_sessions = 0

    def __repr__(self) -> str:
        return (
            f"BackfillResult(sessions={self.sessions}, filed={self.filed}, "
            f"already_filed={self.already_filed}, failed={self.failed}, "
            f"empty_sessions={self.empty_sessions})"
        )


# ---------------------------------------------------------------------------
# Reading sessions
# ---------------------------------------------------------------------------


def _live_rows(messages: Any) -> List[Dict[str, Any]]:
    """Message dicts, without the rows Hermes itself treats as undone.

    ``hermes sessions export`` writes every stored row with ``active`` and
    ``compacted`` flags: ``1/0`` is live context, ``0/1`` was archived by
    compaction and is still real history, and ``0/0`` was removed by a rewind,
    undo or edit (Hermes' own ``drop_undone_rows``). Rows without the flags
    (older session files) are all kept. Compaction summary rows are dealt
    with by ``_segment_turns``.
    """
    rows = []
    for msg in messages if isinstance(messages, list) else []:
        if not isinstance(msg, dict):
            continue
        if ("active" in msg or "compacted" in msg) and not (
            msg.get("active") or msg.get("compacted")
        ):
            continue
        rows.append(msg)
    return rows


def _iso(value: Any) -> Optional[str]:
    """An ISO timestamp from an epoch number or an ISO string, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        return value
    return None


def _session_source(session_id: str) -> str:
    # The live provider's source for the same session, so the dedup scan
    # sees drawers either side filed.
    return f"hermes-session:{session_id}"


def read_export(path: Path) -> Iterator[Session]:
    """Sessions from a ``hermes sessions export`` JSONL file, one per line."""
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            session_id = str(obj.get("id") or "")
            messages = _live_rows(obj.get("messages", obj.get("turns", [])))
            yield Session(
                _session_source(session_id) if session_id else str(path),
                messages,
                session_id=session_id,
                authored_at=_iso(obj.get("started_at")),
                origin=f"{path.name}:{session_id or '?'}",
            )


def _session_id_from_name(path: Path) -> str:
    stem = path.stem
    return stem[len("session_") :] if stem.startswith("session_") else stem


def _file_mtime_iso(path: Path) -> Optional[str]:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        return None


def _read_messages_file(path: Path) -> List[Dict[str, Any]]:
    """Messages from a ``.json`` or ``.jsonl`` session file."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".jsonl":
        messages: List[Dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if "messages" in obj or "turns" in obj:
                messages.extend(_live_rows(obj.get("messages", obj.get("turns", []))))
            else:
                messages.extend(_live_rows([obj]))
        return messages
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = data.get("messages", data.get("turns", []))
    return _live_rows(data)


_MD_ROLES = {
    "user": "user",
    "**user**": "user",
    "assistant": "assistant",
    "**assistant**": "assistant",
}


def _markdown_messages(text: str) -> List[Dict[str, Any]]:
    """Messages from ``User:`` / ``Assistant:`` blocks.

    Every block becomes a message in order, and the live segmentation turns
    them into exchanges, so two user blocks in a row, a last user block
    without a reply, and an assistant block before the first user block are
    all kept. Lines before the first heading (a title, say) belong to no
    speaker and are left out.
    """
    messages: List[Dict[str, Any]] = []
    role: Optional[str] = None
    lines: List[str] = []

    def flush() -> None:
        if role is not None:
            content = "\n".join(lines).strip()
            if content:
                messages.append({"role": role, "content": content})

    for line in text.splitlines():
        head, sep, rest = line.partition(":")
        key = head.strip().lower()
        heading = _MD_ROLES.get(key) if sep else None
        if heading is None:
            for marker, mapped in (("**user**", "user"), ("**assistant**", "assistant")):
                if line.lower().startswith(marker):
                    heading, rest = mapped, line[len(marker) :].lstrip(" :")
                    break
        if heading is not None:
            flush()
            role, lines = heading, []
            if rest.strip():
                lines.append(rest.strip())
        else:
            lines.append(line)
    flush()
    return messages


def find_session_files(sessions_dir: Path) -> List[Path]:
    """Conversation files under ``sessions_dir``: ``.json``, ``.jsonl``, ``.md``."""
    files: List[Path] = []
    for pattern in ("*.json", "*.jsonl", "*.md"):
        for path in sessions_dir.rglob(pattern):
            if path.name in _NOT_SESSIONS or path.name.startswith(_NOT_SESSION_PREFIXES):
                continue
            files.append(path)
    return sorted(files)


def read_sessions_dir(sessions_dir: Path) -> Iterator[Session]:
    """Sessions from an older Hermes' per-session files.

    ``<id>.jsonl``, ``<id>.json`` and ``session_<id>.json`` can all exist for
    one session and share turns, so one file is read per session id: the one
    with the most messages. Markdown exports carry no id and file under
    their own path.
    """
    by_id: Dict[str, tuple] = {}
    for path in find_session_files(sessions_dir):
        if path.suffix == ".md":
            messages = _markdown_messages(path.read_text(encoding="utf-8", errors="replace"))
            yield Session(str(path), messages, authored_at=_file_mtime_iso(path))
            continue
        messages = _read_messages_file(path)
        session_id = _session_id_from_name(path)
        best = by_id.get(session_id)
        if best is None or len(messages) > len(best[1]):
            by_id[session_id] = (path, messages)
    for session_id, (path, messages) in sorted(by_id.items()):
        yield Session(
            _session_source(session_id),
            messages,
            session_id=session_id,
            authored_at=_file_mtime_iso(path),
            origin=str(path),
        )


def parse_session_file(path: Path) -> List[Dict[str, str]]:
    """The exchanges in one session file, as the live provider segments them."""
    from mempalace.integrations.hermes import _segment_turns

    if path.suffix == ".md":
        messages = _markdown_messages(path.read_text(encoding="utf-8", errors="replace"))
    else:
        messages = _read_messages_file(path)
    return _segment_turns(messages)


# ---------------------------------------------------------------------------
# Filing
# ---------------------------------------------------------------------------


def _file_one(collection, seg: Dict[str, str], session: Session, target) -> bool:
    """Write one exchange, waiting out a mine's palace lock. True when stored."""
    from mempalace.convo_miner import file_conversation_exchange
    from mempalace.integrations.hermes import _compose_exchange_text
    from mempalace.palace import MineAlreadyRunning

    text = _compose_exchange_text(seg["user"], seg["assistant"])
    extra: Dict[str, Any] = {"source": "hermes_backfill"}
    if session.session_id:
        extra["session_id"] = session.session_id
    if seg.get("turn_fp"):
        extra["turn_fp"] = seg["turn_fp"]
    delays = iter(LOCK_RETRY_DELAYS)
    while True:
        try:
            drawer_id = file_conversation_exchange(
                collection,
                wing=target.classify_wing(text),
                room="conversations",
                text=text,
                source_file=session.source_file,
                agent="hermes",
                authored_at=session.authored_at,
                extra_metadata=extra,
            )
            return drawer_id is not None
        except MineAlreadyRunning as exc:
            delay = next(delays, None)
            if delay is None:
                logger.warning("  %s: palace lock still held, exchange not filed", session.origin)
                logger.debug("lock error: %s", exc)
                return False
            time.sleep(delay)
        except Exception as exc:
            logger.warning("  %s: exchange not filed (%s)", session.origin, type(exc).__name__)
            return False


def backfill_sessions(
    sessions: Iterator[Session],
    target,
    *,
    collection=None,
    limit: int = 0,
    dry_run: bool = False,
    verbose: bool = False,
) -> BackfillResult:
    """File the exchanges of ``sessions`` that the palace does not have yet."""
    from mempalace.integrations.hermes import (
        _scan_filed_pairs,
        _segment_turns,
        _uncovered_segments,
    )

    result = BackfillResult()
    for session in sessions:
        if limit and result.sessions >= limit:
            break
        result.sessions += 1
        segments = _segment_turns(session.messages)
        if not segments:
            result.empty_sessions += 1
            if verbose:
                logger.info("  %s — no exchanges", session.origin)
            continue
        if collection is None:
            to_file = segments
        else:
            to_file = _uncovered_segments(
                segments, _scan_filed_pairs(collection, [session.source_file])
            )
        result.already_filed += len(segments) - len(to_file)
        filed_here = 0
        for seg in to_file:
            if dry_run:
                filed_here += 1
                continue
            if _file_one(collection, seg, session, target):
                filed_here += 1
            else:
                result.failed += 1
        result.filed += filed_here
        if verbose or dry_run:
            logger.info(
                "  %s — %d new, %d already filed",
                session.origin,
                filed_here,
                len(segments) - len(to_file),
            )
    return result


def open_target_collection(target):
    """The provider's collection, opened through the configured backend."""
    from mempalace.palace import get_collection

    return get_collection(target.palace_path, collection_name=target.collection_name, create=True)


def report(result: BackfillResult, *, dry_run: bool = False) -> None:
    action = "Would file" if dry_run else "Filed"
    logger.info(
        "%s %d exchanges from %d sessions (%d already in the palace)",
        action,
        result.filed,
        result.sessions,
        result.already_filed,
    )
    if result.empty_sessions:
        logger.info("%d sessions had no exchanges", result.empty_sessions)
    if result.failed:
        logger.warning(
            "%d exchanges could not be filed. Run the backfill again to retry them: "
            "exchanges already filed are skipped.",
            result.failed,
        )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(
        description="Backfill existing Hermes sessions into MemPalace.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--export",
        action="append",
        default=[],
        metavar="FILE",
        help="A `hermes sessions export` JSONL file (repeatable)",
    )
    parser.add_argument(
        "--sessions-dir",
        default=None,
        help="An older Hermes' per-session files (e.g. ~/.hermes/sessions)",
    )
    parser.add_argument(
        "--hermes-home",
        default=None,
        help="Hermes home whose mempalace.json picks the palace [default: $HERMES_HOME or ~/.hermes]",
    )
    parser.add_argument("--limit", type=int, default=0, help="Max sessions to process (0 = all)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be filed")
    parser.add_argument("--verbose", action="store_true", help="Print per-session progress")
    args = parser.parse_args(argv)

    import os

    from mempalace.integrations.hermes import resolve_palace_target

    if not args.export and not args.sessions_dir:
        parser.error("pass --export FILE (from `hermes sessions export`) or --sessions-dir DIR")

    hermes_home = args.hermes_home or os.environ.get("HERMES_HOME") or str(Path("~/.hermes"))
    target = resolve_palace_target(str(Path(hermes_home).expanduser()))
    logger.info("Palace: %s (collection %s)", target.palace_path, target.collection_name)

    def sessions() -> Iterator[Session]:
        for export in args.export:
            yield from read_export(Path(export).expanduser())
        if args.sessions_dir:
            yield from read_sessions_dir(Path(args.sessions_dir).expanduser())

    if args.dry_run:
        # Check against what is already filed, but create nothing.
        from mempalace.palace import get_collection

        try:
            collection = get_collection(
                target.palace_path, collection_name=target.collection_name, create=False
            )
        except Exception:
            collection = None
            logger.info("(no palace yet: every exchange counts as new)")
    else:
        collection = open_target_collection(target)
    result = backfill_sessions(
        sessions(),
        target,
        collection=collection,
        limit=args.limit,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )
    report(result, dry_run=args.dry_run)
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
