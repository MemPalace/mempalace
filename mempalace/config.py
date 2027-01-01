"""
MemPalace configuration system.

Priority: env vars > config file > defaults.

The default config directory is resolved by ``paths.config_dir`` (XDG with
back-compat for existing ``~/.mempalace`` installs).
"""

import hashlib
import json
import logging
import os
import re
import sys
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from . import fsio, paths
from ._env import env_flag, env_float, env_int, env_str, parse_bool, parse_number
from ._once import first_time
from .secret_env import read_secret_env
from .write_routing import (
    ResolvedWriteRoutingPolicy,
    RoutingPolicyCandidate,
    WriteRoutingError,
    WriteRoutingPolicy,
    resolve_write_routing_policy,
)

# ── Input validation ──────────────────────────────────────────────────────────
# Shared sanitizers for wing/room/entity names. Prevents path traversal,
# excessively long strings, and special characters that could cause issues
# in file paths, SQLite, or ChromaDB metadata.

MAX_NAME_LENGTH = 128
_SAFE_NAME_RE = re.compile(r"^(?:[^\W_]|[^\W_][\w .'-]{0,126}[^\W_])$")

# MCP clients (e.g. Claude Desktop, WorkBuddy) occasionally relay lone UTF-16
# surrogates (U+D800–U+DFFF) when proxying binary-in-Unicode or corrupted
# clipboard input. Python's ``str.encode('utf-8')`` raises on these, which
# crashes ChromaDB add/upsert with -32000.
_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def strip_lone_surrogates(text: str) -> str:
    """Replace lone UTF-16 surrogates with U+FFFD so the string is legal UTF-8."""
    return _LONE_SURROGATE_RE.sub("�", text)


def normalize_wing_name(name: str) -> str:
    """The one wing slug for a project, directory, or agent name.

    Every producer (``init``, the miners, the hooks of every harness, the
    diary) slugs through here, so a project lands in one wing whichever
    tool filed it. Lower-cases, turns spaces and hyphens into ``_``, maps
    any other character ``sanitize_name`` would reject to ``_`` (keeping
    ``.`` and ``'``), collapses ``..``, and trims edge separators so a
    path-encoded dirname like ``-home-user-proj`` yields ``home_user_proj``.
    The length cap keeps ``wing_<slug>`` within ``sanitize_name``'s limit.
    Returns ``""`` when nothing is left; callers pick their own fallback.
    """
    slug = name.lower().replace(" ", "_").replace("-", "_")
    slug = re.sub(r"[^\w.']+", "_", slug)
    slug = re.sub(r"\.{2,}", ".", slug)
    return slug[:120].strip("_.'")


def canonical_wing(value: str, field_name: str = "wing") -> str:
    """Validate and canonicalize a wing to the canonical miner/graph slug.

    Validates input through ``sanitize_name`` first so path traversal,
    null bytes, overlong names, and illegal characters raise the standard
    ``ValueError``, then normalizes valid names via ``normalize_wing_name``
    (lower-casing and collapsing spaces and hyphens to ``_``).
    """
    validated = sanitize_name(value, field_name)
    return sanitize_name(normalize_wing_name(validated), field_name)


# Where a session started in the home directory files (see hooks_cli).
WORKSTATION_WINGS = frozenset({"mac_workstation", "windows_workstation", "linux_workstation"})


def _cursor_wing_slug(name: str) -> str:
    """The slug the Cursor hooks used before 3.10: every byte outside
    ``[a-z0-9_-]`` became ``_``, runs squeezed, edges trimmed."""
    raw = name.encode("utf-8")
    slug = re.sub(rb"[^a-z0-9_-]", b"_", raw.lower()).decode("ascii")
    return re.sub(r"_+", "_", slug).strip("_")


def wing_aliases(wing: str, known=()) -> list:
    """Wing names under which drawers for ``wing``'s project may be stored.

    Earlier releases slugged projects differently per tool: the Claude Code
    and Antigravity hooks filed diaries (and Antigravity transcripts) under
    ``wing_<slug>``, the Cursor hooks kept hyphens and turned every other
    byte outside ``[a-z0-9_-]`` into ``_``, ingest kept characters such as
    ``+``, and a session in the home directory filed its diary under
    ``wing_<user>``. Existing drawers are never re-keyed, so a wing filter
    matches every one of those spellings: the name as given, its current
    slug with and without the ``wing_`` prefix, the slug with hyphens, the
    Cursor rule applied to both, and the old home diary wing for a
    workstation wing. ``known`` (the palace's wing names) adds every stored
    wing whose name slugs to the same thing. The name as given comes first.
    """
    bare = wing[len("wing_") :] if wing.startswith("wing_") else wing
    slug = normalize_wing_name(bare)
    hyphens = slug.replace("_", "-")
    variants = [slug, hyphens]
    # Only when every word keeps a character: `日本_api` was never `api`.
    if all(_cursor_wing_slug(word) for word in re.split(r"[_-]", slug) if word):
        variants += [_cursor_wing_slug(slug), _cursor_wing_slug(hyphens)]
    names = [wing]
    for variant in variants:
        if not variant:
            continue
        for name in (variant, f"wing_{variant}"):
            if name not in names:
                names.append(name)
    if slug in WORKSTATION_WINGS:
        home = normalize_wing_name(Path.home().name)
        if home and f"wing_{home}" not in names:
            names.append(f"wing_{home}")
    if slug:
        for name in sorted(known):
            if name in names or not isinstance(name, str):
                continue
            # Slug first: `wing-c++` only shows its prefix once slugged.
            stored = normalize_wing_name(name)
            if stored.removeprefix("wing_") == slug:
                names.append(name)
    return names


def sanitize_name(value: str, field_name: str = "name") -> str:
    """Validate and sanitize a wing/room/entity name.

    Raises ValueError if the name is invalid.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")

    value = value.strip()

    if len(value) > MAX_NAME_LENGTH:
        raise ValueError(f"{field_name} exceeds maximum length of {MAX_NAME_LENGTH} characters")

    # Block path traversal
    if ".." in value or "/" in value or "\\" in value:
        raise ValueError(f"{field_name} contains invalid path characters")

    # Block null bytes
    if "\x00" in value:
        raise ValueError(f"{field_name} contains null bytes")

    # Enforce safe character set
    if not _SAFE_NAME_RE.match(value):
        raise ValueError(f"{field_name} contains invalid characters")

    return value


def sanitize_kg_value(value: str, field_name: str = "value") -> str:
    """Validate a knowledge-graph entity name (subject or object).

    More permissive than sanitize_name — allows punctuation like commas,
    colons, and parentheses that are common in natural-language KG values.
    Only blocks null bytes and over-length strings.

    Not used for wing/room names (which have filesystem constraints) or
    predicates (which should be simple relationship identifiers).
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")

    value = value.strip()

    if len(value) > MAX_NAME_LENGTH:
        raise ValueError(f"{field_name} exceeds maximum length of {MAX_NAME_LENGTH} characters")

    if "\x00" in value:
        raise ValueError(f"{field_name} contains null bytes")

    return strip_lone_surrogates(value)


def sanitize_kg_lookup(value: str, field_name: str = "value") -> str:
    """Validate a knowledge-graph value that is only looked up, not created.

    For arguments that name an already-stored subject or object (query,
    invalidate, supersede's old value, timeline). Such a value may predate
    the length cap or have been written by a path that skips it, so it must
    stay addressable: same checks as sanitize_kg_value but with no length
    limit. Names that are being written still go through sanitize_kg_value.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")

    value = value.strip()

    if "\x00" in value:
        raise ValueError(f"{field_name} contains null bytes")

    return strip_lone_surrogates(value)


# ISO-8601 temporal validator for knowledge-graph temporal parameters
# (as_of, valid_from, valid_to, ended).
#
# The KG stores temporal values as TEXT. Lexicographic comparisons are only
# safe when datetime values use one canonical shape. Accept full dates for
# legacy compatibility and exact UTC datetimes for sub-day precision.
#
# Accepted:
#   YYYY-MM-DD
#   YYYY-MM-DDTHH:MM:SSZ
#   YYYY-MM-DDTHH:MM:SS+00:00  (normalized to ...Z)
#
# Rejected:
#   partial dates, naive datetimes, non-UTC timezone offsets, fractional
#   seconds, and SQLite-style space-separated datetimes.
_ISO_DATE_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$")

_ISO_UTC_DATETIME_RE = re.compile(
    r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:Z|\+00:00)$"
)


def _validate_iso_temporal_calendar(value: str) -> None:
    """Reject impossible calendar values after regex shape validation."""

    if _ISO_DATE_RE.match(value):
        date.fromisoformat(value)
        return

    if _ISO_UTC_DATETIME_RE.match(value):
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return

    raise ValueError


def sanitize_iso_temporal(value, field_name: str = "date"):
    """Validate an ISO-8601 date or canonical UTC datetime string.

    Accepts ``None`` and ``""`` as pass-through values.

    Accepted non-empty string forms:

    - ``YYYY-MM-DD``
    - ``YYYY-MM-DDTHH:MM:SSZ``
    - ``YYYY-MM-DDTHH:MM:SS+00:00`` normalized to ``...Z``

    Partial dates are rejected because KG queries compare TEXT temporal values.
    Non-canonical datetime forms are rejected because mixed temporal string
    formats can silently return wrong KG query results.
    """

    if value is None or value == "":
        return value
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")

    value = value.strip()

    try:
        _validate_iso_temporal_calendar(value)
    except ValueError:
        raise ValueError(
            f"{field_name}={value!r} is not a valid ISO-8601 date or UTC datetime "
            "(expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ)"
        ) from None

    if value.endswith("+00:00"):
        value = f"{value[:-6]}Z"

    return value


def sanitize_content(value: str, max_length: int = 100_000) -> str:
    """Validate drawer/diary content length."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("content must be a non-empty string")
    if len(value) > max_length:
        raise ValueError(f"content exceeds maximum length of {max_length} characters")
    if "\x00" in value:
        raise ValueError("content contains null bytes")
    return strip_lone_surrogates(value)


# The config directory lives in paths.py; this name is kept for importers.
_default_config_dir = paths.config_dir

