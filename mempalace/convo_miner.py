#!/usr/bin/env python3
"""
convo_miner.py — Mine conversations into the palace.

Ingests chat exports (Claude Code, ChatGPT, Slack, plain text transcripts).
Normalizes format, chunks by exchange pair (Q+A = one unit), files to palace.

Same palace as project mining. Different ingest strategy.
"""

import json
import logging
import os
import re
import stat
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path
from typing import Optional

from ._source_state import source_fingerprint
from .backends import PalaceNotFoundError
from .entities import entities_metadata
from .fsio import encoding_metadata, open_source_file
from .ids import (
    ID_RECIPE,
    make_convo_drawer_id,
    make_convo_sentinel_id,
    make_exchange_drawer_id,
)
from .normalize import (
    UnparsedCodexTranscriptError,
    UnparsedKimiTranscriptError,
    _kimi_time_iso,
    ink_length,
    normalize_conversations_with_mtime,
    recording_transforms,
)
from .palace import (
    CHUNKER_VERSIONS,
    CONVO_CHUNKER_VERSION,
    MINE_ABORTS,
    NORMALIZE_VERSION,
    SKIP_DIRS,
    _validate_palace_fts5_after_mine,
    file_already_mined,
    get_collection,
    mine_lock,
    mine_palace_lock,
    mine_yield_point,
    open_aaak_collection,
    palace_write_serial,
    prefetch_mined_set,
    print_files_failed,
    raise_if_files_failed,
    write_file_drawers,
)
from .source_identity import identity_metadata, source_directory_identity
from .timeutil import parse_timestamp, utc_now_iso

logger = logging.getLogger(__name__)

# Cached hall keywords — avoids re-reading config per drawer
_HALL_KEYWORDS_CACHE = None


def _detect_hall_cached(content: str) -> str:
    """Route content to a hall using cached keywords. Same logic as miner.detect_hall."""
    global _HALL_KEYWORDS_CACHE
    if _HALL_KEYWORDS_CACHE is None:
        from .config import MempalaceConfig

        _HALL_KEYWORDS_CACHE = MempalaceConfig().hall_keywords
    content_lower = content[:3000].lower()
    scores = {}
    for hall, keywords in _HALL_KEYWORDS_CACHE.items():
        score = sum(1 for kw in keywords if kw in content_lower)
        if score > 0:
            scores[hall] = score
    return max(scores, key=scores.get) if scores else "general"


def file_conversation_exchange(
    collection,
    *,
    wing: str,
    room: str,
    text: str,
    source_file: str,
    agent: str,
    authored_at: Optional[str] = None,
    extra_metadata: Optional[dict] = None,
) -> Optional[str]:
    """File one verbatim conversation exchange as a single drawer.

    Canonical write path for live agent integrations (e.g. Hermes) and
    their backfills — both must route here so routing, normalization,
    and metadata conventions stay identical between live and historical
    ingest. Builds the same metadata the convo miner writes so hallway
    traversal, entity search, and since/before date filters see
    integration drawers exactly like mined ones.

    ``wing`` and ``room`` are validated with the same ``sanitize_name``
    rules the MCP write tools apply, but a failed name falls back
    (``wing_general`` / ``conversations``) instead of erroring: this
    path files *live* turns, and dropping a turn over a config typo
    would break the verbatim / 100%-recall promise. The fallback is
    logged at warning level so the misconfiguration is visible.

    ``extra_metadata`` lets callers append integration-specific fields
    (e.g. ``source`` / ``session_id``); keys that collide with the
    canonical fields are ignored, so it cannot be used to overwrite or
    drop them. Returns the drawer id, or None when ``text`` is empty
    after stripping.
    """
    from .config import sanitize_name

    text = (text or "").strip()
    if not text:
        return None
    try:
        wing = sanitize_name(wing, "wing")
    except ValueError:
        logger.warning(
            "file_conversation_exchange: invalid wing %r — filing under wing_general", wing
        )
        wing = "wing_general"
    try:
        room = sanitize_name(room, "room")
    except ValueError:
        logger.warning(
            "file_conversation_exchange: invalid room %r — filing under conversations", room
        )
        room = "conversations"
    filed_at = utc_now_iso()
    drawer_id = make_exchange_drawer_id(wing, room, source_file, filed_at, text)
    metadata = {
        "wing": wing,
        "room": room,
        "hall": _detect_hall_cached(text),
        "source_file": source_file,
        "chunk_index": 0,
        "added_by": agent,
        "filed_at": filed_at,
        "entities": entities_metadata(text),
        "authored_at": authored_at if authored_at is not None else filed_at,
        "ingest_mode": "convos",
        "extract_mode": "exchange",
        "normalize_version": NORMALIZE_VERSION,
        # Not produced by the chunker. Stamped so the version checks treat a
        # live row exactly as they did before the field existed; the separate
        # source_mtime rule is unchanged.
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "id_recipe": ID_RECIPE,
        # Same directory identity a mined drawer carries, so ``sync`` decides
        # a live exchange and a historical one by the same rule.
        **identity_metadata(source_file),
    }
    if extra_metadata:
        for key, value in extra_metadata.items():
            metadata.setdefault(key, value)
    collection.upsert(ids=[drawer_id], documents=[text], metadatas=[metadata])
    return drawer_id


# File types that might contain conversations
CONVO_EXTENSIONS = {
    ".txt",
    ".md",
    ".json",
    ".jsonl",
}

# Directories inside conversation sources that never hold conversations.
# ``tool-results``: Claude Code pages large tool outputs to
# ``<session>/tool-results/*.txt`` inside ``~/.claude/projects/<slug>/``.
# They are raw machine dumps referenced from the transcript JSONL — mining
# them stores megabytes of command output as "memories" (field measurement:
# 12.8k drawers from tool-results files on one palace; a single file
# produced 3.6k). Extends the generic SKIP_DIRS set for the convo scanner
# only — project mining semantics are unchanged.
CONVO_SKIP_DIRS = SKIP_DIRS | {"tool-results"}

# Sidecar metadata that lives next to Kimi Code transcripts but is not itself
# a conversation. Matched only under a ``.kimi-code`` path so a file with the
# same name in another export is still mined:
#   - ``state.json`` — per-session metadata (title, workDir, agents)
#   - ``session_index.jsonl`` — top-level session index
#   - ``media-originals/`` — pasted/attached images, never conversation text
_KIMI_SKIP_FILES = {"state.json", "session_index.jsonl"}
_KIMI_SKIP_DIRS = {"media-originals"}

