"""SQLite exact-vector backend for MemPalace.

This backend is intentionally simple and local-first. It is a correctness
backend, not a high-throughput ANN backend: vectors are stored as float32
blobs and query uses exact cosine distance over the matching collection.
Unfiltered query() ranks from the embedding column only (vectorized numpy),
hydrates the top-k documents afterwards, and caches the matrix on the
long-lived handle so a hub does not re-read every blob on the next search.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from array import array
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..lexical import bm25_scores, tokenize
from ..stored_text import (
    decode_record,
    decode_value,
    encode_filter,
    index_text,
    prepare_stored_write,
)
from ..timeutil import recency_floor, recency_key, utc_now_iso as _utcnow
from ._filters import matches_where, matches_where_document, validate_where
from ._magic import has_sqlite_magic, read_header_fields
from ._numpy import np
from .base import (
    BackendClosedError,
    BackendError,
    BaseBackend,
    BaseCollection,
    CollectionNotInitializedError,
    DimensionMismatchError,
    GetResult,
    HealthStatus,
    LexicalHit,
    LexicalResult,
    PalaceNotFoundError,
    PalaceRef,
    QueryResult,
    UnsupportedCapabilityError,
    _IncludeSpec,
    validate_write_batch,
)

logger = logging.getLogger(__name__)

_DB_FILENAME = "sqlite_exact.sqlite3"
# Compared by immutable readers. A leaf commit does not change the SQLite
# header fields those readers already probe, and the filesystem clock can
# stamp the checkpoint with the same mtime as the previous one.
_WRITE_GENERATION_KEY = "write_generation"
_WRITE_GENERATION_SQL = "SELECT value FROM meta WHERE key = ?"

# Rows per fetchmany() block when streaming a full vector load.
_LOAD_CHUNK_ROWS = 4096

# Incremental vector changelog metadata keys and trigger inventory.
# All 8 triggers must exist for incremental delta sync to be trusted.
_CHANGELOG_EPOCH_KEY = "vector_changelog_epoch"
_CHANGELOG_FLOOR_KEY = "vector_changelog_floor_seq"
_CHANGELOG_TRIGGERS = (
    "trg_documents_clog_ai",
    "trg_documents_clog_ad",
    "trg_documents_clog_au_vec",
    "trg_documents_clog_au_meta",
    "trg_documents_clog_bi",
    "trg_documents_clog_bu_pk",
    "trg_documents_clog_bu_rowid",
    "trg_documents_clog_au_rowid",
)
_CHANGELOG_TRIGGER_COUNT = len(_CHANGELOG_TRIGGERS)

_CHANGELOG_OP_INSERT = 1
_CHANGELOG_OP_DELETE = 2
_CHANGELOG_OP_UPDATE_VEC = 3
_CHANGELOG_OP_UPDATE_META = 4
_CHANGELOG_OP_RECONCILE = 5

# Delta consolidation and amortized changelog pruning thresholds.
_MAX_DELTA_ROWS = 4096
_MAX_DELTA_BYTES = 16 * 1024 * 1024
_COMPACT_BASE_BYTES_LIMIT = 4 * 1024 * 1024
_TOMBSTONE_COMPACT_MIN_BASE = 1024
_TOMBSTONE_COMPACT_RATIO = 0.15

_PRUNE_WRITE_INTERVAL = 1024
_PRUNE_MAX_SPAN = 32768
_PRUNE_KEEP_TAIL = 16384


def _needs_consolidation(
    base_len: int, delta_rows: int, delta_bytes: int, tombstone_count: int
) -> bool:
    """Return True when accumulated delta or tombstones should be consolidated."""
    if delta_rows > _MAX_DELTA_ROWS or delta_bytes > _MAX_DELTA_BYTES:
        return True
    if (
        base_len >= _TOMBSTONE_COMPACT_MIN_BASE
        and tombstone_count / base_len >= _TOMBSTONE_COMPACT_RATIO
    ):
        return True
    return False


def _bump_write_generation(executor) -> None:
    """Advance the immutable-reader generation inside the open write transaction."""
    executor.execute(
        """
        INSERT INTO meta(key, value) VALUES (?, '1')
        ON CONFLICT(key) DO UPDATE SET
            value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
        """,
        (_WRITE_GENERATION_KEY,),
    )


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj or {}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _json_loads(text: str | None) -> dict:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _as_vector_array(vector: list[float]) -> np.ndarray:
    arr = np.asarray(vector, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("embedding must be a non-empty 1D vector")
    return arr


def _decode_vector(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    return np.frombuffer(blob, dtype=np.float32).astype(float).tolist()


def _decode_array(blob: bytes | None) -> Optional[np.ndarray]:
    if not blob:
        return None
    # Keep startup lazy and skip two proxy lookups on every vector.
    import numpy

    arr = numpy.frombuffer(blob, dtype=numpy.float32)
    if arr.size == 0:
        return None
    return arr


_FACET_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CACHED_META_KEYS = ("wing", "room", "source_file")
# Palace loci. VIRTUAL generated columns + one composite index give
# structured access (status, list_drawers where, graph_stats) without
# rewriting the embedding blob table. Mirrors mempalace-structural's
# "search the wing/room, not the whole palace" — as a sqlite index.
_LOCUS_FIELDS = ("wing", "room", "hall")
_LOCUS_INDEX = "idx_documents_coll_wing_room_hall"
# Expression index for closet-enrichment ``get(where={source_file})``.
# Locus columns stay wing/room/hall (low-cardinality facets); source_file
# is high-cardinality and stays in metadata_json.
_SOURCE_FILE_INDEX = "idx_documents_coll_source_file"
# Expression indexes for ``get_recent``: newest ``filed_at`` overall, and
# within a wing (wake-up scopes to the wing's alias set). Both carry ``id``
# so the ordering reads never touch the rows.
_FILED_AT_INDEX = "idx_documents_coll_filed_at"
_WING_FILED_AT_INDEX = "idx_documents_coll_wing_filed_at"
# Both current drawer chunks and legacy diary chunks resolve through these
# high-cardinality metadata keys. Indexes are additive, like source_file.
_PARENT_ID_KEYS = ("parent_drawer_id", "parent_entry_id")


def _json_field_sql(key: str, *, locus_columns: bool = True) -> str:
    """SQL expression for a metadata key; locus fields are real columns."""
    if locus_columns and key in _LOCUS_FIELDS:
        return key
    return f"json_extract(metadata_json, '$.{key}')"


def _document_column_names(conn: sqlite3.Connection) -> set[str]:
    """Column names including VIRTUAL generated columns.

    ``PRAGMA table_info`` omits VIRTUAL generated columns on some SQLite
    builds; ``table_xinfo`` reports them (hidden=2).
    """
    try:
        rows = conn.execute("PRAGMA table_xinfo(documents)").fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute("PRAGMA table_info(documents)").fetchall()
    return {row[1] for row in rows}


def _documents_has_locus_columns(conn: sqlite3.Connection) -> bool:
    return set(_LOCUS_FIELDS) <= _document_column_names(conn)


class _VectorFacets:
    """Dictionary-encoded filter values aligned with the exact matrix.

    Repeated wing, room and source strings belong to this snapshot only.
    Keep one integer per field and row, including a code for missing values.
    """

    def __init__(self):
        self.values = {key: {} for key in _CACHED_META_KEYS}
        self.codes = {key: array("I") for key in _CACHED_META_KEYS}

    def append(self, wing, room, source_file) -> None:
        # SQLite returns scalar values here, including JSON arrays as text.
        self.append_decoded(decode_value(wing), decode_value(room), decode_value(source_file))

    def append_decoded(self, wing, room, source_file) -> None:
        """Append already-decoded facet values without double-decoding."""
        for key, value in zip(_CACHED_META_KEYS, (wing, room, source_file)):
            values = self.values[key]
            self.codes[key].append(values.setdefault(value, len(values)))

    def clone_with_updates(self, updates: list[tuple[int, Any, Any, Any]]) -> _VectorFacets:
        """Return a copy with only modified facet columns CoW-cloned."""
        if not updates:
            return self
        cloned = _VectorFacets()
        cloned.values = {}
        cloned.codes = {}
        for key_idx, key in enumerate(_CACHED_META_KEYS, start=1):
            if key not in self.values:
                cloned.codes[key] = self.codes[key]
                continue
            orig_values = self.values[key]
            orig_codes = self.codes[key]
            # First pass: check whether any row actually changes value in this column.
            changed_rows: list[tuple[int, Any]] = []
            fallback_sql = False
            for row in updates:
                slot = row[0]
                decoded = decode_value(row[key_idx])
                if isinstance(decoded, bool) or (isinstance(decoded, float) and decoded != decoded):
                    fallback_sql = True
                    break
                try:
                    existing_code = orig_values.get(decoded)
                except TypeError:
                    fallback_sql = True
                    break
                if existing_code is None or existing_code != orig_codes[slot]:
                    changed_rows.append((slot, decoded))
            if fallback_sql:
                cloned.codes[key] = orig_codes
                continue
            if not changed_rows:
                cloned.values[key] = orig_values
                cloned.codes[key] = orig_codes
                continue
            new_values = dict(orig_values)
            new_codes = array("I", orig_codes)
            for slot, decoded in changed_rows:
                new_codes[slot] = new_values.setdefault(decoded, len(new_values))
            cloned.values[key] = new_values
            cloned.codes[key] = new_codes
        return cloned

    def reorder(self, indices) -> _VectorFacets:
        """Return a new _VectorFacets with rows selected/reordered by ``indices``."""
        out = _VectorFacets()
        out.values = {}
        out.codes = {}
        for key in _CACHED_META_KEYS:
            src_codes = self.codes[key]
            if key in self.values:
                out.values[key] = dict(self.values[key])
            if len(indices) == 0:
                out.codes[key] = array("I")
            else:
                arr = np.frombuffer(src_codes, dtype=np.uintc)[indices]
                out.codes[key] = array("I", arr.tolist())
        return out

    def raw_value_at(self, key: str, slot: int, reverse: dict[str, list[Any]]) -> Any:
        if key not in reverse:
            return None
        return reverse[key][self.codes[key][slot]]

    def reverse_lookup(self) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for key, values in self.values.items():
            table: list[Any] = [None] * len(values)
            for val, code in values.items():
                if 0 <= code < len(table):
                    table[code] = val
            out[key] = table
        return out

    @classmethod
    def from_columns(cls, columns):
        """Import dictionary-encoded fields from the same native row scan."""
        facets = cls()
        for key in _CACHED_META_KEYS:
            labels, codes = columns[key]
            facets.codes[key] = memoryview(codes).cast("I")
            if labels is None:
                # Non-text values require the original SQL comparison.
                del facets.values[key]
                continue
            facets.values[key] = {None: 0}
            for code, value in enumerate(labels, start=1):
                decoded = decode_value(value)
                if decoded in facets.values[key]:
                    # A legacy unescaped value can alias an escaped label.
                    del facets.values[key]
                    break
                facets.values[key][decoded] = code
        return facets

    def _predicates(self, where: dict) -> Optional[list[tuple]]:
        """Bare equality and text alias filters from build_where_filter."""
        clauses = [where]
        predicates = []
        has_aliases = False
        while clauses:
            clause = clauses.pop()
            if not isinstance(clause, dict):
                return None
            if list(clause) == ["$and"]:
                clauses.extend(clause["$and"] or [])
                continue
            for key, expected in clause.items():
                if key not in self.values:
                    return None
                if isinstance(expected, dict):
                    if (
                        list(expected) != ["$in"]
                        or not _text_equality_operand(expected)
                        or len(expected["$in"]) > _MAX_PUSHED_IN
                    ):
                        return None
                    has_aliases = True
                elif expected is not None and not isinstance(expected, (str, int, float)):
                    return None
                predicates.append((key, expected))
        # Mixed numeric alias filters need SQL's original JSON types rather
        # than the generated wing/room columns with TEXT affinity.
        if has_aliases and not all(_text_equality_operand(v) for _, v in predicates):
            return None
        return predicates

    def positions(self, where: dict) -> Optional[np.ndarray]:
        """Matching row indices in storage order, or None for a general filter."""
        predicates = self._predicates(where)
        if predicates is None:
            return None
        mask = np.ones(len(self.codes["wing"]), dtype=bool)
        for key, expected in predicates:
            values = self.values[key]
            codes = np.frombuffer(self.codes[key], dtype=np.uintc)
            if isinstance(expected, dict):
                accepted = np.zeros(len(values), dtype=bool)
                for value in expected["$in"]:
                    if value in values:
                        accepted[values[value]] = True
                mask &= accepted[codes]
            elif expected not in values:
                return np.empty(0, dtype=np.intp)
            else:
                mask &= codes == values[expected]
        return np.flatnonzero(mask)


@dataclass
class _Segment:
    """One contiguous vector segment (immutable base or small delta)."""

    rowids: np.ndarray
    ids: Sequence[str]
    matrix: np.ndarray
    norms: np.ndarray
    facets: _VectorFacets
    tombstones: Optional[np.ndarray] = None
    tombstone_count: int = 0


@dataclass
class _SegmentedVectors:
    """Unified two-segment exact-vector snapshot for native and Python backends."""

    base: _Segment
    delta: Optional[_Segment] = None
    watermark: Optional[tuple[str, int, int, int]] = None
    version: Optional[tuple] = None
    base_ptr: Optional[int] = None
    base_filter_gen: Optional[tuple[int, int, int]] = None
    schema_version: Optional[int] = None
    collection_name: Optional[str] = None

    @property
    def dim(self) -> int:
        if self.base.matrix.ndim == 2 and self.base.matrix.shape[1] > 0:
            return int(self.base.matrix.shape[1])
        if self.delta is not None and self.delta.matrix.ndim == 2:
            return int(self.delta.matrix.shape[1])
        return 0

    @property
    def has_delta(self) -> bool:
        return (self.delta is not None and len(self.delta.rowids) > 0) or (
            self.base.tombstone_count > 0
        )

    @property
    def live_count(self) -> int:
        delta_len = len(self.delta.rowids) if self.delta is not None else 0
        return (len(self.base.rowids) - self.base.tombstone_count) + delta_len

    @property
    def vector_bytes(self) -> int:
        delta_bytes = self.delta.matrix.nbytes if self.delta is not None else 0
        return int(self.base.matrix.nbytes + delta_bytes)

    @property
    def delta_rows(self) -> int:
        return len(self.delta.rowids) if self.delta is not None else 0

    @property
    def delta_bytes(self) -> int:
        return int(self.delta.matrix.nbytes) if self.delta is not None else 0

    @property
    def tombstone_rows(self) -> int:
        return int(self.base.tombstone_count)

    def __getitem__(self, idx: int):
        return (self.base.ids, self.base.matrix, self.base.norms, self.base.facets)[idx]


def _find_sorted_rowid(rowids: np.ndarray, rowid: int) -> int:
    """Binary search a strictly ascending int64 rowid array; return -1 if absent."""
    if len(rowids) == 0:
        return -1
    pos = int(np.searchsorted(rowids, rowid))
    if pos < len(rowids) and int(rowids[pos]) == rowid:
        return pos
    return -1


def _equality_where_sql(
    where: Optional[dict], *, locus_columns: bool = True
) -> Optional[tuple[str, list]]:
    """Push equality, ``$eq`` / ``$in`` and ``$and`` of them into SQL, else ``None``.

    ``None`` means the filter needs the Python ``matches_where`` path
    (``$or``, comparisons, ``$contains``, ``None`` operands, non-identifier keys).
    """
    if not where:
        return "1=1", []
    if not isinstance(where, dict):
        return None
    if list(where.keys()) == ["$and"]:
        clauses = []
        params: list = []
        for child in where["$and"] or []:
            part = _equality_where_sql(child, locus_columns=locus_columns)
            if part is None:
                return None
            sql, child_params = part
            clauses.append(f"({sql})")
            params.extend(child_params)
        return (" AND ".join(clauses) if clauses else "1=1"), params
    clauses = []
    params = []
    for key, expected in where.items():
        if key.startswith("$") or not _FACET_FIELD_RE.match(key):
            return None
        # Generated locus columns have TEXT affinity. Numeric predicates
        # must inspect the original JSON type, not coerce 1 into "1".
        expr = _json_field_sql(
            key, locus_columns=locus_columns and _text_equality_operand(expected)
        )
        if not isinstance(expected, dict):
            if not _pushable_scalar(expected):
                return None
            clauses.append(f"{expr} = ?")
            params.append(encode_filter(expected))
            continue
        # ``$eq`` / ``$in`` of scalars push down; ``None`` stays in Python,
        # where it also matches a missing key.
        if len(expected) != 1:
            return None
        ((op, operand),) = expected.items()
        if op == "$eq" and _pushable_scalar(operand):
            clauses.append(f"{expr} = ?")
            params.append(encode_filter(expected)["$eq"])
        elif (
            op == "$in"
            and isinstance(operand, (list, tuple))
            and len(operand) <= _MAX_PUSHED_IN
            and all(_pushable_scalar(value) for value in operand)
        ):
            if not operand:
                clauses.append("0=1")
                continue
            clauses.append(f"{expr} IN ({','.join('?' for _ in operand)})")
            params.extend(encode_filter(expected)["$in"])
        else:
            return None
    return (" AND ".join(clauses) if clauses else "1=1"), params


_MAX_PUSHED_IN = 500


def _text_equality_operand(value) -> bool:
    if isinstance(value, dict):
        if list(value) == ["$eq"]:
            value = value["$eq"]
        elif list(value) == ["$in"]:
            values = value["$in"]
            return isinstance(values, (list, tuple)) and all(isinstance(v, str) for v in values)
    return isinstance(value, str)


def _fts_wing_scope(where: Optional[dict]) -> Optional[tuple[str, list]]:
    """Necessary text predicates covered by the wing-leading locus index.

    Only descend through AND. Other predicates, including OR and comparisons,
    are still evaluated on the decoded records. Without a wing, materializing
    all the rowids for a room would scan the entire collection index.
    """
    pending = [where]
    fields = []
    has_wing = False
    while pending:
        clause = pending.pop()
        if not isinstance(clause, dict):
            continue
        for key, value in clause.items():
            if key == "$and" and isinstance(value, (list, tuple)):
                pending.extend(value)
            elif key in _LOCUS_FIELDS and _text_equality_operand(value):
                # Keep legacy unescaped labels on the decoded path.
                if encode_filter(value) == value:
                    fields.append({key: value})
                    has_wing |= key == "wing"
    if not has_wing:
        return None
    scope = _equality_where_sql({"$and": fields})
    if scope is None or len(scope[1]) > _MAX_PUSHED_IN:
        return None
    return scope


def _pushable_scalar(value) -> bool:
    return isinstance(value, (str, int, float)) and not (
        isinstance(value, float) and value != value
    )


def _get_where_sql(where, *, collection_id, locus_columns):
    """Push equality disjunctions as a union of collection-scoped row lookups.

    A plain ``collection_id = ? AND (a = ? OR b = ?)`` can make SQLite
    scan every row in the collection despite indexes on both fields. Each
    arm instead seeks its own index. The arms join with UNION ALL: ``rowid
    IN`` already counts a row matched by two arms once, and SQLite 3.53
    plans a plain UNION as a rowid-ordered merge that scans the collection. The caller orders and paginates the combined result.
    Unsupported predicates retain the decoded Python filter path.
    """
    if not isinstance(where, dict) or list(where) != ["$or"]:
        return _equality_where_sql(where, locus_columns=locus_columns)
    children = where["$or"] or []
    if not isinstance(children, list) or len(children) > 100:
        return None  # stay below SQLite's compound SELECT limit
    arms = []
    params = []
    for child in children:
        part = _equality_where_sql(child, locus_columns=locus_columns)
        if part is None:
            return None
        sql, values = part
        arms.append(f"SELECT rowid FROM documents WHERE collection_id = ? AND ({sql})")
        params.extend([collection_id, *values])
    if not arms:
        return "0=1", []
    return "rowid IN (" + " UNION ALL ".join(arms) + ")", params


def _cosine_distances(
    mat: np.ndarray, query: np.ndarray, norms: Optional[np.ndarray] = None
) -> np.ndarray:
    """Exact cosine distance (1 - cos) for every row of ``mat`` vs ``query``."""
    q = np.asarray(query, dtype=np.float32)
    if mat.size == 0:
        return np.zeros((0,), dtype=np.float32)
    if not q.any():
        return np.ones(len(mat), dtype=np.float32)
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        q_norm = float(np.linalg.norm(q))
        if norms is None:
            norms = np.linalg.norm(mat, axis=1)
        denom = norms * q_norm
        dots = mat @ q
        cos = np.zeros(dots.shape, dtype=np.float32)
        np.divide(dots, denom, out=cos, where=denom > 0)
    # Finite float32 inputs can still overflow or underflow intermediate
    # products. Recompute only affected rows in float64; ordinary embeddings
    # retain the cached float32 path and zero vectors retain distance one.
    unsafe = (~np.isfinite(denom)) | (~np.isfinite(dots)) | (denom < np.finfo(np.float32).tiny)
    if np.any(unsafe):
        # A tiny query can require wide arithmetic for every row. Bound its
        # scratch space even when the input is a view over the native index.
        rows = np.flatnonzero(unsafe)
        wide_q = q.astype(np.float64)
        wide_q_norm = np.linalg.norm(wide_q)
        for start in range(0, len(rows), _LOAD_CHUNK_ROWS):
            selection = rows[start : start + _LOAD_CHUNK_ROWS]
            wide = mat[selection].astype(np.float64)
            wide_denom = np.linalg.norm(wide, axis=1) * wide_q_norm
            wide_cos = np.zeros(len(wide), dtype=np.float64)
            np.divide(wide @ wide_q, wide_denom, out=wide_cos, where=wide_denom > 0)
            cos[selection] = wide_cos
    np.clip(cos, -1.0, 1.0, out=cos)
    return 1.0 - cos


_VISIBLE_DRAWER_SQL = (
    "COALESCE(json_extract(metadata_json, '$.ingest_mode'), '') != 'registry'"
    " AND COALESCE(json_extract(metadata_json, '$.is_sentinel'), 0)"
    " NOT IN (1, 'true', 'True', '1')"
)


def sqlite_has_visible_wing(palace_path: str, collection_name: str, wing: str) -> bool:
    """Prove an exact Light wing match without tallying every drawer.

    Only a positive, unambiguous match short-circuits normal name resolution.
    Legacy schemas, unknown labels and unavailable databases keep the full path.
    """
    if not wing or wing == "?":
        return False
    path = Path(palace_path) / _DB_FILENAME
    try:
        db_uri = path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(db_uri, uri=True, timeout=0.05)) as conn:
            # INDEXED BY also prevents a table scan on pre-locus schemas.
            row = conn.execute(
                f"""
                SELECT wing FROM documents INDEXED BY {_LOCUS_INDEX}
                WHERE collection_id = (SELECT id FROM collections WHERE name = ?)
                    AND wing = ? AND {_VISIBLE_DRAWER_SQL}
                LIMIT 1
                """,
                (collection_name, encode_filter(wing)),
            ).fetchone()
            return row is not None and decode_value(row[0]) == wing
    except (OSError, sqlite3.Error):
        return False


def sqlite_wing_room_counts(
    palace_path: str, collection_name: str
) -> Optional[tuple[int, dict[str, dict[str, int]]]]:
    """Tally drawers by wing/room from ``sqlite_exact.sqlite3`` without paging.

    Returns ``(total, {wing: {room: count}})`` or ``None`` when the read
    cannot be trusted. ``None``/missing wing-or-room values are stored as
    ``"?"`` so ``mcp_server._sqlite_taxonomy`` can map them to ``"unknown"``.
    """
    db_path = os.path.join(palace_path, _DB_FILENAME)
    if not os.path.isfile(db_path):
        return None
    try:
        db_uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            row = conn.execute(
                "SELECT id FROM collections WHERE name = ?",
                (collection_name,),
            ).fetchone()
            if row is None:
                return None
            collection_id = int(row[0])
            # Registry rows and sentinels track sources; they are not drawers.
            # One scan and one snapshot for the total and the breakdown.
            total = 0
            wing_rooms: dict[str, dict[str, int]] = {}
            locus = _documents_has_locus_columns(conn)
            wing_expr = "wing" if locus else "json_extract(metadata_json, '$.wing')"
            room_expr = "room" if locus else "json_extract(metadata_json, '$.room')"
            for wing, room, n in conn.execute(
                f"""
                SELECT {wing_expr}, {room_expr}, COUNT(*)
                FROM documents
                WHERE collection_id = ? AND {_VISIBLE_DRAWER_SQL}
                GROUP BY 1, 2
                """,
                (collection_id,),
            ):
                wkey = "?" if wing is None else str(decode_value(wing))
                rkey = "?" if room is None else str(decode_value(room))
                total += int(n)
                dest = wing_rooms.setdefault(wkey, {})
                dest[rkey] = dest.get(rkey, 0) + int(n)
            return total, wing_rooms
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def sqlite_wing_source_counts(palace_path: str, collection_name: str) -> Optional[list[tuple]]:
    """Grouped ``(wing, source_file, n)`` for transcript-mined drawers, or ``None``.

    Scoped to ``collection_name``: drawers and closets share the
    ``documents`` table, and counting both would double every project.
    Only rows whose ``source_file`` sits under a Claude Code projects
    directory or a Codex sessions directory are returned; that is what
    ``mempalace audit`` needs to see whether one wing mixes several
    projects, and what ``wings split`` plans over.
    """
    db_path = os.path.join(palace_path, _DB_FILENAME)
    if not os.path.isfile(db_path):
        return None
    try:
        db_uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            row = conn.execute(
                "SELECT id FROM collections WHERE name = ?", (collection_name,)
            ).fetchone()
            if row is None:
                return None
            wing_expr = (
                "wing"
                if _documents_has_locus_columns(conn)
                else "json_extract(metadata_json, '$.wing')"
            )
            rows = list(
                conn.execute(
                    f"""
                    SELECT {wing_expr}, json_extract(metadata_json, '$.source_file'), COUNT(*)
                    FROM documents
                    WHERE collection_id = ?
                      AND (json_extract(metadata_json, '$.source_file') LIKE '%.claude%projects%'
                           OR json_extract(metadata_json, '$.source_file') LIKE '%.codex%sessions%')
                    GROUP BY 1, 2
                    """,
                    (int(row[0]),),
                )
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return [(decode_value(wing), decode_value(source), n) for wing, source, n in rows]


def sqlite_room_wing_hall_counts(palace_path: str, collection_name: str) -> Optional[list[tuple]]:
    """Grouped ``(room, wing, hall, n, last_date)`` rows, or ``None``.

    ``last_date`` is the newest ``date`` metadata value in the group — enough
    for ``find_tunnels``' ``recent`` field without paging every drawer.
    """
    db_path = os.path.join(palace_path, _DB_FILENAME)
    if not os.path.isfile(db_path):
        return None
    try:
        db_uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            row = conn.execute(
                "SELECT id FROM collections WHERE name = ?",
                (collection_name,),
            ).fetchone()
            if row is None:
                return None
            collection_id = int(row[0])
            locus = _documents_has_locus_columns(conn)
            room_expr = "room" if locus else "json_extract(metadata_json, '$.room')"
            wing_expr = "wing" if locus else "json_extract(metadata_json, '$.wing')"
            hall_expr = "hall" if locus else "json_extract(metadata_json, '$.hall')"
            rows = list(
                conn.execute(
                    f"""
                    SELECT {room_expr}, {wing_expr}, {hall_expr}, COUNT(*),
                           COALESCE(MAX(json_extract(metadata_json, '$.date')), '')
                    FROM documents
                    WHERE collection_id = ?
                    GROUP BY 1, 2, 3
                    """,
                    (collection_id,),
                )
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return [
        (decode_value(room), decode_value(wing), decode_value(hall), n, decode_value(last))
        for room, wing, hall, n, last in rows
    ]


class _SnapshotChanged(Exception):
    """Retry the complete exact query after a concurrent database change."""


class _SQLiteExactHandle:
    def __init__(
        self,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        palace_path: str,
        *,
        read_only: bool = False,
        immutable: bool = False,
    ):
        self.conn = conn
        self.lock = lock
        self.palace_path = palace_path
        self.read_only = read_only
        # True when opened with ``immutable=1`` because no WAL existed at connect
        # time. Reopen after an active WAL appears or the main file changes;
        # a writer may commit and remove its sidecars between searches.
        self.immutable = immutable
        self.immutable_signature = None
        # Track (st_dev, st_ino) for read-only handles so non-immutable handles
        # detect atomic file replacement (POSIX os.replace / mv) instead of
        # reading an unlinked inode forever.
        self.file_identity: Optional[tuple[int, int]] = None
        self.has_dimension_column = True
        self.has_locus_columns = True
        self.closed = False
        self.retired = False
        self.lifetime = None
        # One aligned two-segment snapshot per collection for the Python path.
        self._vector_cache: dict[int, _SegmentedVectors] = {}
        # Native accelerators share one versioned index per collection across
        # the short-lived wrappers created by application searches.
        self._native_cache: dict[str, Any] = {}
        # Cached changelog/trigger presence keyed by PRAGMA schema_version.
        self._changelog_schema_version: Optional[int] = None
        self._changelog_ready: bool = False
        # Amortized pruning counter incremented on committed write transactions.
        self._writes_since_prune: int = 0

    def close(self) -> None:
        self.closed = True
        self._native_cache.clear()
        self._vector_cache.clear()
        self.conn.close()


class SQLiteExactCollection(BaseCollection):
    def __init__(
        self,
        handle: _SQLiteExactHandle,
        collection_name: str,
        backend: Optional[SQLiteExactBackend] = None,
    ):
        self._handle = handle
        self._collection_name = collection_name
        self._backend = backend
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed or self._handle.closed:
            raise BackendClosedError("SQLiteExactCollection has been closed")

    def _refresh_read_handle(self) -> None:
        if not self._closed and self._handle.read_only and self._backend is not None:
            with self._backend._clients_lock:
                path = self._handle.palace_path
                # Explicit close_palace ends this lifetime, even if a newer
                # collection has since reopened the same directory.
                if self._backend._palace_lifetimes.get(path) is self._handle.lifetime:
                    self._handle = self._backend._connect(path, create=False, read_only=True)

    @contextlib.contextmanager
    def _write_lock(self):
        """Serialize this handle before taking process-wide writer ownership.

        ``mine_palace_lock`` grants cross-thread re-entrant access whenever
        this process already owns the palace. Taking it before ``handle.lock``
        lets a waiting thread consume that re-entrant credit, outlive the
        thread that owns the OS lease, and then mutate after the lease has been
        released. The handle mutex must therefore be the outer context.
        """
        # Late import avoids a palace.py -> backend -> palace.py cycle.
        from ..palace import mine_palace_lock

        with self._handle.lock:
            self._ensure_open()
            with mine_palace_lock(self._handle.palace_path):
                yield

    def _record_cache_stat(self, key: str, delta: int = 1) -> None:
        if self._backend is not None:
            self._backend._record_cache_stat(self._handle.palace_path, key, delta)

    def _maybe_prune_changelog(self, cur) -> None:
        """Amortized pruning of old vector_changelog entries inside the open write txn."""
        try:
            row = cur.execute(
                """
                SELECT
                    CAST(COALESCE((SELECT value FROM meta WHERE key = ?), '0') AS INTEGER),
                    COALESCE((SELECT MAX(seq) FROM vector_changelog), 0)
                """,
                (_CHANGELOG_FLOOR_KEY,),
            ).fetchone()
        except sqlite3.OperationalError:
            return
        if row is None:
            return
        floor_seq, max_seq = int(row[0]), int(row[1])
        if max_seq - floor_seq <= _PRUNE_MAX_SPAN:
            return
        new_floor = max_seq - _PRUNE_KEEP_TAIL
        cur.execute("DELETE FROM vector_changelog WHERE seq <= ?", (new_floor,))
        cur.execute(
            """
            INSERT INTO meta(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (_CHANGELOG_FLOOR_KEY, str(new_floor)),
        )

    @contextlib.contextmanager
    def _cursor(self, *, write: bool = False):
        self._refresh_read_handle()
        serialization = self._write_lock() if write else self._handle.lock
        with serialization:
            self._ensure_open()
            cur = self._handle.conn.cursor()
            was_in_transaction = False
            pruned = False
            try:
                yield cur
                was_in_transaction = bool(write and self._handle.conn.in_transaction)
                # No-op write cursors never start a transaction. Bumping them
                # would drop a warm immutable snapshot that still matches disk.
                if was_in_transaction:
                    _bump_write_generation(cur)
                    if self._handle._writes_since_prune + 1 >= _PRUNE_WRITE_INTERVAL:
                        self._maybe_prune_changelog(cur)
                        pruned = True
                changed_collection_id = None
                if write:
                    # Resolve cache ownership while rollback is still possible.
                    # A new SQL read after commit could report failure even
                    # though the caller's mutation was already durable.
                    try:
                        changed_collection_id = self._collection_id(cur)
                    except CollectionNotInitializedError:
                        pass
                self._handle.conn.commit()
            except Exception:
                self._handle.conn.rollback()
                raise
            else:
                if write:
                    if pruned:
                        self._handle._writes_since_prune = 0
                    elif was_in_transaction:
                        self._handle._writes_since_prune += 1
                    # Preserve warm vector/native base snapshots for attributed
                    # writes so the next search catches up incrementally via
                    # vector_changelog; unattributed writes retain conservative
                    # cache invalidation.
                    if changed_collection_id is None:
                        self._handle._vector_cache.clear()
                        self._handle._native_cache.clear()
            finally:
                cur.close()

    def _collection_id(self, cur) -> int:
        row = cur.execute(
            "SELECT id FROM collections WHERE name = ?",
            (self._collection_name,),
        ).fetchone()
        # A peer can delete and recreate a name with a new AUTOINCREMENT id.
        # Retire only that name's old matrix, before allocating its replacement.
        cache = self._handle._vector_cache
        if cache and (row is None or row[0] not in cache):
            for cid, entry in list(cache.items()):
                if entry.collection_name == self._collection_name:
                    del cache[cid]
        if row is None:
            self._handle._native_cache.pop(self._collection_name, None)
            raise CollectionNotInitializedError(self._collection_name)
        return int(row[0])

    def _collection_dimension(self, cur, collection_id: int) -> Optional[int]:
        if not self._handle.has_dimension_column:
            row = cur.execute(
                "SELECT dim FROM documents WHERE collection_id = ? ORDER BY rowid LIMIT 1",
                (collection_id,),
            ).fetchone()
            return int(row[0]) if row is not None else None
        row = cur.execute(
            "SELECT dimension FROM collections WHERE id = ?",
            (collection_id,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])

    def _ensure_collection_dimension(self, cur, collection_id: int, dims: list[int]) -> None:
        distinct = {int(dim) for dim in dims}
        if not distinct:
            return
        if len(distinct) > 1:
            raise DimensionMismatchError(
                f"sqlite_exact collection {self._collection_name!r} cannot mix "
                f"embedding dimensions {sorted(distinct)}"
            )
        dim = distinct.pop()
        stored = self._collection_dimension(cur, collection_id)
        if stored is None:
            cur.execute(
                "UPDATE collections SET dimension = ? WHERE id = ?",
                (dim, collection_id),
            )
        elif stored != dim:
            raise DimensionMismatchError(
                f"sqlite_exact collection {self._collection_name!r} expects "
                f"embedding dimension {stored}, got {dim}"
            )

    def _fts_available(self, cur) -> bool:
        row = cur.execute("SELECT value FROM meta WHERE key = 'fts5_available'").fetchone()
        return bool(row and row[0] == "1")

    def _embedder_meta_key(self) -> str:
        return f"embedder_model:{self._collection_name}"

    def get_stored_embedder_identity(self):
        from .base import EmbedderIdentity

        with self._cursor() as cur:
            try:
                cid = self._collection_id(cur)
            except CollectionNotInitializedError:
                return None
            row = cur.execute(
                "SELECT value FROM meta WHERE key = ?",
                (self._embedder_meta_key(),),
            ).fetchone()
            if not row or not row[0]:
                return None
            dim = self._collection_dimension(cur, cid) or 0
            return EmbedderIdentity(model_name=str(row[0]), dimension=int(dim))

    def set_embedder_identity(self, identity) -> None:
        if not identity or not identity.model_name:
            return
        with self._cursor(write=True) as cur:
            cur.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (self._embedder_meta_key(), str(identity.model_name)),
            )

    @contextlib.contextmanager
    def _document_write(self):
        with self._cursor(write=True) as cur:
            collection_id = self._collection_id(cur)
            with SQLiteExactBackend._indexed_write(cur.connection):
                yield cur, collection_id

    def _replace_fts(
        self,
        cur,
        collection_id: int,
        doc_id: str,
        document: str,
        *,
        doc_rowid: Optional[int] = None,
        existed: bool = True,
        fts_enabled: Optional[bool] = None,
    ) -> None:
        if fts_enabled is None:
            fts_enabled = self._fts_available(cur)
        if not fts_enabled:
            return
        document = index_text(document)
        if doc_rowid is None:
            row = cur.execute(
                "SELECT rowid FROM documents WHERE collection_id = ? AND id = ?",
                (collection_id, doc_id),
            ).fetchone()
            if row is not None:
                doc_rowid = int(row[0])
        if doc_rowid is not None:
            if existed:
                cur.execute("DELETE FROM docs_fts WHERE rowid = ?", (doc_rowid,))
            cur.execute(
                "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES (?, ?, ?, ?)",
                (doc_rowid, collection_id, doc_id, document),
            )
        else:
            cur.execute(
                "DELETE FROM docs_fts WHERE collection_id = ? AND doc_id = ?",
                (collection_id, doc_id),
            )
            cur.execute(
                "INSERT INTO docs_fts(collection_id, doc_id, document) VALUES (?, ?, ?)",
                (collection_id, doc_id, document),
            )

    def add(self, *, documents, ids, metadatas=None, embeddings=None):
        validate_write_batch(ids, documents=documents, metadatas=metadatas, embeddings=embeddings)
        if embeddings is None:
            raise ValueError("sqlite_exact requires explicit embeddings")
        documents, ids, metadatas = prepare_stored_write(
            documents, ids, metadatas or [{} for _ in ids]
        )
        now = _utcnow()
        with self._document_write() as (cur, collection_id):
            prepared = []
            for doc_id, doc, meta, emb in zip(ids, documents, metadatas, embeddings):
                arr = _as_vector_array(emb)
                prepared.append((doc_id, doc, meta, arr.tobytes(), int(arr.size)))
            self._ensure_collection_dimension(cur, collection_id, [item[4] for item in prepared])
            fts_enabled = self._fts_available(cur)
            for doc_id, doc, meta, emb_blob, dim in prepared:
                cur.execute(
                    """
                    INSERT INTO documents
                        (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        collection_id,
                        doc_id,
                        doc,
                        _json_dumps(meta),
                        emb_blob,
                        dim,
                        now,
                        now,
                    ),
                )
                self._replace_fts(
                    cur,
                    collection_id,
                    doc_id,
                    doc,
                    doc_rowid=int(cur.lastrowid),
                    existed=False,
                    fts_enabled=fts_enabled,
                )

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        validate_write_batch(ids, documents=documents, metadatas=metadatas, embeddings=embeddings)
        if embeddings is None:
            raise ValueError("sqlite_exact requires explicit embeddings")
        documents, ids, metadatas = prepare_stored_write(
            documents, ids, metadatas or [{} for _ in ids]
        )
        now = _utcnow()
        with self._document_write() as (cur, collection_id):
            prepared = []
            for doc_id, doc, meta, emb in zip(ids, documents, metadatas, embeddings):
                arr = _as_vector_array(emb)
                prepared.append((doc_id, doc, meta, arr.tobytes(), int(arr.size)))
            self._ensure_collection_dimension(cur, collection_id, [item[4] for item in prepared])
            fts_enabled = self._fts_available(cur)
            for doc_id, doc, meta, emb_blob, dim in prepared:
                existing = cur.execute(
                    "SELECT rowid FROM documents WHERE collection_id = ? AND id = ?",
                    (collection_id, doc_id),
                ).fetchone()
                if existing is None:
                    cur.execute(
                        """
                        INSERT INTO documents
                            (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            collection_id,
                            doc_id,
                            doc,
                            _json_dumps(meta),
                            emb_blob,
                            dim,
                            now,
                            now,
                        ),
                    )
                    self._replace_fts(
                        cur,
                        collection_id,
                        doc_id,
                        doc,
                        doc_rowid=int(cur.lastrowid),
                        existed=False,
                        fts_enabled=fts_enabled,
                    )
                else:
                    doc_rowid = int(existing[0])
                    cur.execute(
                        """
                        UPDATE documents
                        SET document = ?, metadata_json = ?, embedding = ?, dim = ?, updated_at = ?
                        WHERE rowid = ?
                        """,
                        (
                            doc,
                            _json_dumps(meta),
                            emb_blob,
                            dim,
                            now,
                            doc_rowid,
                        ),
                    )
                    self._replace_fts(
                        cur,
                        collection_id,
                        doc_id,
                        doc,
                        doc_rowid=doc_rowid,
                        existed=True,
                        fts_enabled=fts_enabled,
                    )

    def update(self, *, ids, documents=None, metadatas=None, embeddings=None):
        if documents is None and metadatas is None and embeddings is None:
            raise ValueError("update requires at least one of documents, metadatas, embeddings")
        n = len(ids)
        for label, value in (
            ("documents", documents),
            ("metadatas", metadatas),
            ("embeddings", embeddings),
        ):
            if value is not None and len(value) != n:
                raise ValueError(f"{label} length {len(value)} does not match ids length {n}")
        documents, ids, metadatas = prepare_stored_write(documents, ids, metadatas)
        with self._document_write() as (cur, collection_id):
            if documents is None and embeddings is None:
                # Metadata-only update (a wing or room move): merge the JSON
                # and leave the document, its embedding and its FTS row alone.
                # Rewriting the FTS row per drawer made a 240k-row wing split
                # run at ~1k rows/min; this path is one UPDATE per row.
                now = _utcnow()
                params = []
                for idx, doc_id in enumerate(ids):
                    row = cur.execute(
                        "SELECT metadata_json FROM documents WHERE collection_id = ? AND id = ?",
                        (collection_id, doc_id),
                    ).fetchone()
                    if row is None:
                        continue
                    meta = _json_loads(row[0])
                    meta.update(metadatas[idx] or {})
                    params.append((_json_dumps(meta), now, collection_id, doc_id))
                cur.executemany(
                    "UPDATE documents SET metadata_json = ?, updated_at = ? "
                    "WHERE collection_id = ? AND id = ?",
                    params,
                )
                return
            updates = []
            select_cols = ["rowid"]
            if metadatas is not None:
                select_cols.append("metadata_json")
            select_sql = (
                f"SELECT {', '.join(select_cols)} FROM documents WHERE collection_id = ? AND id = ?"
            )
            dims_to_check: list[int] = []
            for idx, doc_id in enumerate(ids):
                row = cur.execute(select_sql, (collection_id, doc_id)).fetchone()
                if row is None:
                    continue
                doc_rowid = int(row[0])
                doc = documents[idx] if documents is not None else None
                meta_json = None
                if metadatas is not None:
                    meta = _json_loads(row[1])
                    meta.update(metadatas[idx] or {})
                    meta_json = _json_dumps(meta)
                emb_blob = None
                dim = None
                if embeddings is not None:
                    arr = _as_vector_array(embeddings[idx])
                    emb_blob = arr.tobytes()
                    dim = int(arr.size)
                    dims_to_check.append(dim)
                updates.append((doc_rowid, doc_id, doc, meta_json, emb_blob, dim))
            if embeddings is not None:
                self._ensure_collection_dimension(cur, collection_id, dims_to_check)
            # Only touch columns that were actually provided so doc-only
            # updates fire zero vector/metadata changelog triggers and
            # embedding-only updates do not fire metadata triggers.
            set_clauses = []
            if documents is not None:
                set_clauses.append("document = ?")
            if metadatas is not None:
                set_clauses.append("metadata_json = ?")
            if embeddings is not None:
                set_clauses.append("embedding = ?")
                set_clauses.append("dim = ?")
            set_clauses.append("updated_at = ?")
            update_sql = f"UPDATE documents SET {', '.join(set_clauses)} WHERE rowid = ?"
            fts_enabled = self._fts_available(cur) if documents is not None else False
            for doc_rowid, doc_id, doc, meta_json, emb_blob, dim in updates:
                params: list[Any] = []
                if documents is not None:
                    params.append(doc)
                if metadatas is not None:
                    params.append(meta_json)
                if embeddings is not None:
                    params.append(emb_blob)
                    params.append(dim)
                params.append(_utcnow())
                params.append(doc_rowid)
                cur.execute(update_sql, params)
                if documents is not None:
                    self._replace_fts(
                        cur,
                        collection_id,
                        doc_id,
                        doc,
                        doc_rowid=doc_rowid,
                        existed=True,
                        fts_enabled=fts_enabled,
                    )

    def _rows(
        self,
        cur,
        *,
        where=None,
        where_document=None,
        limit=None,
        offset=None,
        spec: Optional[_IncludeSpec] = None,
    ) -> list[dict]:
        validate_where(where)
        validate_where(where_document)
        spec = spec or _IncludeSpec.resolve(None, default_distances=False)
        collection_id = self._collection_id(cur)
        push = _get_where_sql(
            where,
            collection_id=collection_id,
            locus_columns=self._handle.has_locus_columns,
        )
        python_where = where is not None and push is None
        need_doc = spec.documents or bool(where_document)
        need_meta = spec.metadatas or python_where or need_doc
        need_emb = spec.embeddings
        cols = ["id"]
        if need_doc:
            cols.append("document")
        if need_meta:
            cols.append("metadata_json")
        if need_emb:
            cols.append("embedding")
        sql = f"SELECT {', '.join(cols)}\nFROM documents\nWHERE collection_id = ?"
        params: list = [collection_id]
        if push is not None and where:
            extra_sql, extra_params = push
            sql += " AND " + extra_sql
            params.extend(extra_params)
            # ``rowid + 0`` prevents SQLite's optimizer from abandoning the locus /
            # source_file index in favor of an ordered full-collection scan on
            # ``idx_documents_collection`` when ``LIMIT`` is present.
            sql += "\nORDER BY rowid + 0"
        else:
            sql += "\nORDER BY rowid"
        # Equality where is applied in SQL, so LIMIT/OFFSET are safe there too.
        # Python-side filters still have to scan, then slice.
        can_limit = (not python_where) and not where_document
        if can_limit and (limit is not None or offset):
            if limit is not None:
                sql += "\nLIMIT ?"
                params.append(int(limit))
            elif offset:
                sql += "\nLIMIT -1"
            if offset:
                sql += "\nOFFSET ?"
                params.append(int(offset))
        raw = cur.execute(sql, params).fetchall()
        out = []
        for row in raw:
            idx = 1
            doc = ""
            meta: dict = {}
            emb_blob = None
            if need_doc:
                doc = row[idx] or ""
                idx += 1
            if need_meta:
                doc, meta = decode_record(doc, _json_loads(row[idx]))
                idx += 1
            if need_emb:
                emb_blob = row[idx]
            if python_where and not matches_where(meta, where):
                continue
            if where_document and not matches_where_document(doc, where_document):
                continue
            out.append(
                {
                    "id": row[0],
                    "document": doc,
                    "metadata": meta,
                    "embedding": emb_blob,
                }
            )
        return out

    def _rows_by_ids(self, cur, collection_id: int, ids: list[str], spec: _IncludeSpec) -> dict:
        """Fetch requested columns for ``ids`` via ``IN``, keyed by id."""
        unique = []
        seen = set()
        for doc_id in ids:
            if doc_id not in seen:
                seen.add(doc_id)
                unique.append(doc_id)
        if not unique:
            return {}
        need_meta = spec.documents or spec.metadatas
        cols = ["id"]
        if spec.documents:
            cols.append("document")
        if need_meta:
            cols.append("metadata_json")
        if spec.embeddings:
            cols.append("embedding")
        by_id: dict = {}
        for start in range(0, len(unique), 900):
            chunk = unique[start : start + 900]
            placeholders = ",".join("?" for _ in chunk)
            for row in cur.execute(
                f"SELECT {', '.join(cols)} FROM documents "
                f"WHERE collection_id = ? AND id IN ({placeholders})",
                (collection_id, *chunk),
            ):
                idx = 1
                doc = ""
                meta: dict = {}
                emb_blob = None
                if spec.documents:
                    doc = row[idx] or ""
                    idx += 1
                if need_meta:
                    doc, meta = decode_record(doc, _json_loads(row[idx]))
                    idx += 1
                if spec.embeddings:
                    emb_blob = row[idx]
                by_id[row[0]] = {
                    "id": row[0],
                    "document": doc,
                    "metadata": meta,
                    "embedding": emb_blob,
                }
        return by_id

    def _index_version(self, cur):
        if self._handle.immutable:
            db_file = os.path.join(self._handle.palace_path, _DB_FILENAME)
            # Immutable SQLite connections do not observe peer commits at all.
            # Reject an obsolete snapshot instead of combining it with a fresh
            # query; the next attempt reopens through the backend.
            try:
                wal_has_frames = os.path.getsize(db_file + "-wal") > 0
            except FileNotFoundError:
                wal_has_frames = False
            # SQLite's native read-only opener may leave empty sidecars. They
            # contain no newer data; nonempty WALs or main-file changes do.
            if (
                self._backend._database_signature(db_file) != self._handle.immutable_signature
                or wal_has_frames
            ):
                raise _SnapshotChanged()
        elif (
            self._handle.read_only
            and self._handle.file_identity is not None
            and self._backend is not None
        ):
            db_file = os.path.join(self._handle.palace_path, _DB_FILENAME)
            if self._backend._file_identity(db_file) != self._handle.file_identity:
                raise _SnapshotChanged()
        return (
            self._handle.conn,
            int(cur.execute("PRAGMA data_version").fetchone()[0]),
            self._handle.conn.total_changes,
        )

    def query(self, **kwargs) -> QueryResult:
        for _ in range(3):
            try:
                return self._query_once(**kwargs)
            except _SnapshotChanged:
                with self._handle.lock:
                    native_entry = self._handle._native_cache.get(self._collection_name)
                    if native_entry is not None:
                        native_entry.version = None
                    for vec_entry in self._handle._vector_cache.values():
                        vec_entry.version = None
        raise BackendError("Palace changed repeatedly during exact search; retry the query")

    @staticmethod
    def _top_k_segment(
        seg: _Segment,
        q: np.ndarray,
        k: int,
        positions: Optional[np.ndarray],
        *,
        rowids_sorted: bool,
    ) -> list[tuple[float, int, _Segment, int]]:
        """Exact top-k candidates from one segment ordered by (distance, rowid)."""
        if k <= 0 or seg.matrix.size == 0:
            return []
        if positions is None:
            live_n = len(seg.rowids) - seg.tombstone_count
            if live_n <= 0:
                return []
            dist = _cosine_distances(seg.matrix, q, seg.norms)
            if seg.tombstones is not None:
                dist[seg.tombstones] = np.inf
            take = min(k, live_n)
        else:
            if not positions.size:
                return []
            # Advanced indexing copies vectors. Gather bounded chunks,
            # then apply one exact stable top-k to all scores.
            dist = np.empty(len(positions), dtype=np.float32)
            for start in range(0, len(positions), _LOAD_CHUNK_ROWS):
                rows = positions[start : start + _LOAD_CHUNK_ROWS]
                dist[start : start + len(rows)] = _cosine_distances(
                    seg.matrix[rows], q, seg.norms[rows]
                )
            take = min(k, int(dist.size))

        if take < int(dist.size):
            # Preserve exact rowid ascending tie-break, including ties at the cutoff.
            cutoff = np.partition(dist, take - 1)[take - 1]
            below = np.flatnonzero(dist < cutoff)
            need = take - len(below)
            if need > 0:
                tied = np.flatnonzero(dist == cutoff)
                if not rowids_sorted and len(tied) > need:
                    tied_slots = tied if positions is None else positions[tied]
                    tied = tied[np.argsort(seg.rowids[tied_slots], kind="mergesort")[:need]]
                else:
                    tied = tied[:need]
                selected = np.concatenate((below, tied))
            else:
                selected = below
        else:
            selected = (
                np.flatnonzero(np.isfinite(dist))
                if seg.tombstones is not None and positions is None
                else np.arange(int(dist.size), dtype=np.intp)
            )

        sel_slots = selected if positions is None else positions[selected]
        if rowids_sorted:
            order = selected[np.argsort(dist[selected], kind="mergesort")]
            ordered_slots = order if positions is None else positions[order]
            return [
                (float(dist[int(o)]), int(seg.rowids[int(s)]), seg, int(s))
                for o, s in zip(order, ordered_slots)
            ]
        candidates = [
            (float(dist[int(idx)]), int(seg.rowids[int(slot)]), seg, int(slot))
            for idx, slot in zip(selected, sel_slots)
        ]
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[:take]

    def _query_once(
        self,
        *,
        query_texts=None,
        query_embeddings=None,
        n_results=10,
        where=None,
        where_document=None,
        include=None,
    ) -> QueryResult:
        if query_texts is not None:
            raise ValueError(
                "sqlite_exact requires query_embeddings; use palace.get_collection wrapper"
            )
        if query_embeddings is None:
            raise ValueError("query requires query_embeddings")
        if not query_embeddings:
            raise ValueError("query input must be a non-empty list")

        spec = _IncludeSpec.resolve(include, default_distances=True)
        outer_ids: list[list[str]] = []
        outer_docs: list[list[str]] = []
        outer_metas: list[list[dict]] = []
        outer_dists: list[list[float]] = []
        outer_embeds: list[list[list[float]]] = []
        n_results = max(0, int(n_results))

        with self._cursor() as cur:
            snapshot = self._index_version(cur)
            collection_id = self._collection_id(cur)
            expected_dim = self._collection_dimension(cur, collection_id)

            seg_vec, base_pos, delta_pos = self._rank_vectors(
                cur, collection_id, where=where, where_document=where_document
            )
            base_seg = seg_vec.base
            delta_seg = seg_vec.delta

            is_batch = isinstance(query_embeddings, (list, tuple)) and len(query_embeddings) > 1
            if is_batch and base_pos is not None and len(base_pos) <= _LOAD_CHUNK_ROWS:
                # Share a small gather across a batch. Large masks must still
                # use bounded chunks, even if several queries arrive together.
                base_seg = _Segment(
                    rowids=base_seg.rowids[base_pos],
                    ids=[base_seg.ids[int(i)] for i in base_pos],
                    matrix=base_seg.matrix[base_pos],
                    norms=base_seg.norms[base_pos],
                    facets=base_seg.facets,
                )
                base_pos = None
            if (
                is_batch
                and delta_seg is not None
                and delta_pos is not None
                and len(delta_pos) <= _LOAD_CHUNK_ROWS
            ):
                delta_seg = _Segment(
                    rowids=delta_seg.rowids[delta_pos],
                    ids=[delta_seg.ids[int(i)] for i in delta_pos],
                    matrix=delta_seg.matrix[delta_pos],
                    norms=delta_seg.norms[delta_pos],
                    facets=delta_seg.facets,
                )
                delta_pos = None

            live_total = seg_vec.live_count
            seg_dim = seg_vec.dim

            for query_vector in query_embeddings:
                q = _as_vector_array(query_vector)
                if expected_dim is not None and int(q.size) != expected_dim:
                    raise DimensionMismatchError(
                        f"sqlite_exact collection {self._collection_name!r} expects "
                        f"embedding dimension {expected_dim}, got {int(q.size)}"
                    )
                if live_total == 0 or n_results == 0:
                    outer_ids.append([])
                    outer_docs.append([])
                    outer_metas.append([])
                    outer_dists.append([])
                    if spec.embeddings:
                        outer_embeds.append([])
                    continue
                if seg_dim > 0 and seg_dim != q.size:
                    raise DimensionMismatchError(
                        f"sqlite_exact collection {self._collection_name!r} expects "
                        f"embedding dimension {seg_dim}, got {int(q.size)}"
                    )
                base_hits = self._top_k_segment(
                    base_seg, q, n_results, base_pos, rowids_sorted=True
                )
                if delta_seg is not None and len(delta_seg.rowids) > 0:
                    delta_hits = self._top_k_segment(
                        delta_seg, q, n_results, delta_pos, rowids_sorted=False
                    )
                    if not delta_hits:
                        merged = base_hits
                    elif not base_hits:
                        merged = delta_hits
                    else:
                        merged = sorted(
                            base_hits + delta_hits, key=lambda item: (item[0], item[1])
                        )[:n_results]
                else:
                    merged = base_hits

                top_ids = [seg.ids[slot] for _, _, seg, slot in merged]
                docs_by_id: dict[str, str] = {}
                metas_by_id: dict[str, dict] = {}
                if spec.documents or spec.metadatas:
                    docs_by_id, metas_by_id = self._hydrate(cur, collection_id, top_ids, spec)
                outer_ids.append(top_ids)
                outer_docs.append(
                    [docs_by_id.get(doc_id, "") for doc_id in top_ids] if spec.documents else []
                )
                outer_metas.append(
                    [metas_by_id.get(doc_id, {}) for doc_id in top_ids] if spec.metadatas else []
                )
                outer_dists.append(
                    [dist_val for dist_val, _, _, _ in merged] if spec.distances else []
                )
                if spec.embeddings:
                    outer_embeds.append(
                        [seg.matrix[slot].astype(float).tolist() for _, _, seg, slot in merged]
                    )

            if snapshot != self._index_version(cur):
                raise _SnapshotChanged()

        return QueryResult(
            ids=outer_ids,
            documents=outer_docs,
            metadatas=outer_metas,
            distances=outer_dists,
            embeddings=outer_embeds if spec.embeddings else None,
        )

    def _is_changelog_ready(self, cur) -> bool:
        """Verify vector_changelog, meta keys and all 8 triggers exist (cached by schema_version)."""
        schema_version = int(cur.execute("PRAGMA schema_version").fetchone()[0])
        if self._handle._changelog_schema_version == schema_version:
            return self._handle._changelog_ready
        ready = False
        try:
            has_table = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vector_changelog'"
            ).fetchone()
            if has_table is not None:
                placeholders = ",".join("?" for _ in _CHANGELOG_TRIGGERS)
                trig_count = int(
                    cur.execute(
                        f"SELECT COUNT(*) FROM sqlite_master "
                        f"WHERE type = 'trigger' AND name IN ({placeholders})",
                        _CHANGELOG_TRIGGERS,
                    ).fetchone()[0]
                )
                if trig_count == _CHANGELOG_TRIGGER_COUNT:
                    meta_count = int(
                        cur.execute(
                            "SELECT COUNT(*) FROM meta WHERE key IN (?, ?)",
                            (_CHANGELOG_EPOCH_KEY, _CHANGELOG_FLOOR_KEY),
                        ).fetchone()[0]
                    )
                    ready = meta_count == 2
        except sqlite3.OperationalError:
            ready = False
        self._handle._changelog_schema_version = schema_version
        self._handle._changelog_ready = ready
        return ready

    def _probe_changelog(
        self, cur, collection_id: int
    ) -> Optional[tuple[str, int, int, int, int, int]]:
        """Probe (epoch, floor_seq, global_head_seq, coll_head_seq, min_rowid, max_rowid)."""
        try:
            row = cur.execute(
                """
                SELECT
                    (SELECT value FROM meta WHERE key = ?),
                    (SELECT value FROM meta WHERE key = ?),
                    COALESCE((SELECT MAX(seq) FROM vector_changelog), 0),
                    COALESCE((SELECT MAX(seq) FROM vector_changelog WHERE collection_id = ?), 0),
                    COALESCE((SELECT MIN(rowid) FROM documents WHERE collection_id = ?), 0),
                    COALESCE((SELECT MAX(rowid) FROM documents WHERE collection_id = ?), 0)
                """,
                (
                    _CHANGELOG_EPOCH_KEY,
                    _CHANGELOG_FLOOR_KEY,
                    collection_id,
                    collection_id,
                    collection_id,
                ),
            ).fetchone()
        except sqlite3.OperationalError:
            self._handle._changelog_schema_version = None
            self._handle._changelog_ready = False
            return None
        if row is None or row[0] is None or row[1] is None:
            return None
        try:
            epoch = str(row[0])
            floor_seq = int(row[1])
            max_seq = int(row[2])
            coll_head_seq = int(row[3])
            min_rowid = int(row[4])
            max_rowid = int(row[5])
        except (TypeError, ValueError):
            return None
        global_head_seq = max(floor_seq, max_seq)
        return epoch, floor_seq, global_head_seq, coll_head_seq, min_rowid, max_rowid

    @staticmethod
    def _coalesce_changelog_ops(
        cur, collection_id: int, old_seq: int
    ) -> Optional[tuple[list[int], list[int], list[int], list[int]]]:
        """Stream and coalesce changelog rows > ``old_seq`` for ``collection_id``."""
        changes: dict[int, tuple[bool, bool, int]] = {}
        vec_like: set[int] = set()
        stream = cur.connection.execute(
            """
            SELECT doc_rowid, op
            FROM vector_changelog
            WHERE collection_id = ? AND seq > ?
            ORDER BY seq
            """,
            (collection_id, old_seq),
        )
        with contextlib.closing(stream):
            while chunk := stream.fetchmany(_LOAD_CHUNK_ROWS):
                for raw_rowid, raw_op in chunk:
                    doc_rowid = int(raw_rowid)
                    op = int(raw_op)
                    prev = changes.get(doc_rowid)
                    is_vec_op = op in (
                        _CHANGELOG_OP_INSERT,
                        _CHANGELOG_OP_DELETE,
                        _CHANGELOG_OP_UPDATE_VEC,
                    )
                    if prev is None:
                        has_vec = is_vec_op
                        has_reconcile = op == _CHANGELOG_OP_RECONCILE
                    else:
                        has_vec = prev[0] or is_vec_op
                        has_reconcile = prev[1] or op == _CHANGELOG_OP_RECONCILE
                    changes[doc_rowid] = (has_vec, has_reconcile, op)
                    if op == _CHANGELOG_OP_DELETE:
                        vec_like.discard(doc_rowid)
                    elif has_vec or has_reconcile:
                        vec_like.add(doc_rowid)
                if len(vec_like) > _MAX_DELTA_ROWS:
                    return None

        delete_rowids: list[int] = []
        upsert_rowids: list[int] = []
        reconcile_rowids: list[int] = []
        meta_rowids: list[int] = []
        for doc_rowid, (has_vec, has_reconcile, last_op) in changes.items():
            if last_op == _CHANGELOG_OP_DELETE:
                delete_rowids.append(doc_rowid)
            elif has_reconcile:
                reconcile_rowids.append(doc_rowid)
            elif has_vec:
                upsert_rowids.append(doc_rowid)
            else:
                meta_rowids.append(doc_rowid)
        if len(upsert_rowids) + len(reconcile_rowids) > _MAX_DELTA_ROWS:
            return None
        return delete_rowids, upsert_rowids, reconcile_rowids, meta_rowids

    def _fetch_delta_rows(
        self,
        cur,
        collection_id: int,
        delete_rowids: list[int],
        upsert_rowids: list[int],
        reconcile_rowids: list[int],
        meta_rowids: list[int],
    ) -> Optional[
        tuple[
            list[tuple[int, str, bytes, Any, Any, Any]],
            list[tuple[int, Any, Any, Any]],
            list[int],
        ]
    ]:
        """Fetch only changed rows for coalesced delta ops inside the active read txn."""
        wing_expr = _json_field_sql("wing", locus_columns=self._handle.has_locus_columns)
        room_expr = _json_field_sql("room", locus_columns=self._handle.has_locus_columns)
        upserts: list[tuple[int, str, bytes, Any, Any, Any]] = []
        full_fetch_rowids = upsert_rowids + reconcile_rowids
        if full_fetch_rowids:
            fetched_full: dict[int, tuple[int, str, bytes, Any, Any, Any]] = {}
            for start in range(0, len(full_fetch_rowids), 900):
                chunk_ids = full_fetch_rowids[start : start + 900]
                placeholders = ",".join("?" for _ in chunk_ids)
                for row in cur.execute(
                    f"""
                    SELECT rowid, id, embedding, {wing_expr}, {room_expr},
                           json_extract(metadata_json, '$.source_file')
                    FROM documents
                    WHERE collection_id = ? AND rowid IN ({placeholders})
                    """,
                    (collection_id, *chunk_ids),
                ):
                    rid = int(row[0])
                    blob = row[2]
                    fetched_full[rid] = (
                        rid,
                        str(row[1]),
                        bytes(blob) if blob is not None else b"",
                        row[3],
                        row[4],
                        row[5],
                    )
            for rid in upsert_rowids:
                item = fetched_full.get(rid)
                if item is None:
                    return None
                upserts.append(item)
            for rid in reconcile_rowids:
                item = fetched_full.get(rid)
                if item is None:
                    delete_rowids.append(rid)
                else:
                    upserts.append(item)

        meta_updates: list[tuple[int, Any, Any, Any]] = []
        if meta_rowids:
            for start in range(0, len(meta_rowids), 900):
                chunk_ids = meta_rowids[start : start + 900]
                placeholders = ",".join("?" for _ in chunk_ids)
                for row in cur.execute(
                    f"""
                    SELECT rowid, {wing_expr}, {room_expr},
                           json_extract(metadata_json, '$.source_file')
                    FROM documents
                    WHERE collection_id = ? AND rowid IN ({placeholders})
                    """,
                    (collection_id, *chunk_ids),
                ):
                    meta_updates.append((int(row[0]), row[1], row[2], row[3]))
            if len(meta_updates) != len(meta_rowids):
                return None

        return upserts, meta_updates, delete_rowids

    def _read_delta_from_sqlite(
        self,
        cur,
        collection_id: int,
        watermark: tuple[str, int, int, int],
        schema_version: Optional[int],
    ) -> tuple[str, Any, Optional[tuple], bool]:
        """Atomically probe and coalesce changelog mutations in one short read txn."""
        conn = self._handle.conn
        started_tx = not conn.in_transaction
        if started_tx:
            cur.execute("BEGIN")
        tx_snapshot: Optional[tuple] = None
        status = "full_reload"
        payload: Any = None
        try:
            # SQLite backup into an existing DB changes its schema cookie,
            # as does dropping/reinstalling a trigger. Even an identical log
            # cursor can now describe different vectors. Compare *this* base's
            # cookie inside the read transaction, not the last handle probe.
            if (
                not self._is_changelog_ready(cur)
                or schema_version is None
                or schema_version != self._handle._changelog_schema_version
            ):
                return "full_reload", None, None, False
            # Execute the probe query FIRST so SQLite acquires the WAL read
            # snapshot before we capture tx_snapshot inside that same snapshot.
            probe = self._probe_changelog(cur, collection_id)
            tx_snapshot = self._index_version(cur)
            if probe is None:
                return "full_reload", None, tx_snapshot, False
            epoch, floor_seq, global_head_seq, coll_head_seq, min_rowid, max_rowid = probe
            old_epoch, old_seq, old_min_rowid, old_max_rowid = watermark
            if epoch != old_epoch or old_seq < floor_seq or global_head_seq < old_seq:
                return "full_reload", None, tx_snapshot, False
            new_watermark = (epoch, global_head_seq, min_rowid, max_rowid)
            if coll_head_seq <= old_seq:
                if (min_rowid, max_rowid) != (old_min_rowid, old_max_rowid):
                    return "full_reload", None, tx_snapshot, False
                status = "noop"
                payload = new_watermark
            else:
                coalesced = self._coalesce_changelog_ops(cur, collection_id, old_seq)
                if coalesced is None:
                    return "full_reload", None, tx_snapshot, False
                fetched = self._fetch_delta_rows(cur, collection_id, *coalesced)
                if fetched is None:
                    return "full_reload", None, tx_snapshot, False
                upserts, meta_updates, delete_rowids = fetched
                status = "delta"
                payload = (upserts, meta_updates, delete_rowids, new_watermark)
        finally:
            if started_tx and conn.in_transaction:
                conn.commit()

        post_ok = False
        if tx_snapshot is not None:
            try:
                post_ok = self._index_version(cur) == tx_snapshot
            except _SnapshotChanged:
                post_ok = False
        return status, payload, tx_snapshot, post_ok

    @staticmethod
    def _decode_python_upserts(
        upserts: list[tuple[int, str, bytes, Any, Any, Any]],
        target_dim: int,
        expected_dim: Optional[int],
    ) -> Optional[tuple[int, list[tuple[int, str, np.ndarray, Any, Any, Any]]]]:
        decoded: list[tuple[int, str, np.ndarray, Any, Any, Any]] = []
        for rid, doc_id, blob, wing, room, source_file in upserts:
            vec = _decode_array(blob)
            if vec is None:
                return None
            if expected_dim is not None and vec.size != expected_dim:
                return None
            if target_dim == 0:
                target_dim = int(vec.size)
            elif vec.size != target_dim:
                return None
            decoded.append((rid, doc_id, vec, wing, room, source_file))
        return target_dim, decoded

    @staticmethod
    def _build_python_delta_segment(
        old_delta: Optional[_Segment],
        old_delta_pos: dict[int, int],
        keep_slots: list[int],
        decoded_upserts: list[tuple[int, str, np.ndarray, Any, Any, Any]],
        delta_meta_updates: dict[int, tuple[Any, Any, Any]],
        target_dim: int,
    ) -> Optional[_Segment]:
        total_delta = len(keep_slots) + len(decoded_upserts)
        if total_delta == 0:
            return None
        if (
            old_delta is not None
            and not decoded_upserts
            and len(keep_slots) == len(old_delta.rowids)
        ):
            updated_facets = old_delta.facets.clone_with_updates(
                [(old_delta_pos[rid], *vals) for rid, vals in delta_meta_updates.items()]
            )
            return _Segment(
                rowids=old_delta.rowids,
                ids=old_delta.ids,
                matrix=old_delta.matrix,
                norms=old_delta.norms,
                facets=updated_facets,
            )

        d_rowids = np.empty(total_delta, dtype=np.int64)
        d_ids: list[str] = []
        d_matrix = np.empty((total_delta, target_dim), dtype=np.float32)
        d_norms = np.empty(total_delta, dtype=np.float32)
        d_facets = _VectorFacets()
        dropped_keys: set[str] = set()
        pos = 0
        if old_delta is not None and keep_slots:
            reverse = old_delta.facets.reverse_lookup()
            for key in _CACHED_META_KEYS:
                if key not in old_delta.facets.values:
                    dropped_keys.add(key)
            keep_arr = np.asarray(keep_slots, dtype=np.intp)
            k_len = len(keep_slots)
            d_rowids[:k_len] = old_delta.rowids[keep_arr]
            d_matrix[:k_len] = old_delta.matrix[keep_arr]
            d_norms[:k_len] = old_delta.norms[keep_arr]
            for slot in keep_slots:
                rid = int(old_delta.rowids[slot])
                d_ids.append(old_delta.ids[slot])
                if rid in delta_meta_updates:
                    w, r, sf = delta_meta_updates[rid]
                    d_facets.append(w, r, sf)
                else:
                    d_facets.append_decoded(
                        old_delta.facets.raw_value_at("wing", slot, reverse),
                        old_delta.facets.raw_value_at("room", slot, reverse),
                        old_delta.facets.raw_value_at("source_file", slot, reverse),
                    )
            pos = k_len
        if decoded_upserts:
            upsert_start = pos
            for rid, doc_id, vec, wing, room, source_file in decoded_upserts:
                d_rowids[pos] = rid
                d_ids.append(doc_id)
                d_matrix[pos] = vec
                d_facets.append(wing, room, source_file)
                pos += 1
            with np.errstate(over="ignore", under="ignore"):
                d_norms[upsert_start:pos] = np.linalg.norm(d_matrix[upsert_start:pos], axis=1)
        for key in dropped_keys:
            d_facets.values.pop(key, None)
        return _Segment(
            rowids=d_rowids,
            ids=d_ids,
            matrix=d_matrix,
            norms=d_norms,
            facets=d_facets,
        )

    @staticmethod
    def _promote_dead_base(
        new_delta: Optional[_Segment],
        target_dim: int,
        new_watermark: tuple[str, int, int, int],
    ) -> _SegmentedVectors:
        if new_delta is None:
            promoted = _Segment(
                rowids=np.empty(0, dtype=np.int64),
                ids=[],
                matrix=np.zeros((0, target_dim), dtype=np.float32),
                norms=np.zeros((0,), dtype=np.float32),
                facets=_VectorFacets(),
            )
        else:
            order = np.argsort(new_delta.rowids, kind="mergesort")
            promoted = _Segment(
                rowids=new_delta.rowids[order],
                ids=[new_delta.ids[int(i)] for i in order],
                matrix=np.ascontiguousarray(new_delta.matrix[order]),
                norms=new_delta.norms[order].copy(),
                facets=new_delta.facets.reorder(order),
            )
        return _SegmentedVectors(
            base=promoted,
            delta=None,
            watermark=new_watermark,
            version=None,
        )

    @classmethod
    def _apply_python_delta(
        cls,
        snapshot: _SegmentedVectors,
        upserts: list[tuple[int, str, bytes, Any, Any, Any]],
        meta_updates: list[tuple[int, Any, Any, Any]],
        delete_rowids: list[int],
        new_watermark: tuple[str, int, int, int],
        expected_dim: Optional[int],
    ) -> Optional[_SegmentedVectors]:
        """Apply coalesced SQLite mutations to a Python two-segment snapshot."""
        base = snapshot.base
        old_delta = snapshot.delta
        decoded_pair = cls._decode_python_upserts(
            upserts, snapshot.dim or (expected_dim or 0), expected_dim
        )
        if decoded_pair is None:
            return None
        target_dim, decoded_upserts = decoded_pair

        new_tombstones = base.tombstones
        tombstones_copied = False
        new_tombstone_count = base.tombstone_count

        def mark_base_dead(slot: int) -> None:
            nonlocal new_tombstones, tombstones_copied, new_tombstone_count
            if new_tombstones is None:
                new_tombstones = np.zeros(len(base.rowids), dtype=bool)
                tombstones_copied = True
            elif not tombstones_copied:
                new_tombstones = new_tombstones.copy()
                tombstones_copied = True
            if not new_tombstones[slot]:
                new_tombstones[slot] = True
                new_tombstone_count += 1

        drop_delta: set[int] = set(delete_rowids)
        for rid in delete_rowids:
            slot = _find_sorted_rowid(base.rowids, rid)
            if slot >= 0:
                mark_base_dead(slot)
        for rid, *_ in decoded_upserts:
            drop_delta.add(rid)
            slot = _find_sorted_rowid(base.rowids, rid)
            if slot >= 0:
                mark_base_dead(slot)

        old_delta_pos = (
            {int(rid): i for i, rid in enumerate(old_delta.rowids)} if old_delta is not None else {}
        )
        delta_meta_updates: dict[int, tuple[Any, Any, Any]] = {}
        base_meta_updates: list[tuple[int, Any, Any, Any]] = []
        for rid, wing, room, source_file in meta_updates:
            if rid in old_delta_pos and rid not in drop_delta:
                delta_meta_updates[rid] = (wing, room, source_file)
                continue
            slot = _find_sorted_rowid(base.rowids, rid)
            if slot < 0 or (new_tombstones is not None and bool(new_tombstones[slot])):
                return None
            base_meta_updates.append((slot, wing, room, source_file))

        new_base_facets = (
            base.facets.clone_with_updates(base_meta_updates) if base_meta_updates else base.facets
        )
        new_base = _Segment(
            rowids=base.rowids,
            ids=base.ids,
            matrix=base.matrix,
            norms=base.norms,
            facets=new_base_facets,
            tombstones=new_tombstones if new_tombstone_count > 0 else None,
            tombstone_count=new_tombstone_count,
        )
        keep_slots = (
            [i for i, rid in enumerate(old_delta.rowids) if int(rid) not in drop_delta]
            if old_delta is not None
            else []
        )
        new_delta = cls._build_python_delta_segment(
            old_delta, old_delta_pos, keep_slots, decoded_upserts, delta_meta_updates, target_dim
        )

        # Auto-promotion: when base is empty or 100% dead, promote delta
        # (sorted by rowid) straight into a clean BaseSegment.
        if new_base.tombstone_count == len(new_base.rowids):
            return cls._promote_dead_base(new_delta, target_dim, new_watermark)

        return _SegmentedVectors(
            base=new_base,
            delta=new_delta,
            watermark=new_watermark,
            version=None,
        )

    @staticmethod
    def _compact_python_snapshot(snapshot: _SegmentedVectors) -> _SegmentedVectors:
        """Merge live base and delta rows sorted by rowid into one clean base."""
        base = snapshot.base
        delta = snapshot.delta
        if base.tombstones is not None:
            live_base = np.flatnonzero(~base.tombstones)
        else:
            live_base = np.arange(len(base.rowids), dtype=np.intp)
        n_base = len(live_base)
        n_delta = len(delta.rowids) if delta is not None else 0
        total = n_base + n_delta
        dim = snapshot.dim
        if total == 0:
            clean = _Segment(
                rowids=np.empty(0, dtype=np.int64),
                ids=[],
                matrix=np.zeros((0, dim), dtype=np.float32),
                norms=np.zeros((0,), dtype=np.float32),
                facets=_VectorFacets(),
            )
            return _SegmentedVectors(
                base=clean,
                delta=None,
                watermark=snapshot.watermark,
                version=snapshot.version,
            )

        if n_delta == 0:
            clean = _Segment(
                rowids=base.rowids[live_base].copy(),
                ids=[base.ids[int(i)] for i in live_base],
                matrix=np.ascontiguousarray(base.matrix[live_base]),
                norms=base.norms[live_base].copy(),
                facets=base.facets.reorder(live_base),
            )
            return _SegmentedVectors(
                base=clean,
                delta=None,
                watermark=snapshot.watermark,
                version=snapshot.version,
            )

        assert delta is not None
        combined_rowids = np.concatenate((base.rowids[live_base], delta.rowids))
        order = np.argsort(combined_rowids, kind="mergesort")
        out_rowids = combined_rowids[order]
        out_matrix = np.empty((total, dim), dtype=np.float32)
        out_norms = np.empty(total, dtype=np.float32)
        out_ids: list[str] = []
        out_facets = _VectorFacets()
        base_rev = base.facets.reverse_lookup()
        delta_rev = delta.facets.reverse_lookup()
        dropped_keys = {
            key
            for key in _CACHED_META_KEYS
            if key not in base.facets.values or key not in delta.facets.values
        }
        for out_idx, raw_pos in enumerate(order):
            pos = int(raw_pos)
            if pos < n_base:
                slot = int(live_base[pos])
                out_ids.append(base.ids[slot])
                out_matrix[out_idx] = base.matrix[slot]
                out_norms[out_idx] = base.norms[slot]
                out_facets.append_decoded(
                    base.facets.raw_value_at("wing", slot, base_rev),
                    base.facets.raw_value_at("room", slot, base_rev),
                    base.facets.raw_value_at("source_file", slot, base_rev),
                )
            else:
                slot = pos - n_base
                out_ids.append(delta.ids[slot])
                out_matrix[out_idx] = delta.matrix[slot]
                out_norms[out_idx] = delta.norms[slot]
                out_facets.append_decoded(
                    delta.facets.raw_value_at("wing", slot, delta_rev),
                    delta.facets.raw_value_at("room", slot, delta_rev),
                    delta.facets.raw_value_at("source_file", slot, delta_rev),
                )
        for key in dropped_keys:
            out_facets.values.pop(key, None)
        clean = _Segment(
            rowids=out_rowids,
            ids=out_ids,
            matrix=out_matrix,
            norms=out_norms,
            facets=out_facets,
        )
        return _SegmentedVectors(
            base=clean,
            delta=None,
            watermark=snapshot.watermark,
            version=snapshot.version,
        )

    def _try_incremental_python_sync(
        self,
        cur,
        collection_id: int,
        cached: _SegmentedVectors,
        expected: Optional[int],
    ) -> Optional[_SegmentedVectors]:
        assert cached.watermark is not None
        status, payload, tx_snapshot, post_ok = self._read_delta_from_sqlite(
            cur, collection_id, cached.watermark, cached.schema_version
        )
        if status == "full_reload":
            return None
        stamped = tx_snapshot if post_ok else None
        if status == "noop":
            cached.watermark = payload
            cached.version = stamped
            self._record_cache_stat("noop_syncs")
            return cached

        upserts, meta_updates, delete_rowids, new_watermark = payload
        updated = self._apply_python_delta(
            cached, upserts, meta_updates, delete_rowids, new_watermark, expected
        )
        if updated is None:
            return None
        updated.version = stamped

        base_len = len(updated.base.rowids)
        if _needs_consolidation(
            base_len, updated.delta_rows, updated.delta_bytes, updated.tombstone_rows
        ):
            base_bytes = int(updated.base.matrix.nbytes)
            if base_bytes <= _COMPACT_BASE_BYTES_LIMIT:
                updated = self._compact_python_snapshot(updated)
                self._record_cache_stat("compactions")
            else:
                # Strictly 1x RAM: drop before full reload.
                del updated
                self._record_cache_stat("compactions")
                return None

        updated.schema_version = cached.schema_version
        updated.collection_name = self._collection_name
        self._handle._vector_cache[collection_id] = updated
        self._record_cache_stat("incremental_syncs")
        if not upserts and not delete_rowids and meta_updates:
            self._record_cache_stat("metadata_only_syncs")
        return updated

    def _full_reload_python(
        self, cur, collection_id: int, expected: Optional[int], snapshot: tuple
    ) -> _SegmentedVectors:
        conn = self._handle.conn
        started_tx = not conn.in_transaction
        if started_tx:
            cur.execute("BEGIN")
        try:
            watermark = None
            if self._is_changelog_ready(cur):
                probe = self._probe_changelog(cur, collection_id)
                if probe is not None:
                    epoch, _floor_seq, global_head_seq, _coll_head_seq, min_rowid, max_rowid = probe
                    watermark = (epoch, global_head_seq, min_rowid, max_rowid)
            tx_snapshot = self._index_version(cur)
            ids, matrix, norms, facets = self._load_all_vectors(cur, collection_id, expected)
        finally:
            if started_tx and conn.in_transaction:
                conn.commit()

        rowids = getattr(facets, "_rowids", None)
        if rowids is None or len(rowids) != len(ids) or getattr(facets, "_skipped_rows", False):
            if rowids is None or len(rowids) != len(ids):
                rowids = np.arange(len(ids), dtype=np.int64)
            watermark = None
        elif watermark is not None:
            loaded_min = int(rowids[0]) if len(rowids) > 0 else 0
            loaded_max = int(rowids[-1]) if len(rowids) > 0 else 0
            if (loaded_min, loaded_max) != (watermark[2], watermark[3]):
                watermark = None

        try:
            post_snapshot = self._index_version(cur)
        except _SnapshotChanged:
            stamped = None
        else:
            stamped = (
                tx_snapshot if (post_snapshot == tx_snapshot and tx_snapshot == snapshot) else None
            )

        base = _Segment(rowids=rowids, ids=ids, matrix=matrix, norms=norms, facets=facets)
        seg_vec = _SegmentedVectors(
            base=base,
            watermark=watermark,
            version=stamped,
            schema_version=self._handle._changelog_schema_version,
            collection_name=self._collection_name,
        )
        self._handle._vector_cache[collection_id] = seg_vec
        self._record_cache_stat("full_reloads")
        return seg_vec

    def _vector_snapshot(self, cur, collection_id) -> _SegmentedVectors:
        """Resolve one aligned two-segment snapshot while holding the handle lock."""
        expected = self._collection_dimension(cur, collection_id)
        version = self._index_version(cur)
        cache = self._handle._vector_cache
        cached = cache.get(collection_id)
        if cached is not None and cached.version == version:
            return cached

        if cached is not None and cached.watermark is not None:
            synced = self._try_incremental_python_sync(cur, collection_id, cached, expected)
            if synced is not None:
                return synced

        # Drop the previous matrix before loading its replacement (1x RAM).
        cache.pop(collection_id, None)
        del cached
        return self._full_reload_python(cur, collection_id, expected, version)

    def _rank_vectors(
        self,
        cur,
        collection_id: int,
        *,
        where,
        where_document,
    ) -> tuple[_SegmentedVectors, Optional[np.ndarray], Optional[np.ndarray]]:
        """Return two-segment snapshot and optional row positions for exact ranking.

        The full base embedding matrix and precomputed norms are cached on the
        handle after the first scan so later searches — filtered or not —
        incrementally sync via vector_changelog instead of re-reading every blob.
        Facet filters use the in-memory dictionary columns only when both base
        and delta support the predicate; otherwise membership falls back to SQL.
        """
        validate_where(where)
        validate_where(where_document)
        seg_vec = self._vector_snapshot(cur, collection_id)
        base = seg_vec.base
        delta = seg_vec.delta
        if (not where and not where_document) or seg_vec.live_count == 0:
            return seg_vec, None, None

        if not where_document:
            base_idx = base.facets.positions(where)
            delta_idx = (
                delta.facets.positions(where)
                if delta is not None and len(delta.rowids) > 0
                else np.empty(0, dtype=np.intp)
            )
            if base_idx is not None and delta_idx is not None:
                if base.tombstones is not None and base_idx.size > 0:
                    base_idx = base_idx[~base.tombstones[base_idx]]
                base_pos = (
                    None
                    if (base.tombstones is None and base_idx.size == len(base.rowids))
                    else base_idx
                )
                delta_pos = (
                    None if (delta is None or delta_idx.size == len(delta.rowids)) else delta_idx
                )
                return seg_vec, base_pos, delta_pos

        wanted = {
            row["id"]
            for row in self._rows(
                cur,
                where=where,
                where_document=where_document,
                spec=_IncludeSpec(documents=False, metadatas=False),
            )
        }
        if base.tombstones is None:
            base_idx = np.fromiter(
                (i for i, doc_id in enumerate(base.ids) if doc_id in wanted), dtype=np.intp
            )
            base_pos = None if base_idx.size == len(base.rowids) else base_idx
        else:
            base_pos = np.fromiter(
                (
                    i
                    for i in range(len(base.rowids))
                    if not base.tombstones[i] and base.ids[i] in wanted
                ),
                dtype=np.intp,
            )
        if delta is None or len(delta.rowids) == 0:
            delta_pos = None
        else:
            delta_idx = np.fromiter(
                (i for i, doc_id in enumerate(delta.ids) if doc_id in wanted), dtype=np.intp
            )
            delta_pos = None if delta_idx.size == len(delta.rowids) else delta_idx
        return seg_vec, base_pos, delta_pos

    def _vector_rows(self, cur, collection_id: int):
        """Count and stream the Python matrix in the same order as native pages."""
        wing_expr = _json_field_sql("wing", locus_columns=self._handle.has_locus_columns)
        room_expr = _json_field_sql("room", locus_columns=self._handle.has_locus_columns)
        # Stream rows into one preallocated matrix. ``fetchall()`` plus a list of
        # per-row arrays plus ``np.stack`` held roughly three copies of the matrix at once.
        total = cur.execute(
            "SELECT COUNT(*) FROM documents WHERE collection_id = ?", (collection_id,)
        ).fetchone()[0]
        stream = cur.execute(
            f"""
            SELECT rowid, id, embedding, {wing_expr}, {room_expr},
                   json_extract(metadata_json, '$.source_file')
            FROM documents
            WHERE collection_id = ?
            ORDER BY rowid
            """,
            (collection_id,),
        )
        return total, stream

    def _load_all_vectors(
        self, cur, collection_id: int, expected: Optional[int]
    ) -> tuple[list[str], np.ndarray, np.ndarray, _VectorFacets]:
        total, stream = self._vector_rows(cur, collection_id)
        ids: list[str] = []
        facets = _VectorFacets()
        rowids_buffer = np.empty(total, dtype=np.int64)
        buffer: Optional[np.ndarray] = None
        norm_buffer: Optional[np.ndarray] = None
        normed = 0
        skipped_rows = False
        while chunk := stream.fetchmany(_LOAD_CHUNK_ROWS):
            for doc_rowid, doc_id, blob, wing, room, source_file in chunk:
                vec = _decode_array(blob)
                if vec is None:
                    skipped_rows = True
                    continue
                if expected is not None and vec.size != expected:
                    skipped_rows = True
                    continue
                n = len(ids)
                if buffer is None:
                    alloc = max(total, 1)
                    buffer = np.empty((alloc, vec.size), dtype=np.float32)
                    norm_buffer = np.empty(alloc, dtype=np.float32)
                    if len(rowids_buffer) < alloc:
                        rowids_buffer = np.empty(alloc, dtype=np.int64)
                elif n == len(buffer):  # rows were added after COUNT(*)
                    buffer = np.concatenate([buffer, np.empty_like(buffer)])
                    norm_buffer = np.concatenate([norm_buffer, np.empty_like(norm_buffer)])
                    rowids_buffer = np.concatenate([rowids_buffer, np.empty_like(rowids_buffer)])
                if vec.size != buffer.shape[1]:
                    raise ValueError("all input arrays must have same shape")
                rowids_buffer[n] = int(doc_rowid)
                buffer[n] = vec
                ids.append(doc_id)
                facets.append(wing, room, source_file)
            if buffer is not None and len(ids) > normed:
                # Per chunk: one whole-matrix np.linalg.norm allocates a matrix-sized temporary.
                with np.errstate(over="ignore", under="ignore"):
                    norm_buffer[normed : len(ids)] = np.linalg.norm(
                        buffer[normed : len(ids)], axis=1
                    )
                normed = len(ids)
        facets._rowids = rowids_buffer[: len(ids)]
        facets._skipped_rows = skipped_rows
        if buffer is None:
            return (
                ids,
                np.zeros((0, expected or 0), dtype=np.float32),
                np.zeros((0,), dtype=np.float32),
                facets,
            )
        return ids, buffer[: len(ids)], norm_buffer[: len(ids)], facets

    def _hydrate(self, cur, collection_id: int, ids: list[str], spec) -> tuple[dict, dict]:
        docs: dict[str, str] = {}
        metas: dict[str, dict] = {}
        for start in range(0, len(ids), 900):
            for _, doc_id, doc, meta_json in self._document_rows(
                cur, collection_id, ids[start : start + 900], documents=spec.documents
            ):
                docs[doc_id], metas[doc_id] = decode_record(doc or "", _json_loads(meta_json))
        return docs, metas

    @staticmethod
    def _document_rows(cur, collection_id, keys, *, documents=True, by_rowid=False):
        """Fetch a bounded block. Never read the embedding column for hydration."""
        placeholders = ",".join("?" for _ in keys)
        doc_col = "document" if documents else "NULL"
        key = "rowid" if by_rowid else "id"
        return cur.execute(
            f"SELECT rowid, id, {doc_col}, metadata_json FROM documents "
            f"WHERE collection_id = ? AND {key} IN ({placeholders})",
            (collection_id, *keys),
        )

    def get(
        self,
        *,
        ids=None,
        where=None,
        where_document=None,
        limit=None,
        offset=None,
        include=None,
    ) -> GetResult:
        spec = _IncludeSpec.resolve(include, default_distances=False)
        # get(ids=...) must not scan the collection: look up by primary key.
        if ids is not None:
            validate_where(where)
            validate_where(where_document)
            lookup_spec = _IncludeSpec(
                documents=spec.documents or bool(where_document),
                metadatas=spec.metadatas or bool(where),
                distances=False,
                embeddings=spec.embeddings,
            )
            with self._cursor() as cur:
                collection_id = self._collection_id(cur)
                by_id = self._rows_by_ids(cur, collection_id, list(ids), lookup_spec)
            rows = [
                by_id[doc_id]
                for doc_id in ids
                if doc_id in by_id
                and matches_where(by_id[doc_id]["metadata"], where)
                and matches_where_document(by_id[doc_id]["document"], where_document)
            ]
            if offset:
                rows = rows[offset:]
            if limit is not None:
                rows = rows[:limit]
            return self._get_result(rows, spec)

        # Unfiltered (or SQL-pushable equality) pages: LIMIT/OFFSET in SQL.
        # Negative bounds stay on the Python slice path — SQLite does not
        # honor a negative LIMIT/OFFSET the way a Python slice does.
        with self._cursor() as cur:
            push = _get_where_sql(
                where,
                collection_id=self._collection_id(cur),
                locus_columns=self._handle.has_locus_columns,
            )
            python_where = bool(where_document) or (where is not None and push is None)
            push_page = (
                not python_where
                and (limit is None or limit >= 0)
                and (offset is None or offset >= 0)
                and (limit is not None or offset)
            )
            if push_page:
                rows = self._rows(
                    cur,
                    where=where,
                    where_document=where_document,
                    limit=limit,
                    offset=offset,
                    spec=spec,
                )
            else:
                rows = self._rows(cur, where=where, where_document=where_document, spec=spec)
        if not push_page:
            if offset:
                rows = rows[offset:]
            if limit is not None:
                rows = rows[:limit]
        return self._get_result(rows, spec)

    def get_recent(self, *, limit, where=None, order_field="filed_at", include=None):
        """Newest ``limit`` records by the instant in ``order_field``, read in SQL.

        Text order is instant order only within one timestamp form, so the
        newest UTC-suffixed values and the newest of the rest are read
        separately and merged; records without the field follow in storage
        order. A filter SQL cannot evaluate keeps the base implementation.
        """
        if limit is None or limit <= 0:
            return super().get_recent(
                limit=limit, where=where, order_field=order_field, include=include
            )
        validate_where(where)
        push = _equality_where_sql(where, locus_columns=self._handle.has_locus_columns)
        if push is None or not _FACET_FIELD_RE.match(order_field):
            return super().get_recent(
                limit=limit, where=where, order_field=order_field, include=include
            )
        spec = _IncludeSpec.resolve(include, default_distances=False)
        filter_sql, filter_params = push
        # Spelled exactly like the recency indexes so the planner can use them.
        ts = _json_field_sql(order_field, locus_columns=False)
        dated = f"typeof({ts}) = 'text' AND {ts} > ''"
        utc = f"(substr({ts}, -6) = '+00:00' OR substr({ts}, -1) IN ('Z', 'z'))"
        with self._cursor() as cur:
            collection_id = self._collection_id(cur)
            # For a wing ``IN`` list the planner prefers walking the whole
            # filed_at index over reading each wing's newest from the wing one.
            scopes = [where or {}, *(where or {}).get("$and", [])]
            hint = ""
            if (
                order_field == "filed_at"
                and any("wing" in scope for scope in scopes)
                and self._handle.has_locus_columns
                and cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
                    (_WING_FILED_AT_INDEX,),
                ).fetchone()
            ):
                hint = f" INDEXED BY {_WING_FILED_AT_INDEX}"

            def read(condition, condition_params, order):
                return cur.execute(
                    f"SELECT id, {ts} FROM documents{hint}"
                    f" WHERE collection_id = ? AND ({filter_sql}) AND {condition}"
                    f" ORDER BY {order} LIMIT ?",
                    (collection_id, *filter_params, *condition_params, limit),
                ).fetchall()

            # The newest ``limit`` values in text order give a text floor that
            # bounds how far back either form reads.
            newest = read(dated, [], f"{ts} DESC")
            floor = recency_floor(r[1] for r in newest) if len(newest) == limit else ""
            rows = read(f"{dated} AND {ts} >= ? AND {utc}", [floor], f"{ts} DESC, id") + read(
                f"{dated} AND {ts} >= ? AND NOT {utc}", [floor], f"{ts} DESC, id"
            )
            rows.sort(key=lambda r: r[0])
            rows.sort(key=lambda r: recency_key(r[1]), reverse=True)
            ids = [r[0] for r in rows[:limit]]
            if len(ids) < limit:
                ids += [r[0] for r in read(f"NOT ({dated})", [], "rowid")][: limit - len(ids)]
            by_id = self._rows_by_ids(cur, collection_id, ids, spec)
        return self._get_result([by_id[i] for i in ids if i in by_id], spec)

    @staticmethod
    def _get_result(rows: list[dict], spec: _IncludeSpec) -> GetResult:
        return GetResult(
            ids=[row["id"] for row in rows],
            documents=[row["document"] for row in rows] if spec.documents else [],
            metadatas=[row["metadata"] for row in rows] if spec.metadatas else [],
            embeddings=(
                [_decode_vector(row["embedding"]) for row in rows] if spec.embeddings else None
            ),
        )

    def delete(self, *, ids=None, where=None):
        with self._document_write() as (cur, collection_id):
            if ids is None:
                rows = self._rows(cur, where=where)
                ids = [row["id"] for row in rows]
            target_ids = list(ids or [])
            if not target_ids:
                return
            fts_enabled = self._fts_available(cur)
            rowids: list[int] = []
            for start in range(0, len(target_ids), 900):
                chunk = target_ids[start : start + 900]
                placeholders = ",".join("?" for _ in chunk)
                found = cur.execute(
                    f"SELECT rowid FROM documents WHERE collection_id = ? AND id IN ({placeholders})",
                    (collection_id, *chunk),
                ).fetchall()
                rowids.extend(int(r[0]) for r in found)
            for start in range(0, len(rowids), 900):
                chunk = rowids[start : start + 900]
                placeholders = ",".join("?" for _ in chunk)
                cur.execute(
                    f"DELETE FROM documents WHERE rowid IN ({placeholders})",
                    chunk,
                )
                if fts_enabled:
                    cur.execute(
                        f"DELETE FROM docs_fts WHERE rowid IN ({placeholders})",
                        chunk,
                    )

    def count(self) -> int:
        with self._cursor() as cur:
            collection_id = self._collection_id(cur)
            row = cur.execute(
                "SELECT COUNT(*) FROM documents WHERE collection_id = ?",
                (collection_id,),
            ).fetchone()
            return int(row[0]) if row else 0

    def iter_metadata(
        self,
        keys: Optional[Any] = None,
        *,
        require_key: Optional[str] = None,
        equals: Optional[dict] = None,
    ):
        """Stream every drawer's metadata from sqlite_exact in one linear pass.

        Matches :meth:`ChromaCollection.iter_metadata`:
        - With ``keys``, only those keys are returned, and a drawer that has
          none of them (or only ``None`` values) is skipped.
        - With ``keys=None``, every key is returned and a drawer without
          metadata yields ``None``.
        - ``require_key`` limits the scan to drawers holding a string value
          under that key.
        - ``equals`` limits the scan to drawers whose string value under each
          key equals the given one (pushed into SQL via locus/expression
          indexes when possible).
        """
        key_tuple = tuple(keys) if keys is not None else None
        equals_dict = dict(equals) if equals else None

        def rows():
            with self._cursor() as cur:
                collection_id = self._collection_id(cur)
                locus = self._handle.has_locus_columns
                clauses = ["collection_id = ?"]
                params: list[Any] = [collection_id]
                multi_key: Optional[str] = None
                multi_vals: Optional[list[str]] = None
                # True only when every ``equals`` entry is enforced in SQL, so
                # the source_file shortcut below may skip the Python recheck.
                fully_pushed = True
                if equals_dict:
                    for k, v in equals_dict.items():
                        if isinstance(v, (list, tuple, set, frozenset)) and not v:
                            return  # empty membership list matches nothing
                        if _FACET_FIELD_RE.match(k) and isinstance(v, str):
                            expr = _json_field_sql(k, locus_columns=locus)
                            clauses.append(f"{expr} = ?")
                            params.append(encode_filter(v))
                        elif (
                            _FACET_FIELD_RE.match(k)
                            and multi_key is None
                            and isinstance(v, (list, tuple, set, frozenset))
                            and all(isinstance(x, str) for x in v)
                        ):
                            multi_key = k
                            # De-duplicate so a value repeated across 900-item
                            # chunks cannot yield the same row twice.
                            multi_vals = list(dict.fromkeys(encode_filter(value) for value in v))
                        else:
                            fully_pushed = False
                if (
                    fully_pushed
                    and key_tuple == ("source_file",)
                    # The shortcut yields string paths only, which is exactly
                    # require_key="source_file"; otherwise non-string values
                    # must survive, so take the general path.
                    and require_key == "source_file"
                    and multi_key is None
                ):
                    sf_expr = _json_field_sql("source_file", locus_columns=locus)
                    clauses.append(f"{sf_expr} IS NOT NULL")
                    where_sql = " AND ".join(clauses)
                    for (sf,) in cur.execute(
                        f"SELECT {sf_expr} FROM documents WHERE {where_sql}", params
                    ):
                        if isinstance(sf, str):
                            yield {"source_file": decode_value(sf)}
                    return
                where_sql = " AND ".join(clauses)
                if multi_key is not None and multi_vals is not None:
                    m_expr = _json_field_sql(multi_key, locus_columns=locus)
                    chunks = (
                        multi_vals[start : start + 900] for start in range(0, len(multi_vals), 900)
                    )
                else:
                    chunks = (None,)
                for chunk in chunks:
                    sql = f"SELECT metadata_json FROM documents WHERE {where_sql}"
                    query_params = params
                    if chunk is not None:
                        ph = ",".join("?" for _ in chunk)
                        sql += f" AND {m_expr} IN ({ph})"
                        query_params = (*params, *chunk)
                    # Keep the cursor lazy: a metadata pass over a large palace
                    # must not retain every JSON document before yielding one.
                    for (raw,) in cur.execute(sql, query_params):
                        _, meta = decode_record("", _json_loads(raw))
                        if require_key is not None and not isinstance(meta.get(require_key), str):
                            continue
                        if equals_dict and not all(
                            isinstance(meta.get(k), str)
                            and (
                                meta.get(k) == v
                                if isinstance(v, str)
                                else isinstance(v, (list, tuple, set, frozenset))
                                and meta.get(k) in v
                            )
                            for k, v in equals_dict.items()
                        ):
                            continue
                        if key_tuple is not None:
                            # Keep explicit nulls so the mined-file prefetch can
                            # distinguish an absent key from a stored null.
                            projected = {k: meta[k] for k in key_tuple if k in meta}
                            if any(v is not None for v in projected.values()):
                                yield projected
                        else:
                            yield meta if meta else None

        return rows()

    def get_all_metadata(self, where: Optional[dict] = None) -> list[dict]:
        """Every matching drawer's metadata in one pass."""
        if where is None:
            rows = self.iter_metadata()
            if rows is not None:
                try:
                    return [m or {} for m in rows]
                except sqlite3.Error:
                    logger.debug("sqlite_exact metadata scan failed; paging instead", exc_info=True)
        return super().get_all_metadata(where=where)

    def facet_counts(
        self,
        field: str,
        where: Optional[dict] = None,
        limit: int = 1000,
    ) -> dict[str, int]:
        validate_where(where)
        if not _FACET_FIELD_RE.match(field):
            raise UnsupportedCapabilityError(f"facet field {field!r} is not a JSON key")
        push = _equality_where_sql(where, locus_columns=self._handle.has_locus_columns)
        if push is None:
            raise UnsupportedCapabilityError("facet_counts does not support local-only filters")
        extra_sql, params = push
        with self._cursor() as cur:
            collection_id = self._collection_id(cur)
            expr = _json_field_sql(field, locus_columns=self._handle.has_locus_columns)
            rows = cur.execute(
                f"""
                SELECT {expr} AS k, COUNT(*)
                FROM documents
                WHERE collection_id = ?
                  AND {expr} IS NOT NULL
                  AND ({extra_sql})
                GROUP BY 1
                ORDER BY 2 DESC, 1
                LIMIT ?
                """,
                (collection_id, *params, int(limit)),
            ).fetchall()
        return {str(decode_value(key)): int(count) for key, count in rows if key is not None}

    def lexical_search(self, *, query: str, n_results: int = 10, where: Optional[dict] = None):
        validate_where(where)
        with self._cursor() as cur:
            # A short ranked result can exhaust the FTS cursor before hydration.
            # Keep both reads on one snapshot even if a writer reuses a rowid.
            if not cur.connection.in_transaction:
                cur.execute("BEGIN")
            hits = self._lexical_search_fts(cur, query=query, n_results=n_results, where=where)
            if hits is not None:
                return LexicalResult(hits=hits)
            rows = self._rows(cur, where=where)
        scores = bm25_scores(query, [row["document"] for row in rows])
        scored = [
            LexicalHit(
                id=row["id"],
                document=row["document"],
                metadata=row["metadata"],
                score=score,
            )
            for row, score in zip(rows, scores)
            if score > 0
        ]
        scored.sort(key=lambda hit: hit.score, reverse=True)
        return LexicalResult(hits=scored[:n_results])

    def _lexical_search_fts(self, cur, *, query: str, n_results: int, where: Optional[dict]):
        if not self._fts_available(cur):
            return None
        # A physical move preserves the words, but a raw edit, DELETE or
        # REPLACE invalidates the corpus itself. An ID join would hydrate
        # stale words and a LIMIT could hide a valid match behind duplicates.
        guard = cur.execute("SELECT value FROM meta WHERE key='fts5_guard'").fetchone()
        if not guard or guard[0] not in ("clean", "moved"):
            return None  # scan live documents in this same snapshot
        tokens = [t for t in tokenize(query) if len(t) >= 2]
        if not tokens:
            return None
        fts_query = " OR ".join(tokens)
        collection_id = self._collection_id(cur)
        if n_results <= 0:
            return []
        # A read-only palace may predate rowid sync or the supporting indexes.
        # In that case keep using the original FTS columns and BM25 scores.
        synced = cur.execute("SELECT value FROM meta WHERE key = 'fts5_rowid_synced'").fetchone()
        if guard[0] == "clean" and synced and synced[0] == "1":
            try:
                return self._ranked_hits(
                    cur, collection_id, fts_query, where, n_results, by_rowid=True
                )
            except sqlite3.Error:
                logger.debug(
                    "Indexed FTS scope unavailable; retrying by document ID", exc_info=True
                )
        try:
            return self._ranked_hits(
                cur, collection_id, fts_query, where, n_results, by_rowid=False
            )
        except sqlite3.Error:
            logger.debug("sqlite_exact FTS query failed; using Python lexical scan", exc_info=True)
            return None

    def _fts_ranked_cursor(self, cur, collection_id, fts_query, where, n_results, *, by_rowid):
        params = [fts_query, collection_id]
        key = "doc_id"
        scope = "collection_id = ?2"
        if by_rowid:
            # The FTS content columns are UNINDEXED. Keep them out of the scan
            # and sort. The two B-tree seeks and membership test run inside
            # the same SQLite statement, including on a concurrently written WAL.
            key = "rowid"
            scope = """
                docs_fts.rowid BETWEEN
                  (SELECT min(rowid) FROM documents INDEXED BY idx_documents_collection
                   WHERE collection_id = ?2)
                  AND
                  (SELECT max(rowid) FROM documents INDEXED BY idx_documents_collection
                   WHERE collection_id = ?2)
            """
            wing = _fts_wing_scope(where) if self._handle.has_locus_columns else None
            if wing:
                # Unary + prevents SQLite from running MATCH once per rowid.
                # Build the narrow wing set once and probe it from the FTS scan.
                predicate, args = wing
                scope += f"""
                    AND +docs_fts.rowid IN (
                        SELECT rowid FROM documents INDEXED BY {_LOCUS_INDEX}
                        WHERE collection_id = ?2 AND ({predicate})
                    )
                """
                params.extend(args)
            else:
                # Drawers and closets can be interleaved inside the bounds.
                scope += """
                    AND EXISTS (
                        SELECT 1 FROM documents AS d INDEXED BY idx_documents_collection
                        WHERE d.collection_id = ?2 AND d.rowid = docs_fts.rowid
                    )
                """
        limit_sql = "" if where else "LIMIT ?"
        if not where:
            params.append(n_results * 5)
        # Do not change the MATCH expression or corpus used for BM25. Explicit
        # rowid tie-breaking preserves the original ascending FTS scan order.
        return cur.connection.execute(
            f"""
            SELECT {key}, bm25(docs_fts) AS score FROM docs_fts
            WHERE docs_fts MATCH ?1 AND {scope}
            ORDER BY score, docs_fts.rowid {limit_sql}
            """,
            params,
        )

    def _ranked_hits(self, cur, collection_id, fts_query, where, n_results, *, by_rowid):
        ranked = self._fts_ranked_cursor(
            cur, collection_id, fts_query, where, n_results, by_rowid=by_rowid
        )
        hits = []
        # Keep the ranked cursor open while fetching the original text using a
        # second cursor. Fetch just k records first, then larger blocks if the
        # decoded filter rejects hits. Never cap the filtered candidate set.
        with contextlib.closing(ranked):
            batch = min(n_results, 256)
            while rows := ranked.fetchmany(batch):
                batch = 256
                keys = [row[0] for row in rows]
                records = {
                    (rid if by_rowid else doc_id): (doc_id, doc, meta)
                    for rid, doc_id, doc, meta in self._document_rows(
                        cur, collection_id, keys, by_rowid=by_rowid
                    )
                }
                for target, rank in rows:
                    if target not in records:
                        continue
                    doc_id, doc, meta = records[target]
                    doc, meta = decode_record(doc or "", _json_loads(meta))
                    if matches_where(meta, where):
                        hits.append(
                            LexicalHit(id=doc_id, document=doc, metadata=meta, score=-float(rank))
                        )
                        if len(hits) >= n_results:
                            return hits
        return hits

    def close(self) -> None:
        self._closed = True

    def health(self) -> HealthStatus:
        if self._closed or self._handle.closed:
            return HealthStatus.unhealthy("collection closed")
        return HealthStatus.healthy()

    def maintenance_state(self) -> dict:
        try:
            rows = self.count()
        except Exception:
            rows = 0
        # vector_index is null by design — exact cosine over every row, no ANN.
        state = {"row_count": rows, "vector_index": None}
        try:
            with self._cursor() as cur:
                page_count = cur.execute("PRAGMA page_count").fetchone()
                freelist = cur.execute("PRAGMA freelist_count").fetchone()
                data_version = cur.execute("PRAGMA data_version").fetchone()
            state["page_count"] = int(page_count[0]) if page_count else 0
            state["freelist_pages"] = int(freelist[0]) if freelist else 0
            db_path = SQLiteExactBackend._db_path(self._handle.palace_path)
            file_token = []
            for suffix in ("", "-wal"):
                path = f"{db_path}{suffix}"
                try:
                    stat = os.stat(path)
                    file_token.append([suffix or "db", stat.st_size, stat.st_mtime_ns])
                except FileNotFoundError:
                    file_token.append([suffix or "db", None, None])
            state["consistency_token"] = {
                "data_version": int(data_version[0]) if data_version else 0,
                "files": file_token,
            }
        except Exception:
            pass
        return state

    def run_maintenance(self, kind: str):
        from .base import MaintenanceResult, UnsupportedMaintenanceKindError

        if kind not in SQLiteExactBackend.maintenance_kinds:
            raise UnsupportedMaintenanceKindError(
                f"sqlite_exact does not support maintenance kind {kind!r}"
            )
        if kind == "analyze":
            # A reader's _cursor would take _clients_lock under the handle
            # lock, reversing _connect's order. Reject before locking.
            if self._handle.read_only:
                if self._handle.retired:
                    self._refresh_read_handle()
                self._ensure_open()
                raise sqlite3.OperationalError("attempt to write a readonly database")

            # Refresh planner stats. Concurrent runs serialize on the handle lock.
            # The first ANALYZE may create sqlite_stat1. Carry forward only
            # snapshots current at the start of this known, isolated DDL.
            with self._handle.lock:
                with self._cursor(write=True) as cur:
                    cur.execute("BEGIN IMMEDIATE")
                    before = cur.execute("PRAGMA schema_version").fetchone()[0]
                    cur.execute("ANALYZE")
                    after = cur.execute("PRAGMA schema_version").fetchone()[0]
                if before != after:
                    for cache in (self._handle._vector_cache, self._handle._native_cache):
                        for entry in cache.values():
                            if entry.schema_version == before:
                                entry.schema_version = after
            return MaintenanceResult(kind="analyze", status="ran")

        # compact → VACUUM. It cannot run inside a transaction, so flip the
        # connection to autocommit for the duration. _write_lock takes the
        # handle mutex before the palace lease so a waiting thread cannot
        # retain stale process-reentrant ownership after another thread exits.
        before = self.maintenance_state()
        with self._write_lock():
            conn = self._handle.conn
            prev_isolation = conn.isolation_level
            try:
                conn.commit()
                conn.isolation_level = None
                conn.execute("VACUUM")
            finally:
                conn.isolation_level = prev_isolation
            # VACUUM can renumber implicit documents.rowid. Advance the
            # changelog epoch, clear stale changelog rows while keeping the
            # AUTOINCREMENT floor, bump write_generation, and drop local caches.
            cur = conn.cursor()
            try:
                cur.execute(
                    """
                    INSERT INTO meta(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (_CHANGELOG_EPOCH_KEY, uuid.uuid4().hex),
                )
                has_clog = cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vector_changelog'"
                ).fetchone()
                if has_clog is not None:
                    cur.execute("DELETE FROM vector_changelog")
                    try:
                        seq_row = cur.execute(
                            "SELECT COALESCE("
                            "(SELECT seq FROM sqlite_sequence WHERE name = 'vector_changelog'), 0)"
                        ).fetchone()
                        floor_val = int(seq_row[0]) if seq_row else 0
                    except sqlite3.OperationalError:
                        floor_val = 0
                    cur.execute(
                        """
                        INSERT INTO meta(key, value) VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        """,
                        (_CHANGELOG_FLOOR_KEY, str(floor_val)),
                    )
                _bump_write_generation(cur)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
                self._handle._native_cache.clear()
                self._handle._vector_cache.clear()
        after = self.maintenance_state()
        reclaimed = max(0, before.get("page_count", 0) - after.get("page_count", 0))
        return MaintenanceResult(
            kind="compact",
            status="ran",
            stats={
                "pages_before": before.get("page_count", 0),
                "pages_after": after.get("page_count", 0),
                "pages_reclaimed": reclaimed,
            },
        )


class SQLiteExactBackend(BaseBackend):
    name = "sqlite_exact"
    capabilities = frozenset(
        {
            "requires_explicit_embeddings",
            "supports_embeddings_in",
            "supports_embeddings_passthrough",
            "supports_embeddings_out",
            "supports_metadata_filters",
            "supports_metadata_facets",
            "supports_lexical_search",
            "local_mode",
        }
    )
    # "reindex" is intentionally omitted: sqlite_exact does exact cosine over
    # every row (no ANN index to build), so it has no analogue for it.
    maintenance_kinds = frozenset({"analyze", "compact"})

    def __init__(self):
        self._clients: dict[str, _SQLiteExactHandle] = {}
        self._read_only_clients: dict[str, _SQLiteExactHandle] = {}
        self._palace_lifetimes: dict[str, object] = {}
        self._clients_lock = threading.RLock()
        self._stats_lock = threading.Lock()
        self._cache_stats: dict[str, dict[str, int]] = {}
        self._closed = False

    def _record_cache_stat(self, palace_path: str, key: str, delta: int = 1) -> None:
        with self._stats_lock:
            stats = self._cache_stats.setdefault(
                palace_path,
                {
                    "full_reloads": 0,
                    "incremental_syncs": 0,
                    "metadata_only_syncs": 0,
                    "noop_syncs": 0,
                    "compactions": 0,
                },
            )
            stats[key] += delta

    def exact_cache_stats(self, palace_path: str) -> dict:
        """Per-palace incremental sync counters and live delta/tombstone gauges."""
        with self._stats_lock:
            counters = dict(
                self._cache_stats.get(
                    palace_path,
                    {
                        "full_reloads": 0,
                        "incremental_syncs": 0,
                        "metadata_only_syncs": 0,
                        "noop_syncs": 0,
                        "compactions": 0,
                    },
                )
            )
        gauges: dict[str, Any] = {
            "delta_rows": 0,
            "delta_bytes": 0,
            "tombstone_rows": 0,
        }
        if not self._clients_lock.acquire(blocking=False):
            return {**counters, **gauges, "partial": True}
        try:
            handles = [self._clients.get(palace_path), self._read_only_clients.get(palace_path)]
        finally:
            self._clients_lock.release()
        for handle in handles:
            if handle is None:
                continue
            if not handle.lock.acquire(blocking=False):
                gauges["partial"] = True
                continue
            try:
                if handle.closed:
                    continue
                for entry in handle._vector_cache.values():
                    gauges["delta_rows"] += entry.delta_rows
                    gauges["delta_bytes"] += entry.delta_bytes
                    gauges["tombstone_rows"] += entry.tombstone_rows
                for entry in handle._native_cache.values():
                    index = entry.index
                    if index is None:
                        continue
                    if hasattr(index, "delta_len") and hasattr(index, "tombstone_count"):
                        d_rows = int(index.delta_len())
                        gauges["delta_rows"] += d_rows
                        gauges["delta_bytes"] += d_rows * int(index.dim()) * 4
                        gauges["tombstone_rows"] += int(index.tombstone_count())
            finally:
                handle.lock.release()
        return {**counters, **gauges}

    def exact_cache_status(self, palace_path: str, *, detailed: bool = False) -> dict:
        """In-process vector payloads only, without opening or warming a collection."""
        counts: dict[str, Any] = {"numpy_matrices": 0, "native_indexes": 0, "vector_bytes": 0}
        if not self._clients_lock.acquire(blocking=False):
            out = {**counts, "partial": True}
            if detailed:
                out.update(self.exact_cache_stats(palace_path))
            return out
        try:
            handles = [self._clients.get(palace_path), self._read_only_clients.get(palace_path)]
        finally:
            self._clients_lock.release()
        for handle in handles:
            if handle is None:
                continue
            # Status must not wait on a cold load or a long-running query.
            if not handle.lock.acquire(blocking=False):
                counts["partial"] = True
                continue
            try:
                if handle.closed:
                    continue
                for entry in handle._vector_cache.values():
                    counts["numpy_matrices"] += 1
                    counts["vector_bytes"] += entry.vector_bytes
                for entry in handle._native_cache.values():
                    index = entry.index
                    if index is None:
                        continue
                    if entry.view is not None:
                        counts["numpy_matrices"] += 1
                        counts["shared_matrices"] = counts.get("shared_matrices", 0) + 1
                    counts["native_indexes"] += 1
                    if hasattr(index, "base_len") and hasattr(index, "delta_len"):
                        rows = int(index.base_len()) + int(index.delta_len())
                    elif hasattr(index, "len"):
                        rows = int(index.len())
                    else:
                        rows = 0
                    dim = int(index.dim()) if hasattr(index, "dim") else 0
                    counts["vector_bytes"] += rows * dim * 4
            finally:
                handle.lock.release()
        if detailed:
            counts.update(self.exact_cache_stats(palace_path))
        return counts

    @staticmethod
    def _db_path(palace_path: str) -> str:
        return os.path.join(palace_path, _DB_FILENAME)

    @staticmethod
    def _file_identity(db_path: str) -> tuple[int, int]:
        """Return ``(st_dev, st_ino)`` via lock-safe ``os.stat`` (no fd opened)."""
        stat = os.stat(db_path)
        return (stat.st_dev, stat.st_ino)

    @staticmethod
    def _database_signature(db_path: str) -> tuple:
        """Detect completed writer/checkpoint cycles, even with unchanged size.

        Stat identity and times detect replacement and updates between
        checkpoints. The header pragmas cover page-1 changes. A leaf commit
        changes neither, and the filesystem clock can reuse ``st_mtime_ns``,
        so the header tuple ends with ``meta.write_generation``, advanced on
        each write transaction. Never return a cached snapshot after a failed
        filesystem read.

        The header is read through a throwaway ``immutable=1`` connection, not
        a plain ``open()``: closing a non-SQLite descriptor on the database
        drops every POSIX lock this process holds on it, including the SHARED
        lock a sibling writer keeps for the life of its WAL connection. See
        :mod:`mempalace.backends._magic`.
        """
        stat = os.stat(db_path)
        header = read_header_fields(
            db_path,
            extra=(_WRITE_GENERATION_SQL, (_WRITE_GENERATION_KEY,)),
        )
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, header)

    @staticmethod
    def _wal_sidecar_state(db_path: str) -> tuple[bool, bool]:
        return (
            os.path.isfile(f"{db_path}-wal"),
            os.path.isfile(f"{db_path}-shm"),
        )

    @staticmethod
    def _connect_read_only(db_path: str) -> tuple[sqlite3.Connection, bool]:
        """Open without creating WAL files while preserving an active WAL.

        Returns ``(connection, immutable)``. ``immutable`` is True when the
        database was clean (no WAL) and was opened with ``immutable=1``.
        """
        wal_exists, shm_exists = SQLiteExactBackend._wal_sidecar_state(db_path)
        if wal_exists != shm_exists:
            raise BackendError(
                "sqlite_exact read-only open found an incomplete WAL sidecar set; "
                "open the palace after its writer exits cleanly or restore both "
                "the -wal and -shm files"
            )

        db_uri = Path(db_path).resolve().as_uri()
        if wal_exists:
            # An active writer's uncheckpointed rows live in the WAL. With both
            # sidecars already present, mode=ro can read them without creating
            # filesystem state, including on a read-only mount.
            db_uri = f"{db_uri}?mode=ro"
            immutable = False
        else:
            # A clean WAL-mode database would otherwise make SQLite create new
            # -wal/-shm files while connecting. Immutable mode is safe here
            # only until a writer creates sidecars this connection would miss.
            db_uri = f"{db_uri}?mode=ro&immutable=1"
            immutable = True
        return sqlite3.connect(db_uri, uri=True, check_same_thread=False), immutable

    def _retire_read_only_handle(
        self,
        palace_path: str,
        handle: _SQLiteExactHandle,
        *,
        detach_caches: bool = False,
    ) -> tuple[Optional[dict[int, _SegmentedVectors]], Optional[dict[str, Any]]]:
        """Drop a cached read-only handle so the next open re-evaluates WAL state."""
        self._read_only_clients.pop(palace_path, None)
        detached_vectors: Optional[dict[int, _SegmentedVectors]] = None
        detached_native: Optional[dict[str, Any]] = None
        with handle.lock:
            handle.retired = True
            if handle.closed:
                return None, None
            if detach_caches:
                # Transfer warm base matrices to the replacement handle with
                # invalidated versions so the next query catches up incrementally
                # via vector_changelog instead of reloading the entire matrix.
                detached_vectors = {}
                for cid, entry in handle._vector_cache.items():
                    entry.version = None
                    detached_vectors[cid] = entry
                handle._vector_cache.clear()
                detached_native = {}
                for cname, entry in handle._native_cache.items():
                    entry.version = None
                    detached_native[cname] = entry
                handle._native_cache.clear()
            try:
                handle.close()
            except Exception:
                logger.debug(
                    "Failed to close stale immutable sqlite_exact reader for %s",
                    palace_path,
                    exc_info=True,
                )
        return detached_vectors, detached_native

    def _connect(self, palace_path: str, create: bool, *, read_only: bool = False):
        if self._closed:
            raise BackendClosedError("SQLiteExactBackend has been closed")
        if create and read_only:
            raise ValueError("sqlite_exact read-only connections cannot create a palace")
        db_path = self._db_path(palace_path)
        if not create and not os.path.isfile(db_path):
            raise PalaceNotFoundError(db_path)
        if create:
            os.makedirs(palace_path, exist_ok=True)
            try:
                os.chmod(palace_path, 0o700)
            except (OSError, NotImplementedError):
                pass
        # Hold the registry lock across cache-check + connect + schema init:
        # two threads first-opening the same palace must not each create a
        # connection (the loser leaked unclosed and outlived close()) nor run
        # _init_schema concurrently on a fresh file, which surfaces transient
        # "database is locked" errors before WAL mode is established. Only
        # first-open pays for the I/O under the lock; cache hits are a dict
        # probe.
        with self._clients_lock:
            if self._closed:
                raise BackendClosedError("SQLiteExactBackend has been closed")
            clients = self._read_only_clients if read_only else self._clients
            cached = clients.get(palace_path)
            inherited_vectors: Optional[dict[int, _SegmentedVectors]] = None
            inherited_native: Optional[dict[str, Any]] = None
            inherited_from_sig: Optional[tuple] = None
            if cached is not None and not cached.closed:
                if read_only and cached.immutable:
                    # An immutable snapshot freezes the clean-database view.
                    # An active WAL or a completed writer/checkpoint cycle makes
                    # the immutable snapshot stale. A lone sidecar with an
                    # unchanged database remains a transient mid-open state.
                    wal_exists, shm_exists = self._wal_sidecar_state(db_path)
                    new_sig = self._database_signature(db_path)
                    changed = new_sig != cached.immutable_signature
                    try:
                        wal_has_data = wal_exists and os.path.getsize(db_path + "-wal") > 0
                    except FileNotFoundError:
                        wal_has_data = False
                    # Native read-only opens may leave empty sidecars. They
                    # contain no commit and must not evict the warm index.
                    if (wal_has_data and shm_exists) or changed:
                        old_sig = cached.immutable_signature
                        same_inode = (
                            old_sig is not None
                            and new_sig[1] != 0
                            and old_sig[1] != 0
                            and new_sig[:2] == old_sig[:2]
                        )
                        inherited_vectors, inherited_native = self._retire_read_only_handle(
                            palace_path, cached, detach_caches=same_inode
                        )
                        inherited_from_sig = old_sig if same_inode else None
                        cached = None
                elif read_only and cached.file_identity is not None:
                    # Non-immutable read-only handles observe in-place SQLite
                    # commits via PRAGMA data_version, but on POSIX an atomic
                    # file swap (os.replace / mv) leaves the open descriptor
                    # pinned to the unlinked old inode. Detect inode changes via
                    # lock-safe os.stat() and reopen without inheriting caches.
                    if self._file_identity(db_path) != cached.file_identity:
                        self._retire_read_only_handle(palace_path, cached, detach_caches=False)
                        cached = None
                if cached is not None:
                    return cached
            if read_only:
                # Capture before opening/reading so a concurrent writer cannot
                # make an old snapshot appear to have the new file's signature.
                signature = self._database_signature(db_path)
                file_id = self._file_identity(db_path)
                if inherited_from_sig is not None and signature[:2] != inherited_from_sig[:2]:
                    inherited_vectors = None
                    inherited_native = None
                conn, immutable = self._connect_read_only(db_path)
            else:
                conn = sqlite3.connect(db_path, check_same_thread=False)
                immutable = False
                file_id = None
            try:
                conn.row_factory = sqlite3.Row
                lock = threading.RLock()
                handle = _SQLiteExactHandle(
                    conn,
                    lock,
                    palace_path,
                    read_only=read_only,
                    immutable=immutable,
                )
                handle.immutable_signature = signature if immutable else None
                handle.file_identity = (
                    file_id if (file_id is not None and file_id[1] != 0) else None
                )
                handle.lifetime = self._palace_lifetimes.setdefault(palace_path, object())
                if inherited_vectors:
                    handle._vector_cache = inherited_vectors
                if inherited_native:
                    handle._native_cache = inherited_native
                with handle.lock:
                    if read_only:
                        # ``mode=ro`` prevents filesystem writes. ``query_only``
                        # adds a second connection-local guard so a future
                        # refactor cannot accidentally introduce a temp/schema
                        # write through a read-only MCP collection.
                        conn.execute("PRAGMA query_only=ON")
                    else:
                        from ..palace import mine_palace_lock

                        with mine_palace_lock(palace_path):
                            self._init_schema(conn)
                    handle.has_dimension_column = "dimension" in {
                        row[1] for row in conn.execute("PRAGMA table_info(collections)")
                    }
                    handle.has_locus_columns = _documents_has_locus_columns(conn)
            except BaseException:
                conn.close()
                raise
            clients[palace_path] = handle
            return handle

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                dimension INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS documents (
                collection_id INTEGER NOT NULL,
                id TEXT NOT NULL,
                document TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                embedding BLOB NOT NULL,
                dim INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (collection_id, id),
                FOREIGN KEY(collection_id) REFERENCES collections(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_documents_collection
                ON documents(collection_id);
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(collections)").fetchall()}
        if "dimension" not in columns:
            conn.execute("ALTER TABLE collections ADD COLUMN dimension INTEGER")
        self._ensure_locus_columns(conn)
        for key in _PARENT_ID_KEYS:
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_documents_coll_{key} "
                f"ON documents(collection_id, json_extract(metadata_json, '$.{key}'))"
            )
        self._ensure_vector_changelog(conn)
        # No trigger references the virtual table. Writers without FTS5
        # must still be able to edit the underlying document store. An
        # INSERT trigger runs for REPLACE even with recursive triggers off.
        for name, event in (
            ("insert", "INSERT"),
            ("delete", "DELETE"),
            ("change", "UPDATE OF collection_id, id, document"),
        ):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_documents_fts_{name}
                AFTER {event} ON documents BEGIN
                    UPDATE meta SET value='dirty' WHERE key='fts5_guard' AND value!='dirty';
                END
            """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_documents_fts_guard_move
            AFTER UPDATE ON documents WHEN OLD.rowid != NEW.rowid BEGIN
                UPDATE meta SET value='moved' WHERE key='fts5_guard' AND value='clean';
            END
        """)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='docs_fts'").fetchone():
                conn.execute("UPDATE meta SET value='dirty' WHERE key='fts5_guard'")
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts
                USING fts5(collection_id UNINDEXED, doc_id UNINDEXED, document)
                """
            )
            conn.execute(
                """
                INSERT INTO meta(key, value)
                VALUES ('fts5_available', '1')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """
            )
            # Keep raw SQLite writers independent of FTS5. A physical move
            # invalidates the write shortcut; readers can still rank by ID.
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_documents_fts_rowid_moved
                AFTER UPDATE ON documents WHEN OLD.rowid != NEW.rowid BEGIN
                    UPDATE meta SET value = '0' WHERE key = 'fts5_rowid_synced';
                END
                """
            )
            self._ensure_fts_rowid_sync(conn)
        except sqlite3.OperationalError:
            conn.execute("UPDATE meta SET value='dirty' WHERE key='fts5_guard'")
            conn.execute(
                """
                INSERT INTO meta(key, value)
                VALUES ('fts5_available', '0')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """
            )
        conn.commit()

    @staticmethod
    def _ensure_vector_changelog(conn: sqlite3.Connection) -> None:
        """Create additive vector_changelog table, index, 8 triggers, and meta keys.

        Zero table rewrites; safe to run on existing palaces on writable open
        and never invoked in read-only mode. Uses individual statements so all
        DDL and meta initializations commit atomically with ``_init_schema``.
        """
        statements = (
            """
            CREATE TABLE IF NOT EXISTS vector_changelog (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_id INTEGER NOT NULL,
                doc_rowid INTEGER NOT NULL,
                op INTEGER NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_vector_changelog_coll_seq
                ON vector_changelog(collection_id, seq)
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_ai
            AFTER INSERT ON documents BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                VALUES (NEW.collection_id, NEW.rowid, {_CHANGELOG_OP_INSERT});
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_ad
            AFTER DELETE ON documents BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                VALUES (OLD.collection_id, OLD.rowid, {_CHANGELOG_OP_DELETE});
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_au_vec
            AFTER UPDATE OF collection_id, id, embedding, dim ON documents BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                SELECT OLD.collection_id, OLD.rowid, {_CHANGELOG_OP_DELETE}
                WHERE OLD.collection_id != NEW.collection_id;
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                VALUES (
                    NEW.collection_id,
                    NEW.rowid,
                    CASE WHEN OLD.collection_id != NEW.collection_id
                         THEN {_CHANGELOG_OP_INSERT}
                         ELSE {_CHANGELOG_OP_UPDATE_VEC}
                    END
                );
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_au_meta
            AFTER UPDATE OF metadata_json ON documents
            WHEN OLD.metadata_json IS NOT NEW.metadata_json BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                VALUES (NEW.collection_id, NEW.rowid, {_CHANGELOG_OP_UPDATE_META});
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_bi
            BEFORE INSERT ON documents BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                SELECT collection_id, rowid, {_CHANGELOG_OP_RECONCILE} FROM documents
                WHERE collection_id = NEW.collection_id AND id = NEW.id;
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                SELECT collection_id, rowid, {_CHANGELOG_OP_RECONCILE} FROM documents
                WHERE rowid = NEW.rowid
                  AND NOT (collection_id = NEW.collection_id AND id = NEW.id);
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_bu_pk
            BEFORE UPDATE OF collection_id, id ON documents BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                SELECT collection_id, rowid, {_CHANGELOG_OP_RECONCILE} FROM documents
                WHERE collection_id = NEW.collection_id
                  AND id = NEW.id
                  AND rowid != OLD.rowid;
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_bu_rowid
            BEFORE UPDATE ON documents
            WHEN OLD.rowid != NEW.rowid BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                SELECT collection_id, rowid, {_CHANGELOG_OP_RECONCILE} FROM documents
                WHERE rowid = NEW.rowid;
            END
            """,
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_documents_clog_au_rowid
            AFTER UPDATE ON documents
            WHEN OLD.rowid != NEW.rowid BEGIN
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                VALUES (OLD.collection_id, OLD.rowid, {_CHANGELOG_OP_DELETE});
                INSERT INTO vector_changelog(collection_id, doc_rowid, op)
                VALUES (NEW.collection_id, NEW.rowid, {_CHANGELOG_OP_INSERT});
            END
            """,
        )
        for sql in statements:
            conn.execute(sql)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
            (_CHANGELOG_EPOCH_KEY, uuid.uuid4().hex),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES (?, '0')",
            (_CHANGELOG_FLOOR_KEY,),
        )

    @staticmethod
    @contextlib.contextmanager
    def _indexed_write(conn: sqlite3.Connection):
        """Fence validation, document changes and their FTS maintenance together.

        Only backend writes that also update FTS may clear the trigger's
        invalidation. Raw SQL via a generic write cursor must leave it set.
        """
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN IMMEDIATE")
        changes = conn.total_changes
        enabled = (
            conn.execute("SELECT 1 FROM meta WHERE key='fts5_available' AND value='1'").fetchone()
            is not None
        )
        if enabled:
            try:
                # Validate the virtual table even with a previously clean
                # marker. A peer can remove it without moving any document.
                conn.execute("SELECT rowid FROM docs_fts LIMIT 0")
                SQLiteExactBackend._ensure_fts_rowid_sync(conn)
            except sqlite3.OperationalError as exc:
                if not any(
                    msg in str(exc).lower()
                    for msg in ("no such table: docs_fts", "no such module: fts5")
                ):
                    raise
                # A peer may have removed FTS since we opened this handle.
                # Do not swallow unrelated errors (disk, locks, permissions).
                enabled = False
                conn.execute("UPDATE meta SET value='0' WHERE key='fts5_available'")
                conn.execute("UPDATE meta SET value='dirty' WHERE key='fts5_guard'")
        yield enabled
        if enabled and conn.total_changes != changes:
            conn.execute("UPDATE meta SET value='clean' WHERE key='fts5_guard' AND value!='clean'")
        if started and conn.total_changes == changes:
            # Avoid advancing the vector generation on an empty delete.
            conn.rollback()

    @staticmethod
    def _ensure_fts_rowid_sync(conn: sqlite3.Connection) -> None:
        """Repair untrusted FTS contents before any rowid-based writes.

        The caller holds the SQLite write transaction. Check an old database
        once on upgrade, without rewriting an already correct corpus. A raw
        REPLACE can preserve both the ID and rowid while changing the text.
        """
        state = dict(
            conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('fts5_guard','fts5_rowid_synced')"
            )
        )
        if state.get("fts5_guard") == "clean" and state.get("fts5_rowid_synced") == "1":
            return
        mismatch = state.get("fts5_guard") in ("dirty", "moved")
        if not mismatch:
            counts = conn.execute(
                "SELECT (SELECT COUNT(*) FROM documents), (SELECT COUNT(*) FROM docs_fts)"
            ).fetchone()
            mismatch = counts[0] != counts[1]
            if not mismatch:
                with contextlib.closing(
                    conn.execute("""
                    SELECT d.collection_id, d.id, d.document, f.collection_id, f.doc_id, f.document
                    FROM documents d LEFT JOIN docs_fts f ON f.rowid=d.rowid
                """)
                ) as rows:
                    mismatch = any(
                        (cid, key, index_text(doc)) != (fcid, fkey, text)
                        for cid, key, doc, fcid, fkey, text in rows
                    )
        if mismatch:
            # Rebuild even when no documents remain: orphan rowids block
            # inserts. Stream rows and use exactly the normal index encoding.
            conn.execute("DELETE FROM docs_fts")
            with contextlib.closing(
                conn.execute("SELECT rowid, collection_id, id, document FROM documents")
            ) as rows:
                conn.executemany(
                    "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES(?,?,?,?)",
                    ((rid, cid, key, index_text(doc)) for rid, cid, key, doc in rows),
                )
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [("fts5_guard", "clean"), ("fts5_rowid_synced", "1")],
        )

    @staticmethod
    def _ensure_locus_columns(conn: sqlite3.Connection) -> None:
        """Add VIRTUAL wing/room/hall columns, the locus index, and source_file.

        VIRTUAL generated columns are metadata-only (no table rewrite), so a
        1.6 GB palace does not copy embedding blobs. CREATE INDEX walks
        metadata_json once and stores the loci. Existing palaces migrate
        here on the next writable open. The source_file expression index is
        the closet-enrichment lookup (``get(where={source_file})``); the
        filed_at ones serve ``get_recent``. A read-only open never creates
        them and reads without.
        """
        cols = _document_column_names(conn)
        for field in _LOCUS_FIELDS:
            if field in cols:
                continue
            try:
                conn.execute(
                    f"ALTER TABLE documents ADD COLUMN {field} TEXT "
                    f"GENERATED ALWAYS AS (json_extract(metadata_json, '$.{field}')) VIRTUAL"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        conn.execute(
            f"""
            CREATE INDEX IF NOT EXISTS {_LOCUS_INDEX}
                ON documents(collection_id, wing, room, hall)
            """
        )
        conn.execute(
            f"""
            CREATE INDEX IF NOT EXISTS {_SOURCE_FILE_INDEX}
                ON documents(
                    collection_id,
                    (json_extract(metadata_json, '$.source_file'))
                )
            """
        )
        conn.execute(
            f"""
            CREATE INDEX IF NOT EXISTS {_FILED_AT_INDEX}
                ON documents(collection_id, (json_extract(metadata_json, '$.filed_at')), id)
            """
        )
        conn.execute(
            f"""
            CREATE INDEX IF NOT EXISTS {_WING_FILED_AT_INDEX}
                ON documents(collection_id, wing, (json_extract(metadata_json, '$.filed_at')), id)
            """
        )

    def get_collection(
        self,
        *args,
        **kwargs,
    ) -> SQLiteExactCollection:
        palace, collection_name, create, read_only = self._normalize_args(args, kwargs)
        self.require_namespace_support(palace)
        palace_path = palace.local_path
        if palace_path is None:
            raise PalaceNotFoundError("SQLiteExactBackend requires PalaceRef.local_path")
        if not create and not os.path.isdir(palace_path):
            raise PalaceNotFoundError(palace_path)
        handle = self._connect(palace_path, create=create, read_only=read_only)
        with handle.lock:
            row = handle.conn.execute(
                "SELECT id FROM collections WHERE name = ?",
                (collection_name,),
            ).fetchone()
            if row is None:
                if not create:
                    raise CollectionNotInitializedError(collection_name)
                from ..palace import mine_palace_lock

                with mine_palace_lock(palace_path):
                    handle.conn.execute(
                        "INSERT INTO collections(name, created_at) VALUES (?, ?)",
                        (collection_name, _utcnow()),
                    )
                    _bump_write_generation(handle.conn)
                    handle.conn.commit()
        return SQLiteExactCollection(handle, collection_name, backend=self)

    @staticmethod
    def _normalize_args(args, kwargs):
        if "palace" in kwargs:
            palace = kwargs.pop("palace")
            if not isinstance(palace, PalaceRef):
                raise TypeError("palace= must be a PalaceRef instance")
            collection_name = kwargs.pop("collection_name")
            create = bool(kwargs.pop("create", False))
            options = kwargs.pop("options", None) or {}
            read_only = bool(options.get("read_only", False))
            if args or kwargs:
                raise TypeError("unexpected arguments to get_collection")
            return palace, collection_name, create, read_only
        if args:
            palace_path = args[0]
            rest = list(args[1:])
            collection_name = kwargs.pop("collection_name", None) or (rest.pop(0) if rest else None)
            if collection_name is None:
                raise TypeError("collection_name is required")
            create = kwargs.pop("create", False)
            options = kwargs.pop("options", None) or {}
            read_only = bool(options.get("read_only", False))
            if rest:
                create = rest.pop(0)
            if rest or kwargs:
                raise TypeError("unexpected arguments to get_collection")
            return (
                PalaceRef(id=palace_path, local_path=palace_path),
                collection_name,
                bool(create),
                read_only,
            )
        if "palace_path" in kwargs:
            palace_path = kwargs.pop("palace_path")
            collection_name = kwargs.pop("collection_name")
            create = bool(kwargs.pop("create", False))
            options = kwargs.pop("options", None) or {}
            read_only = bool(options.get("read_only", False))
            if kwargs:
                raise TypeError("unexpected arguments to get_collection")
            return (
                PalaceRef(id=palace_path, local_path=palace_path),
                collection_name,
                create,
                read_only,
            )
        raise TypeError("get_collection requires palace= or a positional palace_path")

    def close_palace(self, palace: PalaceRef | str) -> None:
        path = palace.local_path if isinstance(palace, PalaceRef) else palace
        if path is None:
            return
        with self._clients_lock:
            self._palace_lifetimes.pop(path, None)
            cached_handles = [
                self._clients.pop(path, None),
                self._read_only_clients.pop(path, None),
            ]
        for cached in cached_handles:
            if cached is not None:
                with cached.lock:
                    cached.close()

    def close(self) -> None:
        # Flip _closed under the registry lock so a concurrent _connect either
        # sees the flag or finishes before the handle snapshot is taken; a
        # connection can no longer slip into the registry after close().
        # Unlocked readers of _closed elsewhere are advisory fast-fails; the
        # locked recheck in _connect is the authoritative gate.
        with self._clients_lock:
            handles = list(self._clients.values()) + list(self._read_only_clients.values())
            self._clients.clear()
            self._read_only_clients.clear()
            self._palace_lifetimes.clear()
            self._closed = True
        for handle in handles:
            with handle.lock:
                handle.close()

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        if self._closed:
            return HealthStatus.unhealthy("backend closed")
        if palace and palace.local_path and not os.path.isfile(self._db_path(palace.local_path)):
            return HealthStatus.unhealthy("sqlite_exact database not found")
        return HealthStatus.healthy()

    @classmethod
    def detect(cls, path: str) -> bool:
        """Return True when ``path`` looks like a sqlite_exact palace.

        Verifies the SQLite magic header rather than file presence alone, for
        the same reason as :py:meth:`mempalace.backends.chroma.ChromaBackend.detect`:
        bare ``sqlite3.connect()`` against a missing path leaves a 0-byte file
        behind because the SQLite header is written on the first statement,
        not on connection. The 16-byte ``SQLite format 3\\x00`` magic prefix
        accepts every real palace while rejecting empty / garbage files.

        The probe goes through :func:`mempalace.backends._magic.has_sqlite_magic`
        and never opens a plain descriptor on the file: ``detect()`` runs on
        nearly every MCP tool call, and closing a non-SQLite descriptor on the
        database this backend already holds a WAL connection to drops every
        POSIX lock the process owns on that inode -- including the SHARED lock
        that stops an external ``close()`` from checkpointing and unlinking the
        live ``-wal`` / ``-shm`` sidecars.
        """
        return has_sqlite_magic(os.path.join(path, _DB_FILENAME))

    def create_collection(self, palace_path: str, collection_name: str) -> SQLiteExactCollection:
        return self.get_collection(palace_path, collection_name, create=True)

    def get_or_create_collection(self, palace_path: str, collection_name: str):
        return self.get_collection(palace_path, collection_name, create=True)

    def delete_collection(self, palace_path: str, collection_name: str) -> None:
        handle = self._connect(palace_path, create=False)
        with handle.lock, handle.conn:
            with self._indexed_write(handle.conn) as enabled:
                row = handle.conn.execute(
                    "SELECT id FROM collections WHERE name = ?",
                    (collection_name,),
                ).fetchone()
                if row is None:
                    raise CollectionNotInitializedError(collection_name)
                collection_id = int(row[0])
                if enabled:
                    handle.conn.execute(
                        """
                        DELETE FROM docs_fts
                        WHERE rowid IN (
                            SELECT rowid FROM documents WHERE collection_id = ?
                        )
                        """,
                        (collection_id,),
                    )
                handle.conn.execute(
                    "DELETE FROM documents WHERE collection_id = ?", (collection_id,)
                )
                handle.conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
            _bump_write_generation(handle.conn)
            handle.conn.commit()
            handle._vector_cache.pop(collection_id, None)
            handle._native_cache.pop(collection_name, None)


__all__ = ["SQLiteExactBackend", "SQLiteExactCollection"]