# DEPRECATED: kept only for backward compatibility with external importers.
# This constant is frozen at the legacy location and is NOT XDG-aware — prefer
# MempalaceConfig().palace_path in new code.
DEFAULT_PALACE_PATH = paths.default_palace_path()
DEFAULT_COLLECTION_NAME = "mempalace_drawers"
DEFAULT_BACKEND = "chroma"
DEFAULT_EMBEDDINGGEMMA2_REVISION = "914f7f89142e33e77833254d9c9b90c3cef7303b"
logger = logging.getLogger(__name__)
_EMBEDDINGGEMMA2_DIMENSIONS = frozenset({768, 512, 256, 128})
# Upper bound for embeddinggemma2_batch_size: larger values are almost
# certainly a typo and would allocate far beyond any GPU's memory.
_EMBEDDINGGEMMA2_MAX_BATCH_SIZE = 1024
_EMBEDDINGGEMMA2_MODALITIES = frozenset({"text", "text+vision", "text+audio", "all"})
# ChromaDB writes its SQLite store under exactly this filename inside the
# palace directory. It is the artifact the canonical-leaf normalisation uses
# for sibling detection; see ``canonical_palace_path``.
_CHROMA_SQLITE_NAME = "chroma.sqlite3"
DEFAULT_MILVUS_CONSISTENCY_LEVEL = "Strong"
_MILVUS_CONSISTENCY_LEVELS = {
    "strong": "Strong",
    "session": "Session",
    "bounded": "Bounded",
    "eventually": "Eventually",
}

# How many timestamped palace backups to retain before the oldest are
# pruned. Applies to the accumulating backups written by ``mempalace
# migrate`` and ``mempalace repair max-seq-id`` — see
# ``MempalaceConfig.max_backups``.
DEFAULT_MAX_BACKUPS = 10

# Weights for the hybrid re-rank blend (vector embedding-similarity vs BM25
# lexical) in ``searcher._hybrid_rank``. These were the function's hardcoded
# defaults; surfaced as config so users can retune the blend without patching
# site-packages.
DEFAULT_HYBRID_VECTOR_WEIGHT = 0.6
DEFAULT_HYBRID_BM25_WEIGHT = 0.4
DEFAULT_HYBRID_RANK_FUSION = "weighted_linear"
_HYBRID_RANK_FUSIONS = frozenset({"weighted_linear", "rrf"})


class InvalidHybridRankFusionError(ValueError):
    """``hybrid_rank_fusion`` / ``MEMPALACE_HYBRID_FUSION`` names no strategy.

    Raised rather than falling back: someone who set ``rrf`` and misspelled it
    would otherwise get the default ranking with nothing telling them so.
    """


def normalize_milvus_consistency_level(value) -> str:
    raw = str(value).strip() if value else DEFAULT_MILVUS_CONSISTENCY_LEVEL
    normalized = _MILVUS_CONSISTENCY_LEVELS.get(raw.lower())
    if normalized:
        return normalized
    allowed = ", ".join(_MILVUS_CONSISTENCY_LEVELS.values())
    raise ValueError(f"milvus_consistency_level must be one of: {allowed}")


def sqlite_read_uri(db_path: str) -> str:
    """Return a read-only ``file:`` URI for ``sqlite3.connect(..., uri=True)``.

    A bare ``f"file:{db_path}?mode=ro"`` mis-parses paths containing spaces or
    other URI-reserved characters — common in real home directories (a Windows
    user folder like ``First Last``, many macOS paths). ``pathname2url``
    percent-encodes the path and normalizes separators so the database opens on
    every platform.
    """
    from urllib.request import pathname2url

    db_path = os.fspath(db_path)
    return f"file:{pathname2url(db_path)}?mode=ro"


def _is_wal_without_sidecars(db_path: str) -> bool:
    """True for a WAL database whose ``-wal``/``-shm`` sidecars are both absent.

    Byte 18 of the SQLite header is the file format write version: 1 for a
    rollback journal, 2 for WAL. Reading it costs one open and answers the
    question a connection cannot answer without already being usable.
    """
    if os.path.exists(f"{db_path}-shm") or os.path.exists(f"{db_path}-wal"):
        return False
    try:
        with open(db_path, "rb") as handle:
            header = handle.read(19)
    except OSError:
        # Unreadable for another reason; let the normal open report it.
        return False
    return len(header) == 19 and header[:16] == b"SQLite format 3\x00" and header[18] == 2


def connect_sqlite_read(
    db_path: str, *, timeout: "float | None" = None, check_same_thread: bool = True
):
    """Open ``db_path`` for reading, and keep reading when ``mode=ro`` cannot.

    A WAL database whose ``-wal`` and ``-shm`` sidecars are absent cannot be
    read through a read-only connection on every SQLite build: Apple's system
    library, which CPython links on macOS, accepts the connect and then fails
    the first statement with ``SQLITE_CANTOPEN``, because a read-only
    connection may not create the shared-memory index that WAL needs. The
    sidecars are absent exactly when nothing holds the palace open, which is
    the ordinary state before this process opens chroma, so a healthy palace
    came back as unreadable and the integrity gate refused every tool.

    Only that case takes a normal open, which creates the sidecars the
    read-only connection may not and takes SQLite's usual locks. ``immutable=1``
    would also open, but it disables locking and can read a torn page set from
    under a live writer, so it is not a substitute. Everything else keeps the
    read-only connection it had.
    """
    import sqlite3

    kwargs = {} if timeout is None else {"timeout": timeout}
    if not check_same_thread:
        kwargs["check_same_thread"] = False
    if _is_wal_without_sidecars(db_path):
        return sqlite3.connect(os.fspath(db_path), **kwargs)
    return sqlite3.connect(sqlite_read_uri(db_path), uri=True, **kwargs)


# Locations for which the split-brain warning has already been emitted in
# this process. Resolution can run on hot paths, so the warning must stay a
# one-shot per location pair instead of a log flood.
_SPLIT_BRAIN_WARNED: set = set()


def _chroma_store_has_rows(db_path: str) -> bool:
    """Whether ``db_path`` is a ChromaDB store holding at least one row.

    Presence alone does not settle the leaf question: a valid but empty
    ``chroma.sqlite3`` at the configured path and a populated one in a child
    is a split brain, and the store holding data is the palace. The probe
    counts rows through a read-only connection. A file that exists but
    cannot be read counts as holding rows, so an unverifiable store is never
    passed over for another one — the same conservative rule the
    knowledge-graph probe in :mod:`mempalace.paths` uses.
    """
    import sqlite3

    if not os.path.isfile(db_path):
        return False
    try:
        conn = connect_sqlite_read(db_path)
    except sqlite3.Error:
        # Exists but cannot be opened read-only: treat as holding rows.
        return True
    try:
        row = conn.execute("SELECT EXISTS (SELECT 1 FROM embeddings)").fetchone()
    except sqlite3.OperationalError:
        # No embeddings table: not a ChromaDB store, nothing to preserve.
        return False
    except sqlite3.Error:
        # Corrupt or otherwise unreadable: treat as holding rows (safe side).
        return True
    finally:
        conn.close()
    return bool(row and row[0])


def _child_leaves(base, join, listdir, isdir, isfile):
    """Immediate subdirectories of ``base`` holding a ChromaDB store file."""
    try:
        entries = listdir(base)
    except OSError:
        # Not a directory yet (first-run palace) or unreadable: nothing to
        # re-point to; the caller falls through and creates the store.
        return []
    return [
        join(base, name)
        for name in entries
        if isdir(join(base, name)) and isfile(join(base, name, _CHROMA_SQLITE_NAME))
    ]


def canonical_palace_path(palace_path: str) -> str:
    return _resolve_palace_leaf(palace_path)


def _resolve_palace_leaf(palace_path: str, _os=None, _pathmod=None) -> str:
    """Return the canonical *leaf* palace directory for ``palace_path``.

    A palace is the single directory that holds the ChromaDB SQLite store
    (``chroma.sqlite3``). When a caller names a *parent* directory whose
    children each hold their own store — the ``--palace`` flag, a
    ``config.json`` entry, or the ``MEMPALACE_PALACE_PATH`` env var —
    resolving to the parent silently opens an **empty** reader database while
    the real corpus lives in one of the child leaves. That is the reader/
    writer split-brain: ``mine`` may have written to the child (via a CLI env
    var that landed there) while ``search`` opens the parent and sees nothing.

    The resolution rules, checked in order:

    1. ``palace_path`` itself holds a store **with rows** — it already **is**
       the live leaf — return it unchanged. A store holding data is never
       second-guessed.
    2. ``palace_path`` holds an **empty** store (valid schema, zero rows) and
       exactly one immediate child holds a store with rows — return that
       child, and log a one-shot warning naming both locations. That is the
       split-brain case: the configured parent is an empty placeholder and
       the populated child is the intended palace.
    3. ``palace_path`` holds an empty store and zero or several children hold
       data — return ``palace_path`` unchanged. Genuinely ambiguous; never
       re-point to a guessed sibling. (A warning is logged when several do.)
    4. ``palace_path`` holds no store at all: exactly one immediate child
       holds a store — return that child, which is unambiguously the intended
       palace. Otherwise return ``palace_path`` unchanged (not yet
       initialised, or ambiguous).

    The row probe reads through a read-only connection and is tolerant of
    unreadable or non-Chroma files (they count as holding rows, so a store is
    never passed over for another one). It runs at resolution time only —
    callers that resolve on a hot path are expected to cache the result per
    config instance.

    This keeps the invariant "the reader opens the same store the writer
    wrote to" in one place, so every consumer of ``palace_path`` benefits.

    The ``_os`` / ``_pathmod`` overloads exist solely so the resolution logic
    can be exercised against a Windows path flavour (``ntpath`` + fake FS
    predicates) from a non-Windows host — see the cross-platform tests. They
    default to the native OS modules, so every runtime consumer is unchanged.
    The row probe always uses the native OS (fake-FS test paths are not real
    files), which is why a fake store file counts as "empty" there.
    """
    if _pathmod is None:
        import os as _native_os

        _os = _native_os
        _pathmod = _native_os.path
    abspath = _pathmod.abspath
    expanduser = _pathmod.expanduser
    join = _pathmod.join
    listdir = _os.listdir
    isdir = _os.path.isdir
    isfile = _os.path.isfile

    base = abspath(expanduser(palace_path))
    if isfile(join(base, _CHROMA_SQLITE_NAME)):
        if _chroma_store_has_rows(join(base, _CHROMA_SQLITE_NAME)):
            # The configured path itself is a live store — never second-guess it.
            return base
        # The configured path holds an EMPTY store: a reader opening it sees
        # nothing while the corpus may sit in a child. Prefer the one child
        # that actually holds data, and say so once instead of picking
        # silently (rule 2 above).
        leaves = _child_leaves(base, join, listdir, isdir, isfile)
        populated = [
            leaf for leaf in leaves if _chroma_store_has_rows(join(leaf, _CHROMA_SQLITE_NAME))
        ]
        if len(populated) == 1:
            leaf = populated[0]
            if (base, leaf) not in _SPLIT_BRAIN_WARNED:
                _SPLIT_BRAIN_WARNED.add((base, leaf))
                logger.warning(
                    "palace_path points at %s, which holds an empty ChromaDB "
                    "store, while %s holds the data; opening %s. The two "
                    "locations are separate palaces and will not be merged.",
                    base,
                    leaf,
                    leaf,
                )
            return leaf
        if populated:
            key = (base, tuple(populated))
            if key not in _SPLIT_BRAIN_WARNED:
                _SPLIT_BRAIN_WARNED.add(key)
                logger.warning(
                    "palace_path points at %s, which holds an empty ChromaDB "
                    "store, and several children hold data (%s); using %s "
                    "without re-pointing. Decide which palace is the real one "
                    "to avoid split-brain.",
                    base,
                    ", ".join(populated),
                    base,
                )
            return base
        return base
    leaves = _child_leaves(base, join, listdir, isdir, isfile)
    if len(leaves) == 1:
        return leaves[0]
    return base


