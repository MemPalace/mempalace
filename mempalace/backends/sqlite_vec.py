"""SQLite-vec ANN backend for MemPalace.

Nearest-neighbour search via sqlite-vec (Alex Garcia). Note on the
vec0 shape used here: a plain ``float[N]`` column carries no ANN index,
so ``embedding MATCH ? AND k = ?`` is an exact cosine top-k scan in C
(O(n) rows, the same ranking vec_distance_cosine would compute). It is
fast because it is C against a compact blob table (~0.003s where the
Python-side sibling scan took 2-5s), not because it is logarithmic —
results are exact, never approximate. Ideal for WSL where ChromaDB HNSW
regularly corrupts across restarts.

Database file: sqlite_vec.sqlite3
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Optional, Union

import numpy as np

from ._magic import has_sqlite_magic
from .base import (
    BackendClosedError,
    BaseBackend,
    BaseCollection,
    CollectionNotInitializedError,
    DimensionMismatchError,
    EmbedderIdentity,
    GetResult,
    HealthStatus,
    LexicalHit,
    LexicalResult,
    MaintenanceResult,
    PalaceNotFoundError,
    PalaceRef,
    QueryResult,
    UnsupportedFilterError,
    UnsupportedMaintenanceKindError,
    _IncludeSpec,
)

logger = logging.getLogger(__name__)

_DB_FILENAME = "sqlite_vec.sqlite3"
_TOKEN_RE = re.compile(r"\w{2,}", re.UNICODE)
_SUPPORTED_OPERATORS = frozenset(
    {"$eq", "$ne", "$in", "$nin", "$and", "$or", "$contains", "$gt", "$gte", "$lt", "$lte"}
)
# vec0 creates shadow tables named <vec_table>_info, _chunks, _rowids and
# _vector_chunksNN. Since the vec table name is doc_vec_<collection>, a
# collection called 'a_rowids' (or 'a_info', 'a_chunks', 'a_vector_chunks00')
# owns a physical table that is really collection 'a''s shadow table: creating
# it dropped 'a''s vec0 index as "legacy" and the next query segfaulted.
_VEC0_SHADOW_SUFFIX_RE = re.compile(r"_(info|chunks|rowids|vector_chunks\d+)$")
_NAME_RE = re.compile(r"[a-zA-Z0-9_-]+")


def _validate_collection_name(collection_name: str) -> None:
    """One gate for every 'name goes into DDL / vec table naming' site."""
    if not _NAME_RE.fullmatch(str(collection_name)):
        raise ValueError(f"Invalid collection name: {collection_name!r}")
    if _VEC0_SHADOW_SUFFIX_RE.search(str(collection_name)):
        raise ValueError(
            f"Invalid collection name: {collection_name!r} ends with a vec0 shadow-table "
            "suffix (_info, _chunks, _rowids, _vector_chunksNN); doc_vec_<name> would "
            "collide with another collection's vec0 internal table"
        )


_EMBEDDING_DIM = 384  # EmbeddingGemma ONNX


# ── sqlite_vec loader ────────────────────────────────────────────────────


def _load_sqlite_vec():
    """Load the sqlite_vec package."""
    try:
        import sqlite_vec

        return sqlite_vec
    except ImportError as exc:
        raise ImportError(
            "sqlite_vec is required for sqlite_vec backend. "
            "Install it with: pip install mempalace[sqlite_vec]"
        ) from exc


_sqlite_vec_module = None
_has_vec = False


def _ensure_sqlite_vec():
    """Load sqlite_vec on first use, not at import time."""
    global _sqlite_vec_module, _has_vec
    if _sqlite_vec_module is not None:
        return _sqlite_vec_module
    _sqlite_vec_module = _load_sqlite_vec()
    _has_vec = True
    return _sqlite_vec_module


# ── Helpers ──────────────────────────────────────────────────────────────


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def _encode_vector(vector: list[float]) -> bytes:
    arr = _as_vector_array(vector)
    return struct.pack(f"{len(arr)}f", *arr)


def _decode_vector(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


#: Distance reported for a zero-vector row (NULL cosine distance). The sibling
#: sqlite_exact keeps such rows at 1.0 ("zero vectors retain distance one") and
#: returns them last; +inf would split the backends on the value and is not
#: strict JSON. Ordering is by NULL first, this value only renders the row.
_ZERO_VECTOR_DISTANCE = 1.0


def _has_valid_direction(arr: np.ndarray) -> bool:
    """A stored embedding must be finite and keep a direction in float32: NaN
    or inf have no cosine distance (NULL) and, in vec0 0.1.9, corrupt the KNN
    for OTHER rows (nan at pos 1024 -> 3/10 true neighbours, Claude follow-up
    F1); a vector whose float32 squared norm underflows to 0 is the same case
    (vec_distance_cosine returned NULL / -inf for [1e-30]*8)."""
    if not np.isfinite(arr).all():
        return False
    with np.errstate(over="ignore"):
        sq = float(np.sum(arr.astype(np.float32) ** 2))
    # finite: [1e19]*8 overflows the float32 square sum to inf (Claude nit 5)
    return math.isfinite(sq) and sq > 0.0


def _invalid_direction_error(doc_id) -> ValueError:
    return ValueError(
        f"embedding for id {doc_id!r} has no valid direction (NaN, inf or "
        "zero-norm in float32): cosine distance is undefined and sqlite-vec "
        "vec0 returns wrong neighbours for the whole collection when such a "
        "vector is stored; it is rejected"
    )


def _distance_value(distance) -> float:
    """Cosine distance can be NULL: vec_distance_cosine() returns NULL for a
    zero vector (the cosine is undefined). float(None) raised TypeError and
    took down the whole query. The row ranks last through the EXPLICIT
    ``ORDER BY _dist IS NULL, _dist`` key (raw SQLite ASC puts NULL first -
    measured) and is reported at the sibling's 1.0."""
    return _ZERO_VECTOR_DISTANCE if distance is None else float(distance)


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    return _TOKEN_RE.findall(text.lower())