MIN_CHUNK_SIZE = 30
CHUNK_SIZE = 800  # chars per drawer — align with miner.py
_LINE_GROUP_SIZE = 25  # lines per fallback group when no paragraph breaks
_LINE_FALLBACK_MIN_NEWLINES = 20  # trigger line-group fallback above this newline count
MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB — skip files larger than this.
# Matches miner.py at 500 MB. Long Claude Code sessions, multi-year
# ChatGPT exports, and lifetime Slack dumps routinely exceed 10 MB; the
# cap at that level silently dropped them with `continue`. Per-drawer
# size is bounded by CHUNK_SIZE, but larger source files still produce
# more drawers and therefore more embedding/storage work — and content
# is normalized and loaded fully into memory before chunking, so memory
# use also scales with source size.


def _path_within_root(path: Path, root: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(root.expanduser().resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_regular_source_file(filepath: Path, root: Path) -> bool:
    if not _path_within_root(filepath, root):
        return False
    try:
        fd, st = open_source_file(filepath)
    except OSError as exc:
        # open_source_file's own refusals (symlink, not a regular file) carry
        # no errno. An error from the OS is the caller's to report, not a skip.
        if exc.errno is not None:
            raise
        return False
    os.close(fd)
    return st.st_size <= MAX_FILE_SIZE


def _register_file(
    collection,
    source_file: str,
    wing: str,
    agent: str,
    extract_mode: str,
    source_mtime: Optional[float] = None,
    source_metadata: Optional[dict] = None,
):
    """Write a sentinel so file_already_mined() returns True for 0-chunk files.

    Without this, files that normalize to nothing or produce zero chunks are
    re-read and re-processed on every mine run because nothing was written to
    ChromaDB on the first pass.

    Stamps the verified source state like every real drawer does, so a file that later
    grows past the min-chunk-size floor (e.g. a short session that gets
    extended) is correctly detected as changed on the next mine instead of
    being skipped forever by this sentinel.
    """
    write_file_drawers(
        collection,
        source_file,
        [_registry_row(source_file, wing, agent, extract_mode, source_mtime, source_metadata)],
        extract_mode=extract_mode,
        prune=False,
        owner="convo",
    )


def _registry_row(
    source_file: str,
    wing: str,
    agent: str,
    extract_mode: str,
    source_mtime: Optional[float] = None,
    source_metadata: Optional[dict] = None,
    file_stamps: Optional[dict] = None,
) -> tuple:
    """The file's registry row: ``(drawer_id, document, metadata)``.

    It holds no text, only the source state a mine finished filing. A file
    with no chunks has nothing else; for one with drawers it is the
    completion marker ``write_file_drawers`` writes last, so drawers an
    appended transcript already had need not be rewritten to carry the new
    source state. ``file_stamps`` are the facts about the whole file its
    drawers carry too (how it decoded, what its parse did, where it was read
    from), so the row describes the file as it was last filed.
    """
    sentinel_id = make_convo_sentinel_id(source_file, extract_mode)
    meta = {
        "wing": wing,
        "room": "_registry",
        "source_file": source_file,
        "added_by": agent,
        "filed_at": utc_now_iso(),
        "ingest_mode": "registry",
        "extract_mode": extract_mode,
        "normalize_version": NORMALIZE_VERSION,
        "id_recipe": ID_RECIPE,
    }
    if extract_mode in CHUNKER_VERSIONS:
        key, version = CHUNKER_VERSIONS[extract_mode]
        meta[key] = version
    if source_mtime is not None:
        meta["source_mtime"] = source_mtime
    meta.update(source_metadata or {})
    meta.update(file_stamps or {})
    return (sentinel_id, f"[registry] {source_file}", meta)


# =============================================================================
# CHUNKING — exchange pairs for conversations
# =============================================================================


def chunk_exchanges(
    content: str,
    chunk_size: int = None,
    min_chunk_size: int = None,
) -> list:
    """
    Chunk by exchange pair: one > turn + AI response = one unit.
    Falls back to paragraph chunking if no > markers.

    Optional params override module-level defaults when provided.

    Raises ``ValueError`` if ``chunk_size`` is not a positive integer or
    ``min_chunk_size`` is negative. A non-positive ``chunk_size`` would
    cause ``_chunk_by_exchange`` below to loop forever — ``content[:0]``
    is empty, ``content[0:]`` is the whole string, and the remainder
    never shrinks.
    """
    if chunk_size is None:
        chunk_size = CHUNK_SIZE
    if min_chunk_size is None:
        min_chunk_size = MIN_CHUNK_SIZE

    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be > 0, got {chunk_size}")
    if min_chunk_size < 0:
        raise ValueError(f"min_chunk_size must be >= 0, got {min_chunk_size}")

    lines = content.split("\n")
    quote_lines = sum(1 for line in lines if line.strip().startswith(">"))

    if quote_lines >= 3:
        chunks = _chunk_by_exchange(lines, chunk_size, min_chunk_size)
    else:
        chunks = _chunk_by_paragraph(content, chunk_size, min_chunk_size)

    # Splitting a long run of whitespace can leave a slice with no text in it.
    chunks = [chunk for chunk in chunks if chunk["content"].strip()]
    for index, chunk in enumerate(chunks):
        chunk["chunk_index"] = index
    return chunks


def _chunk_by_exchange(lines: list, chunk_size: int, min_chunk_size: int) -> list:
    """One user turn (>) + the AI response that follows = one or more chunks.

    Every non-blank line lands in a chunk. A response runs until the next
    user turn — a ``---`` rule inside it is part of the response — and any
    text before the first user turn is filed as its own unit. When a unit
    exceeds chunk_size it is split across consecutive drawers.
    """
    chunks = []
    i = 0
    # Separator between the previous unit and the next one as it stood in the
    # source: the newline ending that unit plus the blank lines trimmed off it.
    # A unit small enough to join the previous drawer is joined with it.
    gap = "\n"

    preamble = []
    while i < len(lines) and not lines[i].strip().startswith(">"):
        preamble.append(lines[i])
        i += 1
    raw_preamble = "\n".join(preamble)
    _emit_bounded(chunks, raw_preamble.strip("\n"), chunk_size, min_chunk_size)
    gap = "\n" * (len(raw_preamble) - len(raw_preamble.rstrip("\n")) + 1)

    while i < len(lines):
        # Lines are kept as-is: blank lines and indentation carry meaning
        # (paragraph breaks, list/code structure) and must survive verbatim.
        unit = [lines[i]]
        i += 1
        while i < len(lines) and not lines[i].strip().startswith(">"):
            unit.append(lines[i])
            i += 1

        # Trim only the blank lines produced by the loop stopping at the next
        # `>` turn; they become the separator to the next unit.
        raw_unit = "\n".join(unit)
        content = raw_unit.rstrip("\n")
        _emit_bounded(chunks, content, chunk_size, min_chunk_size, joiner=gap)
        gap = "\n" * (len(raw_unit) - len(content) + 1)

    return chunks


def _emit_bounded(
    chunks: list,
    content: str,
    chunk_size: int,
    min_chunk_size: int,
    joiner: str = "\n",
) -> None:
    """Append ``content`` as one or more drawers, none exceeding ``chunk_size``.

    Nothing but whitespace is ever dropped. A unit whose stripped length is
    at or below ``min_chunk_size`` is too small to be a useful drawer on its
    own, so it is appended to the previous drawer (joined by ``joiner``,
    which callers pass as the separator that stood between the two units in
    the source) when that still fits in ``chunk_size``, and emitted as its
    own drawer otherwise.
    """
    if not content.strip():
        return
    if len(content.strip()) <= min_chunk_size and chunks:
        merged = chunks[-1]["content"] + joiner + content
        if len(merged) <= chunk_size:
            chunks[-1]["content"] = merged
            return
    for piece in _split_bounded(content, chunk_size):
        chunks.append({"content": piece, "chunk_index": len(chunks)})


def _split_bounded(content: str, chunk_size: int) -> list:
    """Split ``content`` into slices of at most ``chunk_size`` characters.

    The slices concatenate back to exactly ``content``. Each cut lands just
    after the last whitespace in the back half of its window, so words are
    not cut in two; a window with no whitespace there is cut at
    ``chunk_size``. Scanning one window at a time keeps this linear.
    """
    pieces = []
    start = 0
    while len(content) - start > chunk_size:
        limit = start + chunk_size
        floor = start + chunk_size // 2
        cut = max(content.rfind(ws, floor, limit) for ws in (" ", "\n", "\t"))
        cut = cut + 1 if cut != -1 else limit
        pieces.append(content[start:cut])
        start = cut
    pieces.append(content[start:])
    return pieces


def _chunk_by_paragraph(content: str, chunk_size: int, min_chunk_size: int) -> list:
    """Fallback: chunk by paragraph breaks.

    Drawers are slices of ``content``: indentation and blank lines inside one
    stay as written, and only blank lines between two drawers are left out.
    """
    chunks = []
    body = content.strip("\n")
    # Units at even positions, the newlines that separate them at odd ones.
    parts = re.split(r"(\n{2,})", body)

    # If no paragraph breaks and long content, chunk by line groups
    if (
        sum(1 for part in parts if part.strip()) <= 1
        and body.count("\n") > _LINE_FALLBACK_MIN_NEWLINES
    ):
        lines = body.split("\n")
        parts = []
        for i in range(0, len(lines), _LINE_GROUP_SIZE):
            parts += ["\n".join(lines[i : i + _LINE_GROUP_SIZE]), "\n"]

    # What stood between the last drawer and the next unit, so that a unit
    # small enough to join that drawer is joined as it was written.
    gap = ""
    for part in parts:
        if part.strip():
            _emit_bounded(chunks, part, chunk_size, min_chunk_size, joiner=gap)
            gap = ""
        else:
            gap += part

    return chunks


# =============================================================================
# ROOM DETECTION — topic-based for conversations
# =============================================================================

TOPIC_KEYWORDS = {
    "architecture": [
        "architecture",
        "design",
        "pattern",
        "structure",
        "schema",
        "interface",
        "module",
        "component",
        "service",
        "layer",
    ],
    "planning": [
        "plan",
        "planning",
        "roadmap",
        "milestone",
        "deadline",
        "priority",
        "sprint",
        "backlog",
        "scope",
        "requirement",
        "requirements",
        "spec",
    ],
    "decisions": [
        "decide",
        "decided",
        "decision",
        "chose",
        "picked",
        "switched",
        "migrated",
        "replaced",
        "trade-off",
        "tradeoff",
        "alternative",
        "alternatives",
        "option",
        "options",
        "approach",
    ],
    "problems": [
        "problem",
        "problems",
        "issue",
        "broken",
        "failed",
        "failure",
        "crash",
        "crashed",
        "stuck",
        "workaround",
        "fix",
        "solved",
        "resolved",
    ],
    "documentation": [
        "documentation",
        "docs",
        "readme",
        "tutorial",
        "guide",
        "changelog",
        "docstring",
        "walkthrough",
    ],
    "technical": [
        "code",
        "python",
        "function",
        "bug",
        "error",
        "api",
        "database",
        "server",
        "deploy",
        "git",
        "test",
        "debug",
        "refactor",
    ],
}

# Ubiquitous coding-session tokens appear as background vocabulary in almost
# every engineering exchange. Down-weight them so specific topic rooms win
# unless an exchange is genuinely generic implementation work, and require at
# least two weak hits (or one strong hit) before assigning ``technical``.
_WEAK_TECHNICAL_KEYWORDS = frozenset({"code", "test", "api", "deploy", "git"})
_WEAK_TECHNICAL_WEIGHT = 0.25
_TECHNICAL_MIN_SCORE = 0.5
_SPECIFIC_ROOM_THRESHOLD = 2
_ROOM_SAMPLE_CHARS = 6000

_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_LS_LONG_LINE_RE = re.compile(r"(?m)^\s*[cbdlps-][rwxstST-]{9}[+@.]?\s+\d+\s+")
_DEPLOY_PROGRESS_RE = re.compile(
    r"(?im)(?:^\s*(?:deploy\s+id\b|deploying\s+\w+|deployment\s+status\b)"
    r"|[█▓▒░=#>-]{5,}\s*\d{1,3}%)"
)


def _is_terminal_noise(sample: str) -> bool:
    """Return True when a chunk is dominated by raw terminal or deploy log output."""
    lines = [line for line in sample.splitlines() if line.strip()]
    if not lines:
        return False
    ansi_lines = 0
    ls_lines = 0
    deploy_lines = 0
    noise_lines = 0
    for line in lines:
        has_ansi = bool(_ANSI_CSI_RE.search(line))
        has_ls = bool(_LS_LONG_LINE_RE.search(line))
        has_deploy = bool(_DEPLOY_PROGRESS_RE.search(line))
        if has_ansi:
            ansi_lines += 1
        if has_ls:
            ls_lines += 1
        if has_deploy:
            deploy_lines += 1
        if has_ansi or has_ls or has_deploy:
            noise_lines += 1
    if noise_lines < 2:
        return False
    if noise_lines / len(lines) >= 0.4:
        return True
    return max(ansi_lines, ls_lines, deploy_lines) >= 4


def _keyword_matches(kw: str, tokens: set[str], sample_lower: str) -> bool:
    """Match a keyword on word boundaries rather than raw substrings."""
    if " " not in kw:
        return kw in tokens
    return bool(re.search(rf"\b{re.escape(kw)}\b", sample_lower))


def detect_convo_room(content: str) -> str:
    """Classify a conversation chunk into a topic room.

    Routes raw terminal/deploy log dumps to ``logs``, prefers specific rooms
    (``architecture``, ``planning``, ``decisions``, ``problems``,
    ``documentation``) over down-weighted generic coding tokens, and falls back
    to ``technical`` or ``general`` when no specific room dominates.
    """
    if not content:
        return "general"
    sample = content[:_ROOM_SAMPLE_CHARS]
    if _is_terminal_noise(sample):
        return "logs"

    sample_lower = sample.lower()
    raw_tokens = _WORD_TOKEN_RE.findall(sample_lower)
    tokens = set(raw_tokens)
    for tok in raw_tokens:
        if "-" in tok:
            tokens.update(tok.split("-"))

    specific_scores: dict[str, int] = {}
    for room, keywords in TOPIC_KEYWORDS.items():
        if room == "technical":
            continue
        score = sum(1 for kw in keywords if _keyword_matches(kw, tokens, sample_lower))
        if score > 0:
            specific_scores[room] = score

    tech_keywords = TOPIC_KEYWORDS.get("technical", ())
    tech_score = sum(
        _WEAK_TECHNICAL_WEIGHT if kw in _WEAK_TECHNICAL_KEYWORDS else 1.0
        for kw in tech_keywords
        if _keyword_matches(kw, tokens, sample_lower)
    )

    if specific_scores:
        best_room = max(specific_scores, key=specific_scores.get)
        best_specific = specific_scores[best_room]
        if best_specific >= _SPECIFIC_ROOM_THRESHOLD or best_specific >= tech_score:
            return best_room

    if tech_score >= _TECHNICAL_MIN_SCORE:
        return "technical"
    return "general"


# =============================================================================
# PALACE OPERATIONS
# =============================================================================


# =============================================================================
# SCAN FOR CONVERSATION FILES
# =============================================================================


def scan_convos(convo_dir: str, include_subagents: bool = False) -> list:
    """Find all potential conversation files.

    Skips symlinks and oversized files. Each skipped symlink is logged to
    ``sys.stderr`` with a ``  SKIP: <relative-path> (symlink)`` line so the
    caller can tell why an apparent conversation directory yielded no files.

    By default, directories named ``subagents`` are skipped: Claude Code
    records Explore/Plan/Grep subagent transcripts there, and on typical
    workspaces they outnumber main session files by one to two orders of
    magnitude. Pass ``include_subagents=True`` to mine them anyway.

    The match is case-insensitive on the directory name only (``subagents``
    or ``Subagents``), so directories like ``mysubagents`` or
    ``subagentsbackup`` are not affected.
    """
    # A direct conversation file is a valid source. For a file, feed only
    # its basename through the existing directory validation loop.
    requested_path = Path(convo_dir).expanduser()
    single_file = requested_path.is_file()
    convo_path = (requested_path.parent if single_file else requested_path).resolve()
    scan_entries = (
        [(str(convo_path), [], [requested_path.name])] if single_file else os.walk(convo_path)
    )
    files = []
    for root, dirs, filenames in scan_entries:
        kimi_root = _is_kimi_code_path(Path(root))
        dirs[:] = [
            d
            for d in dirs
            if d not in CONVO_SKIP_DIRS
            and (include_subagents or d.lower() != "subagents")
            and not (kimi_root and d in _KIMI_SKIP_DIRS)
        ]
        for filename in filenames:
            if filename.endswith(".meta.json"):
                continue
            # Claude Code session artifacts, not conversations (workflow state, classifier dumps)
            if filename == "auto-mode-classifier-error.txt" or (
                filename.startswith("wf_")
                and filename.endswith(".json")
                and os.path.basename(root) == "workflows"
            ):
                continue
            if kimi_root and filename in _KIMI_SKIP_FILES:
                continue
            filepath = Path(root) / filename
            if filepath.suffix.lower() in CONVO_EXTENSIONS:
                # Skip symlinks and oversized files
                if filepath.is_symlink():
                    rel = filepath.relative_to(convo_path).as_posix()
                    try:
                        print(f"  SKIP: {rel} (symlink)", file=sys.stderr)
                    except OSError:
                        pass
                    continue
                # Skip files exceeding size limit, or those whose stat() raises
                # (permission denied, racing delete, broken symlink that
                # survived the earlier is_symlink check). Both branches log
                # to stderr to match the SKIP: (symlink) line above, so no
                # file is dropped here without a word.
                try:
                    file_stat = filepath.stat()
                    # Drop non-regular entries (FIFO, socket, device node)
                    # before any reader touches them — see the matching
                    # gate in ``miner.scan_project``.
                    if not stat.S_ISREG(file_stat.st_mode):
                        print(
                            f"  SKIP: {filepath.name} (not a regular file)",
                            file=sys.stderr,
                        )
                        continue
                    file_size = file_stat.st_size
                    if file_size > MAX_FILE_SIZE:
                        print(
                            f"  SKIP: {filepath.name} ({file_size / (1024 * 1024):.1f} MB)"
                            f" exceeds {MAX_FILE_SIZE // (1024 * 1024)} MB limit",
                            file=sys.stderr,
                        )
                        continue
                except OSError as exc:
                    # Prefer ``exc.strerror`` so the path isn't duplicated in
                    # the output (see the matching comment in
                    # ``miner.scan_project``).
                    print(
                        f"  SKIP: {filepath.name} (stat error: {exc.strerror or exc})",
                        file=sys.stderr,
                    )
                    continue
                try:
                    if not _is_regular_source_file(filepath, convo_path):
                        continue
                except OSError as exc:
                    print(
                        f"  SKIP: {filepath.name} (open error: {exc.strerror or exc})",
                        file=sys.stderr,
                    )
                    continue
                files.append(filepath)
    return files


# =============================================================================
# MINE CONVERSATIONS
# =============================================================================


def _date_chunks(chunks: list, exchange_times: list) -> None:
    """Give each chunk of a transcript the time of the exchange it begins in.

    ``exchange_times`` is :attr:`NormalizeRun.exchange_times`. Every chunk of
    an exchange gets that exchange's time, and a chunk that also holds a short
    next exchange keeps the time of the first. None means the exchange has no
    valid timestamp. Chunks are left as they are when the list is empty.
    """
    if not exchange_times:
        return
    starts = [start for start, _ in exchange_times]
    position = 0
    for chunk in chunks:
        chunk["authored_at"] = exchange_times[bisect_right(starts, position) - 1][1]
        position += ink_length(chunk["content"])


def _source_timestamps(path: Path):
    """The valid line timestamps of a JSONL transcript, as written, in file order."""
    saw_first = False
    kimi = False
    with path.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            is_first = not saw_first
            saw_first = True
            try:
                entry = json.loads(line)
            except (ValueError, TypeError):
                continue
            if is_first:
                kimi = (
                    isinstance(entry, dict)
                    and entry.get("type") == "metadata"
                    and "protocol_version" in entry
                )
            if not isinstance(entry, dict):
                continue
            ts = entry.get("timestamp")
            if parse_timestamp(ts) is not None:
                yield ts
            elif kimi:
                kimi_ts = _kimi_time_iso(entry.get("time"))
                if kimi_ts is not None:
                    yield kimi_ts


def _extract_authored_at(filepath):
    """Most-recent message timestamp in a transcript: the date of the whole file.

    It dates the file's registry row, and the drawers :func:`_date_chunks`
    could not date by exchange.

    Both Claude Code and Codex JSONL transcripts carry a top-level ISO-8601
    ``timestamp`` on each line. Kimi Code ``wire.jsonl`` carries epoch-millis
    ``time`` instead, but only after a ``metadata`` header with
    ``protocol_version``. We take the max so ``authored_at`` reflects when the
    content was actually written, independent of when it was mined (``filed_at``).
    This restores chronology: a session from days ago keeps its real date even when
    re-mined today, instead of every drawer collapsing to ingest time. Returns None
    for formats without per-line timestamps (e.g. plain ``.md``).
    """
    path = Path(filepath)
    if path.suffix != ".jsonl":
        return None
    try:
        return max(_source_timestamps(path), key=parse_timestamp, default=None)
    except OSError:
        return None


def _drawer_ids(collection, source_file: str, wing: str, extract_mode: str, chunks: list) -> list:
    """The drawer id for each ``(room, chunk_index)`` of a file filed in ``wing``.

    An id spells the wing the drawer was first filed in, and ``wings split``
    moves a drawer by changing its metadata alone. A drawer ``wing`` already
    holds for the same room and position therefore keeps its stored id:
    recomputing it would embed and file every moved drawer again.
    """
    kept: dict = {}
    offset = 0
    try:
        while True:
            batch = collection.get(
                where={"source_file": source_file},
                limit=1000,
                offset=offset,
                include=["metadatas"],
            )
            ids = batch.get("ids") or []
            for drawer_id, meta in zip(ids, batch.get("metadatas") or []):
                meta = meta or {}
                if (
                    meta.get("wing") == wing
                    and meta.get("ingest_mode") == "convos"
                    and meta.get("extract_mode") == extract_mode
                    and meta.get("id_recipe") == ID_RECIPE
                ):
                    key = (meta.get("room"), meta.get("chunk_index"))
                    kept.setdefault(key, set()).add(drawer_id)
            if not ids:
                break
            offset += len(ids)
    except MINE_ABORTS:
        raise
    except Exception:
        # Keeping ids is only a saving; the re-file prunes what it replaces.
        logger.warning(
            "could not read the drawer ids of %r; filing it under new ones",
            source_file,
            exc_info=True,
        )
        kept.clear()
    result = []
    for room, chunk_index in chunks:
        drawer_id = make_convo_drawer_id(wing, room, source_file, extract_mode, chunk_index)
        stored = kept.get((room, chunk_index))
        if stored and drawer_id not in stored:
            drawer_id = min(stored)
        result.append(drawer_id)
    return result


def _file_chunks_locked(
    collection,
    source_file,
    chunks,
    wing,
    room,
    agent,
    extract_mode,
    authored_at=None,
    source_dir_ino=None,
    source_mtime: Optional[float] = None,
    source_metadata: Optional[dict] = None,
    transforms: str = "",
    source_encoding: str = "utf-8",
    aaak_col=None,
    palace_path: Optional[str] = None,
):
    """Lock the source file and replace its drawers in this extraction mode.

    The lock stops concurrent agents from duplicating work, and
    ``write_file_drawers`` files the fresh chunks before it drops the stale
    ones. That rebuild fires on either a normalize-version bump or a
    changed/grown source file (fingerprint differs from what's stored) --
    transcripts are not assumed immutable, since a Claude Code session keeps
    appending to its own file while active and /compact or /clear can rewrite
    one in place.

    A conversation is preserved memory: the text a rebuild overwrites or
    drops is journaled to ``palace_path``'s ``drawer_revisions.jsonl`` first,
    and the prune leaves drawers other producers filed for the same path.

    Returns (drawers_added, room_counts_delta, skipped). Raises
    ``StaleDrawerPurgeFailed`` when the stale drawers could not be removed,
    or its ``PriorTextArchiveFailed`` subclass when the prior text could not be
    journaled; the mine counts either as an error.
    """
    room_counts_delta: dict = defaultdict(int)
    with mine_lock(source_file):
        # Re-check after lock — another agent may have just finished this file
        # at the current schema/fingerprint.
        if file_already_mined(
            collection,
            source_file,
            check_mtime=True,
            extract_mode=extract_mode,
            check_source_fingerprint=True,
            wing=wing,
        ):
            return 0, room_counts_delta, True

        # One filed_at per source file so all transcript drawers share an
        # ingest timestamp. Prefer the mtime captured with the read: a fresh
        # stat here can observe an append that this pass did not ingest.
        filed_at = utc_now_iso()
        # Facts about the whole file, on each drawer and on its registry row.
        file_stamps = {"authored_at": authored_at if authored_at is not None else filed_at}
        if transforms:
            # Every drawer of a file whose parse changed its text: the
            # RFC 002 transformations it applied.
            file_stamps["transforms"] = transforms
        file_stamps.update(encoding_metadata(source_encoding))
        if source_dir_ino:
            # Which directory this transcript was read from, so ``sync``
            # can tell a neighbour in the same directory from one on a
            # volume mounted there since.
            file_stamps["source_dir_ino"] = source_dir_ino
        drawers = []
        for chunk in chunks:
            if extract_mode == "general":
                chunk_room = chunk.get("memory_type", room) or "general"
                room_counts_delta[chunk_room] += 1
            elif room is not None:
                chunk_room = room
            else:
                chunk_room = chunk.get("room") or detect_convo_room(chunk["content"])
                room_counts_delta[chunk_room] += 1
            meta = {
                "wing": wing,
                "room": chunk_room,
                "hall": _detect_hall_cached(chunk["content"]),
                "source_file": source_file,
                "chunk_index": chunk["chunk_index"],
                "added_by": agent,
                "filed_at": filed_at,
                "entities": entities_metadata(chunk["content"]),
                "ingest_mode": "convos",
                "extract_mode": extract_mode,
                "normalize_version": NORMALIZE_VERSION,
                "id_recipe": ID_RECIPE,
            }
            if extract_mode in CHUNKER_VERSIONS:
                key, version = CHUNKER_VERSIONS[extract_mode]
                meta[key] = version
            if source_mtime is not None:
                meta["source_mtime"] = source_mtime
            meta.update(source_metadata or {})
            meta.update(file_stamps)
            if "authored_at" in chunk:
                meta["authored_at"] = chunk["authored_at"] or filed_at
            drawers.append((chunk["content"], meta))
        drawer_ids = _drawer_ids(
            collection,
            source_file,
            wing,
            extract_mode,
            [(meta["room"], meta["chunk_index"]) for _, meta in drawers],
        )
        drawers = [(drawer_id, *drawer) for drawer_id, drawer in zip(drawer_ids, drawers)]
        drawers_added = write_file_drawers(
            collection,
            source_file,
            drawers,
            extract_mode=extract_mode,
            aaak_col=aaak_col,
            owner="convo",
            palace_path=palace_path,
            prune_wing=wing,
            completion=_registry_row(
                source_file, wing, agent, extract_mode, source_mtime, source_metadata, file_stamps
            ),
        )
    return drawers_added, room_counts_delta, False


def _is_ai_tool_path(path: Path) -> bool:
    """Return True when `path` lives inside a known AI-tool storage dir.

    Detected paths (exact-segment match — substrings like `.gemini-backup`
    or `.codex-archive` do NOT match):
      - any segment ``.codex`` (Codex CLI sessions / archives)
      - any segment ``.gemini`` (Gemini CLI sessions under ~/.gemini/tmp/...)
      - any segment ``.kimi-code`` (Kimi Code CLI sessions under
        ~/.kimi-code/sessions/...)
      - the consecutive segment pair ``.claude/projects`` (Claude Code).
        ``.claude`` alone is NOT matched — that is the settings/config dir,
        not a conversation source.

    Used by ``_resolve_wing`` to default the destination wing to
    ``wing_api`` when the user hasn't passed an explicit ``--wing``.
    """
    try:
        parts = path.resolve().parts
    except (OSError, RuntimeError):
        return False

    if ".codex" in parts:
        return True
    if ".gemini" in parts:
        return True
    if ".kimi-code" in parts:
        return True
    for i in range(len(parts) - 1):
        if parts[i] == ".claude" and parts[i + 1] == "projects":
            return True
    return False


def _is_kimi_code_path(path: Path) -> bool:
    """True when ``path`` lives under a ``.kimi-code`` directory."""
    try:
        return ".kimi-code" in path.resolve().parts
    except (OSError, RuntimeError):
        return ".kimi-code" in path.parts


def _is_unchanged_since_last_mine(source_file: str, mined_fingerprints: dict) -> bool:
    """Skip a complete snapshot matching the source's tracked stat fields.

    Legacy rows without a fingerprint need one re-mine. A failed stat also
    leaves the source eligible rather than trusting stale content.
    """
    fingerprint = mined_fingerprints.get(source_file)
    if fingerprint is None:
        return False
    try:
        return fingerprint == source_fingerprint(os.stat(source_file))
    except OSError:
        return False


def _target_wing(
    collection,
    source_file: str,
    wing: str,
    extract_mode: str,
    filed_wings: Optional[dict],
    reread: bool,
) -> str:
    """The wing to file one transcript into: the one it is already filed in, else ``wing``.

    ``filed_wings`` is what :func:`prefetch_mined_set` found before the first
    file, or None when the caller asked for ``wing`` itself. ``reread`` says
    other requests ran since then, and one of them may have filed this file.
    """
    if filed_wings is None:
        return wing
    if reread:
        filed_wings.pop(source_file, None)
        prefetch_mined_set(
            collection,
            extract_mode=extract_mode,
            source_files=[source_file],
            source_fingerprints=True,
            filed_wings=filed_wings,
        )
    return filed_wings.get(source_file, wing)


def _resolve_wing(convo_path: Path, wing: Optional[str]) -> str:
    """Determine the default destination wing for ``mine_convos``.

    Without an explicit ``wing`` (or with ``keep_wing``) a transcript already
    filed in another wing stays there; see :func:`_target_wing`.

    Precedence (first match wins):

      1. Explicit ``wing`` argument from the user — validated and canonicalized,
         then wins even on an AI-tool path. Empty string is treated as "no wing".
      2. AI-tool path detection — defaults to ``wing_api`` so Claude
         Code / Codex / Gemini conversations group under a single wing
         dedicated to API-sourced content.
      3. Basename fallback — sanitized via ``config.normalize_wing_name``
         (lowercase, spaces/hyphens collapsed to underscores). Shared
         single source of truth with ``cmd_init``,
         ``room_detector_local``, and ``miner.load_config`` so all
         wing-slug producers stay in sync.
    """
    from .config import canonical_wing, normalize_wing_name

    if wing:
        return canonical_wing(wing, "wing")
    if _is_ai_tool_path(convo_path):
        return "wing_api"
    return normalize_wing_name(convo_path.name)


def mine_convos(
    convo_dir: str,
    palace_path: str,
    wing: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    extract_mode: str = "exchange",
    include_subagents: bool = False,
    keep_wing: bool = False,
):
    """Mine a directory of conversation files into the palace.

    wing:
        None — a transcript already filed in some wing (by a save hook, an
               earlier mine or ``wings split``) is skipped or updated there;
               only new ones go to the default wing (see :func:`_resolve_wing`).
        name — file every transcript into that wing, as a second copy when
               another wing already holds it. That wing's copy is not touched.
    keep_wing:
        True — ``wing`` only places transcripts not filed yet, like the default
               wing. For callers that derive a wing instead of being given one.
    extract_mode:
        "exchange" — default exchange-pair chunking (Q+A = one unit)
        "general"  — general extractor: decisions, preferences, milestones, problems, emotions
    include_subagents:
        False (default) — skip Claude Code ``subagents/`` directories
        True            — also mine subagent transcripts

    The real work is in :func:`_mine_convos_impl`; this wrapper holds the
    per-palace flock around it so two concurrent ``mempalace mine --mode
    convos`` invocations against the same palace can't pile up. This
    mirrors the pattern in :func:`mempalace.miner.mine`. The lock is
    non-blocking: ``MineAlreadyRunning`` propagates to the CLI (which
    renders a holder-aware message and exits non-zero) or to in-process
    callers that expect to coexist with another writer.

    Dry-run skips the lock — it never writes to the palace and so cannot
    corrupt anything, and skipping the lock lets dry-run probes coexist
    with a live mine.

    Chunking parameters (chunk_size, min_chunk_size) are read from
    MempalaceConfig inside :func:`_mine_convos_impl` so `config.json`
    governs both this path and the project-file miner in `miner.py`.
    """
    from .miner import _cleanup_mine_pid_file

    try:
        if dry_run:
            return _mine_convos_impl(
                convo_dir,
                palace_path,
                wing=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                extract_mode=extract_mode,
                include_subagents=include_subagents,
                keep_wing=keep_wing,
            )

        with mine_palace_lock(palace_path):
            return _mine_convos_impl(
                convo_dir,
                palace_path,
                wing=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                extract_mode=extract_mode,
                include_subagents=include_subagents,
                keep_wing=keep_wing,
            )
    finally:
        _cleanup_mine_pid_file()


def _compute_hallways_for_wing_safe(wing, collection, drawers_filed, config=None):
    """Auto-populate the associative graph from the entities just mined.

    Best-effort: hallway computation must never fail an otherwise-good mine, and is
    skipped when nothing new was filed.
    """
    if drawers_filed <= 0:
        return
    from .config import MempalaceConfig
    from .hallways import WingTooLargeForHallways, compute_hallways_for_wing

    try:
        compute_hallways_for_wing(
            wing,
            col=collection,
            config=config,
            max_wing_drawers=(config or MempalaceConfig()).hallway_auto_max_wing_drawers,
        )
    except WingTooLargeForHallways as exc:
        # One line per mine: the wing, the cap setting and the rebuild command.
        print(f"  {exc}")
    except Exception as exc:
        print(f"  (hallways skipped: {exc})")


def _normalize_convo_conversations(
    filepath: Path,
    source_file: str,
    collection,
    wing: str,
    agent: str,
    extract_mode: str,
    dry_run: bool,
    source_metadata: Optional[dict] = None,
) -> Optional[tuple[list, float]]:
    """Normalize a transcript file into its individual conversations,
    registering it as filed when there's nothing worth mining. Returns None
    when the caller should skip the file (normalize failed, or the normalized
    content is only whitespace). A short transcript is still mined: the
    chunker keeps text below the min chunk size rather than dropping it.

    On success the second item is the mtime from the same ``fstat`` as the
    read. Callers stamp that value; they must not stat the file again.
    """
    if source_metadata is None:
        source_metadata = {}
    try:
        conversations, source_mtime = normalize_conversations_with_mtime(
            str(filepath), source_metadata=source_metadata
        )
        conversations = [c for c in conversations if c]
    except (OSError, UnparsedCodexTranscriptError, UnparsedKimiTranscriptError) as exc:
        # No verified snapshot was read. Keep retrying, including size-limit
        # failures: a later pass can succeed after permissions or limits change
        # even when the source metadata has not changed. Never mark it as filed.
        logger.warning("Skipping %s: %s; source remains eligible for retry", filepath, exc)
        return None
    except ValueError:
        if not dry_run:
            _register_file(
                collection, source_file, wing, agent, extract_mode, source_metadata=source_metadata
            )
        return None

    if not any(c.strip() for c in conversations):
        if not dry_run:
            _register_file(
                collection,
                source_file,
                wing,
                agent,
                extract_mode,
                source_mtime=source_mtime,
                source_metadata=source_metadata,
            )
        return None

    return conversations, source_mtime


def _print_room_counts(room_counts) -> None:
    if room_counts:
        print("\n  By room:")
        for room, count in sorted(room_counts.items(), key=lambda x: x[1], reverse=True):
            print(f"    {room:20} {count} drawers")


def _yield_and_reopen(palace_path: str, collection, dry_run: bool) -> tuple:
    """Pass a file boundary, reopening the collection if requests ran in it.

    Returns ``(collection, reopened)``.

    A request in the hub's handoff may close the backend under this handle (a
    search resets the Chroma caches after a transient index error). Reopening
    returns the cached collection when nothing closed it.
    """
    if not mine_yield_point() or dry_run:
        return collection, False
    return _open_convo_collection(palace_path, dry_run=False), True


def _open_convo_collection(
    palace_path: str,
    *,
    dry_run: bool,
):
    """Open the conversation collection without creating it during dry-run."""
    if not dry_run:
        return get_collection(palace_path)

    try:
        return get_collection(
            palace_path,
            create=False,
            read_only=True,
        )
    except PalaceNotFoundError:
        # A missing palace or uninitialized collection represents empty
        # prior state to a dry-run. Do not create either one.
        return None


def _mine_convos_impl(
    convo_dir: str,
    palace_path: str,
    wing: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    extract_mode: str = "exchange",
    include_subagents: bool = False,
    keep_wing: bool = False,
):
    from .config import MempalaceConfig

    writes_at_start = palace_write_serial()
    palace_config = MempalaceConfig(palace_path=palace_path)
    cfg_chunk_size = palace_config.chunk_size
    spellcheck = palace_config.convo_spellcheck
    # Only override convo_miner's MIN_CHUNK_SIZE when the user has set
    # min_chunk_size explicitly. min_chunk_size_explicit returns the
    # validated value or None — None keeps convo's lower 30-char floor
    # (more permissive than the 50-char project default, so short
    # exchanges aren't dropped). Using the validated accessor (not raw
    # _file_config) means a garbage/negative/bool config value can't
    # TypeError the length gate below or ValueError out of
    # chunk_exchanges and abort convo ingest.
    explicit_min = palace_config.min_chunk_size_explicit
    cfg_min_chunk_size = explicit_min if explicit_min is not None else MIN_CHUNK_SIZE

    convo_path = Path(convo_dir).expanduser().resolve()
    # Filled by the prefetch below with the wing each transcript is filed in.
    filed_wings: Optional[dict] = {} if keep_wing or not wing else None
    wing = _resolve_wing(convo_path, wing)

    files = scan_convos(convo_dir, include_subagents=include_subagents)

    print(f"\n{'=' * 55}")
    print("  MemPalace Mine -- Conversations")
    print(f"{'=' * 55}")
    kept_note = "" if filed_wings is None else " (transcripts already filed keep their wing)"
    print(f"  Wing:    {wing}{kept_note}")
    print(f"  Source:  {convo_path}")
    limit_suffix = f" (limit: {limit} new)" if limit > 0 else ""
    print(f"  Files:   {len(files)}{limit_suffix}")
    print(f"  Palace:  {palace_path}")
    if dry_run:
        print("  DRY RUN -- nothing will be filed")
    print(f"{'-' * 55}\n")

    collection = _open_convo_collection(
        palace_path,
        dry_run=dry_run,
    )
    aaak_col = None if dry_run else open_aaak_collection(palace_path)

    # Bulk pre-fetch already-mined source_file -> verified fingerprint in one
    # paginated pass instead of `len(files)` separate WHERE-source_file
    # queries. On a 150k-drawer palace each per-file query costs ~2s, so a
    # 2000-file sweep used to spend >1h just deciding to skip.
    # prefetch_mined_set() does the same decisions in a single scan; loop
    # body becomes an O(1) dict lookup + a cheap local stat comparison.
    candidate_source_files = [str(f) for f in files]
    mined_fingerprints: dict = (
        prefetch_mined_set(
            collection,
            extract_mode=extract_mode,
            source_files=candidate_source_files,
            source_fingerprints=True,
            **({"wing": wing} if filed_wings is None else {"filed_wings": filed_wings}),
        )
        if collection is not None
        else {}
    )

    total_drawers = 0
    files_mined = 0
    files_skipped = 0
    files_failed: list = []
    files_processed = 0
    room_counts = defaultdict(int)
    wing_drawers: Counter = Counter()
    requests_ran = False

    for i, filepath in enumerate(files, 1):
        collection, reopened = _yield_and_reopen(palace_path, collection, dry_run)
        requests_ran = requests_ran or reopened
        files_processed = i
        source_file = str(filepath)

        try:
            # Skip only if already filed at the current NORMALIZE_VERSION AND
            # unchanged on disk since. Transcripts are NOT assumed immutable:
            # a Claude Code session keeps appending to the same file while
            # active, and /compact or /clear can rewrite one in place -- so
            # "we've seen this source_file before" alone is not sufficient.
            # Falling through re-mines: _file_chunks_locked drops this
            # source_file's stale drawers once the fresh ones are filed, so
            # this never leaves duplicates behind.
            if _is_unchanged_since_last_mine(source_file, mined_fingerprints):
                files_skipped += 1
                continue

            try:
                if not _is_regular_source_file(filepath, Path(convo_dir).expanduser().resolve()):
                    files_skipped += 1
                    continue
            except OSError as exc:
                # Unreadable since the scan. Same contract as a failed read:
                # warn, keep it eligible for retry, never count it as filed.
                logger.warning("Skipping %s: %s; source remains eligible for retry", filepath, exc)
                continue

            file_wing = _target_wing(
                collection, source_file, wing, extract_mode, filed_wings, requests_ran
            )
            wing_note = f" -> {file_wing}" if file_wing != wing else ""
            source_metadata: dict = {}
            with recording_transforms(spellcheck=spellcheck) as normalize_run:
                normalized = _normalize_convo_conversations(
                    filepath,
                    source_file,
                    collection,
                    file_wing,
                    agent,
                    extract_mode,
                    dry_run,
                    source_metadata=source_metadata,
                )
            if normalized is None:
                continue
            conversations, source_mtime = normalized

            # Each file keeps its own drawers even when another file holds the
            # same conversation: dropping the copy would hide it from anything
            # scoped to this source.
            content = "\n\n".join(conversations)

            # Chunk — either exchange pairs or general extraction
            if extract_mode == "general":
                from .general_extractor import extract_memories

                chunks = extract_memories(content, chunk_size=cfg_chunk_size)
                # Each chunk already has memory_type; use it as the room name
            else:
                chunks = chunk_exchanges(
                    content,
                    chunk_size=cfg_chunk_size,
                    min_chunk_size=cfg_min_chunk_size,
                )
                _date_chunks(chunks, normalize_run.exchange_times)

            if not chunks:
                if not dry_run:
                    _register_file(
                        collection,
                        source_file,
                        file_wing,
                        agent,
                        extract_mode,
                        source_mtime=source_mtime,
                        source_metadata=source_metadata,
                    )
                continue

            # Classify each chunk into its own room rather than scoring only the
            # file's opening characters and collapsing the whole transcript.
            room = None
            if extract_mode != "general":
                for chunk in chunks:
                    chunk.setdefault("room", detect_convo_room(chunk["content"]))

            if dry_run:
                room_key = "memory_type" if extract_mode == "general" else "room"
                label = "memories" if extract_mode == "general" else "drawers"
                type_counts = Counter(c.get(room_key, "general") for c in chunks)
                types_str = ", ".join(f"{t}:{n}" for t, n in type_counts.most_common())
                print(
                    f"    [DRY RUN] {filepath.name} -> {len(chunks)} {label} ({types_str}){wing_note}"
                )
                for t, n in type_counts.items():
                    room_counts[t] += n
                total_drawers += len(chunks)
                files_mined += 1
                if limit > 0 and files_mined >= limit:
                    break
                continue

            # Lock + file fresh chunks + drop stale ones. Lock serializes
            # concurrent agents; the prune removes pre-v2 drawers so the schema
            # bump applies. A failed prune raises into the per-file handler.
            drawers_added, room_delta, skipped = _file_chunks_locked(
                collection,
                source_file,
                chunks,
                file_wing,
                room,
                agent,
                extract_mode,
                authored_at=_extract_authored_at(filepath),
                source_dir_ino=source_directory_identity(filepath),
                source_mtime=source_mtime,
                source_metadata=source_metadata,
                transforms=normalize_run.transforms,
                source_encoding=normalize_run.encoding,
                aaak_col=aaak_col,
                palace_path=palace_path,
            )
            if skipped:
                files_skipped += 1
                continue
            for r, n in room_delta.items():
                room_counts[r] += n

            total_drawers += drawers_added
            wing_drawers[file_wing] += drawers_added
            files_mined += 1
            print(f"  + [{i:4}/{len(files)}] {filepath.name[:50]:50} +{drawers_added}{wing_note}")
            if limit > 0 and files_mined >= limit:
                break
        except MINE_ABORTS:
            raise
        except Exception as exc:
            files_failed.append(source_file)
            print(f"  ! [error] {filepath.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue

    if not dry_run:
        # Compute hallways before the FTS5 validation: the latter opens a direct sqlite
        # connection to the Chroma DB, which can invalidate the live collection handle on
        # some Chroma builds and make the hallway fetch fail.
        for filed_wing, filed in wing_drawers.items():
            _compute_hallways_for_wing_safe(filed_wing, collection, filed, config=palace_config)
        _validate_palace_fts5_after_mine(palace_path, writes_since=writes_at_start)

    print(f"\n{'=' * 55}")
    print("  Done.")
    print(f"  Files processed: {files_processed - files_skipped - len(files_failed)}")
    print_files_failed(files_failed)
    print(f"  Files skipped (already filed): {files_skipped}")
    print(f"  Drawers filed: {total_drawers}")
    _print_room_counts(room_counts)
    print('\n  Next: mempalace search "what you\'re looking for"')
    print(f"{'=' * 55}\n")
    # After the summary, so the operator still sees what was filed.
    raise_if_files_failed(files_failed, files_processed)