@lru_cache(maxsize=1)
def get_configured_collection_name() -> str:
    """Return the configured drawer collection name without repeated config-file reads."""
    return MempalaceConfig().collection_name


# Single source of truth for chunking defaults. ``mempalace.miner``
# imports these so the legacy module-level ``CHUNK_SIZE`` /
# ``CHUNK_OVERLAP`` / ``MIN_CHUNK_SIZE`` constants stay in sync with
# ``MempalaceConfig.chunk_*``. Putting them here (not in miner.py) keeps
# the config layer self-contained and avoids circular imports.
DEFAULT_CHUNK_SIZE = 800
DEFAULT_CHUNK_OVERLAP = 100
DEFAULT_MIN_CHUNK_SIZE = 50

DEFAULT_HALL_KEYWORDS = {
    "emotions": [
        "scared",
        "afraid",
        "worried",
        "happy",
        "sad",
        "love",
        "hate",
        "feel",
        "cry",
        "tears",
    ],
    "consciousness": [
        "consciousness",
        "conscious",
        "aware",
        "real",
        "genuine",
        "soul",
        "exist",
        "alive",
    ],
    "memory": ["memory", "remember", "forget", "recall", "archive", "palace", "store"],
    "technical": [
        "code",
        "python",
        "script",
        "bug",
        "error",
        "function",
        "api",
        "database",
        "server",
    ],
    "identity": ["identity", "name", "who am i", "persona", "self"],
    "family": [
        "family",
        "kids",
        "children",
        "daughter",
        "son",
        "parent",
        "mother",
        "father",
    ],
    "creative": [
        "game",
        "gameplay",
        "player",
        "app",
        "design",
        "art",
        "music",
        "story",
    ],
}


def _make_config_dir(directory: Path) -> None:
    """Create the config directory, restricted to the owner when this call makes it.

    ``mkdir(mode=...)`` is masked by the umask, so the mode is set afterwards,
    and only on a directory this call created: the config written here holds
    the user's ``people_map``, while a directory that was already there has
    whatever the user gave it and is not this function's to change. That is
    narrower than ``init()``, which sets the mode on an existing directory too.

    Raises whatever stopped it, which is what ``develop`` did: three setters
    and ``save_people_map`` created the directory outside any ``try``, so a
    directory they could not make came out as ``PermissionError``. Only
    ``set_hook_setting`` did not create it at all and returned instead, which
    is what ``tool_hook_settings`` relies on, and that one still returns: it
    reaches this through the writer, where the error becomes a message.
    """
    existed = directory.is_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if not existed:
        try:
            directory.chmod(0o700)
        except (OSError, NotImplementedError):
            pass  # Windows has no Unix permission bits; init() tolerates this too.