def _bm25_scores(query: str, documents: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
    """Simple BM25 scoring for lexical search fallback."""
    query_terms = set(_tokenize(query))
    if not query_terms:
        return [0.0] * len(documents)
    n_docs = len(documents)
    avgdl = sum(len(_tokenize(d)) for d in documents) / max(1, n_docs)
    scores = []
    for doc in documents:
        doc_terms = _tokenize(doc)
        doc_len = len(doc_terms)
        score = 0.0
        for term in query_terms:
            tf = doc_terms.count(term)
            if tf == 0:
                continue
            df = sum(1 for d in documents if term in _tokenize(d))
            idf = max(0, np.log((n_docs - df + 0.5) / (df + 0.5) + 1))
            numerator = tf * (k1 + 1)
            denominator = tf + k1 * (1 - b + b * doc_len / max(1, avgdl))
            score += idf * numerator / denominator
        scores.append(score)
    return scores


# ── Where-clause matching ────────────────────────────────────────────────


def _compare(value: Any, op: str, expected: Any) -> bool:
    if op == "$eq":
        return value == expected
    if op == "$ne":
        return value != expected
    if op == "$in":
        return value in (expected if isinstance(expected, list) else [])
    if op == "$nin":
        return value not in (expected if isinstance(expected, list) else [])
    if op == "$contains":
        return str(expected) in str(value) if value is not None else False
    if op == "$gt":
        try:
            return float(value) > float(expected)
        except (TypeError, ValueError):
            return False
    if op == "$gte":
        try:
            return float(value) >= float(expected)
        except (TypeError, ValueError):
            return False
    if op == "$lt":
        try:
            return float(value) < float(expected)
        except (TypeError, ValueError):
            return False
    if op == "$lte":
        try:
            return float(value) <= float(expected)
        except (TypeError, ValueError):
            return False
    raise UnsupportedFilterError(f"operator {op!r} not supported by sqlite_vec")


def _validate_where(where: Optional[dict]) -> None:
    if where is None:
        return
    if not isinstance(where, dict):
        raise UnsupportedFilterError(f"where must be a dict, got {type(where).__name__}")
    for key, expected in where.items():
        if key in ("$and", "$or"):
            if not isinstance(expected, list):
                raise UnsupportedFilterError(f"{key} value must be a list")
            for clause in expected:
                _validate_where(clause)
            continue
        if isinstance(key, str) and key.startswith("$"):
            # A top-level operator ($eq, $contains, ...) has no field to apply
            # to. The shared _filters.matches_where raises UnsupportedFilterError
            # on it; this validator used to skip it, and _matches_where then
            # skipped the key too - every row matched, so delete(where={"$contains":
            # "x"}) emptied the collection and query() returned everything.
            raise UnsupportedFilterError(
                f"operator {key!r} cannot be a top-level where key; nest it under a field"
            )
        if isinstance(expected, dict):
            for op in expected:
                if op not in _SUPPORTED_OPERATORS:
                    raise UnsupportedFilterError(f"operator {op!r} not supported by sqlite_vec")


def _matches_where(meta: dict, where: Optional[dict]) -> bool:
    if not where:
        return True
    for key, expected in where.items():
        if key == "$and":
            if not all(_matches_where(meta, clause) for clause in (expected or [])):
                return False
            continue
        if key == "$or":
            if not any(_matches_where(meta, clause) for clause in (expected or [])):
                return False
            continue
        if isinstance(key, str) and key.startswith("$"):
            # Same rule as _filters.matches_where: an operator at the top level
            # is an error, never a silent "match every row".
            raise UnsupportedFilterError(
                f"operator {key!r} cannot be a top-level where key; nest it under a field"
            )
        if key not in meta:
            # A missing key reads as None. Negations ($ne / $nin) must still
            # match such rows (Chroma's semantics, see _MISSING_KEY_CASES in
            # tests/_backend_conformance.py); every other operator needs the key.
            if isinstance(expected, dict) and set(expected) <= {"$ne", "$nin"}:
                actual = None
            else:
                return False
        else:
            actual = meta.get(key)
        if isinstance(expected, dict):
            for op, operand in expected.items():
                if op not in _SUPPORTED_OPERATORS:
                    raise UnsupportedFilterError(f"operator {op!r} not supported")
                if not _compare(actual, op, operand):
                    return False
        elif actual != expected:
            return False
    return True


def _validate_where_document(where_document: Optional[dict]) -> None:
    """where_document has its own dialect: $contains is a legal TOP-LEVEL key
    here (where only allows $and/$or at the top level)."""
    if where_document is None:
        return
    if not isinstance(where_document, dict):
        raise UnsupportedFilterError(
            f"where_document must be a dict, got {type(where_document).__name__}"
        )
    for key, value in where_document.items():
        if key == "$contains":
            continue
        if key in ("$and", "$or"):
            if not isinstance(value, list):
                raise UnsupportedFilterError(f"{key} value must be a list")
            for clause in value:
                _validate_where_document(clause)
            continue
        raise UnsupportedFilterError(f"where_document operator {key!r} not supported")


def _matches_where_document(document: str, where_document: Optional[dict]) -> bool:
    if not where_document:
        return True
    if not isinstance(where_document, dict):
        return False
    for key, value in where_document.items():
        if key == "$contains":
            if str(value) not in document:
                return False
            continue
        if key == "$and":
            if not all(_matches_where_document(document, clause) for clause in value or []):
                return False
            continue
        if key == "$or":
            if not any(_matches_where_document(document, clause) for clause in value or []):
                return False
            continue
        raise UnsupportedFilterError(f"where_document operator {key!r} not supported")
    return True


def _validate_write_batch(
    *,
    documents: list[str],
    ids: list[str],
    metadatas: Optional[list[dict]],
    embeddings: Optional[list[list[float]]],
) -> None:
    n = len(ids)
    if len(documents) != n:
        raise ValueError(f"documents length {len(documents)} does not match ids length {n}")
    if metadatas is not None and len(metadatas) != n:
        raise ValueError(f"metadatas length {len(metadatas)} does not match ids length {n}")
    if embeddings is not None and len(embeddings) != n:
        raise ValueError(f"embeddings length {len(embeddings)} does not match ids length {n}")


# ── Handle ────────────────────────────────────────────────────────────────


def _file_signature(path: str) -> Optional[tuple]:
    """(size, mtime_ns, ctime_ns) - enough to detect a completed writer or
    replacement cycle without reading the database. None on stat failure."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class _SQLiteVecHandle:
    def __init__(
        self,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        read_only: bool = False,
        *,
        immutable: bool = False,
        immutable_signature: Optional[tuple] = None,
        palace_path: str = "",
        db_path: str = "",
    ):
        self.conn = conn
        self.lock = lock
        self.closed = False
        self.read_only = read_only
        # Palace write-lock target (write-routing-policy): every mutation on
        # this handle must sit inside mine_palace_lock(palace_path), the same
        # lease `mempalace mine` takes, or a second writer process corrupts
        # the vec0/documents tables exactly like it corrupts Chroma's HNSW.
        self.palace_path = palace_path
        # immutable=1 snapshots bypass SQLite's change detection; remember the
        # file signature captured before open so a long-lived cache can retire
        # staleness once a writer touches the database (the sibling does the
        # same; the filesystem clock can reuse mtime ticks, hence size and
        # ctime ride along).
        self.immutable = immutable
        self.immutable_signature = immutable_signature
        # Read-only collections reopen a stale immutable snapshot through the
        # backend; an explicit close_palace must end that reopen ability. This
        # identity token mirrors sqlite_exact._palace_lifetimes so a retired
        # handle is not silently reconnected after an intentional close.
        self.lifetime = None
        # Signature of (db, -wal) at the moment docs_fts parity was last
        # verified on this handle. The parity probe costs two COUNTs plus
        # joins over the whole table, so a cached writable open runs it only
        # when the files changed since the last verification (our own writes
        # refresh the signature in _cursor; a foreign writer or VACUUM moves
        # it).
        self.db_path = db_path
        self.fts_probe_signature: Optional[tuple] = None
        # Collection ids whose zero/invalid vec0 rows this handle already
        # purged, plus the PRAGMA data_version they were purged at. data_version
        # changes when ANOTHER connection commits (not on our own writes), so a
        # foreign write from an older build empties the set and the next write
        # scans again (Claude follow-up 2).
        self.purged_collections: set[int] = set()
        self.purged_data_version: Optional[int] = None

    def current_signature(self):
        return (_file_signature(self.db_path), _file_signature(self.db_path + "-wal"))


# ── Collection ─────────────────────────────────────────────────────────────


def _pushdown_sql(clause: dict) -> Optional[tuple[str, list[Any]]]:
    """Translate one flat metadata clause into a JSON1 SQL predicate.

    Returns ``None`` for anything JSON1 cannot evaluate with the same
    semantics as :func:`_matches_where` — bare logical operators, unsupported
    operators, ``None`` operands, keys outside the identifier charset — so the
    caller can fall back to Python-side filtering.
    """
    if not clause:
        return ("1", [])
    parts: list[str] = []
    params: list[Any] = []
    for key, expected in clause.items():
        if key in _SUPPORTED_OPERATORS:
            return None
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", str(key)):
            return None
        path = f"json_extract(metadata_json, '$.{key}')"
        if isinstance(expected, dict):
            for op, operand in expected.items():
                if operand is None or (
                    isinstance(operand, list) and any(v is None for v in operand)
                ):
                    # Parity with _matches_where (review item 8): json_extract()
                    # reads NULL both for "key missing" and for "key stored as
                    # null", and every SQL comparison against NULL is NULL - so
                    # the pushed-down ({path} IS NULL OR {path} != ?) for
                    # {"$ne": None} keeps exactly the rows Python would DROP and
                    # loses the rows Python KEEPS (stored-null); {"$nin": [None]}
                    # inverts the same way; {"$in": [..., None]} silently drops
                    # the null member. Fall back to the Python evaluator, which
                    # treats missing and null identically - this is the
                    # same-semantics guarantee this docstring already promises.
                    return None
                if op == "$eq":
                    parts.append(f"{path} = ?")
                    params.append(operand)
                elif op == "$ne":
                    # json_extract() is NULL for a row that lacks the key, and
                    # SQL "NULL != x" is NULL (the row is dropped). Chroma's
                    # $ne matches missing keys, so keep those rows explicitly.
                    parts.append(f"({path} IS NULL OR {path} != ?)")
                    params.append(operand)
                elif op in ("$gt", "$gte", "$lt", "$lte"):
                    # No SQL pushdown for range comparisons: _compare() reads
                    # both sides through float(), and SQLite has no expression
                    # that agrees with it on strings. CAST('2026-01-05' AS REAL)
                    # is 2026.0 while float('2026-01-05') raises, and the GLOB
                    # guard only admitted [0-9.eE+-], so a date-like metadata
                    # value matched in query() (pushdown) and was dropped by
                    # get() (Python). Same-semantics rule wins: evaluate ranges
                    # in the Python evaluator.
                    return None
                elif op in ("$in", "$nin"):
                    if not isinstance(operand, list) or not operand:
                        return None
                    placeholders = ", ".join(["?"] * len(operand))
                    if op == "$nin":
                        # same NULL-vs-missing-key reasoning as $ne above
                        parts.append(f"({path} IS NULL OR {path} NOT IN ({placeholders}))")
                    else:
                        parts.append(f"{path} IN ({placeholders})")
                    params.extend(operand)
                else:
                    return None
        elif expected is None:
            return None
        else:
            parts.append(f"{path} = ?")
            params.append(expected)
    return ("(" + " AND ".join(parts) + ")", params) if parts else ("1", [])


class SQLiteVecCollection(BaseCollection):
    """Per-collection operations backed by sqlite-vec."""

    def __init__(self, handle: _SQLiteVecHandle, collection_name: str, backend=None):
        # fullmatch, not match+$.: $ accepts a trailing newline, and the name
        # is interpolated into the vec0 table identifier. The shadow-suffix
        # check keeps doc_vec_<name> from colliding with another collection's
        # vec0 internal tables (a_rowids vs a).
        _validate_collection_name(collection_name)
        self._handle = handle
        self._collection_name = collection_name
        self._backend = backend
        self._closed = False

    def _refresh_read_handle(self) -> None:
        # Authority order (sqlite_exact._refresh_read_handle): the token check
        # and the reconnect are ONE _clients_lock region, or a concurrent
        # close_palace can slip between them - pop the lifetime, close the
        # handles - and have this thread reopen a fresh one under the dead
        # collection, resurrecting an explicitly closed palace.
        if not self._closed and self._handle.read_only and self._backend is not None:
            with self._backend._clients_lock:
                path = self._handle.palace_path
                if self._backend._palace_lifetimes.get(path) is self._handle.lifetime:
                    self._handle = self._backend._connect_read_only(
                        self._backend._db_path(path), palace_path=path
                    )

    def _ensure_open(self) -> None:
        if self._closed or self._handle.closed:
            raise BackendClosedError("SQLiteVecCollection has been closed")

    @contextlib.contextmanager
    def _write_lock(self):
        """Serialize this handle before taking process-wide writer ownership.

        Same nesting order as sqlite_exact._write_lock (read that docstring):
        ``mine_palace_lock`` grants cross-thread re-entrant credit while this
        process owns the lease, so ``handle.lock`` must be the OUTER context —
        a thread that grabs the palace lease first could otherwise consume that
        credit and mutate after the owner released it. Late import avoids the
        palace -> backend -> palace cycle.
        """
        from ..palace import mine_palace_lock

        with self._handle.lock:
            self._ensure_open()
            with mine_palace_lock(self._handle.palace_path):
                yield

    @contextlib.contextmanager
    def _cursor(self, *, write: bool = False):
        # A warm immutable snapshot freezes the file view; the backend's
        # signature/WAL check decides whether to retire and reopen it before
        # this cursor reads (same contract as sqlite_exact._cursor).
        self._refresh_read_handle()
        serialization = self._write_lock() if write else self._handle.lock
        with serialization:
            self._ensure_open()
            cur = self._handle.conn.cursor()
            try:
                yield cur
            except BaseException:
                # BaseException, not Exception: a KeyboardInterrupt/SystemExit
                # during a write used to leave the transaction open, and the
                # next read's commit() in this same generator committed the
                # half-finished write later.
                self._handle.conn.rollback()
                # The purge rides inside this transaction: if it rolled back,
                # forget it so the next write scans again.
                self._handle.purged_collections.clear()
                raise
            else:
                self._handle.conn.commit()
                if write:
                    self._handle.fts_probe_signature = self._handle.current_signature()
            finally:
                cur.close()

    def _ensure_vec_table(self, cur, dim: int) -> None:
        """Create vec0 virtual table on first write with correct dimension.

        Each collection gets its own vec0 table to support different dimensions
        and prevent cross-collection vector corruption. Rows are keyed by the
        document id (vec0 text primary key): ``documents`` stays the single
        source of truth and no parallel rowid mapping is kept in sync.
        """
        table_name = self._vec_table()
        meta_key = f"vec0_table_created:{self._collection_name}"
        row = cur.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
        if row and row[0] == "1":
            if self._vec_table_is_legacy(cur, table_name):
                self._rebuild_vec_table(cur, table_name, dim)
            return
        # The meta flag is missing. A vec0 table may STILL exist (manual meta
        # edit, interrupted setup): dropping and recreating it would silently
        # erase every vector row while documents stayed, so count() looks
        # healthy and every ANN query comes back empty. Adopt instead - a
        # legacy-shaped table is rebuilt losslessly from documents.embedding,
        # a live table only needs its flag restored, and a dimension conflict
        # must be an error rather than a silent wipe.
        existing = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?",
            (table_name,),
        ).fetchone()
        if existing is None or not existing[0]:
            self._create_vec_table(cur, dim)
        elif self._vec_table_is_legacy(cur, table_name):
            self._rebuild_vec_table(cur, table_name, dim)
        else:
            declared = re.search(r"float\[(\d+)\]", str(existing[0]), re.IGNORECASE)
            if declared is not None and int(declared.group(1)) != int(dim):
                raise DimensionMismatchError(
                    f"sqlite_vec collection {self._collection_name!r} already has a "
                    f"vec0 table with dimension {int(declared.group(1))}, got {int(dim)}"
                )
        cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, '1')", (meta_key,))

    def _purge_zero_vectors(self, cur) -> None:
        """Invalid-direction rows (zero, NaN/inf - written before they were
        refused) can sit in the vec0 table of an older palace. One of them
        corrupts the KNN result for OTHER rows (sqlite-vec 0.1.9: a zero/nan at
        a chunk boundary returned only 2-3 of the 10 true neighbours, with no
        NULL distance in the answer - Claude round-6 F1, follow-up F1), so
        they are removed from the vec table and stay only in documents (SQL /
        Python filter paths; reported LAST at distance 1.0). Runs on this
        handle's FIRST write per collection and is remembered on the handle,
        not in a persistent meta flag: a flag stopped cleaning forever as soon
        as an older build wrote another invalid row (Claude follow-up F2)."""
        version = cur.execute("PRAGMA data_version").fetchone()[0]
        if version != self._handle.purged_data_version:
            self._handle.purged_collections.clear()
            self._handle.purged_data_version = version
        collection_id = self._collection_id(cur)
        if collection_id in self._handle.purged_collections:
            return
        invalid_ids = [
            r[0]
            for r in cur.execute(
                "SELECT id FROM documents WHERE collection_id = ? "
                "AND vec_distance_cosine(embedding, embedding) IS NULL",
                (collection_id,),
            ).fetchall()
        ]
        vec_table = self._vec_table_sql()
        for doc_id in invalid_ids:
            cur.execute(f"DELETE FROM {vec_table} WHERE doc_id = ?", (doc_id,))
        self._handle.purged_collections.add(collection_id)

    def _vec_table_sql(self) -> str:
        """Vec table name as a quoted SQL identifier.

        Collection names may contain '-' (the charset allows it and the
        sibling accepts them), and an unquoted doc_vec_team-notes parses as
        an expression - the CREATE/DROP/SELECT on a hyphenated name failed at
        the FIRST write (review item 5). Quoting makes every name-safe
        collection usable; sqlite_master lookups still bind the BARE name as
        a parameter.
        """
        return '"' + self._vec_table() + '"'

    def _create_vec_table(self, cur, dim: int) -> None:
        cur.execute(
            f"CREATE VIRTUAL TABLE {self._vec_table_sql()} USING vec0("
            f"  doc_id text primary key,"
            f"  embedding float[{dim}] distance_metric=cosine"
            f")"
        )

    def _vec_table_is_legacy(self, cur, table_name: str) -> bool:
        """True when the vec table predates the doc_id primary key shape."""
        try:
            cur.execute(f'SELECT doc_id FROM "{table_name}" LIMIT 0')
        except sqlite3.OperationalError:
            return True
        return False

    def _rebuild_vec_table(self, cur, table_name: str, dim: int) -> None:
        """Rebuild a rowid-keyed (pre-merge) vec table as doc_id-keyed.

        documents.embedding holds the authoritative vector blob, so the
        rebuild is lossless and runs inside the caller's transaction.
        """
        cur.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        self._create_vec_table(cur, dim)
        cur.execute(
            f'INSERT INTO "{table_name}" (doc_id, embedding) '
            "SELECT id, embedding FROM documents WHERE collection_id = ?",
            (self._collection_id(cur),),
        )

    def _vec_table(self) -> str:
        """Collection-specific vec0 table name."""
        return f"doc_vec_{self._collection_name}"

    def _collection_id(self, cur) -> int:
        row = cur.execute(
            "SELECT id FROM collections WHERE name = ?",
            (self._collection_name,),
        ).fetchone()
        if row is None:
            raise CollectionNotInitializedError(self._collection_name)
        return int(row[0])

    def _collection_dimension(self, cur, collection_id: int) -> Optional[int]:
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
                f"sqlite_vec collection {self._collection_name!r} cannot mix "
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
                f"sqlite_vec collection {self._collection_name!r} expects "
                f"embedding dimension {stored}, got {dim}"
            )

    def _fts_available(self, cur) -> bool:
        row = cur.execute("SELECT value FROM meta WHERE key = 'fts5_available'").fetchone()
        return bool(row and row[0] == "1")

    def _embedder_meta_key(self) -> str:
        return f"embedder_model:{self._collection_name}"

    def get_stored_embedder_identity(self):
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

    def _replace_fts(self, cur, collection_id: int, doc_id: str, document: str) -> None:
        if not self._fts_available(cur):
            return
        # docs_fts.rowid ALIASES documents.seq (the explicit INTEGER PRIMARY
        # KEY added for this contract), so the write is two rowid lookups
        # instead of a full scan over every UNINDEXED collection_id/doc_id
        # row (review item 7: 141ms per write at 100k rows). Keying by rowid
        # rather than by doc_id also keeps the fts row anchored across VACUUM:
        # documents.seq survives compaction, an implicit rowid would not.
        _seq_sql = "SELECT seq FROM documents WHERE collection_id = ? AND id = ?"
        cur.execute(f"DELETE FROM docs_fts WHERE rowid = ({_seq_sql})", (collection_id, doc_id))
        cur.execute(
            "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) "
            f"VALUES (({_seq_sql}), ?, ?, ?)",
            (collection_id, doc_id, collection_id, doc_id, document),
        )

    # ── CRUD ──────────────────────────────────────────────────────────────

    def add(self, *, documents, ids, metadatas=None, embeddings=None):
        _validate_write_batch(
            documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings
        )
        if not ids:
            return
        if embeddings is None:
            raise ValueError("sqlite_vec requires explicit embeddings")
        metadatas = metadatas or [{} for _ in ids]
        now = _utcnow()
        with self._cursor(write=True) as cur:
            collection_id = self._collection_id(cur)
            prepared = []
            for doc_id, doc, meta, emb in zip(ids, documents, metadatas, embeddings):
                arr = _as_vector_array(emb)
                if not _has_valid_direction(arr):
                    # A zero/NaN/inf vector has no direction: cosine distance
                    # is NULL and it corrupts vec0's KNN for other rows
                    # (Claude round-6 F1; EHO n4870 N1; Claude follow-up F1).
                    raise _invalid_direction_error(doc_id)
                blob = _encode_vector(emb)
                prepared.append((doc_id, doc, meta, blob, int(arr.size)))
            self._ensure_collection_dimension(cur, collection_id, [item[4] for item in prepared])
            self._ensure_vec_table(cur, prepared[0][4])
            self._purge_zero_vectors(cur)
            vec_table = self._vec_table_sql()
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
                cur.execute(
                    f"INSERT INTO {vec_table} (doc_id, embedding) VALUES (?, ?)",
                    (doc_id, emb_blob),
                )
                self._replace_fts(cur, collection_id, doc_id, doc)

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        _validate_write_batch(
            documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings
        )
        if not ids:
            return
        if embeddings is None:
            raise ValueError("sqlite_vec requires explicit embeddings")
        metadatas = metadatas or [{} for _ in ids]
        now = _utcnow()
        with self._cursor(write=True) as cur:
            collection_id = self._collection_id(cur)
            prepared = []
            for doc_id, doc, meta, emb in zip(ids, documents, metadatas, embeddings):
                arr = _as_vector_array(emb)
                blob = _encode_vector(emb)
                skip_vec = False
                if not _has_valid_direction(arr):
                    # update() re-sends the stored embedding when only metadata
                    # changes (mempalace 3.12.1): a legacy zero row
                    # (documents-only after the purge) must stay updatable. An
                    # UNCHANGED invalid blob is accepted and kept out of vec0;
                    # any NEW invalid vector is refused (Claude follow-up F3).
                    existing = cur.execute(
                        "SELECT embedding FROM documents WHERE collection_id = ? AND id = ?",
                        (collection_id, doc_id),
                    ).fetchone()
                    if existing is None or bytes(existing[0]) != blob:
                        raise _invalid_direction_error(doc_id)
                    skip_vec = True
                prepared.append((doc_id, doc, meta, blob, int(arr.size), skip_vec))
            self._ensure_collection_dimension(cur, collection_id, [item[4] for item in prepared])
            self._ensure_vec_table(cur, prepared[0][4])
            self._purge_zero_vectors(cur)
            vec_table = self._vec_table_sql()
            for doc_id, doc, meta, emb_blob, dim, skip_vec in prepared:
                cur.execute(
                    """
                    INSERT INTO documents
                        (collection_id, id, document, metadata_json, embedding, dim, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(collection_id, id) DO UPDATE SET
                        document = excluded.document,
                        metadata_json = excluded.metadata_json,
                        embedding = excluded.embedding,
                        dim = excluded.dim,
                        updated_at = excluded.updated_at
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
                # DELETE unconditionally: a duplicate id earlier in the same
                # batch may have (re)written the vec row, and skip_vec must
                # still drop it (Claude nit 4).
                cur.execute(
                    f"DELETE FROM {vec_table} WHERE doc_id = ?",
                    (doc_id,),
                )
                if not skip_vec:
                    cur.execute(
                        f"INSERT INTO {vec_table} (doc_id, embedding) VALUES (?, ?)",
                        (doc_id, emb_blob),
                    )
                self._replace_fts(cur, collection_id, doc_id, doc)

    def _lexical_search_fts(self, cur, *, query: str, n_results: int, where: Optional[dict]):
        """Try FTS5 lexical search. Returns None if FTS unavailable."""
        if not self._fts_available(cur):
            return None
        collection_id = self._collection_id(cur)
        fts_query = " OR ".join(_tokenize(query))
        if not fts_query:
            return None
        try:
            # with a metadata filter the window must be the FULL match set:
            # LIMIT n*3 BEFORE _matches_where could hide the only matching doc
            # behind 3n better-ranked non-matching ones (same contract as the
            # sibling's "filters after full fts window" test). Without a
            # filter, the ranked prefix is exact and cheap.
            limit_sql = "" if where else "LIMIT ?"
            params: list[Any] = [collection_id, fts_query]
            if not where:
                params.append(n_results * 3)
            rows = cur.execute(
                f"""
                SELECT d.id, d.document, d.metadata_json,
                       rank AS score
                FROM docs_fts f
                JOIN documents d ON d.collection_id = f.collection_id AND d.id = f.doc_id
                WHERE f.collection_id = ? AND docs_fts MATCH ?
                ORDER BY rank
                {limit_sql}
                """,
                params,
            ).fetchall()
        except sqlite3.OperationalError:
            return None
        hits = []
        for doc_id, doc, meta_json, score in rows:
            meta = _json_loads(meta_json)
            if not _matches_where(meta, where):
                continue
            hits.append(
                LexicalHit(
                    id=doc_id,
                    document=doc or "",
                    metadata=meta,
                    # FTS5 rank is negative and more-negative is better; the
                    # LexicalHit contract (and the sibling, and this class's
                    # own Python BM25 fallback) is higher-is-better. Without
                    # the negation the two lexical paths merge inverted.
                    score=(-float(score)) if score else 0.0,
                )
            )
            if len(hits) >= n_results:
                break
        return hits if hits else []

    def _rows(self, cur, *, where=None, where_document=None, limit=None, offset=None, ids=None):
        """Retrieve all matching rows. Used by get() and lexical fallback."""
        _validate_where(where)
        _validate_where_document(where_document)
        collection_id = self._collection_id(cur)
        if ids is not None and where is None and where_document is None:
            # Targeted PK lookup, chunked under SQLite's variable limit:
            # reading every row + every embedding blob to answer ids=[one]
            # is O(collection) per call (the sibling uses _rows_by_ids).
            out = []
            id_list = [str(doc_id) for doc_id in ids]
            for start in range(0, len(id_list), 500):
                chunk = id_list[start : start + 500]
                if not chunk:
                    continue
                placeholders = ",".join("?" * len(chunk))
                rows = cur.execute(
                    "SELECT id, document, metadata_json, embedding\n"
                    "FROM documents\n"
                    f"WHERE collection_id = ? AND id IN ({placeholders})\n"
                    "ORDER BY rowid",
                    [collection_id, *chunk],
                ).fetchall()
                for doc_id, doc, meta_json, emb_blob in rows:
                    out.append(
                        {
                            "id": doc_id,
                            "document": doc or "",
                            "metadata": _json_loads(meta_json),
                            "embedding": emb_blob,
                        }
                    )
            return out
        sql = (
            "SELECT id, document, metadata_json, embedding\n"
            "FROM documents\n"
            "WHERE collection_id = ?\n"
            "ORDER BY rowid"
        )
        params = [collection_id]
        if where is None and where_document is None and (limit is not None or offset):
            if limit is not None:
                sql += "\nLIMIT ?"
                params.append(int(limit))
            elif offset:
                sql += "\nLIMIT -1"
            if offset:
                sql += "\nOFFSET ?"
                params.append(int(offset))
        rows = cur.execute(sql, params).fetchall()
        out = []
        for doc_id, doc, meta_json, emb_blob in rows:
            meta = _json_loads(meta_json)
            if not _matches_where(meta, where):
                continue
            if not _matches_where_document(doc or "", where_document):
                continue
            out.append(
                {
                    "id": doc_id,
                    "document": doc or "",
                    "metadata": meta,
                    "embedding": emb_blob,
                }
            )
        return out

    @staticmethod
    def _json1_available(cur) -> bool:
        try:
            cur.execute("SELECT json_extract('{}', '$.x')")
        except sqlite3.OperationalError:
            return False
        return True

    @staticmethod
    def _where_conjuncts(where: dict) -> Optional[list[dict]]:
        """Flat conjunction equivalents of ``where``.

        Returns ``None`` when the filter uses ``$or`` (or nested logic) that a
        single AND-of-predicates cannot express, so the caller falls back to
        Python-side evaluation.
        """
        if any(key in _SUPPORTED_OPERATORS for key in where):
            if set(where) == {"$and"} and all(isinstance(clause, dict) for clause in where["$and"]):
                out: list[dict] = []
                for clause in where["$and"]:
                    sub = SQLiteVecCollection._where_conjuncts(clause)
                    if sub is None:
                        return None
                    out.extend(sub)
                return out
            return None
        return [where]

    def _knn_candidates(self, cur, collection_id: int, q_blob: bytes, k: int) -> list[tuple]:
        """Unfiltered ANN candidates: (doc_id, distance, document, metadata_json, embedding)."""
        try:
            return cur.execute(
                f"SELECT v.doc_id, v.distance, d.document, d.metadata_json, d.embedding "
                f"FROM {self._vec_table_sql()} v "
                f"JOIN documents d ON d.collection_id = ? AND d.id = v.doc_id "
                f"WHERE v.embedding MATCH ? AND k = ? "
                # NULL distance (zero vector) sorts FIRST in SQLite ASC; it is
                # infinitely far, not the best match (EHO n4870 N1).
                f"ORDER BY v.distance IS NULL, v.distance",
                (collection_id, q_blob, int(k)),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc) or "no such module" in str(exc):
                # vec0 table not created yet (no documents written)
                return []
            raise

    def _filtered_query_candidates(
        self,
        cur,
        collection_id: int,
        q_blob: bytes,
        n_results: int,
        where: Optional[dict],
        where_document: Optional[dict],
    ) -> list[tuple]:
        """Filtered candidates via an exact distance ranking over ``documents``.

        Scalar metadata predicates are pushed down into JSON1
        (``json_extract``) when the where-dialect allows it; everything else
        ($or, $contains, malformed JSON, document filters) is evaluated in
        Python. Ranking always covers the whole collection, so a matching row
        can never fall outside a bounded ANN window — the k-expansion miss
        this replaces.
        """
        _validate_where(where)
        _validate_where_document(where_document)
        needs_python_filter = False
        pushdown: Optional[tuple[str, list[Any]]] = None
        if where:
            conjuncts = self._where_conjuncts(where)
            if conjuncts is None or not self._json1_available(cur):
                needs_python_filter = True
            else:
                built = [_pushdown_sql(clause) for clause in conjuncts]
                if any(part is None for part in built):
                    needs_python_filter = True
                else:
                    parts = [part[0] for part in built]
                    flat_params = [p for part in built for p in part[1]]
                    if parts:
                        pushdown = (" AND ".join(parts), flat_params)

        sql = (
            "SELECT id, document, metadata_json, embedding, "
            # NULL when the stored vector itself has no direction (zero, NaN/
            # inf, float32-underflow tiny): vec_distance_cosine against a query
            # returned -inf for [1e-30]*8 and sorted it FIRST (Claude follow-up
            # 3), so such rows are ranked via NULL (last) here.
            "CASE WHEN vec_distance_cosine(embedding, embedding) IS NULL THEN NULL "
            "ELSE vec_distance_cosine(embedding, ?) END AS _dist "
            "FROM documents WHERE collection_id = ?"
        )
        params: list[Any] = [q_blob, collection_id]
        if pushdown is not None:
            sql += " AND " + pushdown[0]
            params.extend(pushdown[1])

        if needs_python_filter or where_document:
            raw = [
                (doc_id, dist, doc, meta_json, emb_blob)
                for doc_id, doc, meta_json, emb_blob, dist in cur.execute(
                    sql + " ORDER BY rowid", params
                )
                if _matches_where(_json_loads(meta_json), where)
                and _matches_where_document(doc or "", where_document)
            ]
            # Rank EVERY match by distance before truncating: first-n in
            # insertion order is not nearest-n, and silently dropping the
            # nearer matches beyond n_results is exactly the bounded-window
            # miss this whole method replaced (maintainer blocker a). The
            # rowid scan above computes _dist for every row already; sorting
            # it here costs no extra reads and makes the ranking claim in the
            # docstring true for the Python branch too. NULL (zero vector)
            # ranks after every real distance; its reported value (1.0) must
            # not decide the rank (EHO n4881).
            raw.sort(key=lambda row: (row[1] is None, row[1] if row[1] is not None else 0.0))
            return [
                (doc_id, _distance_value(dist), doc, meta_json, emb_blob)
                for doc_id, dist, doc, meta_json, emb_blob in raw[: max(0, int(n_results))]
            ]
        # NULL distance (zero vector) sorts FIRST in SQLite ASC (EHO n4870 N1);
        # NULLs are ordered after real distances here and reported at 1.0.
        rows = cur.execute(
            sql + " ORDER BY _dist IS NULL, _dist LIMIT ?", params + [int(n_results)]
        ).fetchall()
        return [
            (doc_id, _distance_value(dist), doc, meta_json, emb_blob)
            for doc_id, doc, meta_json, emb_blob, dist in rows
        ]

    def query(
        self,
        *,
        query_texts=None,
        query_embeddings=None,
        n_results=10,
        where=None,
        where_document=None,
        include=None,
    ) -> QueryResult:
        """Nearest-neighbour search via the vec0 table (exact cosine scan,
        C-speed) or the documents path when filtered.

        Contract for a legacy invalid-direction row (zero/NaN/inf; refused on
        write and purged from the vec table on the first write of a handle):
        on the SQL and Python filter paths (where or where_document given) it
        is returned LAST, reporting distance 1.0 like sqlite_exact - a
        consumer must NOT re-sort by distance (real cosine reaches 2.0, so
        the 1.0 of the last row can be smaller than its predecessor). An
        unfiltered KNN (where=None, where_document=None, n_results<=4096)
        does not include it once purged (it is not in the vec table), and
        until the first write it may affect KNN results of other rows (vec0
        0.1.9).

        A QUERY embedding must have a valid direction too: zero/NaN/inf/tiny
        raises ValueError here, while sqlite_exact accepts such a query and
        reports distance 1.0."""
        if query_texts is not None:
            raise ValueError(
                "sqlite_vec requires query_embeddings; use palace.get_collection wrapper"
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
            collection_id = self._collection_id(cur)
            expected_dim = self._collection_dimension(cur, collection_id)

            for query_vector in query_embeddings:
                q = _as_vector_array(query_vector)
                if expected_dim is not None and int(q.size) != expected_dim:
                    raise DimensionMismatchError(
                        f"sqlite_vec collection {self._collection_name!r} expects "
                        f"embedding dimension {expected_dim}, got {int(q.size)}"
                    )
                if n_results == 0:
                    # zero results means zero, not "the first one"
                    outer_ids.append([])
                    outer_docs.append([])
                    outer_metas.append([])
                    outer_dists.append([])
                    if spec.embeddings:
                        outer_embeds.append([])
                    continue
                q_arr = _as_vector_array(query_vector)
                if not _has_valid_direction(q_arr):
                    # A query with no direction (zero, NaN/inf, float32
                    # underflow) yields NULL for every row (all 1.0, no
                    # ordering) or a -inf distance on the filter path (Claude
                    # follow-up 3). Refuse it like a stored vector.
                    raise ValueError(
                        "query embedding has no valid direction (NaN, inf or "
                        "zero-norm in float32): cosine distance is undefined"
                    )
                q_blob = _encode_vector(q_arr)

                ids_out: list[str] = []
                docs_out: list[str] = []
                metas_out: list[dict] = []
                dists_out: list[float] = []
                embs_out: list[list[float]] = []

                if where is None and where_document is None and n_results <= 4096:
                    # vec0 refuses k above 4096 outright ("k value in knn
                    # query too large", measured on sqlite-vec 0.1.9), so a
                    # deep page falls through to the exact-scan candidate
                    # path - same ranking (cosine), same rows, more work.
                    # Ask for exactly n_results: with no filter there is
                    # nothing to discard afterwards, and the old
                    # max(n_results*3, 10) over-fetch both wasted work and
                    # pushed the exact-scan fallback down to k=1365.
                    # Zero vectors are rejected on write and purged from the
                    # vec table on first write (_purge_zero_vectors), so this
                    # KNN holds only real directions. No k widening: it could
                    # not see the corrupted-neighbour case (no NULL in the
                    # answer) and walked k to 4096 when a NULL stayed in the
                    # window (Claude round-6 F1/F2).
                    vec_rows = self._knn_candidates(cur, collection_id, q_blob, n_results)
                else:
                    vec_rows = self._filtered_query_candidates(
                        cur, collection_id, q_blob, n_results, where, where_document
                    )

                for doc_id, distance, doc_text, meta_json, emb_blob in vec_rows:
                    ids_out.append(doc_id)
                    if spec.documents:
                        docs_out.append(doc_text or "")
                    if spec.metadatas:
                        metas_out.append(_json_loads(meta_json))
                    if spec.distances:
                        dists_out.append(_distance_value(distance))
                    if spec.embeddings:
                        embs_out.append(_decode_vector(emb_blob))
                    if len(ids_out) >= n_results:
                        break

                outer_ids.append(ids_out)
                outer_docs.append(docs_out)
                outer_metas.append(metas_out)
                outer_dists.append(dists_out)
                if spec.embeddings:
                    outer_embeds.append(embs_out)

        return QueryResult(
            ids=outer_ids,
            documents=outer_docs,
            metadatas=outer_metas,
            distances=outer_dists,
            embeddings=outer_embeds if spec.embeddings else None,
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
        # Negative bounds stay on the Python slice path on purpose - SQLite
        # does not honor negative LIMIT/OFFSET the way a Python slice does.
        # Same documented contract as sqlite_exact.get (see L1327 there), so
        # get(limit=-1) means "all but the last", consistent across backends.
        push_page = (
            ids is None
            and where is None
            and where_document is None
            and (limit is None or limit >= 0)
            and (offset is None or offset >= 0)
            and (limit is not None or offset)
        )
        with self._cursor() as cur:
            if push_page:
                rows = self._rows(cur, limit=limit, offset=offset)
            elif ids is not None and where is None and where_document is None:
                rows = self._rows(cur, ids=ids)
            else:
                rows = self._rows(cur, where=where, where_document=where_document)
        if not push_page:
            if ids is not None:
                by_id = {row["id"]: row for row in rows}
                rows = [by_id[doc_id] for doc_id in ids if doc_id in by_id]
            if offset:
                rows = rows[offset:]
            if limit is not None:
                rows = rows[:limit]
        return GetResult(
            ids=[row["id"] for row in rows],
            documents=[row["document"] for row in rows] if spec.documents else [],
            metadatas=[row["metadata"] for row in rows] if spec.metadatas else [],
            embeddings=(
                [_decode_vector(row["embedding"]) for row in rows] if spec.embeddings else None
            ),
        )

    def get_all_metadata(self, where: Optional[dict] = None) -> list[dict]:
        """Single native-cursor pass (base.py contract: this backend's get()
        answers filtered limit/offset by Python-slicing a fully materialized
        row list, so the default page loop here is O(n^2))."""
        with self._cursor() as cur:
            return [row["metadata"] for row in self._rows(cur, where=where)]

    def get_all_rows(
        self, where: Optional[dict] = None, include: Optional[list[str]] = None
    ) -> GetResult:
        """Ids-carrying sibling of get_all_metadata, same single-pass rule."""
        spec = _IncludeSpec.resolve(include or ["metadatas"], default_distances=False)
        with self._cursor() as cur:
            rows = self._rows(cur, where=where)
        return GetResult(
            ids=[row["id"] for row in rows],
            documents=[row["document"] for row in rows] if spec.documents else [],
            metadatas=[row["metadata"] for row in rows] if spec.metadatas else [],
            embeddings=(
                [_decode_vector(row["embedding"]) for row in rows] if spec.embeddings else None
            ),
        )

    def delete(self, *, ids=None, where=None):
        _validate_where(where)
        with self._cursor(write=True) as cur:
            collection_id = self._collection_id(cur)
            if ids is None:
                rows = self._rows(cur, where=where)
                ids = [row["id"] for row in rows]
            elif where is not None:
                # ids AND where: the caller named ids and a filter, so a row is
                # deleted only if it satisfies both. Ignoring where deleted ids
                # the filter excluded.
                allowed = {row["id"] for row in self._rows(cur, where=where)}
                ids = [doc_id for doc_id in ids if doc_id in allowed]
            # A created-but-never-written collection has no vec0 table yet.
            vec_table_exists = (
                cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (self._vec_table(),),
                ).fetchone()
                is not None
            )
            fts_available = self._fts_available(cur)
            vec_table = self._vec_table_sql()
            for doc_id in ids or []:
                # FTS first: the rowid-keyed delete needs documents.seq alive,
                # and the whole statement pair stays inside this one
                # transaction, so a crash rolls back all three tables alike.
                if fts_available:
                    cur.execute(
                        "DELETE FROM docs_fts WHERE rowid = ("
                        "SELECT seq FROM documents WHERE collection_id = ? AND id = ?)",
                        (collection_id, doc_id),
                    )
                cur.execute(
                    "DELETE FROM documents WHERE collection_id = ? AND id = ?",
                    (collection_id, doc_id),
                )
                if vec_table_exists:
                    cur.execute(
                        f"DELETE FROM {vec_table} WHERE doc_id = ?",
                        (doc_id,),
                    )

    def count(self) -> int:
        with self._cursor() as cur:
            collection_id = self._collection_id(cur)
            row = cur.execute(
                "SELECT COUNT(*) FROM documents WHERE collection_id = ?",
                (collection_id,),
            ).fetchone()
            return int(row[0]) if row else 0

    def lexical_search(self, *, query: str, n_results: int = 10, where: Optional[dict] = None):
        _validate_where(where)
        with self._cursor() as cur:
            hits = self._lexical_search_fts(cur, query=query, n_results=n_results, where=where)
            if hits is not None:
                return LexicalResult(hits=hits)
            rows = self._rows(cur, where=where)
        scores = _bm25_scores(query, [row["document"] for row in rows])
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

    def close(self) -> None:
        self._closed = True

    def health(self) -> HealthStatus:
        try:
            with self._cursor() as cur:
                cur.execute("SELECT 1 FROM documents LIMIT 1")
                return HealthStatus.healthy()
        except Exception as exc:
            return HealthStatus.unhealthy(str(exc))

    def maintenance_state(self) -> dict:
        try:
            with self._cursor() as cur:
                rows = cur.execute(
                    "SELECT page_count, freelist_count FROM pragma_page_count, pragma_freelist_count"
                ).fetchone()
                if rows:
                    return {"page_count": rows[0], "freelist_count": rows[1]}
        except Exception:
            pass
        return {}

    def run_maintenance(self, kind: str) -> MaintenanceResult:
        if kind == "analyze":
            with self._cursor(write=True) as cur:
                cur.execute("ANALYZE")
            return MaintenanceResult(kind="analyze", status="ran")
        if kind == "compact":
            before = self.maintenance_state()
            # VACUUM rewrites every page: it is a write and must hold the
            # palace lease like any other mutation (review items 6/7). The
            # seq INTEGER PRIMARY KEY on documents keeps rowid->seq (and
            # therefore the docs_fts mapping) stable across it.
            with self._write_lock():
                conn = self._handle.conn
                prev = conn.isolation_level
                try:
                    conn.commit()
                    conn.isolation_level = None
                    conn.execute("VACUUM")
                finally:
                    conn.isolation_level = prev
                # VACUUM rewrites the file outside the cursor path; refresh
                # the parity signature so the next cached open does not treat
                # its own compaction as foreign drift.
                self._handle.fts_probe_signature = self._handle.current_signature()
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
        raise UnsupportedMaintenanceKindError(f"Unknown maintenance kind: {kind}")


# ── Backend ────────────────────────────────────────────────────────────────


class SQLiteVecBackend(BaseBackend):
    """Fast ANN backend via sqlite-vec.

    vec0 with a plain float[N] column has no ANN index: the KNN query is an
    exact cosine top-k scan in C, fast per row but O(n) rows. WAL mode,
    mmap_size=0 (safe on WSL). EmbeddingGemma 384-dim cosine.
    """

    name = "sqlite_vec"
    capabilities = frozenset(
        {
            "requires_explicit_embeddings",
            "supports_embeddings_in",
            "supports_embeddings_passthrough",
            "supports_embeddings_out",
            "supports_metadata_filters",
            "supports_lexical_search",
            "local_mode",
        }
    )
    maintenance_kinds = frozenset({"analyze", "compact"})

    def __init__(self):
        self._clients: dict[str, _SQLiteVecHandle] = {}
        self._ro_clients: dict[str, _SQLiteVecHandle] = {}
        # Palace identity tokens (mirrors sqlite_exact._palace_lifetimes):
        # close_palace pops the token so read-only collections bound to the
        # closed palace refuse to auto-reopen on their next cursor.
        self._palace_lifetimes: dict[str, object] = {}
        self._clients_lock = threading.RLock()
        self._closed = False

    @classmethod
    def detect(cls, path: str) -> bool:
        # Lock-safe header probe. A plain open()+close() on the database inode
        # drops every POSIX fcntl lock the process holds on it — including the
        # SHARED lock of a live WAL connection (see _magic module docs, the
        # corruption class that module exists to eliminate). has_sqlite_magic
        # reads through SQLite itself (mode=ro&immutable) and takes no locks;
        # the sibling sqlite_exact.detect uses the same helper.
        return has_sqlite_magic(os.path.join(path, _DB_FILENAME))

    @staticmethod
    def _db_path(palace_path: str) -> str:
        return os.path.join(palace_path, _DB_FILENAME)

    @staticmethod
    def _palace_identity(palace_path: str) -> str:
        # ONE string per palace, for every spelling. This is exactly the
        # identity the palace lease itself computes (mempalace.paths.
        # canonical_palace_path + normcase, the expanduser/realpath/abspath/
        # case chain palace_lock cites in its own docstring) - so the caches,
        # lifetime tokens, lease arguments and this backend's db-path keys all
        # agree with the writer-exclusion layer. Bare os.path.normpath is NOT
        # enough (qwen4-max delta round on fc6958e8): '.' maps to '' under
        # dirname and resurrects closed palaces, and case/symlink spellings
        # split cache identity while the lease stayed unified.
        from ..paths import canonical_palace_path

        return os.path.normcase(canonical_palace_path(palace_path))

    def _connect(self, palace_path: str, create: bool, *, read_only: bool = False):
        if self._closed:
            raise BackendClosedError("SQLiteVecBackend has been closed")
        if create and read_only:
            raise ValueError("sqlite_vec read-only connections cannot create a palace")
        # IRIS n4834 finding A: a palace is ONE key. The rw path used to take
        # the path as passed while the ro handle derives os.path.dirname
        # (db_path) - a trailing separator gave _clients, _palace_lifetimes
        # and mine_palace_lock the form 'x/' and the read side 'x', so
        # close_palace evicted one key and left the read-only lifetime alive:
        # an explicitly closed palace resurrected on the next ro read.
        # Canonicalize once here; every cache key, lifetime token and lease
        # below is derived from this form (same in _connect_read_only,
        # close_palace and delete_collection, which lease directly).
        palace_path = self._palace_identity(palace_path)
        db_path = self._db_path(palace_path)
        if not os.path.isfile(db_path):
            if not create:
                raise PalaceNotFoundError(db_path)
        if read_only:
            return self._connect_read_only(db_path, palace_path=palace_path)
        if create:
            os.makedirs(palace_path, exist_ok=True)
            try:
                os.chmod(palace_path, 0o700)
            except (OSError, NotImplementedError):
                pass

        from ..palace import mine_palace_lock

        with self._clients_lock:
            if self._closed:
                raise BackendClosedError("SQLiteVecBackend has been closed")
            cached = self._clients.get(palace_path)
            if cached is not None and not cached.closed:
                # Parity probe on EVERY writable open (review item 7): a
                # once-per-database bootstrap cannot see an external VACUUM,
                # an out-of-band writer, or a file made by an older build of
                # this backend. The probes are read-only; the repair is a
                # write and therefore takes the palace lease - a contended
                # lease defers the repair to the next open instead of making
                # a read-only use of the backend fail like a write.
                with cached.lock:
                    if cached.current_signature() != cached.fts_probe_signature:
                        repaired = True
                        if self._fts_rowid_drift(cached.conn):
                            try:
                                with mine_palace_lock(palace_path):
                                    self._rebuild_fts_rows(cached.conn)
                                    # The repair must FINISH inside the lease: the
                                    # DELETE+INSERT leaves a write transaction
                                    # open, and a dangling one both keeps other
                                    # processes out of the palace after the lease
                                    # is gone (SQLITE_BUSY behind an unlocked file)
                                    # and lets some later, unrelated cursor commit
                                    # the half-rebuilt index on failure.
                                    cached.conn.commit()
                            except Exception:
                                repaired = False
                                try:
                                    cached.conn.rollback()
                                except sqlite3.Error:
                                    pass
                                logger.warning(
                                    "sqlite_vec: docs_fts parity repair deferred for %s "
                                    "(palace lease held or repair failed)",
                                    palace_path,
                                    exc_info=True,
                                )
                        if repaired:
                            cached.fts_probe_signature = cached.current_signature()
                return cached
            conn = sqlite3.connect(db_path, check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                lock = threading.RLock()
                handle = _SQLiteVecHandle(conn, lock, palace_path=palace_path, db_path=db_path)
                handle.lifetime = self._palace_lifetimes.setdefault(palace_path, object())
                # Schema setup mutates the palace (tables, WAL, legacy
                # rebuild), so it holds the same write lease as any add().
                with handle.lock:
                    with mine_palace_lock(palace_path):
                        self._init_schema(conn)
                handle.fts_probe_signature = handle.current_signature()
            except BaseException:
                conn.close()
                raise
            self._clients[palace_path] = handle
            return handle

    # Two one-sided LEFT JOIN probes; count equality plus both directions
    # fixes the 1:1 alias docs_fts.rowid == documents.seq. The second probe
    # also compares the stored (collection_id, doc_id) against the document
    # that owns the rowid (IRIS n4838 B3): a permuted fts row passes pure
    # existence pairing and then deletes or updates the WRONG row through
    # any rowid-targeted statement.
    _FTS_PROBE_SQL = (
        "SELECT 1 FROM documents d LEFT JOIN docs_fts f ON f.rowid = d.seq "
        "WHERE f.rowid IS NULL LIMIT 1",
        "SELECT 1 FROM docs_fts f LEFT JOIN documents d ON d.seq = f.rowid "
        "WHERE d.seq IS NULL OR f.doc_id != d.id "
        "OR CAST(f.collection_id AS INTEGER) != d.collection_id LIMIT 1",
    )

    @classmethod
    def _fts_rowid_drift(cls, conn: sqlite3.Connection) -> bool:
        """True when docs_fts no longer aliases documents.seq one-to-one,
        including a wrong (collection_id, doc_id) stored on the fts row.

        Named limit (IRIS n4834 finding B, recorded not fixed): the probe
        watches existence, rowid pairing and id mapping, not CONTENT. An
        out-of-band UPDATE of documents.document through a raw connection
        leaves stale fts text undetected until the row is rewritten -
        acceptable because fts text is derived by index_text() in Python
        and no in-house path updates documents.document without writing
        docs_fts in the same transaction.

        Named limit (IRIS n4838 B1): on the cached-open path a contended
        palace lease DEFERS the repair to the next lease-free open, so a
        handle can serve known drift for that window. Writes always take
        the lease themselves and keep the rowid pairing they extend, so no
        NEW drift can land while the repair waits.
        """
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'fts5_available'").fetchone()
            if not row or row[0] != "1":
                return False
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "docs_fts" not in tables or "documents" not in tables:
                return False
            if "seq" not in {r[1] for r in conn.execute("PRAGMA table_info(documents)")}:
                return False  # legacy shape: _init_schema rebuilds before syncing
            if (
                conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
                != conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0]
            ):
                return True
            return any(conn.execute(sql).fetchone() is not None for sql in cls._FTS_PROBE_SQL)
        except sqlite3.Error:
            logger.debug("sqlite_vec fts parity probe failed", exc_info=True)
            return False

    @staticmethod
    def _rebuild_fts_rows(conn: sqlite3.Connection) -> None:
        """Re-derive docs_fts from documents, re-establishing the rowid alias."""
        conn.execute("DELETE FROM docs_fts")
        conn.execute(
            "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) "
            "SELECT seq, collection_id, id, document FROM documents"
        )

    def _connect_read_only(self, db_path: str, palace_path: str | None = None) -> _SQLiteVecHandle:
        """Open without creating WAL sidecars while preserving an active WAL.

        Same contract as sqlite_exact._connect_read_only: mode=ro when the
        writer left sidecars (its uncheckpointed rows live in the WAL),
        immutable=1 only for a clean database (otherwise SQLite itself creates
        -wal/-shm on connect). Never runs _init_schema — a read-only
        inspection must not mutate the palace.

        ``palace_path`` is the canonical palace this db belongs to; callers
        that hold one pass it, and the handle's lifetime/lease identity uses
        it directly. Only an explicit-free ro open falls back to deriving the
        palace from dirname(db_path) - the derivation IRIS n4834 named as the
        original split site, so it is now the last resort, not the rule.
        """
        # Same one-key rule as _connect (IRIS n4834 finding A): normalize the
        # db path so _ro_clients and the handle identity agree for every
        # spelling of the same palace (trailing separator, mixed slashes).
        db_path = os.path.normpath(db_path)
        if palace_path is not None:
            palace_path = self._palace_identity(palace_path)
        else:
            palace_path = os.path.normpath(os.path.dirname(db_path))
        with self._clients_lock:
            if self._closed:
                raise BackendClosedError("SQLiteVecBackend has been closed")
            cached = self._ro_clients.get(db_path)
            if cached is not None and not cached.closed:
                if not cached.immutable:
                    # a plain mode=ro reader opens a fresh snapshot per query
                    # and sees later commits; keep it.
                    return cached
                # Same retirement contract as sqlite_exact: a completed
                # writer/checkpoint cycle shows up as a changed signature; an
                # active committed WAL shows up as a non-empty -wal plus its
                # -shm. A lone EMPTY sidecar is a transient mid-open state
                # and must not evict the warm handle.
                signature = _file_signature(db_path)
                try:
                    wal_has_data = os.path.getsize(f"{db_path}-wal") > 0
                except OSError:
                    wal_has_data = False
                stale = (wal_has_data and os.path.exists(f"{db_path}-shm")) or (
                    signature is None or signature != cached.immutable_signature
                )
                if not stale:
                    return cached
                # Mirror sqlite_exact._retire_read_only_handle: mark the handle
                # closed BEFORE close(), under its lock, so collections still
                # bound to it fail their _ensure_open with BackendClosedError
                # instead of a raw ProgrammingError on a closed connection.
                with cached.lock:
                    cached.closed = True
                try:
                    cached.conn.close()
                except Exception:
                    pass
                del self._ro_clients[db_path]
            # capture the signature BEFORE opening: a concurrent writer must
            # not make an old snapshot appear to hold the new file's signature
            signature = _file_signature(db_path)
            wal_exists = os.path.exists(f"{db_path}-wal") or os.path.exists(f"{db_path}-shm")
            db_uri = Path(db_path).resolve().as_uri()
            immutable = not wal_exists
            db_uri += "?mode=ro" if wal_exists else "?mode=ro&immutable=1"
            conn = sqlite3.connect(db_uri, uri=True, check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA mmap_size=0")
                # vec0 tables need the extension on THIS connection to be
                # queryable; schema is already present (read-only never writes).
                vec_mod = _ensure_sqlite_vec()
                if vec_mod and hasattr(conn, "enable_load_extension"):
                    conn.enable_load_extension(True)
                    try:
                        vec_mod.load(conn)
                    finally:
                        conn.enable_load_extension(False)
                handle = _SQLiteVecHandle(
                    conn,
                    threading.RLock(),
                    read_only=True,
                    immutable=immutable,
                    immutable_signature=signature if immutable else None,
                    # The palace path this ro handle belongs to: the canonical
                    # identity computed at the top of this method (explicit
                    # caller palace, else dirname fallback). Kept so accidental
                    # writes on the ro connection still report against the
                    # right lease and the lifetime token matches _connect.
                    palace_path=palace_path,
                    db_path=db_path,
                )
                handle.lifetime = self._palace_lifetimes.setdefault(handle.palace_path, object())
            except BaseException:
                conn.close()
                raise
            self._ro_clients[db_path] = handle
            return handle

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        # WSL-safe pragmas
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA mmap_size=0")

        # A TEXT composite primary key is not a rowid alias: SQLite does not
        # promise those rowids survive VACUUM (run_maintenance compact) or an
        # out-of-band compaction, which breaks any rowid-keyed index. seq is
        # the stable anchor docs_fts joins on (review item 7).
        doc_cols = [row[1] for row in conn.execute("PRAGMA table_info(documents)").fetchall()]
        needs_seq_rebuild = bool(doc_cols) and "seq" not in doc_cols
        documents_ddl = """CREATE TABLE IF NOT EXISTS documents (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_id INTEGER NOT NULL,
                id TEXT NOT NULL,
                document TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                embedding BLOB NOT NULL,
                dim INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (collection_id, id),
                FOREIGN KEY(collection_id) REFERENCES collections(id) ON DELETE CASCADE
            )"""
        if needs_seq_rebuild:
            # Rename (not drop), recreate in the new shape, copy carrying the
            # old rowid into seq so id-based ordering stays stable across the
            # upgrade. The named index follows the renamed table and is dropped
            # so the create below recreates it for the live documents table.
            #
            # The whole rename-copy-drop runs as ONE transaction. SQLite can
            # roll DDL back, but Python's legacy isolation autocommits each
            # DDL statement, so a crash or a failed copy used to leave an
            # EMPTY new-shape documents table beside the untouched
            # documents_pre_seq - and every later open sees seq present,
            # skips the rebuild, and never reads the old rows again: a silent
            # total loss with no error. BEGIN IMMEDIATE + rollback-on-failure
            # makes the OLD shape the state that survives every failure.
            conn.execute("BEGIN IMMEDIATE")
            try:
                # A stray documents_pre_seq from a crashed or hand-made
                # earlier upgrade would make the rename below fail and
                # brick every open of the palace. IRIS n4838 B4 proposed
                # DROP; this renames it aside instead - the stray may hold
                # real rows, and the deletion law says bytes are never
                # silently destroyed. The upgrade proceeds either way.
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents_pre_seq'"
                ).fetchone():
                    orphan = "documents_pre_seq_orphan_" + datetime.now(timezone.utc).strftime(
                        "%Y%m%dT%H%M%S%fZ"
                    )
                    conn.execute(f'ALTER TABLE documents_pre_seq RENAME TO "{orphan}"')
                conn.execute("ALTER TABLE documents RENAME TO documents_pre_seq")
                conn.execute("DROP INDEX IF EXISTS idx_documents_collection")
                conn.execute(documents_ddl)
                conn.execute(
                    "INSERT INTO documents (seq, collection_id, id, document, metadata_json, "
                    "embedding, dim, created_at, updated_at) "
                    "SELECT rowid, collection_id, id, document, metadata_json, embedding, dim, "
                    "created_at, updated_at FROM documents_pre_seq"
                )
                conn.execute("DROP TABLE documents_pre_seq")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        conn.executescript(f"""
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
            {documents_ddl};
            CREATE INDEX IF NOT EXISTS idx_documents_collection
                ON documents(collection_id);
        """)

        # Add dimension column to legacy collections that lack it
        columns = {row[1] for row in conn.execute("PRAGMA table_info(collections)").fetchall()}
        if "dimension" not in columns:
            conn.execute("ALTER TABLE collections ADD COLUMN dimension INTEGER")

        # sqlite-vec extension — load the module but defer vec0 table creation
        # to first write (dimension is unknown until then)
        vec_mod = _ensure_sqlite_vec()
        if vec_mod:
            if not hasattr(conn, "enable_load_extension"):
                raise ImportError(
                    "this Python's sqlite3 was built without loadable-extension "
                    "support, so sqlite-vec cannot be loaded (common on macOS "
                    "python.org builds — use a Homebrew- or uv-managed Python)"
                )
            conn.enable_load_extension(True)
            try:
                vec_mod.load(conn)
            finally:
                conn.enable_load_extension(False)
            # Store in meta that vec extension is available
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('sqlite_vec_available', '1')"
            )

        # FTS5 for lexical search
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts "
                "USING fts5(collection_id UNINDEXED, doc_id UNINDEXED, document)"
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('fts5_available', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        except sqlite3.OperationalError:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('fts5_available', '0') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        # A database written before the rowid-alias contract has arbitrary
        # docs_fts rowids (plain INSERTs); repair it here, under the palace
        # lease the caller holds. Fresh databases find no drift and skip.
        if self._fts_rowid_drift(conn):
            self._rebuild_fts_rows(conn)
        # commit the bootstrap transaction: an open one here outlives the
        # first caller's rollback and matches sqlite_exact._init_schema.
        conn.commit()

    def get_collection(self, *args, **kwargs):
        palace, collection_name, create, read_only = self._normalize_args(args, kwargs)
        self.require_namespace_support(palace)
        palace_path = palace.local_path
        if palace_path is None:
            raise ValueError("sqlite_vec backend requires a local palace")
        handle = self._connect(palace_path, create=create, read_only=read_only)
        collection = SQLiteVecCollection(handle, collection_name, backend=self)
        if create:
            # Collection creation writes the collections table: same lease
            # rule as every other mutation (review item 6).
            with collection._cursor(write=True) as cur:
                # vec0 table names fold case inside SQLite (doc_vec_Foo ==
                # doc_vec_foo) while collections.name is BINARY-unique: two
                # distinct names could otherwise share one physical table and
                # silently DROP each other's index. Reject the collision at
                # creation instead of corrupting either collection.
                clash = cur.execute(
                    "SELECT name FROM collections WHERE LOWER(name) = LOWER(?) AND name IS NOT ?",
                    (collection_name, collection_name),
                ).fetchone()
                if clash is not None:
                    raise ValueError(
                        f"collection name {collection_name!r} collides with existing "
                        f"{clash[0]!r}: vec0 table names are case-insensitive in SQLite"
                    )
                cur.execute(
                    "INSERT OR IGNORE INTO collections(name, created_at) VALUES (?, ?)",
                    (collection_name, _utcnow()),
                )
        else:
            # Same contract as sqlite_exact: a missing collection is refused
            # at open with CollectionNotInitializedError, not handed back as a
            # live-looking handle that only fails on first use.
            with collection._cursor() as cur:
                row = cur.execute(
                    "SELECT 1 FROM collections WHERE name = ?", (collection_name,)
                ).fetchone()
            if row is None:
                raise CollectionNotInitializedError(collection_name)
        return collection

    @staticmethod
    def _normalize_args(args, kwargs):
        """Accept both call shapes used across the tree: keyword ``palace=``
        (RFC 001 contract, same as sqlite_exact._normalize_args) and legacy
        positional ``(palace_path, collection_name, create)``."""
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
            collection_name = kwargs.pop("collection_name", None)
            if collection_name is None:
                raise TypeError("collection_name is required")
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

    def list_collection_names(self, palace_path: str) -> list[str]:
        palace_path = self._palace_identity(palace_path)
        db_path = self._db_path(palace_path)
        if not os.path.exists(db_path):
            return []
        try:
            # listing is an inspection: the writer-path open used to run
            # _init_schema and create WAL sidecars just to read a name list
            handle = self._connect_read_only(db_path, palace_path=palace_path)
        except PalaceNotFoundError:
            return []
        with handle.lock:
            try:
                rows = handle.conn.execute("SELECT name FROM collections ORDER BY name").fetchall()
            except sqlite3.OperationalError:
                # a valid database without the backend schema holds none
                return []
        return [row[0] for row in rows]

    def create_collection(self, palace_path: str, collection_name: str) -> SQLiteVecCollection:
        """Create a new collection and return it."""
        return self.get_collection(
            palace=PalaceRef(id=palace_path, local_path=palace_path),
            collection_name=collection_name,
            create=True,
        )

    def get_or_create_collection(
        self, palace_path: str, collection_name: str
    ) -> SQLiteVecCollection:
        """Get an existing collection or create a new one."""
        return self.get_collection(
            palace=PalaceRef(id=palace_path, local_path=palace_path),
            collection_name=collection_name,
            create=True,
        )

    def delete_collection(self, palace: Union[str, PalaceRef], collection_name: str) -> None:
        """Delete a collection and all its data.

        Accepts ``Union[str, PalaceRef]`` for ``palace``, normalizing to
        ``str(path)`` before use — same pattern as ``__init__``.
        """
        if isinstance(palace, PalaceRef):
            palace_path = palace.local_path
        else:
            palace_path = palace
        if not palace_path:
            raise ValueError("sqlite_vec backend requires a local palace")
        # Lease-key unity (IRIS n4834 finding A): this method takes
        # mine_palace_lock directly below, so it must lease the SAME identity
        # every other writer leases - the canonical palace path.
        palace_path = self._palace_identity(palace_path)
        # The collection name is concatenated into the DROP DDL below; it must
        # pass the SAME identifier charset the collection constructor enforces
        # (multi-statement is refused by sqlite3.execute, but a rejected name
        # must be a clean ValueError, not a crash at prepare time).
        _validate_collection_name(collection_name)
        from ..palace import mine_palace_lock

        handle = self._connect(palace_path, create=False)
        with handle.lock:
            # Dropping tables and deleting rows is a write: palace lease
            # inside the handle lock, same order as every mutation (item 6).
            # The whole transaction runs under BOTH contexts - releasing the
            # lease at cursor-creation time would guard nothing.
            with mine_palace_lock(palace_path):
                cur = handle.conn.cursor()
                try:
                    row = cur.execute(
                        "SELECT id FROM collections WHERE name = ?", (collection_name,)
                    ).fetchone()
                    if row is None:
                        return
                    cid = int(row[0])
                    table_name = f"doc_vec_{collection_name}"

                    # FTS before documents: the rowid-keyed cleanup needs the
                    # documents.seq rows alive. Guarded on availability the
                    # same way _fts_available does - a build without FTS5 has
                    # no docs_fts table to delete from.
                    fts_row = cur.execute(
                        "SELECT value FROM meta WHERE key = 'fts5_available'"
                    ).fetchone()
                    if fts_row is not None and fts_row[0] == "1":
                        cur.execute(
                            "DELETE FROM docs_fts WHERE rowid IN "
                            "(SELECT seq FROM documents WHERE collection_id = ?)",
                            (cid,),
                        )
                    cur.execute("DELETE FROM documents WHERE collection_id = ?", (cid,))
                    # Drop the vec0 table unconditionally (a never-written
                    # collection has none; dropping removes the shadow tables
                    # so a recreate with a new dimension cannot reuse stale
                    # state). It sits AFTER a DML statement on purpose: under
                    # Python's legacy transaction control a DDL executed first
                    # commits immediately, so a mid-delete failure left the
                    # vec table dropped while documents stayed (count()=3,
                    # query() empty). Inside the transaction the rollback
                    # undoes the DROP as well. Quoted: hyphenated names are
                    # legal.
                    cur.execute(f'DROP TABLE IF EXISTS "{table_name}"')
                    cur.execute("DELETE FROM collections WHERE id = ?", (cid,))

                    # Problem B: Clean up collection-scoped metadata
                    cur.execute(
                        "DELETE FROM meta WHERE key = ?",
                        (f"vec0_table_created:{collection_name}",),
                    )
                    cur.execute(
                        "DELETE FROM meta WHERE key = ?",
                        (f"embedder_model:{collection_name}",),
                    )
                    handle.conn.commit()
                except BaseException:
                    # A mid-delete failure must not leave an open write
                    # transaction on the SHARED writer connection: the
                    # already-dropped vec table and deleted document rows would
                    # stay visible to every other collection using this handle
                    # until someone else commits. BaseException so an interrupt
                    # rolls back too.
                    handle.conn.rollback()
                    raise
                finally:
                    cur.close()

    def close_palace(self, palace: Union[str, PalaceRef]) -> None:
        """Evict cached handles for a single palace (base contract).

        Both caches key differently by design: _clients by palace path,
        _ro_clients by database path (same asymmetry the reviewer cited from
        sqlite_exact's close_palace). Without this override a test or tool
        that opens N palaces and calls close_palace leaks every connection -
        the base default is a silent no-op (review item 4). Mark closed
        BEFORE conn.close under each handle lock, the same retire order as
        _connect_read_only, so bound collections see BackendClosedError.
        """
        path = palace.local_path if isinstance(palace, PalaceRef) else palace
        if not path:
            return
        # One key per palace (IRIS n4834 finding A): the caches and lifetimes
        # are keyed by canonical identity, so the eviction must canonicalize
        # the same way - otherwise close_palace pops a spelling nothing
        # inserted (trailing sep, '.'-relative, case).
        path = self._palace_identity(path)
        db_path = self._db_path(path)
        with self._clients_lock:
            self._palace_lifetimes.pop(path, None)
            rw_handle = self._clients.pop(path, None)
            ro_handle = self._ro_clients.pop(db_path, None)
        for cached in (rw_handle, ro_handle):
            if cached is None:
                continue
            with cached.lock:
                cached.closed = True
                try:
                    cached.conn.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._clients_lock:
            self._closed = True
            self._palace_lifetimes.clear()
            for handle in list(self._clients.values()) + list(self._ro_clients.values()):
                handle.closed = True
                try:
                    handle.conn.close()
                except Exception:
                    pass
            self._clients.clear()
            self._ro_clients.clear()

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        if palace is None or not palace.local_path:
            return HealthStatus.unhealthy("No local path for sqlite_vec backend")
        try:
            palace_path = self._palace_identity(palace.local_path)
            db_path = self._db_path(palace_path)
            if os.path.isfile(db_path):
                # liveness must not bootstrap schema or WAL into an untouched
                # palace: read the existing database instead of opening the
                # writer path (the missing-file case still falls through to
                # _connect, whose PalaceNotFoundError makes us unhealthy)
                handle = self._connect_read_only(db_path, palace_path=palace_path)
            else:
                handle = self._connect(palace_path, create=False)
            handle.conn.execute("SELECT 1")
            return HealthStatus.healthy()
        except Exception as exc:
            return HealthStatus.unhealthy(str(exc))

    distance_metric: ClassVar[str] = "cosine"
