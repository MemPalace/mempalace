#!/usr/bin/env python3
"""
sweeper.py — Message-granular miner that catches what the file-level
primary miners dropped.

Algorithm, per session:

    cursor = max(timestamp of sweeper-written drawers for this session_id
                 and this file)
    For each user/assistant message in the jsonl:
        newest = max(timestamp of the messages of the session up to this one)
        if cursor is not None and newest < cursor: skip
        else: upsert a drawer keyed by (session_id, message_uuid)

Properties:

  - Idempotent on its own writes: rerunning is a no-op because drawer
    IDs are deterministic and existence is pre-checked before counting.
  - Resume-safe: a crash mid-sweep is recovered on the next run — the
    cursor advances to the last ingested timestamp and re-attempts at
    that boundary are de-duped by the deterministic ID.
  - Tie-break safe: uses ``< cursor`` (not ``<=``), so if multiple
    messages share the max timestamp and only some were ingested, the
    rest are still picked up on re-run.
  - Order safe: a prompt typed while the assistant was working is written
    when the assistant takes it up, with the time it was typed. It counts
    as new where it stands in the file, not by its own time.
  - Each file for itself: the file of a subagent has the session_id of the
    session that started it, so what is stored of one says nothing about
    the other. A file that was moved is read again, onto the same drawers.
  - No size caps: each drawer holds one exchange, ~1-5 KB.

Coordination with the primary file-level miners (``miner.py`` /
``convo_miner.py``) is limited: those miners chunk at a fixed char size
and do not currently stamp ``session_id``/``timestamp`` metadata that
the sweeper can key off. In practice the sweeper coordinates with its
own prior runs, and may ingest content that also got chunked into
primary-miner drawers (under different IDs). Follow-up: add uniform
``ingest_mode`` + message metadata to the primary miners so dedup spans
both paths.

Usage:
    from mempalace.sweeper import sweep
    result = sweep("/path/to/session.jsonl", "/path/to/palace")
"""

from __future__ import annotations

import json
import logging
import stat
import sys
from pathlib import Path
from typing import Iterator, Optional

from .fsio import decode_source, encoding_metadata
from .palace import get_collection
from .source_identity import source_directory_identity
from .timeutil import utc_now_iso

logger = logging.getLogger(__name__)


# ── JSONL parsing ────────────────────────────────────────────────────