def _json_type_name(value) -> str:
    """Name a decoded JSON value by its JSON type, for messages."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def _warn_unusable_config_once(config_file: Path, problem: str) -> None:
    """Say on stderr that ``config_file`` is being ignored, once per process.

    MempalaceConfig is built many times per process (CLI, MCP, hooks, search),
    and one unusable file should be one line on stderr, not one per construction.
    """
    if not first_time("config", "unusable", str(config_file), problem):
        return
    print(
        f"  ! {config_file} {problem}; ignoring it and using default settings. "
        "Fix or remove it; the next settings write keeps it aside and starts a new one.",
        file=sys.stderr,
    )


class MempalaceConfig:
    """Configuration manager for MemPalace.

    Load order: env vars > config file > defaults.
    """

    def __init__(self, config_dir=None, palace_path=None):
        """Initialize config.

        Args:
            config_dir: Override config directory (useful for testing).
                        Defaults to the XDG-aware base directory — see
                        _default_config_dir() for the resolution order.
            palace_path: Explicit palace data directory. This is primarily
                         used by CLI operations that received ``--palace``;
                         it takes precedence over environment and file config.
        """
        self._config_dir = Path(config_dir).expanduser() if config_dir else _default_config_dir()
        self._config_file = self._config_dir / "config.json"
        self._people_map_file = self._config_dir / "people_map.json"
        self._palace_path_override = (
            os.path.abspath(os.path.expanduser(str(palace_path)))
            if palace_path is not None
            else None
        )
        self._file_config = {}
        # Instance cache for the canonicalised ``palace_path`` resolution
        # ``None`` = not yet resolved; otherwise the
        # (source_path, canonical_leaf) pair. Seeded here, cleared by
        # ``_persist_file_config``. See the ``palace_path`` property for the
        # full caching / invalidation contract.
        self._palace_path_cache = None
        # What this process established about the file on disk, which decides
        # what the first setter is allowed to do with it. The defaults below
        # apply either way, as they always did, but they stop being written
        # over a file nobody read.
        #   "absent"   nothing resolved under that name
        #   "read"     this is its content
        #   "unparsed" it was read and is not a JSON object: a truncated write
        #              or a hand-edit that lost a brace lands here, and the
        #              first setter renames it aside before writing
        #   "unread"   it is there and could not be read at all, a permission
        #              bit or a directory at that name, and the first setter
        #              declines rather than writing defaults into it
        self._file_config_state = "absent"
        self._file_config_error = None
        # Why an "unparsed" file was set aside, for the warnings below.
        self._file_config_problem = None
        try:
            raw = self._config_file.read_bytes()
        except FileNotFoundError:
            raw = None
        except OSError as exc:
            # Present, or unreachable: not proven absent, so not ours to lose.
            # A permission bit, a directory at that name, a symlink loop and a
            # share that stopped answering all arrive here, and the setter's
            # message names which one rather than guessing at permissions.
            raw = None
            self._file_config_state = "unread"
            self._file_config_error = exc
        if raw is not None:
            try:
                # ``utf-8-sig`` rather than ``utf-8``: a BOM is what a
                # Windows editor leaves on an otherwise valid config, and
                # ``json.loads`` on bytes accepts one, so decoding by hand has
                # to accept it too.
                loaded = json.loads(raw.decode("utf-8-sig"))
            except ValueError:
                # JSONDecodeError and UnicodeDecodeError are both ValueErrors:
                # text that is not JSON, and bytes that are not UTF-8.
                self._file_config_state = "unparsed"
                self._file_config_problem = "does not parse"
            else:
                if isinstance(loaded, dict):
                    self._file_config = loaded
                    self._file_config_state = "read"
                else:
                    # Valid JSON whose top level is not an object (``null``,
                    # ``[]``, ``"x"``, ``42``, ``true``). Every setting reads
                    # it through ``.get()``, so it is treated exactly like a
                    # file that does not parse: defaults now, kept aside by
                    # the first setter.
                    self._file_config_state = "unparsed"
                    self._file_config_problem = (
                        f"is a JSON {_json_type_name(loaded)}, not an object"
                    )
            if self._file_config_state == "unparsed":
                _warn_unusable_config_once(self._config_file, self._file_config_problem)

    @property
    def search_config_fingerprint(self) -> str:
        """Stable digest of the effective search configuration for this process.

        A long-running Hub keeps this configuration snapshot and may also keep
        a collection opened from it.  CLI search forwarding compares this
        digest with a freshly loaded config so a changed ``config.json`` falls
        back to the direct path instead of querying stale Hub state.

        Hash only resolved settings that affect the currently selected search
        backend, as listed in ``hub_client.SEARCH_SETTINGS``.  This detects
        relevant file edits and Hub-start environment overrides without
        treating hook/UI settings or inactive-backend values as stale search
        state.  The digest keeps secrets out of the registry.
        """
        try:
            # Match the backend selection used by palace.get_collection(),
            # including artifact auto-detection for an existing palace.
            from .palace import resolve_backend_name

            backend = resolve_backend_name(self.palace_path)
            backend_resolution_error = None
        except Exception as exc:  # noqa: BLE001 - fingerprint must remain total
            # A mismatched or otherwise invalid palace still needs a stable
            # digest so the Hub gate can fall back to the direct path, where
            # normal backend opening reports the actionable error.
            backend = self.backend
            backend_resolution_error = f"{type(exc).__name__}: {exc}"
        from .embedding import UnknownEmbeddingModelError

        embedding_model_error = None
        try:
            embedding_model = self.embedding_model
        except UnknownEmbeddingModelError as exc:
            # Same contract as the backend: stay total and let the direct path
            # report the misspelled model.
            embedding_model = self._configured_embedding_model()
            embedding_model_error = f"{type(exc).__name__}: {exc}"
        from .hub_client import SEARCH_SETTINGS, search_setting_in_scope

        effective = {"backend": backend, "embedding_model": embedding_model}
        if backend_resolution_error is not None:
            effective["backend_resolution_error"] = backend_resolution_error
        if embedding_model_error is not None:
            effective["embedding_model_error"] = embedding_model_error
        for attr, _env_names, scope in SEARCH_SETTINGS:
            if not search_setting_in_scope(scope, backend, embedding_model):
                continue
            try:
                effective[attr] = getattr(self, attr)
            except (TypeError, ValueError) as exc:
                # An invalid value still needs a stable digest; the backend or
                # embedder reports it if the search reaches them, and the
                # fingerprint must never crash the CLI before the direct-path
                # fallback is chosen.
                effective[f"{attr}_error"] = f"{type(exc).__name__}: {exc}"
        payload = json.dumps(
            effective, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _persist_file_config(self):
        """Write ``_file_config`` to ``config.json``, keeping what it replaces.

        A file this process never read is renamed aside first, so a setter
        called on defaults cannot be the last word on settings nobody could
        read. The write itself goes through a temporary file, because
        truncating the config and serializing into it afterwards is what
        produced the unreadable files in the first place.
        """
        if self._file_config_state == "unread":
            # The file is there and this process could not open it. Its
            # contents are still whatever they are; the settings in memory are
            # this session's defaults, and writing them here is how a
            # permission bit or an absent volume turns into a lost config.
            print(
                f"  ! Not writing {self._config_file}: it exists and could not be read "
                f"({self._file_config_error}), so it is not overwritten. Move it aside "
                "or fix what is in its way.",
                file=sys.stderr,
            )
            return
        try:
            _make_config_dir(self._config_dir)
        except OSError as exc:
            print(
                f"  ! Could not create {self._config_dir} ({exc}), so "
                f"{self._config_file.name} was not written",
                file=sys.stderr,
            )
            return
        if self._file_config_state == "unparsed":
            try:
                kept = fsio.move_aside(self._config_file, label="unreadable")
            except OSError as exc:
                print(
                    f"  ! Not writing {self._config_file}: it {self._file_config_problem} "
                    f"and could not be moved aside ({exc})",
                    file=sys.stderr,
                )
                return
            self._file_config_state = "read"
            if kept is not None:
                print(
                    f"  ! {self._config_file} {self._file_config_problem}; kept it as {kept} "
                    "and started a new one",
                    file=sys.stderr,
                )
        try:
            fsio.atomic_write_json(self._config_file, self._file_config)
            # A setter just rewrote config.json. If the resolved
            # ``palace_path`` came from the file-config branch it may now
            # disagree with disk, so drop the instance cache and let the next
            # access re-resolve. A failed write leaves disk unchanged,
            # so the cache is intentionally retained on the OSError path.
            self._palace_path_cache = None
        except OSError as exc:
            print(f"  ! Could not write {self._config_file}: {exc}", file=sys.stderr)

    @property
    def config_dir(self):
        """Active config directory (XDG-aware).

        Public accessor for the resolved config-dir path so callers outside
        ``config.py`` can derive sibling locations (write-ahead-log dir,
        cache dir, etc.) without reaching into ``_config_dir``.
        """
        return self._config_dir

    @property
    def palace_path(self):
        """Path to the memory palace data directory.

        Defaults to a "palace" sub-directory inside the active config
        directory, so the palace follows the config wherever XDG places it.

        Every resolution path (constructor override, env var, config file)
        is canonicalised through :func:`canonical_palace_path` so the reader
        always opens the leaf that actually holds the ChromaDB store, even
        when the caller named a parent directory. See the helper for
        the full invariant.
        - Caching / invalidation contract:

        - The cache is written only when the *resolved* path already
          holds a ChromaDB store **with rows**.  That state is definitive
          for the life of the instance, so it is safe to memoize per source
          path.
        - A resolution to a *transient* state (no store found, an **empty**
          store, or an ambiguous parent) is **not** memoized, so the next
          access re-probes on disk and picks up data a separate process
          wrote in the meantime.  This is the split-brain window guarded
          against, and the re-detection cost per unresolved access is one
          store-file check plus a row-count probe when a store file exists
          (no ``listdir`` unless the parent itself holds an empty store).
        - The cache is cleared independently by ``_persist_file_config``,
          which is the setter-driven invalidation path — kept for belt and
          braces, and because the source path itself can change on disk.
        - ``init()`` is exempt on purpose (it persists the very value it
          reads, and clearing the cache there would double-read).
        - ``search_config_fingerprint`` is orthogonal (own ``@lru_cache``).

        Invariant preserved:
        the reader still opens the same leaf the writer wrote to, even when
        that leaf appears for the first time via a separate process while
        the config is cached.
        """
        # Fast path: if the previous access for this source path was definitive
        # (held the store), the resolution cannot have changed on this instance
        # (the source path is fixed for the instance's lifetime unless a setter
        # clears the cache).  Return in O(1) — one dict lookup, no isfile, no
        # listdir.  This is the hot path that the original strace complaint
        # was about (147 call sites on every MCP tool invocation).
        override = self._palace_path_override
        env_val = None
        if override is None:
            # Precedence: MEMPALACE_PALACE_PATH (documented, primary) >
            # MEMPALACE_PALACE (short alias accepted) > MEMPAL_PALACE_PATH (legacy).
            env_val = (
                os.environ.get("MEMPALACE_PALACE_PATH")
                or os.environ.get("MEMPALACE_PALACE")
                or os.environ.get("MEMPAL_PALACE_PATH")
            )

        # Determine the source path WITHOUT calling canonical_palace_path yet.
        if override is not None:
            source = override
        elif env_val:
            # Normalize: expand ~ and collapse .. to match the CLI --palace
            # code path (mcp_server.py:62) and prevent surprise redirection
            # when the env var contains unresolved components. Canonicalised
            # per access (uncached on purpose — see docstring).
            source = os.path.abspath(os.path.expanduser(env_val))
        else:
            source = os.path.expanduser(
                self._file_config.get("palace_path", str(self._config_dir / "palace"))
            )

        # Fast-path: cached and source path unchanged → return immediately.
        cached = self._palace_path_cache
        if cached is not None and cached[0] == source:
            # Cache only holds entries whose resolved path held chroma.sqlite3,
            # so this is always definitive.
            return cached[1]

        # --- slow path: resolve and conditionally memoise ---------------------
        # A resolved path that actually holds a chroma.sqlite3 store is
        # definitive → memoize it, so the 147-call-site MCP hot path returns
        # from the dict in O(1) instead of re-statting on every access.
        # A resolved path with no store (not yet initialised, or an ambiguous
        # parent) is transient → do NOT memoize, so the next access re-probes
        # and picks up a leaf a separate process created in the meantime.
        #
        # Split-brain note: the data-aware selection above already re-pointed
        # an empty parent at its populated child, so ``resolved`` here is the
        # child — which holds a store and is therefore memoized. An empty base
        # with no populated child still resolves to the base, and its empty
        # store marks it as initialised (definitive) rather than transient.
        resolved = canonical_palace_path(source)
        if os.path.isfile(os.path.join(resolved, _CHROMA_SQLITE_NAME)):
            self._palace_path_cache = (source, resolved)
        return resolved

    @property
    def tunnel_file(self):
        """Path to the tunnel file, sibling of palace_path."""
        return os.path.join(os.path.dirname(self.palace_path), "tunnels.json")

    @property
    def hallway_file(self):
        """Path to ``hallways.json``, sibling of palace_path.

        Mirrors ``tunnel_file`` so within-wing hallway state is scoped to the
        configured palace and survives palace rebuilds (it does not live in
        ChromaDB which can be recreated). The records now live in
        ``hallways.sqlite3`` beside this path; the first hallway write imports
        this file once (see ``hallways._import_json_once``). Prior to this
        property the path was hardcoded under ``~/.mempalace/hallways.json``
        and multiple palaces on one host silently shared one file (see
        ``hallways._legacy_hallway_file``).
        """
        return os.path.join(os.path.dirname(self.palace_path), "hallways.json")

    @property
    def collection_name(self):
        """ChromaDB collection name."""
        return self._file_config.get("collection_name", DEFAULT_COLLECTION_NAME)

    @property
    def backend(self):
        """Storage backend name.

        Read from ``config.json`` first, then ``MEMPALACE_BACKEND``, then
        ``"chroma"`` for backwards compatibility with existing palaces.
        """
        cfg_val = self._file_config.get("backend")
        if cfg_val:
            return str(cfg_val).strip().lower()
        env_val = os.environ.get("MEMPALACE_BACKEND")
        if env_val:
            return env_val.strip().lower()
        return DEFAULT_BACKEND

    @property
    def recorded_backend(self):
        """The backend ``config.json`` names, or ``None`` when it names none."""
        cfg_val = self._file_config.get("backend")
        return str(cfg_val).strip().lower() if cfg_val else None

    @property
    def qdrant_url(self):
        """Qdrant endpoint for the opt-in ``qdrant`` backend.

        Defaults to localhost so selecting Qdrant never silently sends memory
        to a remote service. Users can point at a LAN or cloud endpoint via
        config or ``MEMPALACE_QDRANT_URL`` when they deliberately choose that.
        """
        env_val = os.environ.get("MEMPALACE_QDRANT_URL")
        if env_val:
            return env_val.strip()
        return str(self._file_config.get("qdrant_url", "http://localhost:6333")).strip()

    @property
    def qdrant_api_key(self):
        """API key for the opt-in ``qdrant`` backend, if configured.

        ``MEMPALACE_QDRANT_API_KEY_FILE`` names a file holding the key, as an
        alternative to the env var (see :mod:`mempalace.secret_env`).
        """
        env_val = read_secret_env("MEMPALACE_QDRANT_API_KEY")
        if env_val:
            return env_val
        value = self._file_config.get("qdrant_api_key")
        return str(value) if value else None

    @property
    def qdrant_namespace(self):
        """Optional Qdrant collection namespace/prefix."""
        env_val = os.environ.get("MEMPALACE_QDRANT_NAMESPACE")
        if env_val:
            return env_val.strip()
        value = self._file_config.get("qdrant_namespace")
        return str(value).strip() if value else None

    @property
    def qdrant_timeout(self):
        """Qdrant HTTP timeout in seconds."""
        timeout = env_float("MEMPALACE_QDRANT_TIMEOUT")
        if timeout is None:
            timeout = parse_number(self._file_config.get("qdrant_timeout", 10.0))
        return timeout if timeout is not None and timeout > 0 else 10.0

    @property
    def milvus_uri(self):
        """Milvus endpoint for the opt-in ``milvus`` backend.

        Defaults to ``None`` so selecting Milvus uses per-palace Milvus Lite at
        ``<palace>/milvus.db``. Set this only to deliberately use a shared
        Milvus server, Zilliz Cloud, or a custom local Lite file.
        """
        env_val = os.environ.get("MEMPALACE_MILVUS_URI")
        if env_val:
            return env_val.strip()
        value = self._file_config.get("milvus_uri")
        return str(value).strip() if value else None

    @property
    def milvus_token(self):
        """Token for the opt-in ``milvus`` backend, if configured.

        ``MEMPALACE_MILVUS_TOKEN_FILE`` names a file holding the token, as an
        alternative to the env var (see :mod:`mempalace.secret_env`).
        """
        env_val = read_secret_env("MEMPALACE_MILVUS_TOKEN")
        if env_val:
            return env_val
        value = self._file_config.get("milvus_token")
        return str(value) if value else None

    @property
    def milvus_db_name(self):
        """Optional Milvus database name for the opt-in ``milvus`` backend."""
        env_val = os.environ.get("MEMPALACE_MILVUS_DB_NAME")
        if env_val:
            return env_val.strip()
        value = self._file_config.get("milvus_db_name")
        return str(value).strip() if value else None

    @property
    def milvus_namespace(self):
        """Optional Milvus collection namespace/prefix."""
        env_val = os.environ.get("MEMPALACE_MILVUS_NAMESPACE")
        if env_val:
            return env_val.strip()
        value = self._file_config.get("milvus_namespace")
        return str(value).strip() if value else None

    @property
    def milvus_consistency_level(self):
        """Milvus read consistency level for the opt-in ``milvus`` backend."""
        env_val = os.environ.get("MEMPALACE_MILVUS_CONSISTENCY_LEVEL")
        if env_val:
            return normalize_milvus_consistency_level(env_val)
        value = self._file_config.get("milvus_consistency_level")
        return normalize_milvus_consistency_level(value)

    @property
    def pgvector_dsn(self):
        """Postgres DSN for the opt-in ``pgvector`` backend.

        Defaults to a localhost DSN so selecting pgvector never silently sends
        memory to a remote database. Point at a LAN or cloud Postgres via config
        or ``MEMPALACE_PGVECTOR_DSN`` only when deliberately chosen. The DSN can
        carry a password, so ``MEMPALACE_PGVECTOR_DSN_FILE`` may name a file
        holding it instead (see :mod:`mempalace.secret_env`).
        """
        env_val = read_secret_env("MEMPALACE_PGVECTOR_DSN")
        if env_val:
            return env_val.strip()
        return str(
            self._file_config.get("pgvector_dsn", "postgresql://localhost:5432/mempalace")
        ).strip()

    @property
    def pgvector_namespace(self):
        """Optional pgvector table namespace/prefix for multi-tenant isolation."""
        env_val = os.environ.get("MEMPALACE_PGVECTOR_NAMESPACE")
        if env_val:
            return env_val.strip()
        value = self._file_config.get("pgvector_namespace")
        return str(value).strip() if value else None

    @property
    def pgvector_shared_namespace(self):
        """Optional shared table namespace for a pgvector palace spanning hosts.

        By default the pgvector backend derives each table name from a hash of
        the palace's *local* path, so several machines pointed at one Postgres
        silently write to separate tables instead of sharing memory. Set this to
        any name the whole fleet agrees on (letters, digits and ``_ - . / :``
        or spaces) and every node resolves the same tables.

        Leave unset — the default — for single-machine palaces; table naming is
        then exactly as before and no migration is needed. It is orthogonal to
        ``pgvector_namespace``, which stays the tenant-isolation dimension.
        """
        env_val = os.environ.get("MEMPALACE_PGVECTOR_SHARED_NAMESPACE")
        if env_val:
            return env_val.strip()
        value = self._file_config.get("pgvector_shared_namespace")
        return str(value).strip() if value else None

    @property
    def people_map(self):
        """Mapping of name variants to canonical names."""
        if self._people_map_file.exists():
            try:
                with open(self._people_map_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                pass
        return self._file_config.get("people_map", {})

    @property
    def hooks_auto_save(self):
        """Whether the stop/precompact hooks should block for auto-save.

        When False, hooks pass through without blocking — equivalent to
        disabling auto-save while keeping hook scripts installed.
        """
        flag = env_flag("MEMPALACE_HOOKS_AUTO_SAVE")
        if flag is not None:
            return flag
        hooks = self._file_config.get("hooks", {})
        return hooks.get("auto_save", True)

    @property
    def convo_spellcheck(self):
        """Whether the conversation miner spell-corrects user turns. Off by default.

        Opt in with ``convo.spellcheck`` or ``MEMPALACE_CONVO_SPELLCHECK``.
        Every drawer from a file whose text the speller changed carries
        ``transforms: "spellcheck_user"``.
        """
        flag = env_flag("MEMPALACE_CONVO_SPELLCHECK")
        if flag is not None:
            return flag
        convo = self._file_config.get("convo")
        value = convo.get("spellcheck", False) if isinstance(convo, dict) else False
        return parse_bool(value) is True

    @property
    def hall_keywords(self):
        """Mapping of hall names to keyword lists."""
        return self._file_config.get("hall_keywords", DEFAULT_HALL_KEYWORDS)

    @staticmethod
    def _try_coerce_int(value, minimum=None):
        """Coerce a raw config value to int, or ``None`` if it cannot be a
        valid setting.

        bool, empty/garbage string, non-numeric, and below-``minimum``
        values all return ``None``. Shared by ``_coerce_config_int``
        (which substitutes a documented default) and
        ``min_chunk_size_explicit`` (which must distinguish "unusable"
        from "explicitly set" without crashing the convo path).
        """
        if isinstance(value, bool):
            return None
        try:
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    return None
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: JSON ``1e1000`` parses to float('inf'), and
            # ``int(inf)`` raises it — still just garbage config, not a crash.
            return None
        if minimum is not None and value < minimum:
            return None
        return value

    def _coerce_config_int(self, key: str, default: int, minimum=None) -> int:
        """Read an int config value, falling back to ``default`` on bad input.

        Hand-edited ``config.json`` is the most common source of garbage:
        a string, a bool, a negative number, or a JSON null. None of those
        should crash mining or hang ``chunk_text()`` — fall back silently
        to the documented default rather than letting a typo break ingest.
        """
        coerced = self._try_coerce_int(self._file_config.get(key, default), minimum)
        return default if coerced is None else coerced

    def _validated_chunk_config(self):
        """Return ``(chunk_size, chunk_overlap, min_chunk_size)`` post-validation.

        Enforces the invariants the miner relies on:
          * ``chunk_size >= 1``
          * ``0 <= chunk_overlap <= chunk_size // 2``. A larger overlap can
            loop the miner forever on short-line content
          * ``min_chunk_size <= chunk_size`` — otherwise no chunk is ever
            large enough to file, and ingest silently produces 0 drawers

        Repairs (rather than raises) on violation so a single bad
        config.json key doesn't take ingest down.
        """
        chunk_size = self._coerce_config_int("chunk_size", DEFAULT_CHUNK_SIZE, minimum=1)
        chunk_overlap = self._coerce_config_int("chunk_overlap", DEFAULT_CHUNK_OVERLAP, minimum=0)
        min_chunk_size = self._coerce_config_int(
            "min_chunk_size", DEFAULT_MIN_CHUNK_SIZE, minimum=0
        )

        if chunk_overlap > chunk_size // 2:
            # Overlap past half the chunk size can hang miner.chunk_text's
            # windowing loop on short-line content: a boundary pull can
            # shrink a chunk below chunk_overlap, so
            # ``start = end - chunk_overlap`` stops advancing. Repair to the
            # default when it is still at most half, else clamp to the largest
            # safe overlap.
            chunk_overlap = min(DEFAULT_CHUNK_OVERLAP, chunk_size // 2)

        if min_chunk_size > chunk_size:
            min_chunk_size = (
                DEFAULT_MIN_CHUNK_SIZE if DEFAULT_MIN_CHUNK_SIZE <= chunk_size else chunk_size
            )

        return chunk_size, chunk_overlap, min_chunk_size

    @property
    def chunk_size(self) -> int:
        """Characters per drawer chunk (validated, ``>= 1``)."""
        return self._validated_chunk_config()[0]

    @property
    def chunk_overlap(self) -> int:
        """Overlap between adjacent chunks (validated, ``<= chunk_size // 2``)."""
        return self._validated_chunk_config()[1]

    @property
    def min_chunk_size(self) -> int:
        """Minimum chunk size — skip smaller chunks (validated, ``<= chunk_size``)."""
        return self._validated_chunk_config()[2]

    @property
    def min_chunk_size_explicit(self):
        """Validated ``min_chunk_size`` iff the user explicitly set it.

        Returns the coerced int when ``config.json`` defines a usable
        ``min_chunk_size`` (``>= 0`` and ``<= chunk_size``); ``None`` when
        the key is absent/null or the value is unusable. ``convo_miner``
        relies on the ``None`` sentinel to keep its lower 30-char floor
        (more permissive than the 50-char project default, so short
        exchanges are not dropped) for untuned users while still honoring
        an explicit override —
        replacing the raw, unvalidated ``_file_config`` reach that crashed
        convo ingest on a bad key.
        """
        raw = self._file_config.get("min_chunk_size")
        if raw is None:
            return None
        coerced = self._try_coerce_int(raw, minimum=0)
        if coerced is None or coerced > self.chunk_size:
            return None
        return coerced

    @property
    def entity_languages(self):
        """Languages whose entity-detection patterns should be applied.

        Reads from env var ``MEMPALACE_ENTITY_LANGUAGES`` (comma-separated)
        first, then the ``entity_languages`` field in ``config.json``,
        defaulting to ``["en"]``.
        """
        env_val = os.environ.get("MEMPALACE_ENTITY_LANGUAGES") or os.environ.get(
            "MEMPAL_ENTITY_LANGUAGES"
        )
        if env_val:
            return [s.strip() for s in env_val.split(",") if s.strip()] or ["en"]
        cfg = self._file_config.get("entity_languages")
        if isinstance(cfg, list) and cfg:
            return [str(s) for s in cfg]
        return ["en"]

    def set_entity_languages(self, languages):
        """Persist the entity-detection language list to ``config.json``."""
        normalized = [s.strip() for s in languages if s and s.strip()]
        if not normalized:
            normalized = ["en"]
        self._file_config["entity_languages"] = normalized
        # ``develop`` created the directory here, outside any ``try``, so this
        # setter raised when it could not be made. ``set_hook_setting`` did not
        # create it at all and returned instead, and that difference is kept:
        # ``tool_hook_settings`` does not wrap its call.
        _make_config_dir(self._config_dir)
        self._persist_file_config()
        return normalized

    @property
    def mine_allowed_roots(self):
        """Directories a hub other machines can reach may mine, from ``config.json``.

        ``MEMPALACE_MINE_ALLOWED_ROOTS`` overrides it (see ``mempalace.mine_scope``).
        Only strings are kept; there is deliberately no MCP setter, so a hub
        client cannot widen its own reach.
        """
        cfg = self._file_config.get("mine_allowed_roots")
        if cfg is None:
            return []
        if isinstance(cfg, str):
            return [cfg] if cfg.strip() else []
        if isinstance(cfg, list):
            # Non-string items stay as text so mine_scope refuses them as invalid
            # rather than silently leaving mines unconfined.
            return [
                s if isinstance(s, str) else repr(s)
                for s in cfg
                if not (isinstance(s, str) and not s.strip())
            ]
        return [repr(cfg)]

    @property
    def embedding_device(self):
        """Hardware device for the ONNX embedding model.

        Values: ``"auto"`` (default), ``"cpu"``, ``"cuda"``, ``"coreml"``,
        ``"dml"``; ``embeddinggemma2`` (PyTorch) takes ``"auto"``, ``"cpu"``,
        ``"cuda"`` and ``"mps"`` (see :mod:`mempalace.embedding`). Read from env ``MEMPALACE_EMBEDDING_DEVICE`` first, then
        ``embedding_device`` in ``config.json``, then ``"auto"``.

        ``auto`` resolves to the first available accelerator at runtime via
        :mod:`mempalace.embedding`; requesting an unavailable accelerator
        logs a warning and falls back to CPU.
        """
        env_val = os.environ.get("MEMPALACE_EMBEDDING_DEVICE")
        if env_val:
            return env_val.strip().lower()
        return str(self._file_config.get("embedding_device", "auto")).strip().lower()

    @property
    def embedding_model(self):
        """Embedding model identifier.

        Values: ``"minilm"`` (ChromaDB's all-MiniLM-L6-v2 — English-only),
        ``"embeddinggemma"`` (multilingual, 100+ languages),
        ``"embeddinggemma2"`` (Google EmbeddingGemma 2), or
        ``"openai-compat"`` (embeddings served by an OpenAI-compatible
        ``/v1/embeddings`` endpoint — see ``embedding_api_url`` /
        ``embedding_api_model`` / ``embedding_api_key``). Read from env
        ``MEMPALACE_EMBEDDING_MODEL`` first, then ``embedding_model`` in
        ``config.json``, then ``"minilm"``, the model every older palace
        was built with.

        Switching models on an existing palace requires re-embedding
        (different vector space) — ChromaDB rejects reads when the persisted
        EF name doesn't match. Run ``mempalace repair rebuild-index`` after
        changing this value.

        The value is resolved to the embedder that will actually be built
        (:func:`mempalace.embedding._resolve_embedding_model`): an
        unrecognized name (including ``""`` and a JSON ``null``) is logged
        once with the configured value and reads as ``"minilm"``, so the
        identity a palace records and checks is the model that embeds it. A
        near miss of a supported name (``"embeddinggemm2"``, ``"openai"``)
        raises :class:`~mempalace.embedding.UnknownEmbeddingModelError`.
        """
        from .embedding import _resolve_embedding_model

        return _resolve_embedding_model(self._configured_embedding_model())

    def _configured_embedding_model(self) -> "str | None":
        """``embedding_model`` as configured (env first), stripped and lowercased.

        A JSON ``null`` in config.json stays ``None`` (not the string
        ``"none"``) so the fallback warning can show it as ``null``.
        """
        env_val = os.environ.get("MEMPALACE_EMBEDDING_MODEL")
        if env_val:
            return env_val.strip().lower()
        value = self._file_config.get("embedding_model", "minilm")
        return None if value is None else str(value).strip().lower()

    @property
    def embedding_threads(self) -> int:
        """Cap on the embedder's ONNX Runtime intra-op thread pool.

        ChromaDB's ONNX embedder builds its ``InferenceSession`` with no thread
        cap, so the intra-op pool defaults to the physical core count and a
        background ``mine`` pins every core — stacked Stop-hook fires turn into
        thermal events. ``OMP_NUM_THREADS`` is inert here (ORT owns its own
        pool), so the cap is applied via ``SessionOptions`` in
        :mod:`mempalace.embedding`.

        Read from env ``MEMPALACE_EMBEDDING_THREADS`` first, then
        ``embedding_threads`` in ``config.json``. Semantics:

        - unset / ``"auto"`` → half the logical CPUs (min 1), so a background
          mine leaves the machine usable out of the box.
        - a positive integer → exactly that many intra-op threads.
        - ``0`` or negative → uncapped: ORT's default (physical core count),
          for users who want maximum indexing throughput.
        """
        raw = os.environ.get("MEMPALACE_EMBEDDING_THREADS")
        if raw is None:
            raw = self._file_config.get("embedding_threads")
        if raw is None or str(raw).strip().lower() in ("", "auto"):
            return max(1, (os.cpu_count() or 2) // 2)
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError):
            return max(1, (os.cpu_count() or 2) // 2)
        return val if val > 0 else 0

    @property
    def embeddinggemma_batch_size(self) -> int:
        """Documents per ``session.run()`` for the EmbeddingGemma ONNX model.

        Sub-batching bounds a run by document COUNT, not
        allocation: attention buffers scale with ``batch * padded_len ** 2``, so
        a batch of long documents can still exceed available memory at the
        module default (``mempalace.embedding._EMBEDDINGGEMMA_BATCH_SIZE``, 32).
        Read from env ``MEMPALACE_EMBEDDINGGEMMA_BATCH_SIZE`` first, then
        ``embeddinggemma_batch_size`` in ``config.json``, then the module
        default. Unset, non-numeric, or non-positive values fall back to the
        default rather than raising; ``EmbeddinggemmaONNX.__init__`` still
        raises on an explicitly-passed non-positive ``batch_size``.
        """
        from .embedding import _EMBEDDINGGEMMA_BATCH_SIZE

        raw = os.environ.get("MEMPALACE_EMBEDDINGGEMMA_BATCH_SIZE")
        if raw is None:
            raw = self._file_config.get("embeddinggemma_batch_size")
        if raw is None:
            return _EMBEDDINGGEMMA_BATCH_SIZE
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError):
            return _EMBEDDINGGEMMA_BATCH_SIZE
        return val if val > 0 else _EMBEDDINGGEMMA_BATCH_SIZE

    @property
    def embeddinggemma2_batch_size(self) -> "int | None":
        """Documents per encode() call for EmbeddingGemma 2, or None for the default.

        The default depends on the device the model runs on (32 on CUDA, 4 on
        CPU and MPS; ``mempalace.embeddinggemma2``). Read from env
        ``MEMPALACE_EMBEDDINGGEMMA2_BATCH_SIZE`` first, then
        ``embeddinggemma2_batch_size`` in ``config.json``; a set value wins on
        every device. Separate from ``embeddinggemma_batch_size``, which sizes
        ONNX runs of the first EmbeddingGemma model. A value that is not an
        integer from 1 to 1024 logs one warning per process and value and
        means the per-device default.
        """
        source = "MEMPALACE_EMBEDDINGGEMMA2_BATCH_SIZE"
        raw = os.environ.get(source)
        if raw is None:
            source = "embeddinggemma2_batch_size"
            raw = self._file_config.get(source)
        if raw is None:
            return None
        val = None
        if not isinstance(raw, (bool, float)):
            try:
                val = int(str(raw).strip())
            except (TypeError, ValueError):
                val = None
        if val is not None and 1 <= val <= _EMBEDDINGGEMMA2_MAX_BATCH_SIZE:
            return val
        if first_time("config", "batch-size", source, repr(raw)):
            logger.warning(
                "%s=%r is not an integer from 1 to %d; EmbeddingGemma 2 uses the "
                "per-device default batch size (32 on CUDA, 4 on CPU/MPS).",
                source,
                raw,
                _EMBEDDINGGEMMA2_MAX_BATCH_SIZE,
            )
        return None

    @property
    def embeddinggemma2_dimension(self) -> int:
        """EmbeddingGemma 2 output dimension (768, 512, 256, or 128).

        Read from ``MEMPALACE_EMBEDDINGGEMMA2_DIMENSION`` first, then
        ``embeddinggemma2_dimension`` in ``config.json``, then 768. Invalid
        values raise ``ValueError`` so the selected model cannot silently use
        a dimension different from the configured vector space.
        """
        raw = os.environ.get("MEMPALACE_EMBEDDINGGEMMA2_DIMENSION")
        if raw is None:
            raw = self._file_config.get("embeddinggemma2_dimension", 768)
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "embeddinggemma2_dimension must be one of 768, 512, 256, or 128"
            ) from exc
        if value not in _EMBEDDINGGEMMA2_DIMENSIONS:
            raise ValueError("embeddinggemma2_dimension must be one of 768, 512, 256, or 128")
        return value

    @property
    def embeddinggemma2_modalities(self) -> str:
        """Enabled modalities: text, text+vision, text+audio, or all.

        Read from ``MEMPALACE_EMBEDDINGGEMMA2_MODALITIES`` first, then
        ``embeddinggemma2_modalities`` in ``config.json``, then ``"text"``.
        Values are normalized to lowercase and invalid values raise
        ``ValueError``.
        """
        raw = os.environ.get("MEMPALACE_EMBEDDINGGEMMA2_MODALITIES")
        if raw is None:
            raw = self._file_config.get("embeddinggemma2_modalities", "text")
        value = str(raw).strip().lower()
        if value not in _EMBEDDINGGEMMA2_MODALITIES:
            allowed = ", ".join(sorted(_EMBEDDINGGEMMA2_MODALITIES))
            raise ValueError(f"embeddinggemma2_modalities must be one of: {allowed}")
        return value

    @property
    def embeddinggemma2_revision(self) -> str:
        """Immutable Hugging Face commit pinned for reproducible model loading.

        Read from ``MEMPALACE_EMBEDDINGGEMMA2_REVISION`` first, then
        ``embeddinggemma2_revision`` in ``config.json``, then the pinned
        default. Only a full 40-character hexadecimal commit is accepted;
        branch names and tags are mutable and rejected.
        """
        raw = os.environ.get("MEMPALACE_EMBEDDINGGEMMA2_REVISION")
        if raw is None:
            raw = self._file_config.get(
                "embeddinggemma2_revision", DEFAULT_EMBEDDINGGEMMA2_REVISION
            )
        value = str(raw).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ValueError("embeddinggemma2_revision must be a 40-character hexadecimal commit")
        return value

    @property
    def hybrid_rank_vector_weight(self) -> float:
        """Weight of the vector (embedding-similarity) signal in the hybrid
        re-rank (``searcher._hybrid_rank``).

        Read from env ``MEMPALACE_HYBRID_VECTOR_WEIGHT`` first, then
        ``hybrid_rank_vector_weight`` in ``config.json``, then the built-in
        default (``0.6``). Unset, non-numeric, infinite, or negative values
        fall back to the default rather than raising — a hand-edited
        ``config.json`` shouldn't take retrieval down. The default reproduces
        the previously-hardcoded weight, so leaving it unset is a
        byte-identical blend.
        """
        return self._resolve_float_setting(
            "MEMPALACE_HYBRID_VECTOR_WEIGHT",
            "hybrid_rank_vector_weight",
            DEFAULT_HYBRID_VECTOR_WEIGHT,
        )

    @property
    def hybrid_rank_bm25_weight(self) -> float:
        """Weight of the BM25 (lexical) signal in the hybrid re-rank
        (``searcher._hybrid_rank``).

        Read from env ``MEMPALACE_HYBRID_BM25_WEIGHT`` first, then
        ``hybrid_rank_bm25_weight`` in ``config.json``, then the built-in
        default (``0.4``). Unset, non-numeric, infinite, or negative values
        fall back to the default rather than raising.
        """
        return self._resolve_float_setting(
            "MEMPALACE_HYBRID_BM25_WEIGHT",
            "hybrid_rank_bm25_weight",
            DEFAULT_HYBRID_BM25_WEIGHT,
        )

    @property
    def hybrid_rank_fusion(self) -> str:
        """Fusion strategy for the hybrid re-rank.

        Read from env ``MEMPALACE_HYBRID_FUSION`` first (a blank value counts
        as unset), then ``hybrid_rank_fusion`` in ``config.json``, then
        ``"weighted_linear"``, which is the ranking search used before the
        setting existed. Values are stripped and lower-cased.

        Raises :class:`InvalidHybridRankFusionError` for any other value,
        naming where it came from and the accepted values. Search reports
        that error instead of silently ranking with the default.
        """
        source = "MEMPALACE_HYBRID_FUSION"
        raw = env_str(source)
        if raw is None:
            source = "hybrid_rank_fusion"
            raw = self._file_config.get(source, DEFAULT_HYBRID_RANK_FUSION)
        value = raw.strip().lower() if isinstance(raw, str) else None
        if value in _HYBRID_RANK_FUSIONS:
            return value
        allowed = ", ".join(sorted(_HYBRID_RANK_FUSIONS))
        raise InvalidHybridRankFusionError(
            f"{source}={raw!r} is not a hybrid-rank fusion strategy; use one of: {allowed}"
        )

    def set_embedding_model(self, model: str) -> None:
        """Persist the embedding-model choice to ``config.json``.

        ``mempalace init --embedding-model`` calls this. Accepts ``"minilm"``,
        ``"embeddinggemma"``, ``"embeddinggemma2"``, or ``"openai-compat"``;
        other values are normalized to lowercase and persisted
        (:attr:`embedding_model` then reads unrecognized values as minilm,
        with a warning, and refuses near misses of supported names).
        """
        self._file_config["embedding_model"] = str(model).strip().lower()
        # ``develop`` created the directory here, outside any ``try``, so this
        # setter raised when it could not be made. ``set_hook_setting`` did not
        # create it at all and returned instead, and that difference is kept:
        # ``tool_hook_settings`` does not wrap its call.
        _make_config_dir(self._config_dir)
        self._persist_file_config()

    def set_backend(self, backend: str) -> None:
        """Persist the storage backend choice to ``config.json``."""
        backend = str(backend).strip().lower()
        from .backends import get_backend_class

        get_backend_class(backend)
        self._file_config["backend"] = backend
        # ``develop`` created the directory here, outside any ``try``, so this
        # setter raised when it could not be made. ``set_hook_setting`` did not
        # create it at all and returned instead, and that difference is kept:
        # ``tool_hook_settings`` does not wrap its call.
        _make_config_dir(self._config_dir)
        self._persist_file_config()

    def _resolve_str_setting(self, env_var: str, config_key: str):
        """Resolve a string setting: env var > ``config.json`` > ``None``.

        Whitespace-only values are treated as unset, so a blank env var or a
        hand-edited empty config key doesn't mask the value below it. Unlike
        ``embedding_model`` the result is not lower-cased — URLs, model ids,
        and API keys are case-sensitive.
        """
        env_val = env_str(env_var)
        if env_val:
            return env_val
        cfg_val = self._file_config.get(config_key)
        if isinstance(cfg_val, str) and cfg_val.strip():
            return cfg_val.strip()
        return None

    def _resolve_float_setting(self, env_var: str, config_key: str, default: float) -> float:
        """Resolve a float setting: env var > ``config.json`` > ``default``.

        Whitespace-only values are treated as unset, so a blank env var or a
        hand-edited empty config key doesn't mask the value below it. A set
        value that is not a finite, non-negative number falls back to
        ``default`` rather than raising — a stray type or non-numeric string
        in ``config.json`` shouldn't take retrieval down (mirrors
        ``embedding_threads`` / ``embeddinggemma_batch_size``).
        """
        val = env_float(env_var)
        if val is None:
            val = parse_number(self._file_config.get(config_key))
        return default if val is None or val < 0 else val

    @property
    def embedding_api_url(self):
        """Base URL of the OpenAI-compatible ``/v1/embeddings`` endpoint.

        Used only when ``embedding_model == "openai-compat"``. Resolved from
        env ``MEMPALACE_EMBEDDING_API_URL`` first, then ``embedding_api_url``
        in ``config.json``; ``None`` when unset. Accepts a bare host, a
        ``…/v1`` base, or a full endpoint URL.
        """
        return self._resolve_str_setting("MEMPALACE_EMBEDDING_API_URL", "embedding_api_url")

    @property
    def embedding_api_model(self):
        """Server-side model id for the ``openai-compat`` embeddings endpoint.

        Resolved from env ``MEMPALACE_EMBEDDING_API_MODEL`` first, then
        ``embedding_api_model`` in ``config.json``; ``None`` when unset.
        """
        return self._resolve_str_setting("MEMPALACE_EMBEDDING_API_MODEL", "embedding_api_model")

    @property
    def embedding_api_key(self):
        """Optional bearer token / API key for the embeddings endpoint.

        Resolved from env ``MEMPALACE_EMBEDDING_API_KEY`` (or the file
        ``MEMPALACE_EMBEDDING_API_KEY_FILE`` names) first, then
        ``embedding_api_key`` in ``config.json``; ``None`` when unset (for
        local endpoints that need no auth).
        """
        env_val = read_secret_env("MEMPALACE_EMBEDDING_API_KEY")
        if env_val and env_val.strip():
            return env_val.strip()
        cfg_val = self._file_config.get("embedding_api_key")
        if isinstance(cfg_val, str) and cfg_val.strip():
            return cfg_val.strip()
        return None

    @property
    def topic_tunnel_min_count(self):
        """Minimum number of overlapping confirmed topics required to create
        a cross-wing tunnel between two wings.

        Default is ``1`` — any single shared topic produces a tunnel. Bump
        to ``2+`` if your projects share lots of common-tech labels (Python,
        Docker, Git) and you want only meaningfully overlapping wings to
        link. Reads ``MEMPALACE_TOPIC_TUNNEL_MIN_COUNT`` env first, then the
        config-file value, then ``1``.
        """
        parsed = env_int("MEMPALACE_TOPIC_TUNNEL_MIN_COUNT")
        if parsed is not None and parsed >= 1:
            return parsed
        cfg_val = self._file_config.get("topic_tunnel_min_count")
        try:
            parsed = int(cfg_val) if cfg_val is not None else 1
        except (TypeError, ValueError):
            parsed = 1
        return max(1, parsed)

    @property
    def entity_tunnels(self):
        """Whether the miner derives cross-wing entity tunnels.

        Default is ``True`` — any entity with hallways in this wing AND
        another wing produces a ``kind="entity"`` tunnel at mine time. Set
        ``false`` to stop deriving new entity tunnels; existing tunnels are
        left untouched (``mempalace tunnels prune --yes`` removes only the
        generic, dangling and duplicate ones), and explicit
        ``mempalace tunnels propose --yes`` keeps working. Reads
        ``MEMPALACE_ENTITY_TUNNELS`` env first, then the ``entity_tunnels``
        config-file value, then ``True``. An unrecognised value falls
        through to the default rather than raising, mirroring
        :attr:`hooks_auto_save`.
        """
        flag = env_flag("MEMPALACE_ENTITY_TUNNELS")
        if flag is not None:
            return flag
        parsed = parse_bool(self._file_config.get("entity_tunnels"))
        return True if parsed is None else parsed

    @property
    def hallway_min_count(self):
        """Minimum co-occurrence count required to materialize a within-wing
        hallway between two entities.

        Mirrors :attr:`topic_tunnel_min_count` (same env > file > default
        resolution and ``>=1`` floor), but for the within-wing hallway
        primitive (``mempalace.hallways.compute_hallways_for_wing``) rather
        than the cross-wing topic tunnels. Default is ``2`` — a single
        co-occurrence is noise (two entities named together once in one drawer
        is not a real link); two or more is a real signal. Bump to ``3+`` if
        your corpus has loosely-associated entity pairs you don't want linked.
        Reads ``MEMPALACE_KG_HALLWAY_MIN_COUNT`` env first, then the
        ``hallway_min_count`` config-file value, then ``2``. Clamped to ``>=1``.
        """
        parsed = env_int("MEMPALACE_KG_HALLWAY_MIN_COUNT")
        if parsed is not None and parsed >= 1:
            return parsed
        cfg_val = self._file_config.get("hallway_min_count")
        try:
            parsed = int(cfg_val) if cfg_val is not None else 2
        except (TypeError, ValueError):
            parsed = 2
        return max(1, parsed)

    @property
    def hallway_auto_max_wing_drawers(self) -> int:
        """Largest wing whose hallways a mine recomputes on its own.

        After filing, the project and conversation miners recompute hallways
        for the wing they filed into. That recompute reads every drawer in
        the wing, however few the mine just added, so on a large wing every
        auto-save hook pays for the whole wing in time and memory. Above this
        many drawers (every drawer of the wing, with entities or not, on
        every backend) the mine leaves the wing's hallways as they were and
        prints one line naming the wing, this setting and the rebuild command;
        ``mempalace hallways --rebuild`` ignores the cap. ``0`` means no
        cap. Reads ``MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS`` env first,
        then the ``hallway_auto_max_wing_drawers`` config-file value, then
        ``100000``. Negative or unparseable values fall through to the next
        source.
        """
        default = 100_000
        parsed = env_int("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS")
        if parsed is not None and parsed >= 0:
            return parsed
        cfg_val = self._file_config.get("hallway_auto_max_wing_drawers")
        try:
            parsed = int(cfg_val) if cfg_val is not None else default
        except (TypeError, ValueError):
            parsed = default
        return parsed if parsed >= 0 else default

    @property
    def post_mine_integrity_check(self) -> str:
        """``"scoped"`` (default) or ``"full"``: what a writing mine checks at its end.

        ``scoped`` scans the rows the mine wrote and quick_checks the two
        tables writes touch, running the whole-database check only when it is
        due (see :mod:`mempalace.integrity_check`). ``full`` restores the
        whole-database ``PRAGMA quick_check`` after every writing mine. Reads
        ``MEMPALACE_POST_MINE_INTEGRITY_CHECK`` env first, then
        ``post_mine_integrity_check`` in ``config.json``. Anything else is
        ``scoped``.
        """
        for raw in (
            os.environ.get("MEMPALACE_POST_MINE_INTEGRITY_CHECK"),
            self._file_config.get("post_mine_integrity_check"),
        ):
            if isinstance(raw, str) and raw.strip().lower() in ("scoped", "full"):
                return raw.strip().lower()
        return "scoped"

    @property
    def integrity_full_check_interval_hours(self) -> float:
        """Hours a clean full check stays fresh before a writing mine runs another.

        Reads ``MEMPALACE_INTEGRITY_FULL_CHECK_INTERVAL_HOURS`` env first, then
        ``integrity_full_check_interval_hours`` in ``config.json``, then 24.
        ``0`` turns the interval trigger off (the unclean-exit trigger and
        ``mempalace integrity-check`` still run the full check). Negative or
        non-numeric values fall back to the default.
        """
        for raw in (
            os.environ.get("MEMPALACE_INTEGRITY_FULL_CHECK_INTERVAL_HOURS"),
            self._file_config.get("integrity_full_check_interval_hours"),
        ):
            if raw is None or isinstance(raw, bool):
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if value >= 0 and value == value and value != float("inf"):
                return value
        return 24.0

    @property
    def min_free_disk_mb(self) -> float:
        """Free space (MiB) the palace volume must keep for a Chroma write to proceed.

        Reads ``MEMPALACE_MIN_FREE_DISK_MB`` env first, then
        ``min_free_disk_mb`` in ``config.json``, then 1024. ``0`` turns the
        check off. Negative or non-numeric values fall back to the default.
        See :mod:`mempalace.backends.chroma_disk_guard`.
        """
        from .backends.chroma_disk_guard import DEFAULT_MIN_FREE_DISK_MB

        return self._resolve_float_setting(
            "MEMPALACE_MIN_FREE_DISK_MB", "min_free_disk_mb", DEFAULT_MIN_FREE_DISK_MB
        )

    @property
    def hnsw_max_link_ratio(self) -> float:
        """Largest ``link_lists.bin`` / ``data_level0.bin`` ratio a Chroma write accepts.

        Reads ``MEMPALACE_HNSW_MAX_LINK_RATIO`` env first, then
        ``hnsw_max_link_ratio`` in ``config.json``, then 10 (the same limit
        the open-time segment quarantine uses). ``0`` turns the check off.
        Negative or non-numeric values fall back to the default. See
        :mod:`mempalace.backends.chroma_disk_guard`.
        """
        from .backends.chroma_disk_guard import DEFAULT_HNSW_MAX_LINK_RATIO

        return self._resolve_float_setting(
            "MEMPALACE_HNSW_MAX_LINK_RATIO", "hnsw_max_link_ratio", DEFAULT_HNSW_MAX_LINK_RATIO
        )

    @property
    def max_backups(self) -> int:
        """Number of timestamped palace backups to retain before pruning.

        Applies to the accumulating, timestamped backups created by
        ``mempalace migrate`` (``<palace>.pre-migrate.<timestamp>``) and
        ``mempalace repair max-seq-id``
        (``chroma.sqlite3.max-seq-id-backup-<timestamp>``). Each of those
        commands writes a fresh full-size copy every run and historically
        never deleted the old ones, so on a machine that mines or repairs on
        a schedule the backup set could silently grow until it filled the
        disk. After each backup is written, copies beyond this count (oldest
        first) are removed.

        Reads ``MEMPALACE_MAX_BACKUPS`` env first, then ``max_backups`` in
        ``config.json``, then the default of ``10``. A value of ``0`` disables
        pruning and keeps every backup (use when an external retention policy
        manages cleanup). Negative or non-numeric values fall back to the
        default rather than crashing migrate/repair.
        """
        coerced = env_int("MEMPALACE_MAX_BACKUPS")
        if coerced is not None and coerced >= 0:
            return coerced
        coerced = self._try_coerce_int(
            self._file_config.get("max_backups", DEFAULT_MAX_BACKUPS), minimum=0
        )
        return DEFAULT_MAX_BACKUPS if coerced is None else coerced

    @property
    def lang_explicit(self):
        """Primary language code when explicitly configured, else ``None``.

        Resolution order: ``MEMPALACE_LANG`` / ``MEMPAL_LANG`` env var, then
        ``config.json["lang"]``. Returns ``None`` if neither is set. Use this
        when a caller needs to know whether the user has opted in to locale
        behaviour (e.g. to avoid silently changing search scoring for palaces
        that have never set a language).
        """
        env_val = os.environ.get("MEMPALACE_LANG") or os.environ.get("MEMPAL_LANG")
        if env_val and env_val.strip():
            return env_val.strip()
        cfg = self._file_config.get("lang")
        if isinstance(cfg, str) and cfg.strip():
            return cfg.strip()
        return None

    @property
    def lang(self):
        """Primary language code for localized output and display.

        Resolution order: ``lang_explicit`` (env or config.json), first entry
        of ``entity_languages``, then ``"en"``. Always returns a non-empty
        string so callers that need a language for display purposes never
        have to handle ``None``. Code paths that must not silently change
        behaviour for unconfigured palaces should read ``lang_explicit``
        instead.
        """
        explicit = self.lang_explicit
        if explicit:
            return explicit
        entity_langs = self.entity_languages
        if entity_langs:
            return entity_langs[0]
        return "en"

    @property
    def hook_silent_save(self):
        """Whether the stop hook saves directly (True) or blocks for MCP calls (False)."""
        return self._file_config.get("hooks", {}).get("silent_save", True)

    @property
    def hook_desktop_toast(self):
        """Whether the stop hook shows a desktop notification via notify-send."""
        return self._file_config.get("hooks", {}).get("desktop_toast", False)

    def resolve_write_routing(self, scope: str) -> ResolvedWriteRoutingPolicy:
        """Resolve the configured write policy for ``hooks`` or ``cli``.

        Precedence is:

        1. scope-specific environment variable;
        2. global environment variable;
        3. legacy hook environment variable;
        4. scope-specific config value;
        5. global config value;
        6. legacy hook config value;
        7. ``direct``.

        This foundation does not change current hook or CLI behavior. The
        policy-aware consumers are introduced by follow-up PRs.
        """

        normalized_scope = str(scope).strip().lower()
        env_names = {
            "hooks": "MEMPALACE_HOOK_WRITE_ROUTING",
            "cli": "MEMPALACE_CLI_WRITE_ROUTING",
        }

        if normalized_scope not in env_names:
            raise WriteRoutingError("write routing scope must be 'hooks' or 'cli'")

        routing_config = self._file_config.get("write_routing", {})
        if routing_config is None:
            routing_config = {}

        if not isinstance(routing_config, dict):
            raise WriteRoutingError("config write_routing must be an object")

        candidates = [
            RoutingPolicyCandidate(
                env_names[normalized_scope],
                os.environ.get(env_names[normalized_scope]),
            ),
            RoutingPolicyCandidate(
                "MEMPALACE_WRITE_ROUTING",
                os.environ.get("MEMPALACE_WRITE_ROUTING"),
            ),
        ]

        if normalized_scope == "hooks":
            candidates.append(
                RoutingPolicyCandidate(
                    "MEMPALACE_HOOKS_DAEMON (legacy)",
                    os.environ.get("MEMPALACE_HOOKS_DAEMON"),
                    legacy_boolean=True,
                )
            )

        candidates.extend(
            [
                RoutingPolicyCandidate(
                    f"config write_routing.{normalized_scope}",
                    routing_config.get(normalized_scope),
                ),
                RoutingPolicyCandidate(
                    "config write_routing.default",
                    routing_config.get("default"),
                ),
            ]
        )

        if normalized_scope == "hooks":
            hooks_config = self._file_config.get("hooks", {})
            if hooks_config is None:
                hooks_config = {}

            if not isinstance(hooks_config, dict):
                raise WriteRoutingError("config hooks must be an object")

            candidates.append(
                RoutingPolicyCandidate(
                    "config hooks.daemon (legacy)",
                    hooks_config.get("daemon"),
                    legacy_boolean=True,
                )
            )

        return resolve_write_routing_policy(candidates)

    @property
    def cli_write_routing(self) -> WriteRoutingPolicy:
        """Resolved future routing policy for routine CLI writes."""

        return self.resolve_write_routing("cli").policy

    @property
    def hook_use_daemon(self):
        """Whether hooks should submit save/mine work to the opt-in daemon."""
        flag = env_flag("MEMPALACE_HOOKS_DAEMON")
        if flag is not None:
            return flag
        value = self._file_config.get("hooks", {}).get("daemon", False)
        if isinstance(value, (bool, str)):
            return parse_bool(value) is True
        return value == 1

    def set_hook_setting(self, key: str, value: bool):
        """Update a hook setting and write config to disk."""
        if "hooks" not in self._file_config:
            self._file_config["hooks"] = {}
        self._file_config["hooks"][key] = value
        self._persist_file_config()

    def init(self, palace_path=None):
        """Create the config directory, and ``config.json`` if it doesn't exist.

        A new file records only what was chosen explicitly: ``palace_path``
        (or the constructor's ``palace_path``). Defaults are left out, so a
        later release's defaults and the environment keep applying (env, then
        file, then default), and the default palace keeps following the
        config directory. An existing file is never rewritten.
        """
        self._config_dir.mkdir(parents=True, exist_ok=True)
        # Restrict directory permissions to owner only (Unix)
        try:
            self._config_dir.chmod(0o700)
        except (OSError, NotImplementedError):
            pass  # Windows doesn't support Unix permissions
        if not self._config_file.exists():
            chosen = {}
            explicit_palace = palace_path if palace_path is not None else self._palace_path_override
            if explicit_palace is not None:
                chosen["palace_path"] = os.path.abspath(os.path.expanduser(str(explicit_palace)))
            fsio.atomic_write_json(self._config_file, chosen)
            self._file_config = dict(chosen)
            self._file_config_state = "read"
            # Restrict config file to owner read/write only
            try:
                self._config_file.chmod(0o600)
            except (OSError, NotImplementedError):
                pass
        return self._config_file

    def save_people_map(self, people_map):
        """Write people_map.json to config directory.

        Args:
            people_map: Dict mapping name variants to canonical names.
        """
        _make_config_dir(self._config_dir)
        fsio.atomic_write_json(self._people_map_file, people_map)
        return self._people_map_file
