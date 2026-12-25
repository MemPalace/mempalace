#!/usr/bin/env python3
"""
sweeper.py — Message-granular miner that catches what the file-level
primary miners dropped.

Algorithm, per session:

    cursor = max(timestamp of sweeper-written drawers for this session_id)
    For each user/assistant message in the jsonl:
        if cursor is not None and message.timestamp < cursor: skip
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

from .config import canonical_wing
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


def get_palace_cursor(collection, session_id: str) -> Optional[str]:
    """Return the max timestamp of drawers for this session_id, or None.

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
    timestamps = [m.get("timestamp") for m in metas if m and m.get("timestamp")]
    if not timestamps:
        return None
    return max(timestamps)


# ── Sweep ────────────────────────────────────────────────────────────

_PLACEMENT_KEYS = ("wing", "room")


def _canonical_wing_or_none(wing: Optional[str]) -> Optional[str]:
    """The slug ``mine --mode convos --wing`` files under, or None for a blank wing.

    Raises ``ValueError`` for a name ``sanitize_name`` rejects.
    """
    return canonical_wing(wing, "wing") if (wing or "").strip() else None


def _placement(metadata: Optional[dict]) -> dict:
    """The wing and room a stored drawer is filed under, keys it lacks left out."""
    return {
        key: metadata[key] for key in _PLACEMENT_KEYS if metadata and metadata.get(key) is not None
    }


def _with_placement(metadata: dict, placement: dict) -> dict:
    """``metadata`` for rewriting a stored drawer: its own wing and room, not this run's."""
    kept = {key: value for key, value in metadata.items() if key not in _PLACEMENT_KEYS}
    kept.update(placement)
    return kept


def _drawer_id_for_message(session_id: str, message_uuid: str) -> str:
    """Deterministic drawer ID so upserts at the same message are no-ops.

    Uses the full session_id (not a prefix) to avoid any cross-session
    collision risk if a transcript source ever uses non-UUID session
    identifiers or shares prefixes across sessions.
    """
    return f"sweep_{session_id}_{message_uuid}"