def _flatten_content(content) -> str:
    """Normalize Claude Code's message content to a plain string.

    User messages are strings already; assistant messages are a list of
    content blocks like [{"type": "text", "text": "..."}, {"type":
    "tool_use", ...}]. All blocks are preserved verbatim — the design
    principle is "verbatim always", so tool inputs and results are
    serialized in full, never truncated.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype == "text":
                parts.append(block.get("text", ""))
            elif btype == "tool_use":
                parts.append(
                    f"[tool_use: {block.get('name', '?')} "
                    f"input={json.dumps(block.get('input', {}), default=str)}]"
                )
            elif btype == "tool_result":
                parts.append(f"[tool_result: {json.dumps(block.get('content', ''), default=str)}]")
            else:
                parts.append(f"[{btype}: {json.dumps(block, default=str)}]")
        return "\n".join(p for p in parts if p)
    return str(content)


def parse_claude_jsonl(path: str) -> Iterator[dict]:
    """Yield user/assistant records from a Claude Code .jsonl file.

    Each yield is:
        {
          "session_id": str,
          "uuid":       str,   # per-message UUID
          "timestamp":  str,   # ISO 8601
          "role":       "user" | "assistant",
          "content":    str,   # flattened text
          "encoding":   str,   # codec the line decoded with
        }

    Non-message records (progress, file-history-snapshot, system,
    queue-operation, last-prompt) are filtered out. Malformed lines are
    skipped silently — data quality is the transcript writer's problem,
    not ours.

    Raises ``OSError`` when ``path`` is not a regular file. ``rglob`` in
    ``sweep_directory`` lists a FIFO named ``session.jsonl`` like any
    other match, and opening one for reading blocks in the kernel until a
    writer appears — an unbounded hang for the whole sweep. ``stat`` never
    blocks on one, and it raises for a missing path exactly as ``open``
    did before, so callers see the same error for the same mistake.
    """
    if not stat.S_ISREG(Path(path).stat().st_mode):
        raise OSError(f"Refusing non-regular file: {path}")
    with open(path, "rb") as f:
        for raw_line in f:
            line, encoding = decode_source(raw_line)
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = record.get("type")
            if rtype not in ("user", "assistant"):
                continue
            msg = record.get("message") or {}
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            timestamp = record.get("timestamp")
            if not timestamp:
                continue
            uuid = record.get("uuid")
            if not uuid:
                continue
            session_id = record.get("sessionId") or record.get("session_id")
            if not session_id:
                continue
            content = _flatten_content(msg.get("content", ""))
            if not content.strip():
                continue
            yield {
                "session_id": session_id,
                "uuid": uuid,
                "timestamp": timestamp,
                "role": role,
                "content": content,
                "encoding": encoding,
            }


# ── Cursor resolution ────────────────────────────────────────────────


def get_palace_cursor(
    collection, session_id: str, source_file: Optional[str] = None
) -> Optional[str]:
    """Return the max timestamp of drawers for this session_id, or None.

    With ``source_file``, only of those that were read from that file.

    ISO-8601 strings compare lexically in the right order, so we don't
    need to parse them. Query scans metadatas for the session via the
    backend's where-filter, then reduces.

    Backend errors are logged at WARNING and surface as a `None` cursor —
    which makes the caller treat the session as empty and ingest every
    message. That's intentional: a no-cursor sweep is recovered from on
    the next run by deterministic drawer IDs, so a degraded cursor never
    causes silent data loss.
    """
    try:
        data = collection.get(
            where={"session_id": session_id},
            include=["metadatas"],
        )
    except Exception as exc:
        logger.warning(
            "sweeper: cursor lookup failed for session_id=%s (%s); "
            "treating as empty — drawers will be re-upserted idempotently.",
            session_id,
            exc,
        )
        return None
    metas = data.get("metadatas") or []
    if source_file is not None:
        metas = [m for m in metas if m and m.get("source_file") == source_file]
    timestamps = [m.get("timestamp") for m in metas if m and m.get("timestamp")]
    if not timestamps:
        return None
    return max(timestamps)


# ── Sweep ────────────────────────────────────────────────────────────


def _drawer_id_for_message(session_id: str, message_uuid: str) -> str:
    """Deterministic drawer ID so upserts at the same message are no-ops.

    Uses the full session_id (not a prefix) to avoid any cross-session
    collision risk if a transcript source ever uses non-UUID session
    identifiers or shares prefixes across sessions.
    """
    return f"sweep_{session_id}_{message_uuid}"


def sweep(jsonl_path: str, palace_path: str, source_label: Optional[str] = None) -> dict:
    """Ingest every user/assistant message not already represented.

    For each message in the jsonl:
      - If timestamp < cursor for that session, and so is that of every
        message of the session before it in the file, skip (it stands before
        the last message already in the palace — already covered). Once the
        file has reached the cursor, what follows is new even with an older
        time, as a prompt that waited for the assistant has.
      - At timestamp == cursor we do NOT skip, because multiple messages
        can share the same ISO-8601 timestamp; if only some of them were
        ingested before a crash, a `<= cursor` skip would lose the rest
        forever. Deterministic drawer IDs make re-attempting at the
        cursor boundary safe (existing rows are found via a pre-flight
        `get(ids=...)` and counted as "already present", not "added").
      - Else, upsert a drawer with deterministic ID so reruns dedupe.

    Returns ``{drawers_added, drawers_already_present, drawers_skipped,
    drawers_upserted, cursor_by_session}``:

    * ``drawers_added`` — rows that did not exist before this sweep.
    * ``drawers_already_present`` — rows whose deterministic ID was
      already in the palace and got rewritten idempotently.
    * ``drawers_skipped`` — records skipped by the cursor (strictly
      earlier than what's already stored).
    * ``drawers_upserted`` — total writes = added + already_present.
    """
    collection = get_collection(palace_path, create=True)
    source_file = source_label or jsonl_path
    cursors: dict = {}
    newest: dict = {}

    drawers_added = 0
    drawers_already_present = 0
    drawers_skipped = 0

    batch_ids: list[str] = []
    batch_docs: list[str] = []
    batch_metas: list[dict] = []
    BATCH_SIZE = 64

    def _flush():
        nonlocal drawers_added, drawers_already_present
        if not batch_ids:
            return
        # Collapse repeated deterministic IDs before backend calls.
        # Rewritten transcripts can contain the same message UUID more than
        # once, and Chroma rejects duplicate IDs in one get or upsert request.
        # Reassigning a dict key preserves its first position but replaces its
        # value, so the final occurrence supplies the document and metadata.
        deduped: dict[str, tuple[str, dict]] = {}
        for drawer_id, document, metadata in zip(
            batch_ids,
            batch_docs,
            batch_metas,
        ):
            deduped[drawer_id] = (document, metadata)

        unique_ids = list(deduped)
        unique_docs = [deduped[drawer_id][0] for drawer_id in unique_ids]
        unique_metas = [deduped[drawer_id][1] for drawer_id in unique_ids]

        # Pre-flight: which unique IDs are already present?
        try:
            existing = collection.get(
                ids=unique_ids,
                include=[],
            )
            # Chroma returns a dict; typed backends return GetResult - the
            # compatibility shim makes .get("ids") work on both.
            present = set(existing.get("ids") or [])
        except Exception as exc:
            logger.warning(
                "sweeper: existence pre-check failed (%s); "
                "counting all unique batch rows as new "
                "(metric may over-count on reruns).",
                exc,
            )
            present = set()

        new_count = sum(1 for drawer_id in unique_ids if drawer_id not in present)
        already_count = len(unique_ids) - new_count

        collection.upsert(
            ids=unique_ids,
            documents=unique_docs,
            metadatas=unique_metas,
        )
        drawers_added += new_count
        drawers_already_present += already_count
        batch_ids.clear()
        batch_docs.clear()
        batch_metas.clear()

    # Established once per transcript, before any drawer is built, and taken
    # from the directory of the path that goes into ``source_file`` below.
    # ``sync`` looks the drawer up by that path, so an identity read from any
    # other directory would answer for something the drawer never names.
    source_dir_ino = source_directory_identity(source_file)

    for rec in parse_claude_jsonl(jsonl_path):
        sid = rec["session_id"]
        if sid not in cursors:
            cursors[sid] = get_palace_cursor(collection, sid, source_file)

        cursor = cursors[sid]
        newest[sid] = max(newest.get(sid, rec["timestamp"]), rec["timestamp"])
        if cursor is not None and newest[sid] < cursor:
            drawers_skipped += 1
            continue

        drawer_id = _drawer_id_for_message(sid, rec["uuid"])
        document = f"{rec['role'].upper()}: {rec['content']}"
        metadata = {
            "session_id": sid,
            "timestamp": rec["timestamp"],
            "message_uuid": rec["uuid"],
            "role": rec["role"],
            "source_file": source_file,
            "filed_at": utc_now_iso(),
            "ingest_mode": "sweep",
        }
        # The directory this drawer's ``source_file`` sits in, so ``sync``
        # decides a swept drawer by the same reading as a mined one.
        if source_dir_ino:
            metadata["source_dir_ino"] = source_dir_ino
        metadata.update(encoding_metadata(rec["encoding"]))

        batch_ids.append(drawer_id)
        batch_docs.append(document)
        batch_metas.append(metadata)

        if len(batch_ids) >= BATCH_SIZE:
            _flush()

    _flush()

    return {
        "drawers_added": drawers_added,
        "drawers_already_present": drawers_already_present,
        "drawers_upserted": drawers_added + drawers_already_present,
        "drawers_skipped": drawers_skipped,
        "cursor_by_session": cursors,
    }


def sweep_directory(dir_path: str, palace_path: str) -> dict:
    """Sweep every .jsonl file in a directory (recursive).

    Returns aggregated summary across all files. ``files_attempted``
    includes files that raised, so the count reflects discovery rather
    than only successes; ``files_succeeded`` is the subset that
    completed without error.
    """
    dir_p = Path(dir_path).expanduser().resolve()
    files = sorted(dir_p.rglob("*.jsonl"))

    total_added = 0
    total_already_present = 0
    total_skipped = 0
    per_file = []

    failures: list[dict] = []
    for f in files:
        # A non-regular match is not a sweep failure, it is nothing to sweep.
        # ``rglob`` lists a FIFO or a symlink to /dev/null like any other
        # ``*.jsonl``; report it the way ``miner.scan_project`` reports one
        # and leave ``failures`` (and the exit status) for real errors.
        # ``parse_claude_jsonl`` still refuses one, for callers arriving by
        # another route.
        try:
            regular = stat.S_ISREG(f.stat().st_mode)
        except OSError as exc:
            # A stat that FAILS is a real error, not a benign type. A dangling
            # symlink, a symlink loop and a file unlinked between rglob and
            # here all land here, and every one of them used to reach ``open``
            # and be booked below. Keep booking them, or ``sweep`` reports
            # success on a transcript it could not read.
            logger.error("sweeper: stat failed on %s: %s", f, exc)
            print(f"  WARNING: stat failed on {f}: {exc}", file=sys.stderr)
            failures.append({"file": str(f), "error": str(exc)})
            continue
        if not regular:
            print(f"  SKIP: {f.name} (not a regular file)", file=sys.stderr)
            continue
        try:
            result = sweep(str(f), palace_path, source_label=str(f))
        except Exception as exc:
            logger.error("sweeper: sweep failed on %s: %s", f, exc)
            print(f"  WARNING: sweep failed on {f}: {exc}", file=sys.stderr)
            failures.append({"file": str(f), "error": str(exc)})
            continue
        total_added += result["drawers_added"]
        total_already_present += result.get("drawers_already_present", 0)
        total_skipped += result["drawers_skipped"]
        per_file.append(
            {
                "file": str(f),
                "added": result["drawers_added"],
                "already_present": result.get("drawers_already_present", 0),
                "skipped": result["drawers_skipped"],
            }
        )

    return {
        "files_attempted": len(files),
        "files_succeeded": len(per_file),
        "drawers_added": total_added,
        "drawers_already_present": total_already_present,
        "drawers_skipped": total_skipped,
        "per_file": per_file,
        "failures": failures,
    }