def sweep(
    jsonl_path: str,
    palace_path: str,
    source_label: Optional[str] = None,
    wing: Optional[str] = None,
    room: Optional[str] = None,
) -> dict:
    """Ingest every user/assistant message not already represented.

    For each message in the jsonl:
      - If timestamp < cursor for that session, skip (strictly earlier
        than anything already in the palace — already covered).
      - At timestamp == cursor we do NOT skip, because multiple messages
        can share the same ISO-8601 timestamp; if only some of them were
        ingested before a crash, a `<= cursor` skip would lose the rest
        forever. Deterministic drawer IDs make re-attempting at the
        cursor boundary safe (existing rows are found via a pre-flight
        `get(ids=...)` and counted as "already present", not "added").
      - Else, upsert a drawer with deterministic ID so reruns dedupe.

    Args:
        source_label: Value stored as each drawer's ``source_file`` metadata
            (defaults to ``jsonl_path``).
        wing: When set, classify the drawers this sweep adds under this wing
            like ``mine --wing`` so they leave the ``?/?`` bucket. The name
            becomes the slug conversation mining uses (``My-Project`` files
            under ``my_project``) and an invalid one raises ``ValueError``;
            blank/whitespace is treated as unset. When unset, they get no
            wing/room metadata, the historical unclassified behavior. Either
            way a drawer already in the palace keeps the wing and room it has,
            including one moved since it was swept. A classified drawer is in
            scope for ``sync --wing <wing>`` like a mined one: its
            ``source_file`` takes part in root auto-detection and it can be
            pruned as gitignored or missing.
        room: Room for the drawers this sweep adds when ``wing`` is set;
            defaults to the miners' fallback room ``"general"``. Ignored when
            ``wing`` is unset.

    Returns ``{drawers_added, drawers_already_present, drawers_skipped,
    drawers_upserted, cursor_by_session}``:

    * ``drawers_added`` — rows that did not exist before this sweep.
    * ``drawers_already_present`` — rows whose deterministic ID was
      already in the palace; they are rewritten and keep their wing and room.
    * ``drawers_skipped`` — records skipped by the cursor (strictly
      earlier than what's already stored).
    * ``drawers_upserted`` — total writes = added + already_present.
    """
    wing = _canonical_wing_or_none(wing)
    collection = get_collection(palace_path, create=True)

    # Optional taxonomy: when a wing is given, the drawers this sweep adds are
    # classified under wing/room like ``mine --wing`` (room defaults to the
    # miners' fallback room "general") so message-level catch-up is searchable
    # instead of stranded as ``?/?`` in status and search. With no wing we stamp
    # nothing, preserving the historical unclassified behavior for existing callers.
    room = (room or "").strip() or None
    taxonomy = {"wing": wing, "room": room or "general"} if wing else {}

    cursors: dict = {}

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

        # Pre-flight: which unique IDs are already present, and where are they
        # filed? A re-sweep writes the drawer at each session's cursor again.
        # That drawer keeps the wing and room it has: this run's taxonomy is
        # for the messages it adds, and a move made since (rooms apply, wings
        # split) must outlive the rewrite. Chroma merges stored keys back on
        # its own; the other backends (sqlite_exact, pgvector, qdrant, milvus)
        # replace a row's metadata on upsert.
        try:
            existing = collection.get(
                ids=unique_ids,
                include=["metadatas"],
            )
            # Chroma returns a dict; typed backends return GetResult - the
            # compatibility shim makes .get("ids") work on both.
            existing_ids = existing.get("ids") or []
            existing_metas = existing.get("metadatas") or [None] * len(existing_ids)
            placed = {
                drawer_id: _placement(metadata)
                for drawer_id, metadata in zip(existing_ids, existing_metas)
            }
        except Exception as exc:
            logger.warning(
                "sweeper: existence pre-check failed (%s); "
                "counting all unique batch rows as new "
                "(metric may over-count on reruns, and a drawer already "
                "filed may lose the wing and room it has).",
                exc,
            )
            placed = {}

        unique_metas = [
            _with_placement(metadata, placed[drawer_id]) if drawer_id in placed else metadata
            for drawer_id, metadata in zip(unique_ids, unique_metas)
        ]
        new_count = sum(1 for drawer_id in unique_ids if drawer_id not in placed)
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
    source_dir_ino = source_directory_identity(source_label or jsonl_path)

    for rec in parse_claude_jsonl(jsonl_path):
        sid = rec["session_id"]
        if sid not in cursors:
            cursors[sid] = get_palace_cursor(collection, sid)

        cursor = cursors[sid]
        if cursor is not None and rec["timestamp"] < cursor:
            drawers_skipped += 1
            continue

        drawer_id = _drawer_id_for_message(sid, rec["uuid"])
        document = f"{rec['role'].upper()}: {rec['content']}"
        metadata = {
            "session_id": sid,
            "timestamp": rec["timestamp"],
            "message_uuid": rec["uuid"],
            "role": rec["role"],
            "source_file": source_label or jsonl_path,
            "filed_at": utc_now_iso(),
            "ingest_mode": "sweep",
            **taxonomy,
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


def sweep_directory(
    dir_path: str,
    palace_path: str,
    wing: Optional[str] = None,
    room: Optional[str] = None,
) -> dict:
    """Sweep every .jsonl file in a directory (recursive).

    ``wing`` / ``room`` are forwarded to each file's :func:`sweep` call, so a
    whole directory is classified under one wing in a single run. An invalid
    wing raises ``ValueError`` here, once, instead of failing every file.

    Returns aggregated summary across all files. ``files_attempted``
    includes files that raised, so the count reflects discovery rather
    than only successes; ``files_succeeded`` is the subset that
    completed without error.
    """
    wing = _canonical_wing_or_none(wing)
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
            result = sweep(str(f), palace_path, source_label=str(f), wing=wing, room=room)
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
