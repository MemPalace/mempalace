"""Postgres + pgvector backend for MemPalace.

pgvector is an opt-in external-service backend, the SQL counterpart to the
Qdrant REST backend. Chroma remains the default; this adapter only runs when
the user explicitly selects ``pgvector`` via config, env, or CLI/MCP flag.
Embeddings are still produced locally by MemPalace through the core embedding
wrapper before vectors are written to Postgres.

Why a second external backend: it exercises the storage contract on a
fundamentally different substrate (SQL + JSONB + the pgvector ``<=>`` operator)
than Qdrant's REST/dict model, proving the ``BaseBackend`` / ``BaseCollection``
surface is not accidentally shaped around one vendor.

Isolation model (RFC 001 isolation contract): one table per
``namespace`` + ``palace`` + ``collection``. The namespace contributes to the
table name, so this backend advertises ``supports_namespace_isolation`` and
satisfies the cross-namespace conformance arm.

Shared multi-node databases: the per-palace component of a table name is a
hash of ``PalaceRef.id``, which is the palace's *local filesystem path*. That
is the right default (two palaces on one host never collide), but it makes a
palace shared by several machines shard silently — a laptop at
``/Users/ada/.mempalace/palace`` and a server at ``/srv/mempalace/palace``
pointed at one Postgres hash to different prefixes, so each node writes and
reads its own private tables and no error is ever raised. Setting
``pgvector_shared_namespace`` (see :func:`_shared_namespace_slug`) replaces
that path hash with a name every node can agree on, so a fleet converges on
one set of tables. Unset — the default — nothing changes.

Dependency posture: the live client needs the optional ``psycopg`` dependency
(``pip install mempalace[pgvector]``), imported lazily so the package imports
fine without it. CI runs against an in-memory fake client; the live Postgres
round-trip is gated behind ``MEMPALACE_PGVECTOR_LIVE_URL``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from hashlib import md5, sha256
from typing import Any, Optional
from urllib import parse as urlparse

from ..lexical import TOKENIZER_VERSION, bm25_scores, tokenize
from ..secret_env import read_secret_env
from ..stored_text import (
    FLAG as _ESCAPED_FLAG,
    decode_record,
    decode_value,
    encode_filter,
    prepare_stored_write,
)
from ..timeutil import utc_now_iso as _utcnow
from ._filters import matches_where, matches_where_document, validate_where
from ._numpy import np
from ._remote_common import (
    RemoteMarkerMixin,
    as_vector_array,
    jsonable_metadata,
    normalize_vectors,
)
from ._sidecar import EMBEDDER_SIDECAR_FILENAME, read_embedder_sidecar, write_embedder_sidecar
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
    UnsupportedFilterError,
    _IncludeSpec,
    recency_sort_key,
    validate_write_batch,
)

logger = logging.getLogger(__name__)


class _ConnectionLost(Exception):
    """Internal signal: the server dropped the connection, retry is warranted.

    Never escapes ``_PgVectorClient._execute`` — it is converted to
    ``BackendError`` there, either after a successful retry never happens or
    when a second attempt on a fresh connection is dropped too.
    """

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause = cause


_DEFAULT_DSN = "postgresql://localhost:5432/mempalace"
_MARKER_FILENAME = "pgvector_backend.json"
_MAX_IDENTIFIER = 63  # Postgres identifier byte limit.
# Shared-namespace normalization (see _shared_namespace_slug): separators that
# fold to "_", and the character set the result must then consist of.
_SHARED_NAMESPACE_SEPARATOR_RE = re.compile(r"[\s\-./:_]+")
_SHARED_NAMESPACE_RE = re.compile(r"^[a-z0-9_]*[a-z0-9][a-z0-9_]*$")
# Operators that translate to a JSONB containment predicate and so can be
# pushed down to SQL. Comparisons, $or and $contains stay on the local exact
# path (Python filtering), mirroring the Qdrant backend's local fallback.
_PUSHDOWN_OPERATORS = frozenset({"$eq", "$ne", "$in", "$nin", "$and"})
# Bounds for the local-post-filter branch of ``get_recent``. The pushdown
# branch needs none — SQL does ORDER BY ... LIMIT n and returns exactly n
# rows. The post-filter branch cannot push the predicate, so it walks the
# table newest-first in pages and stops as soon as ``limit`` rows match.
# The page size trades round trips against rows on the wire; the row cap
# bounds the pathological case (a filter that matches nothing in a large
# table) so one call can never walk unboundedly.
_RECENT_SCAN_PAGE_MIN = 500
_RECENT_SCAN_PAGE_MAX = 5000
_RECENT_SCAN_ROW_CAP = 50_000
# BM25 needs the mean token count of the whole collection. Each row carries its
# own count, made by ``tokenize`` in Python, and what the count was made for:
# the Unicode tables of that Python and the checksum of the text. The server
# derives the checksum column from the row itself, so whoever changes the text,
# and however, leaves a count that no longer matches and is not used. The escape
# flag belongs to it, because it decides which text a read returns.
_COUNT_COLUMN = f"token_count_v{TOKENIZER_VERSION}"
_COUNTED_FOR_COLUMN = f"token_count_v{TOKENIZER_VERSION}_for"
_CHECKSUM_COLUMN = "document_checksum"
_CHECKSUM_SQL = f"md5(document) || coalesce((metadata -> '{_ESCAPED_FLAG}')::text, '')"
_COUNTED_FOR = f"'{unicodedata.unidata_version} ' || "
_IS_COUNTED = (
    f"({_COUNT_COLUMN} IS NOT NULL "
    f"AND {_COUNTED_FOR_COLUMN} = {_COUNTED_FOR}{_CHECKSUM_COLUMN}) IS TRUE"
)
# ``pg_trgm`` cannot index a text of some hundred MB (PostgreSQL 18 takes 340 and
# refuses 380), and the write would fail with it. The index leaves out rows from
# 100 MB on, and every search fetches them.
_IS_INDEXED = "octet_length(document) < 100000000"
_COUNT_BATCH = 2000


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj or {}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _merge_recent(rows: list[dict], order_field: str) -> list[dict]:
    """Rows newest first by instant (ties by id), each id once."""
    unique = list({row["id"]: row for row in rows}.values())
    unique.sort(key=lambda row: row["id"])
    unique.sort(key=lambda row: recency_sort_key(row["metadata"], order_field), reverse=True)
    return unique


def _requires_local_filter(where: Optional[dict], where_document: Optional[dict] = None) -> bool:
    """True when ``where``/``where_document`` cannot be fully pushed to SQL.

    Equality, ``$in``, ``$nin``, ``$ne`` and ``$and`` become JSONB containment
    predicates; everything else ($or, $contains, comparisons, any
    where_document) is evaluated on the local exact path so correctness never
    depends on a hand-rolled SQL cast.
    """
    if where_document:
        return True
    if not where:
        return False
    stack = [where]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        for key, value in node.items():
            if key.startswith("$") and key not in _PUSHDOWN_OPERATORS:
                return True
            if isinstance(value, dict):
                # A field mapping to an operator dict: only pushdown operators
                # keep it on the fast path.
                for op in value:
                    if op.startswith("$") and op not in _PUSHDOWN_OPERATORS:
                        return True
                stack.append(value)
            elif isinstance(value, list):
                stack.extend(item for item in value if isinstance(item, dict))
    return False


def _checksum(document: str, metadata: Optional[dict]) -> str:
    """What the server's checksum column holds for a row in stored form."""
    flag = (metadata or {}).get(_ESCAPED_FLAG)
    digest = md5(document.encode(), usedforsecurity=False).hexdigest()
    return digest + ("" if flag is None else str(flag))


def _is_text_filter(where: Optional[dict]) -> bool:
    """True when SQL and :func:`matches_where` accept the same rows for ``where``.

    A full read applies both. The lexical filter has only the SQL, because it
    counts the collection there, so it takes equality with plain text and
    nothing else. For a list or an object containment accepts more than equality
    does; for a number, a boolean or null ``$ne`` differs; and text that is
    stored escaped compares differently in a row an older release wrote.
    """
    if not where:
        return True
    if not isinstance(where, dict):
        return False
    for key, expected in where.items():
        if key == "$and":
            if not isinstance(expected, list) or not all(map(_is_text_filter, expected)):
                return False
            continue
        if key.startswith("$"):
            return False
        for op, operand in (expected if isinstance(expected, dict) else {"$eq": expected}).items():
            if op in ("$in", "$nin") and isinstance(operand, list):
                values = operand
            elif op in ("$eq", "$ne"):
                values = [operand]
            else:
                return False
            if not all(isinstance(v, str) and encode_filter(v) == v for v in values):
                return False
    return True


def _case_forms(server_lower: dict[str, str]) -> dict[str, str]:
    """Map a character of a token to a pattern for what a document may hold there.

    That is the character itself and those ``str.lower()`` turns into it.
    ``server_lower`` is the server's own lowercasing. It adds the letters by
    which the trigram index knows the same characters, because that index
    stores text the server lowered: a Turkish database, for one, files "INDEX"
    under a dotless "i".
    """
    forms: dict[str, set] = {}
    for code in range(0x20000):  # no cased character lies above this
        char = chr(code)
        lowered = char.lower()
        if lowered != char:
            for target in lowered:
                forms.setdefault(target, set()).add(char)
    for char in server_lower:
        if char.lower() == char:
            forms.setdefault(char, set())
    # Which of the two small sigmas a capital one becomes depends on its place in
    # the word, and Python and the server do not agree on where a word ends.
    forms["\u03c3"].add("\u03c2")
    forms["\u03c2"] = {"\u03a3", "\u03c3"}
    patterns = {}
    for target, chars in forms.items():
        chars.add(target)
        chars.update(low for low in map(server_lower.get, tuple(chars)) if low and len(low) == 1)
        # A letter the server would lower once more is one its index cannot look
        # up (macOS does that to a Greek capital), so there any character will do.
        lowered = {server_lower.get(char, char) for char in chars}
        settled = all(server_lower.get(low, low) == low for low in lowered)
        patterns[target] = f"[{''.join(sorted(chars))}]" if settled else "."
    return patterns


def _token_pattern(tokens: list[str], forms: dict[str, str]) -> str:
    """Regular expression that finds every document holding one of ``tokens``.

    ``ILIKE`` folds case by the locale of the database, which is not what
    ``str.lower()`` does: a UTF-8 locale misses a final sigma and the ``C``
    locale folds ASCII only. Here the pattern spells out the ``forms`` of each
    character, so the server compares characters and folds nothing. A token
    has only ``\\w`` characters, so nothing in it needs escaping.
    """
    return "|".join(
        "".join(forms.get(char, char) for char in token) for token in dict.fromkeys(tokens)
    )


def _vector_distance(query: np.ndarray, vector: list[float] | None) -> Optional[float]:
    if vector is None:
        return None
    vec = as_vector_array(vector)
    if vec.size != query.size:
        return None
    denom = float(np.linalg.norm(query)) * float(np.linalg.norm(vec))
    cos = 0.0 if denom <= 0 else float(np.dot(query, vec) / denom)
    return 1.0 - max(-1.0, min(1.0, cos))


def _vector_literal(vector: list[float]) -> str:
    """Render a vector as the pgvector text literal ``[1,2,3]``.

    Using the text form keeps the optional dependency surface to ``psycopg``
    alone — no ``pgvector`` Python adapter is required, only the server-side
    extension.
    """
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"


def _parse_vector(value: Any) -> Optional[list[float]]:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [float(v) for v in value]
    text = str(value).strip()
    if not text:
        return None
    text = text.strip("[]")
    if not text:
        return []
    return [float(part) for part in text.split(",")]


def _slug(value: str, fallback: str = "palace") -> str:
    safe = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")
    safe = safe or fallback
    if len(safe) <= 48:
        return safe
    digest = sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    return f"{safe[:35]}_{digest}"


def _shared_namespace_slug(value: str) -> str:
    """Normalize a shared-namespace setting into a safe Postgres identifier part.

    ``pgvector_shared_namespace`` names a *logical* palace that several machines
    share. Its whole contract is that every node derives the same table name
    from it, so normalization is strict and total:

    * lower-cased — identifiers are quoted by this backend, so ``Fleet`` and
      ``fleet`` would otherwise be two different tables and re-introduce the
      silent sharding this setting exists to prevent;
    * common separators (whitespace, ``-``, ``.``, ``/``, ``:`` and ``_``
      itself) collapse to a *single* ``_``, and leading/trailing ``_`` are
      trimmed, so ``atk-fleet``, ``atk fleet``, ``atk__fleet`` and
      ``atk_fleet`` are one namespace. ``_`` has to fold like every other
      separator: leaving it alone made ``atk--fleet`` equal ``atk-fleet`` while
      ``atk__fleet`` stayed distinct, so a doubled underscore in one node's
      config sharded the fleet silently, which is the exact failure this
      setting exists to prevent;
    * anything left outside ``[a-z0-9_]`` — quotes, semicolons, non-ASCII — is
      **rejected** with ``ValueError``.

    Rejecting rather than scrubbing follows :func:`mempalace.config.sanitize_name`
    and :func:`mempalace.config.normalize_milvus_consistency_level`, which also
    raise ``ValueError`` on an unusable setting. It matters more here than it
    does for :func:`_slug`: scrubbing maps distinct inputs onto one identifier
    (``"日本"`` and ``"한국"`` both reduce to nothing), and two nodes quietly
    landing on the same or different tables is exactly the failure this setting
    is meant to make impossible. A loud error at config time is cheap; silently
    mismatched fleet memory is not.

    Over-length values are clamped here rather than by :func:`_slug`: 35 chars
    (trailing ``_`` trimmed) plus a 12-hex digest of the normalized value, which
    is deterministic across nodes. The clamp is written out instead of delegated
    so the result never contains a doubled ``_``, which keeps this function
    idempotent — :class:`_PgVectorConfig` re-normalizes an already-normalized
    value on every reconstruction, so ``f(f(x)) != f(x)`` would silently move a
    long namespace onto a second table. The final table name is additionally
    clamped to Postgres' 63-byte limit by :func:`_pg_identifier`.
    """
    if not isinstance(value, str):
        raise ValueError("pgvector_shared_namespace must be a string")
    normalized = _SHARED_NAMESPACE_SEPARATOR_RE.sub("_", value.strip().lower()).strip("_")
    if not normalized or not _SHARED_NAMESPACE_RE.match(normalized):
        raise ValueError(
            "pgvector_shared_namespace must contain at least one ASCII letter or "
            "digit and may only use letters, digits, '_', '-', '.', '/', ':' and "
            f"spaces (got {value!r})"
        )
    if len(normalized) <= 48:
        return normalized
    digest = sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return f"{normalized[:35].rstrip('_')}_{digest}"


def _shared_namespace_key(namespace_slug: str, shared_namespace: str) -> str:
    """Unambiguous table-prefix segment for a shared namespace.

    The prefix is ``_``-joined and both the tenant namespace slug and the shared
    namespace slug are variable length, so the readable spelling alone does not
    determine the pair: namespace ``acme`` with shared namespace ``prod_fleet``
    and namespace ``acme_prod`` with shared namespace ``fleet`` both render
    ``mempalace_acme_prod_fleet``. Two unrelated tenants would land on one table
    with no error — the same silent merge this feature exists to prevent, but
    across the isolation boundary the backend advertises with
    ``supports_namespace_isolation``.

    A fixed-width digest of the *pair*, with an explicit boundary between the
    two components, restores the information the join loses. It also keeps a
    shared namespace from ever colliding with the default per-palace slot: that
    slot is 16 hex characters, and ``<slug>_<12 hex>`` cannot spell 16 hex
    characters because ``_`` is not a hex digit.

    ``namespace_slug`` is the *slugged* tenant segment, not the raw setting, so
    the tenant dimension keeps exactly the identity it has today: two raw
    namespaces that already slug alike stay one tenant whether or not a shared
    namespace is set.

    Palaces without a shared namespace keep byte-identical table names, so this
    costs no migration.
    """
    digest = sha256(f"{namespace_slug}\x00{shared_namespace}".encode("utf-8")).hexdigest()[:12]
    return f"{shared_namespace}_{digest}"


def _pg_identifier(name: str) -> str:
    """Clamp an identifier to Postgres' 63-byte limit, hashing the overflow."""
    if len(name.encode("utf-8")) <= _MAX_IDENTIFIER:
        return name
    digest = sha256(name.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    return f"{name[:50]}_{digest}"


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# Session-level advisory-lock namespace for serializing HNSW index builds
# across daemon writers (RFC 001). classid is a fixed mempalace constant
# ("MEMP" in ASCII); objid is a stable per-table key. Both must fit a signed
# int4, which ``pg_advisory_lock(int4, int4)`` requires.
_MAINTENANCE_LOCK_CLASSID = 0x4D454D50  # "MEMP" — a positive, valid int4


def _advisory_objid(table: str) -> int:
    """Stable signed-int4 advisory key derived from the table name."""
    raw = int(sha256(table.encode("utf-8")).hexdigest()[:8], 16)  # 0 .. 2**32-1
    return raw - 2**32 if raw >= 2**31 else raw


def _hnsw_index_name(table: str) -> str:
    """Deterministic, collision-safe index name for ``table``.

    Routes through :func:`_pg_identifier`, which hashes the overflow when the
    name exceeds Postgres' 63-byte limit. A naive ``[:63]`` truncation could
    return the table name verbatim (tables and indexes share the ``pg_class``
    namespace), which would fail with "relation already exists".
    """
    return _pg_identifier(f"{table}_hnsw_idx")


def _lexical_index_name(table: str) -> str:
    """Deterministic, collision-safe name of the trigram index of ``table``."""
    return _pg_identifier(f"{table}_lexical_idx")


def _field_sql(field: str, expression: Any, params: list) -> str:
    """Translate one field predicate to a JSONB containment expression."""
    if isinstance(expression, dict):
        parts = []
        for op, operand in expression.items():
            if op == "$eq":
                params.append(_json_dumps({field: operand}))
                parts.append("metadata @> %s::jsonb")
            elif op == "$ne":
                params.append(_json_dumps({field: operand}))
                parts.append("(NOT (metadata @> %s::jsonb))")
            elif op == "$in":
                ors = []
                for item in operand or []:
                    params.append(_json_dumps({field: item}))
                    ors.append("metadata @> %s::jsonb")
                parts.append("(" + (" OR ".join(ors) if ors else "FALSE") + ")")
            elif op == "$nin":
                ors = []
                for item in operand or []:
                    params.append(_json_dumps({field: item}))
                    ors.append("metadata @> %s::jsonb")
                parts.append("(NOT (" + (" OR ".join(ors) if ors else "FALSE") + "))")
            else:  # pragma: no cover - guarded by _requires_local_filter
                raise UnsupportedFilterError(f"operator {op!r} not pushed down by pgvector")
        return " AND ".join(parts) if parts else "TRUE"
    params.append(_json_dumps({field: expression}))
    return "metadata @> %s::jsonb"


def _where_to_sql(where: Optional[dict], params: list) -> str:
    """Translate the pushdown filter subset to a JSONB SQL predicate.

    Appends bound parameters to ``params`` and returns a boolean SQL string.
    Only operators allowed past :func:`_requires_local_filter` reach here.
    """
    if not where:
        return "TRUE"
    clauses = []
    for key, expected in where.items():
        if key == "$and":
            for clause in expected or []:
                clauses.append(f"({_where_to_sql(clause, params)})")
            continue
        if key.startswith("$"):  # pragma: no cover - guarded upstream
            raise UnsupportedFilterError(f"operator {key!r} not pushed down by pgvector")
        clauses.append(_field_sql(key, encode_filter(expected), params))
    return " AND ".join(clauses) if clauses else "TRUE"


@dataclass(frozen=True)
class _PgVectorConfig:
    """Resolved pgvector target.

    ``namespace`` is the tenant dimension (``PalaceRef.namespace`` /
    ``pgvector_namespace``): it partitions *in addition to* the palace.
    ``shared_namespace`` is the fleet dimension (``pgvector_shared_namespace``):
    it *replaces* the per-palace path hash so several machines converge on one
    set of tables. The two are orthogonal and may be combined.

    ``shared_namespace`` is normalized and validated on construction, so every
    instance holds a value that is already a safe identifier part.
    """

    dsn: str = _DEFAULT_DSN
    namespace: Optional[str] = None
    shared_namespace: Optional[str] = None

    def __post_init__(self) -> None:
        if self.shared_namespace is None:
            return
        # frozen dataclass: normalize in place so every construction path
        # (from_options, _table_name's re-derivation, direct calls) validates.
        object.__setattr__(self, "shared_namespace", _shared_namespace_slug(self.shared_namespace))

    @classmethod
    def from_options(cls, options: Optional[dict] = None) -> "_PgVectorConfig":
        options = options or {}
        try:
            from ..config import MempalaceConfig

            cfg = MempalaceConfig()
        except Exception:  # pragma: no cover - config import should be boring
            cfg = None
        dsn = (
            options.get("dsn")
            or options.get("url")
            or read_secret_env("MEMPALACE_PGVECTOR_DSN")
            or getattr(cfg, "pgvector_dsn", None)
            or _DEFAULT_DSN
        )
        namespace = (
            options.get("namespace")
            or os.environ.get("MEMPALACE_PGVECTOR_NAMESPACE")
            or getattr(cfg, "pgvector_namespace", None)
        )
        shared_namespace = (
            options.get("shared_namespace")
            or os.environ.get("MEMPALACE_PGVECTOR_SHARED_NAMESPACE")
            or getattr(cfg, "pgvector_shared_namespace", None)
        )
        return cls(
            dsn=str(dsn).strip() or _DEFAULT_DSN,
            namespace=str(namespace).strip() or None if namespace else None,
            shared_namespace=str(shared_namespace).strip() or None if shared_namespace else None,
        )


class _PgVectorClient:
    """Thin psycopg wrapper. ``psycopg`` is imported lazily on first connect."""

    def __init__(self, config: _PgVectorConfig):
        self._config = config
        self._conn = None
        self._closed = False
        self._lock = threading.RLock()
        self._forms: Optional[dict[str, str]] = None

    def _connect(self):
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - exercised only without the extra
            raise BackendError(
                "pgvector backend requires the optional 'psycopg' dependency; "
                "install mempalace[pgvector]"
            ) from exc
        # One client is shared across threads (PgVectorBackend caches a
        # single instance per config), so the read-create-store on self._conn
        # must hold the same lock _execute serializes on; unlocked, two
        # first-connect threads each opened a connection and the loser leaked
        # unclosed. The RLock makes the _execute -> _connect nesting safe. A
        # stalled connect blocks peers under the lock the same way any
        # in-flight query on this single shared connection already does.
        with self._lock:
            if self._closed:
                raise BackendError("pgvector client has been closed")
            if self._conn is not None and not getattr(self._conn, "closed", False):
                return self._conn
            try:
                self._conn = psycopg.connect(self._config.dsn)
            except Exception as exc:  # noqa: BLE001 - surface any driver failure uniformly
                raise BackendError(f"pgvector connection failed: {exc}") from exc
            return self._conn

    def _discard_connection(self) -> None:
        """Drop the pooled connection so the next ``_connect`` opens a new one.

        Called only after the server has already dropped its end, so the close
        is best-effort: the handle is being thrown away either way.
        """
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.close()
        except Exception:  # pragma: no cover - closing a dead handle is best effort
            pass

    @staticmethod
    def _is_connection_lost(conn, exc: Exception) -> bool:
        """True when ``exc`` means the server dropped the connection.

        The pooled connection outlives any single query, so a Postgres restart
        (package upgrade, failover, an operator's ``pg_ctl restart``) leaves a
        handle that looks alive until the next statement runs on it. That first
        statement is the one that surfaces the drop; retrying it on a fresh
        connection is what a short-lived client would have done implicitly.

        Two signals, both required to be about the *connection* rather than the
        statement:

        * SQLSTATE ``57P*`` — ``57P01`` admin shutdown, ``57P02`` crash
          shutdown, ``57P03`` cannot connect now. The rest of class ``57`` is
          statement-level: ``57014`` (``statement_timeout`` or
          ``pg_cancel_backend()``) cancels one query and keeps the session, so
          retrying it would run the cancelled statement a second time.
        * A driver error raised on a handle psycopg has already marked closed
          or broken, which is how a mid-query TCP drop arrives (no SQLSTATE,
          because no server response came back to carry one).

        A statement-level failure — bad SQL, constraint violation, type error —
        leaves the connection usable and must propagate unchanged: retrying it
        would run the same failing statement twice and report the second one.
        """
        sqlstate = getattr(exc, "sqlstate", None) or getattr(
            getattr(exc, "diag", None), "sqlstate", None
        )
        if isinstance(sqlstate, str) and sqlstate.startswith("57P"):
            return True
        # ``closed``/``broken`` are psycopg's own view of the handle; consult
        # them only when no SQLSTATE arrived, so a live connection that merely
        # rejected the statement is never treated as lost.
        if sqlstate:
            return False
        return bool(getattr(conn, "closed", False) or getattr(conn, "broken", False))

    def _execute_once(self, sql: str, params=None, *, fetch: bool = False, many: bool = False):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                if many:
                    cur.executemany(sql, params or [])
                    rows = None
                else:
                    cur.execute(sql, params or [])
                    rows = cur.fetchall() if fetch else None
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - normalize to BackendError
            try:
                conn.rollback()
            except Exception:  # pragma: no cover - rollback best effort
                pass
            raise (
                _ConnectionLost(exc)
                if self._is_connection_lost(conn, exc)
                else BackendError(f"pgvector query failed: {exc}")
            ) from exc
        return rows

    def _execute(self, sql: str, params=None, *, fetch: bool = False, many: bool = False):
        with self._lock:
            try:
                return self._execute_once(sql, params, fetch=fetch, many=many)
            except _ConnectionLost:
                # The server dropped the connection out from under a statement
                # that never ran on it. Reconnect and run it once more; a second
                # drop is a real outage rather than a stale pooled handle, so it
                # surfaces as the BackendError callers already expect.
                self._discard_connection()
                try:
                    return self._execute_once(sql, params, fetch=fetch, many=many)
                except _ConnectionLost as second:
                    raise BackendError(
                        f"pgvector query failed after reconnect: {second.cause}"
                    ) from second.cause

    def ping(self) -> None:
        self._execute("SELECT 1", fetch=True)

    def ensure_extension(self) -> None:
        try:
            self._execute("CREATE EXTENSION IF NOT EXISTS vector")
        except BackendError:
            # Extension may already exist or require elevated privilege; the
            # table create will fail loudly later if the vector type is absent.
            logger.debug("pgvector CREATE EXTENSION skipped", exc_info=True)

    def table_exists(self, table: str) -> bool:
        rows = self._execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = %s",
            [table],
            fetch=True,
        )
        return bool(rows)

    def table_dimension(self, table: str) -> Optional[int]:
        # Read the declared dimension via ``format_type`` (which invokes the
        # type's own typmod_out and yields canonical ``vector(384)`` text)
        # rather than the raw ``atttypmod``. On the pgvector versions tested
        # (0.8.x) atttypmod already equals the bare dimension, so the direct
        # read also worked — but format_type is the canonical, version-proof
        # source of truth and avoids depending on the internal typmod encoding
        # staying stable across pgvector releases.
        try:
            rows = self._execute(
                "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                "WHERE a.attrelid = %s::regclass AND a.attname = 'embedding'",
                [_quote_identifier(table)],
                fetch=True,
            )
        except BackendError:
            return None
        if not rows or not rows[0] or not rows[0][0]:
            return None
        match = re.search(r"\((\d+)\)", str(rows[0][0]))
        return int(match.group(1)) if match else None

    def create_table(self, table: str, dimension: int) -> None:
        self.ensure_extension()
        qi = _quote_identifier(table)
        self._execute(
            f"CREATE TABLE IF NOT EXISTS {qi} ("
            "id text PRIMARY KEY, "
            "document text NOT NULL DEFAULT '', "
            "metadata jsonb NOT NULL DEFAULT '{}'::jsonb, "
            f"embedding vector({int(dimension)}), "
            "updated_at timestamptz)"
        )
        try:
            self.add_token_counts(table)
            self.create_lexical_index(table)
        except BackendError:
            logger.debug("pgvector token counts not created", exc_info=True)

    def upsert_rows(self, table: str, rows: list[dict]) -> None:
        if not rows:
            return
        documents, ids, metadatas = prepare_stored_write(
            [row["document"] for row in rows],
            [row["id"] for row in rows],
            [row.get("metadata") for row in rows],
        )
        columns = ["id", "document", "metadata", "embedding", "updated_at"]
        params = [
            (
                doc_id,
                document,
                _json_dumps(meta),
                _vector_literal(row["embedding"]),
                row.get("updated_at") or _utcnow(),
            )
            for doc_id, document, meta, row in zip(ids, documents, metadatas, rows)
        ]

        def write(columns: list[str], params: list[tuple]) -> None:
            casts = {"metadata": "::jsonb", "embedding": "::vector"}
            values = ", ".join(f"%s{casts.get(column, '')}" for column in columns)
            self._execute(
                f"INSERT INTO {_quote_identifier(table)} ({', '.join(columns)}) "
                f"VALUES ({values}) ON CONFLICT (id) DO UPDATE SET "
                + ", ".join(f"{column} = EXCLUDED.{column}" for column in columns[1:]),
                params,
                many=True,
            )

        try:
            if self.has_token_counts(table):
                # The caller's text, not the escaped form the column holds:
                # BM25 scores the text a read gives back.
                counts = [
                    (
                        len(tokenize(row["document"])),
                        f"{unicodedata.unidata_version} {_checksum(document, meta)}",
                    )
                    for document, meta, row in zip(documents, metadatas, rows)
                ]
                write(
                    [*columns, _COUNT_COLUMN, _COUNTED_FOR_COLUMN],
                    [bound + count for bound, count in zip(params, counts)],
                )
                return
        except BackendError:
            # For one, a role with rights on the five older columns only. The
            # counts are never worth a lost write: the row goes in without.
            logger.debug("pgvector write with token counts failed", exc_info=True)
        write(columns, params)

    # ------------------------------------------------------------------
    # Lexical search
    # ------------------------------------------------------------------
    def has_token_counts(self, table: str) -> bool:
        """Whether ``table`` has the token count columns and the checksum.

        A checksum column that the server does not generate, as in a copy made
        with ``CREATE TABLE AS``, is as good as none. Asked each time and never
        cached: another process can add the columns at any moment, and a writer
        that missed it would leave rows uncounted.
        """
        rows = self._execute(
            "SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass(%s) "
            "AND NOT attisdropped AND (attname = ANY(%s) OR attname = %s AND attgenerated = 's')",
            [
                _quote_identifier(table),
                [_COUNT_COLUMN, _COUNTED_FOR_COLUMN],
                _CHECKSUM_COLUMN,
            ],
            fetch=True,
        )
        return bool(rows) and int(rows[0][0]) == 3

    def add_token_counts(self, table: str) -> bool:
        """Add the count columns and the checksum. ``False``: they are there.

        Raises where the server cannot have them. Adding the checksum makes
        Postgres write the whole table anew, under a lock.
        """
        if self.has_token_counts(table):
            return False
        # A server in FIPS mode refuses md5. Ask before every write depends on it.
        self._execute("SELECT md5('')", fetch=True)
        self._execute(
            f"ALTER TABLE {_quote_identifier(table)} "
            f"DROP COLUMN IF EXISTS {_CHECKSUM_COLUMN}, "
            f"ADD COLUMN {_CHECKSUM_COLUMN} text GENERATED ALWAYS AS ({_CHECKSUM_SQL}) STORED, "
            f"ADD COLUMN IF NOT EXISTS {_COUNT_COLUMN} integer, "
            f"ADD COLUMN IF NOT EXISTS {_COUNTED_FOR_COLUMN} text"
        )
        return True

    def case_forms(self) -> dict[str, str]:
        """:func:`_case_forms` for this database, whose locale never changes."""
        if self._forms is None:
            rows = self._execute(
                "SELECT chr(code), lower(chr(code)) FROM generate_series(65, 131071) AS code "
                "WHERE code NOT BETWEEN 55296 AND 57343 AND lower(chr(code)) <> chr(code)",
                fetch=True,
            )
            self._forms = _case_forms(dict(rows))
        return self._forms

    def uncounted_rows(self, table: str) -> int:
        """Rows without a current token count. Needs the count columns."""
        rows = self._execute(
            f"SELECT count(*) FROM {_quote_identifier(table)} WHERE NOT ({_IS_COUNTED})",
            fetch=True,
        )
        return int(rows[0][0])

    def lexical_candidates(
        self, table: str, *, tokens: list[str], where: Optional[dict]
    ) -> tuple[list[dict], int, int]:
        """Rows that can match ``tokens``, with the size of the collection.

        Returns ``(rows, corpus_size, corpus_tokens)``. The server only leaves
        out rows that BM25 would score zero. It does not rank and has no
        ``LIMIT``, so it never decides which rows win. A row without a current
        token count, or too large for the index, is always returned and counted
        here, which keeps the totals exact whoever wrote it. One statement reads
        everything, so the totals and the rows belong to the same moment.
        """
        qi = _quote_identifier(table)
        scope_params: list = []
        scope = _where_to_sql(where, scope_params)
        pattern = _token_pattern(tokens, self.case_forms())
        usable = f"({_IS_COUNTED} AND {_IS_INDEXED})"
        records = self._execute(
            "SELECT NULL, NULL, NULL, count(*), "
            f"sum({_COUNT_COLUMN}) FILTER (WHERE {usable}) FROM {qi} WHERE {scope} "
            f"UNION ALL SELECT id, document, metadata, 1, NULL FROM {qi} "
            f'WHERE ({scope}) AND {usable} AND document COLLATE "C" ~ %s '
            f"UNION ALL SELECT id, document, metadata, 0, NULL FROM {qi} "
            f"WHERE ({scope}) AND NOT {usable}",
            [*scope_params, *scope_params, pattern, *scope_params],
            fetch=True,
        )
        rows = []
        corpus_size = corpus_tokens = 0
        for record in records:
            if record[0] is None:
                corpus_size = int(record[3])
                corpus_tokens += int(record[4] or 0)
                continue
            row = self._row(record, with_embedding=False, with_distance=False)
            if not record[3]:
                corpus_tokens += len(tokenize(row["document"]))
            rows.append(row)
        return rows, corpus_size, corpus_tokens

    def has_lexical_index(self, table: str) -> bool:
        rows = self._execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
            "AND tablename = %s AND indexname = %s",
            [table, _lexical_index_name(table)],
            fetch=True,
        )
        return bool(rows)

    def create_lexical_index(self, table: str) -> bool:
        """Build the trigram index, or return ``False`` where that is refused.

        Without it a search reads the table on the server, which is slower but
        gives the same rows, so a role that may not run ``CREATE EXTENSION``
        keeps working. Not a ``tsvector`` index: that has a size limit per
        document, and a large drawer would then fail to write.
        """
        try:
            self._execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            self._execute(
                f"CREATE INDEX IF NOT EXISTS {_quote_identifier(_lexical_index_name(table))} "
                f'ON {_quote_identifier(table)} USING gin (document COLLATE "C" gin_trgm_ops) '
                f"WHERE {_IS_INDEXED}"
            )
        except BackendError:
            logger.debug("pgvector trigram index not created", exc_info=True)
            return False
        return True

    def prepare_lexical(self, table: str) -> dict:
        """Give an existing table what a new one starts with.

        Looks first and changes only what is missing, so a second run takes no
        table lock. Returns what was done.
        """
        added = self.add_token_counts(table)
        # Before the index, so the updates do not have to maintain it.
        counted = self.count_tokens(table)
        indexed = not self.has_lexical_index(table) and self.create_lexical_index(table)
        return {"columns_added": added, "rows_counted": counted, "index_created": indexed}

    def count_tokens(self, table: str) -> int:
        """Store the token count of every row that has no current one.

        Pages by id, so the walk ends even while another client keeps writing.
        It never waits for a row that a writer holds, so it cannot deadlock with
        that writer. Such a row, and one that changed after it was read, is left
        for the next run. Returns the number of counts stored.
        """
        qi = _quote_identifier(table)
        counted = 0
        last_id = ""
        while True:
            records = self._execute(
                f"SELECT id, document, metadata, {_CHECKSUM_COLUMN} FROM {qi} "
                f"WHERE NOT ({_IS_COUNTED}) AND id > %s "
                "ORDER BY id LIMIT %s",
                [last_id, _COUNT_BATCH],
                fetch=True,
            )
            if not records:
                return counted
            ids = [record[0] for record in records]
            rows = [self._row(r, with_embedding=False, with_distance=False) for r in records]
            stored = self._execute(
                "WITH made AS MATERIALIZED (SELECT id, tokens, checksum "
                "FROM unnest(%s::text[], %s::int[], %s::text[]) AS made(id, tokens, checksum) "
                f"JOIN {qi} AS stored USING (id) WHERE stored.{_CHECKSUM_COLUMN} = checksum "
                "FOR UPDATE OF stored SKIP LOCKED) "
                f"UPDATE {qi} AS stored SET {_COUNT_COLUMN} = made.tokens, "
                f"{_COUNTED_FOR_COLUMN} = {_COUNTED_FOR}made.checksum "
                "FROM made WHERE stored.id = made.id RETURNING 1",
                [
                    ids,
                    [len(tokenize(row["document"])) for row in rows],
                    [record[3] for record in records],
                ],
                fetch=True,
            )
            counted += len(stored)
            last_id = ids[-1]

    def query_rows(
        self,
        table: str,
        *,
        vector: list[float],
        limit: int,
        where: Optional[dict],
        with_embedding: bool,
    ) -> list[dict]:
        qi = _quote_identifier(table)
        params: list = [_vector_literal(vector)]
        where_sql = _where_to_sql(where, params) if where else "TRUE"
        cols = "id, document, metadata"
        if with_embedding:
            cols += ", embedding"
        params.append(int(limit))
        # SQL text order — distance %s::vector, then WHERE params, then LIMIT %s
        # — already matches positional binding order in ``params``.
        sql = (
            f"SELECT {cols}, embedding <=> %s::vector AS distance "
            f"FROM {qi} WHERE {where_sql} ORDER BY distance ASC LIMIT %s"
        )
        rows = self._execute(sql, params, fetch=True)
        return [
            self._row(record, with_embedding=with_embedding, with_distance=True)
            for record in rows or []
        ]

    def scroll_rows(
        self,
        table: str,
        *,
        where: Optional[dict] = None,
        ids: Optional[list] = None,
        with_embedding: bool = False,
        with_document: bool = True,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        order_field: Optional[str] = None,
        order_form: Optional[str] = None,
    ) -> list[dict]:
        qi = _quote_identifier(table)
        params: list = []
        if ids is not None and not ids:
            return []
        where_sql = _where_to_sql(where, params) if where else "TRUE"
        if ids is not None:
            where_sql = f"({where_sql}) AND id = ANY(%s)"
            params.append([str(item) for item in ids])
        # Project NULL into the document slot when the caller only needs
        # metadata (e.g. mempalace_status's wing/room tally). Keeps the
        # positional _row parser unchanged — document remains record[1] —
        # while avoiding O(n × document_size) bytes over the wire on remote
        # pgvector deployments.
        cols = "id, document, metadata" if with_document else "id, NULL::text, metadata"
        if with_embedding:
            cols += ", embedding"
        sql = f"SELECT {cols} FROM {qi} WHERE {where_sql}"
        if order_field is not None and order_form is not None:
            # Text order is instant order only within one timestamp form, so
            # recency reads fetch the UTC-suffixed values ("utc") and the rest
            # ("other") separately and merge them by instant.
            params.extend([order_field, order_field])
            utc = "(right(metadata->>%s, 6) = '+00:00' OR right(metadata->>%s, 1) IN ('Z', 'z'))"
            sql += f" AND {utc}" if order_form == "utc" else f" AND NOT COALESCE({utc}, FALSE)"
        # Push pagination into SQL when a page is requested. ORDER BY the
        # primary key gives OFFSET a stable order (an unordered scan may skip
        # or repeat rows across pages); callers that scroll the whole table
        # pass neither bound, leaving their SQL unchanged.
        if order_field is not None:
            # Newest-first on an ISO-8601 metadata field. Within one form
            # (``order_form``) it sorts chronologically as text, so
            # ``metadata->>field DESC`` needs no
            # timestamp cast (a cast would also fail hard on one malformed
            # value). NULLS LAST keeps records without the field at the end;
            # ``id`` breaks ties so the order is total and stable.
            params.append(order_field)
            sql += " ORDER BY metadata->>%s DESC NULLS LAST, id"
            if limit is not None:
                params.append(int(limit))
                sql += " LIMIT %s"
            if offset:
                params.append(int(offset))
                sql += " OFFSET %s"
        elif limit is not None or offset:
            sql += " ORDER BY id"
            if limit is not None:
                params.append(int(limit))
                sql += " LIMIT %s"
            if offset:
                params.append(int(offset))
                sql += " OFFSET %s"
        rows = self._execute(sql, params, fetch=True)
        return [
            self._row(record, with_embedding=with_embedding, with_distance=False)
            for record in rows or []
        ]

    def delete_rows(
        self,
        table: str,
        *,
        ids: Optional[list[str]] = None,
        where: Optional[dict] = None,
    ) -> None:
        qi = _quote_identifier(table)
        if ids is not None:
            self._execute(f"DELETE FROM {qi} WHERE id = ANY(%s)", [list(ids)])
            return
        params: list = []
        where_sql = _where_to_sql(where, params) if where else "TRUE"
        self._execute(f"DELETE FROM {qi} WHERE {where_sql}", params)

    def count_rows(self, table: str) -> int:
        rows = self._execute(f"SELECT count(*) FROM {_quote_identifier(table)}", fetch=True)
        return int(rows[0][0]) if rows and rows[0] else 0

    def facet_counts(
        self,
        table: str,
        *,
        field: str,
        where: Optional[dict] = None,
        limit: int = 1000,
    ) -> dict[str, int]:
        qi = _quote_identifier(table)
        params: list = [field]
        where_sql = _where_to_sql(where, params) if where else "TRUE"
        sql = (
            f"SELECT metadata->>%s AS k, count(*) AS c "
            f"FROM {qi} WHERE {where_sql} "
            f"GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT %s"
        )
        params.append(int(limit))
        rows = self._execute(sql, params, fetch=True)
        # Exclude NULL bucket: matches Qdrant's facet semantics; mcp_server
        # reconciles missing values into "unknown" via the count diff
        # (count(*) - sum(facet_values)).
        return {str(decode_value(row[0])): int(row[1]) for row in rows if row[0] is not None}

    def drop_table(self, table: str) -> None:
        self._execute(f"DROP TABLE IF EXISTS {_quote_identifier(table)}")

    # ------------------------------------------------------------------
    # Maintenance (RFC 001)
    # ------------------------------------------------------------------
    def has_vector_index(self, table: str) -> bool:
        rows = self._execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
            "AND tablename = %s AND indexdef ILIKE %s",
            [table, "%using hnsw%"],
            fetch=True,
        )
        return bool(rows)

    def try_advisory_lock(self, classid: int, objid: int) -> bool:
        rows = self._execute("SELECT pg_try_advisory_lock(%s, %s)", [classid, objid], fetch=True)
        return bool(rows and rows[0] and rows[0][0])

    def advisory_unlock(self, classid: int, objid: int) -> None:
        self._execute("SELECT pg_advisory_unlock(%s, %s)", [classid, objid], fetch=True)

    def create_hnsw_index(self, table: str) -> None:
        qi = _quote_identifier(table)
        idx = _quote_identifier(_hnsw_index_name(table))
        # Non-concurrent build takes ACCESS EXCLUSIVE for the build duration;
        # the advisory lock in the caller ensures only one session builds, so
        # writes are blocked once rather than by every writer that crossed the
        # threshold (the production wedge this serialization fixes).
        self._execute(
            f"CREATE INDEX IF NOT EXISTS {idx} ON {qi} USING hnsw (embedding vector_cosine_ops)"
        )

    def analyze_table(self, table: str) -> None:
        self._execute(f"ANALYZE {_quote_identifier(table)}")

    def close(self) -> None:
        # Terminal: the only caller is PgVectorBackend.close(), after which
        # the backend refuses to hand the client out again. Without the flag a
        # stale reference would silently reconnect and leak a session nobody
        # can ever close.
        with self._lock:
            self._closed = True
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:  # pragma: no cover - close best effort
                    pass
                self._conn = None

    @staticmethod
    def _row(record, *, with_embedding: bool, with_distance: bool) -> dict:
        record = list(record)
        document, metadata = decode_record(
            record[1] if record[1] is not None else "",
            record[2]
            if isinstance(record[2], dict)
            else (json.loads(record[2]) if record[2] else {}),
        )
        row = {
            "id": str(record[0]),
            "document": document,
            "metadata": metadata,
            "embedding": None,
            "distance": None,
        }
        idx = 3
        if with_embedding:
            row["embedding"] = _parse_vector(record[idx])
            idx += 1
        if with_distance:
            row["distance"] = float(record[idx]) if record[idx] is not None else None
        return row


class PgVectorCollection(BaseCollection):
    def __init__(
        self,
        *,
        backend: "PgVectorBackend",
        client: _PgVectorClient,
        config: _PgVectorConfig,
        palace: PalaceRef,
        collection_name: str,
        table: str,
    ):
        self._backend = backend
        self._client = client
        self._config = config
        self._palace = palace
        self._collection_name = collection_name
        self._table = table
        self._lock = threading.RLock()
        self._closed = False
        self._known_dimension: Optional[int] = None

    def _ensure_open(self) -> None:
        if self._closed or self._backend._closed:
            raise BackendClosedError("PgVectorCollection has been closed")

    def _table_exists(self) -> bool:
        return self._client.table_exists(self._table)

    def _marker_exists(self) -> bool:
        return self._backend._marker_exists(self._palace)

    def get_stored_embedder_identity(self):
        return self._backend._get_embedder_identity(self._palace, self._collection_name)

    def set_embedder_identity(self, identity) -> None:
        # Sidecar-backed (see PgVectorBackend), so this records even on a
        # brand-new palace whose mismatch marker doesn't exist yet.
        self._backend._set_embedder_identity(self._palace, self._collection_name, identity)

    def _ensure_table(self, dimension: int) -> None:
        if dimension <= 0:
            raise ValueError("embedding dimension must be positive")
        with self._lock:
            self._ensure_open()
            if self._known_dimension is not None:
                if self._known_dimension != dimension:
                    raise DimensionMismatchError(
                        f"pgvector collection {self._collection_name!r} expects "
                        f"embedding dimension {self._known_dimension}, got {dimension}"
                    )
                return
            if not self._table_exists():
                self._client.create_table(self._table, dimension)
                self._known_dimension = dimension
                return
            existing_dim = self._client.table_dimension(self._table)
            if existing_dim is not None and existing_dim != dimension:
                raise DimensionMismatchError(
                    f"pgvector collection {self._collection_name!r} expects "
                    f"embedding dimension {existing_dim}, got {dimension}"
                )
            self._known_dimension = existing_dim or dimension

    def _scroll(
        self,
        *,
        where=None,
        ids=None,
        with_embedding=False,
        with_document=True,
        limit=None,
        offset=None,
        order_field=None,
        order_form=None,
    ) -> list[dict]:
        self._ensure_open()
        if not self._table_exists():
            if self._marker_exists():
                raise CollectionNotInitializedError(self._collection_name)
            return []
        return self._client.scroll_rows(
            self._table,
            where=where,
            ids=ids,
            with_embedding=with_embedding,
            with_document=with_document,
            limit=limit,
            offset=offset,
            order_field=order_field,
            order_form=order_form,
        )

    def get_all_metadata(self, where=None) -> list[dict]:
        """Single-pass metadata-only fetch — projects out the document column.

        The base implementation pages through ``get(include=["metadatas"])``,
        which routes here via ``_scroll`` and (pre-this-override) always sent
        the ``document`` text over the wire even when nothing consumed it.
        For pgvector deployments where the client is remote (TLS over WAN),
        that meant ``mempalace_status`` transferred O(n × document_size)
        bytes per call, dominating wall time. With ``with_document=False``
        the SELECT replaces document with NULL, dropping the per-row payload
        to id + metadata for every caller of this method.

        Filtered fetches still need the ``matches_where`` post-filter for
        non-pushdown semantics (array/object values where ``metadata @> ...``
        is broader than the exact match the caller asked for — same
        correctness contract as the filtered ``get`` path). Since that
        post-filter only reads ``metadata``, we keep the single-scroll +
        ``with_document=False`` fast path and just apply the filter locally
        on the metadata dicts before returning. This extends the wire-byte
        win to filtered callers as well.
        """
        validate_where(where)
        pushdown = None if _requires_local_filter(where) else where
        rows = self._scroll(where=pushdown, with_document=False)
        if where is None:
            return [row["metadata"] for row in rows]
        return [row["metadata"] for row in rows if matches_where(row["metadata"], where)]

    def _rows(
        self,
        *,
        ids=None,
        where=None,
        where_document=None,
        with_embedding=False,
    ) -> list[dict]:
        validate_where(where)
        validate_where(where_document)
        # ``id`` is the primary key. Push it as ``id = ANY(%s)`` so add/update
        # do not read the rest of the table. A where that SQL cannot express
        # stays a local filter on that already-narrow result.
        pushdown = None if _requires_local_filter(where, where_document) else where
        rows = self._scroll(where=pushdown, ids=ids, with_embedding=with_embedding)
        return [
            row
            for row in rows
            if matches_where(row["metadata"], where)
            and matches_where_document(row["document"], where_document)
        ]

    def add(self, *, documents, ids, metadatas=None, embeddings=None):
        validate_write_batch(
            ids,
            unique_ids=True,
            documents=documents,
            metadatas=metadatas,
            embeddings=embeddings,
        )
        if embeddings is None:
            raise ValueError("pgvector requires explicit embeddings")
        existing = self.get(ids=list(ids), include=[])
        if existing.ids:
            raise ValueError(f"ids already exist in pgvector collection: {existing.ids}")
        self.upsert(documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings)

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        validate_write_batch(ids, documents=documents, metadatas=metadatas, embeddings=embeddings)
        if embeddings is None:
            raise ValueError("pgvector requires explicit embeddings")
        vectors, dimension = normalize_vectors(embeddings, "pgvector")
        self._ensure_table(dimension)
        metadatas = metadatas or [{} for _ in ids]
        rows = [
            {
                "id": str(doc_id),
                "document": str(doc),
                "metadata": jsonable_metadata(meta),
                "embedding": vector,
                "updated_at": _utcnow(),
            }
            for doc_id, doc, meta, vector in zip(ids, documents, metadatas, vectors)
        ]
        self._client.upsert_rows(self._table, rows)
        self._backend._write_marker(self._palace, self._config)

    def _query_local_exact(
        self, *, query_embeddings, n_results, where, where_document, include
    ) -> QueryResult:
        spec = _IncludeSpec.resolve(include, default_distances=True)
        pushdown = None if _requires_local_filter(where, where_document) else where
        rows = self._scroll(where=pushdown, with_embedding=True)
        rows = [
            row
            for row in rows
            if matches_where(row["metadata"], where)
            and matches_where_document(row["document"], where_document)
        ]
        outer_ids: list[list[str]] = []
        outer_docs: list[list[str]] = []
        outer_metas: list[list[dict]] = []
        outer_dists: list[list[float]] = []
        outer_embeds: list[list[list[float]]] = []
        for query_vector in query_embeddings:
            q = as_vector_array(query_vector)
            scored = []
            for row in rows:
                distance = _vector_distance(q, row["embedding"])
                if distance is not None:
                    scored.append((distance, row))
            scored.sort(key=lambda item: item[0])
            top = scored[:n_results]
            outer_ids.append([row["id"] for _, row in top])
            outer_docs.append([row["document"] for _, row in top] if spec.documents else [])
            outer_metas.append([row["metadata"] for _, row in top] if spec.metadatas else [])
            outer_dists.append([float(dist) for dist, _ in top] if spec.distances else [])
            if spec.embeddings:
                outer_embeds.append([row["embedding"] or [] for _, row in top])
        return QueryResult(
            ids=outer_ids,
            documents=outer_docs,
            metadatas=outer_metas,
            distances=outer_dists,
            embeddings=outer_embeds if spec.embeddings else None,
        )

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
        if query_texts is not None:
            raise ValueError(
                "pgvector requires query_embeddings; use palace.get_collection wrapper"
            )
        if query_embeddings is None:
            raise ValueError("query requires query_embeddings")
        if not query_embeddings:
            raise ValueError("query input must be a non-empty list")
        validate_where(where)
        validate_where(where_document)
        if _requires_local_filter(where, where_document):
            return self._query_local_exact(
                query_embeddings=query_embeddings,
                n_results=n_results,
                where=where,
                where_document=where_document,
                include=include,
            )
        self._ensure_open()
        if not self._table_exists():
            if self._marker_exists():
                raise CollectionNotInitializedError(self._collection_name)
            return QueryResult.empty(
                num_queries=len(query_embeddings),
                embeddings_requested=bool(include and "embeddings" in include),
            )
        spec = _IncludeSpec.resolve(include, default_distances=True)
        outer_ids: list[list[str]] = []
        outer_docs: list[list[str]] = []
        outer_metas: list[list[dict]] = []
        outer_dists: list[list[float]] = []
        outer_embeds: list[list[list[float]]] = []
        for query_vector in query_embeddings:
            q = as_vector_array(query_vector)
            if self._known_dimension is None:
                self._known_dimension = self._client.table_dimension(self._table)
            if self._known_dimension is not None and int(q.size) != self._known_dimension:
                raise DimensionMismatchError(
                    f"pgvector collection {self._collection_name!r} expects "
                    f"embedding dimension {self._known_dimension}, got {int(q.size)}"
                )
            rows = self._client.query_rows(
                self._table,
                vector=q.astype(float).tolist(),
                limit=n_results,
                where=where,
                with_embedding=spec.embeddings,
            )
            outer_ids.append([row["id"] for row in rows])
            outer_docs.append([row["document"] for row in rows] if spec.documents else [])
            outer_metas.append([row["metadata"] for row in rows] if spec.metadatas else [])
            outer_dists.append(
                [float(row["distance"]) if row["distance"] is not None else 1.0 for row in rows]
                if spec.distances
                else []
            )
            if spec.embeddings:
                outer_embeds.append([row["embedding"] or [] for row in rows])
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
        # Fast path for the common unfiltered page fetch (e.g.
        # prefetch_mined_set's sweep): push LIMIT/OFFSET into the scan instead
        # of fetching the whole table and slicing in Python, which is the
        # O(rows x pages) cost this avoids. Only the no-filter case is pushed:
        # the "metadata @> ..." pushdown is broader than the exact
        # _matches_where re-filter for array/object values, so any filtered get
        # keeps the full-scan path where that re-filter still runs. ids, where,
        # where_document and negative bounds all fall through to the unchanged
        # path below. (The document column is still selected for metadata-only
        # pages; projecting it out needs the positional _row parser to change,
        # so it stays a separate follow-up.)
        push_page = (
            ids is None
            and not where
            and not where_document
            and (limit is None or limit >= 0)
            and (offset is None or offset >= 0)
            and (limit is not None or offset)
        )
        if push_page:
            rows = self._scroll(
                where=None, with_embedding=spec.embeddings, limit=limit, offset=offset
            )
        else:
            rows = self._rows(
                ids=ids, where=where, where_document=where_document, with_embedding=spec.embeddings
            )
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
            embeddings=[row["embedding"] or [] for row in rows] if spec.embeddings else None,
        )

    def _scroll_recent_local(self, *, where, limit, order_field, with_embedding, with_document):
        """Newest-first paged scan with the filter applied in Python.

        Used when ``where`` is not exactly expressible as ``metadata @> ...``
        ($or, comparisons, ...). The predicate cannot ride along, but the
        *ordering* still can, so instead of dragging the whole table across
        the wire to keep ``limit`` rows we walk it newest-first one SQL page
        at a time and stop at the first page that completes the answer. On
        the common shape (a filter most rows match) that is a single page.

        Page stability: ``ORDER BY metadata->>field DESC NULLS LAST, id`` is a
        total order because ``id`` is the primary key, so OFFSET paging is
        well defined — the same guarantee the existing ``ORDER BY id`` paging
        in :meth:`_PgVectorClient.scroll_rows` relies on. Concurrent writes
        can still shift rows across a page boundary: an insert of a newer row
        pushes one row down and would hand it back twice, which the ``seen``
        set drops, and a delete pulls one row up and can skip it. That skip
        window is inherent to OFFSET paging and is unchanged from the
        pre-existing paged ``get``; a keyset cursor would close it and is a
        separate change.

        Bounded, not exhaustive: the walk stops after ``_RECENT_SCAN_ROW_CAP``
        rows, so a filter that matches almost nothing in a huge table returns
        fewer than ``limit`` rows rather than reading the table. Because the
        walk is newest-first, what it does return is still the newest matching
        rows within the newest ``_RECENT_SCAN_ROW_CAP`` records — a much
        tighter approximation than the base class's storage-order window, but
        an approximation, unlike the pushdown branch which is exact at any
        table size.
        """
        # ``limit`` is ``int`` in the contract; the ``None`` the caller's
        # guard tolerates means "no bound", which on this branch is the cap.
        target = _RECENT_SCAN_ROW_CAP if limit is None else int(limit)
        page_size = max(_RECENT_SCAN_PAGE_MIN, min(target, _RECENT_SCAN_PAGE_MAX))

        def walk(order_form):
            matched: list[dict] = []
            seen: set[str] = set()
            offset = 0
            scanned = 0
            while len(matched) < target and scanned < _RECENT_SCAN_ROW_CAP:
                want = min(page_size, _RECENT_SCAN_ROW_CAP - scanned)
                page = self._scroll(
                    where=None,
                    with_embedding=with_embedding,
                    with_document=with_document,
                    limit=want,
                    offset=offset or None,
                    order_field=order_field,
                    order_form=order_form,
                )
                if not page:
                    break
                scanned += len(page)
                offset += len(page)
                for row in page:
                    if row["id"] in seen:
                        continue
                    seen.add(row["id"])
                    if matches_where(row["metadata"], where):
                        matched.append(row)
                        if len(matched) >= target:
                            break
                if len(page) < want:
                    break  # short page — end of table
            return matched

        # Each timestamp form is walked in its own text order, then merged.
        return _merge_recent(walk("utc") + walk("other"), order_field)[:target]

    def get_recent(self, *, limit, where=None, order_field="filed_at", include=None):
        """Newest-first fetch with the ordering pushed into SQL.

        The base implementation scans a window in storage order and sorts it
        locally, so on a collection larger than ``limit`` the genuinely newest
        records can be missing from the window entirely. Postgres can
        do the whole thing: ``ORDER BY metadata->>'filed_at' DESC ... LIMIT n``
        picks the true top ``limit`` under that ordering at any table size,
        which is why this backend advertises ``supports_recency_order``.

        Filters that ``metadata @> ...`` cannot express exactly ($or,
        comparisons, ...) keep the local post-filter contract that ``get``
        uses, but they do *not* fetch the table to do it: the ordering is
        still pushed into SQL and :meth:`_scroll_recent_local` walks the
        result newest-first a page at a time, stopping as soon as ``limit``
        rows match.

        **This is the one case where ``supports_recency_order`` is weaker than
        it sounds.** That walk is capped, so a non-pushdown filter matching
        very little in a very large table returns fewer than ``limit`` records
        rather than reading the table. The token covers the filters this
        backend can push down, which is every filter Layer 1 uses (``None`` or
        ``{"wing": ...}``) and everything built from ``$eq``/``$ne``/``$in``/
        ``$nin``/``$and``. See :meth:`_scroll_recent_local` for the bound and
        for what the capped answer still guarantees.

        ``limit=None`` is outside the contract (the signature is ``int``). The
        pushdown branch treats it as unbounded; the local branch cannot, and
        treats it as the scan cap.

        SQL orders the JSON *text* of ``order_field``, which is instant order
        only within one timestamp form, so the newest ``limit`` of the
        UTC-suffixed values and of the rest are fetched separately and merged
        by :func:`recency_sort_key` (the instant). Within a form the SQL text
        order can still differ from Python's where nothing that writes
        ``filed_at`` reaches: a non-string JSON value sorts by its text form,
        an empty string sorts above SQL NULL, and the database collation can
        weigh punctuation differently from Python codepoints. The test double
        emulates the ordering in Python and so cannot catch the last one.
        """
        if limit is not None and limit <= 0:
            return GetResult.empty()
        validate_where(where)
        spec = _IncludeSpec.resolve(include, default_distances=False)
        if _requires_local_filter(where):
            rows = self._scroll_recent_local(
                where=where,
                limit=limit,
                order_field=order_field,
                with_embedding=spec.embeddings,
                # The post-filter reads only ``metadata``, and this branch can
                # scan far more rows than it returns, so project the document
                # text out unless the caller actually asked for it (the filtered ``get`` path's
                # wire-byte win). The pushdown branch below is left alone: it
                # fetches ``limit`` rows, so the projection is worth little
                # there and not worth changing that path's SQL for. (It would
                # still pay off for ``limit=None``, which is outside the
                # contract; fold it in when that path grows a real caller.)
                with_document=spec.documents,
            )
        else:
            rows = _merge_recent(
                [
                    row
                    for order_form in ("utc", "other")
                    for row in self._scroll(
                        where=where,
                        with_embedding=spec.embeddings,
                        limit=limit,
                        order_field=order_field,
                        order_form=order_form,
                    )
                ],
                order_field,
            )[:limit]
        return GetResult(
            ids=[row["id"] for row in rows],
            documents=[row["document"] for row in rows] if spec.documents else [],
            metadatas=[row["metadata"] for row in rows] if spec.metadatas else [],
            embeddings=[row["embedding"] or [] for row in rows] if spec.embeddings else None,
        )

    def delete(self, *, ids=None, where=None):
        validate_where(where)
        if not self._table_exists():
            if self._marker_exists():
                raise CollectionNotInitializedError(self._collection_name)
            return
        if ids is not None and where is None:
            self._client.delete_rows(self._table, ids=list(ids))
            return
        if ids is None and where is not None and not _requires_local_filter(where):
            self._client.delete_rows(self._table, where=where)
            return
        rows = self._rows(ids=ids, where=where)
        if rows:
            self._client.delete_rows(self._table, ids=[row["id"] for row in rows])

    def count(self) -> int:
        self._ensure_open()
        if not self._table_exists():
            if self._marker_exists():
                raise CollectionNotInitializedError(self._collection_name)
            return 0
        return self._client.count_rows(self._table)

    def facet_counts(
        self,
        field: str,
        where: Optional[dict] = None,
        limit: int = 1000,
    ) -> dict[str, int]:
        self._ensure_open()
        # Validate the filter before the existence short-circuit so an
        # unsupported local-only filter raises even on an unmaterialized
        # collection — matches the order used by get()/lexical_search() and
        # qdrant.facet_counts.
        validate_where(where)
        if _requires_local_filter(where):
            raise UnsupportedCapabilityError("facet_counts does not support local-only filters")
        if not self._table_exists():
            if self._marker_exists():
                raise CollectionNotInitializedError(self._collection_name)
            return {}
        return self._client.facet_counts(self._table, field=field, where=where, limit=limit)

    def lexical_search(self, *, query: str, n_results: int = 10, where: Optional[dict] = None):
        """BM25 over the collection, without fetching rows that cannot match.

        Postgres only filters. Scores, order and the ``n_results`` cut are
        made here. The scores equal those of a full read, which stays the
        fallback for a table without token counts, a filter SQL cannot express
        exactly and a failed statement. Equal scores are ordered by id.
        """
        validate_where(where)
        rows, corpus = self._lexical_rows(query, where)
        scores = bm25_scores(query, [row["document"] for row in rows], **corpus)
        hits = [
            LexicalHit(
                id=row["id"],
                document=row["document"],
                metadata=row["metadata"],
                score=score,
            )
            for row, score in zip(rows, scores)
            if score > 0
        ]
        hits.sort(key=lambda hit: (-hit.score, hit.id))
        return LexicalResult(hits=hits[:n_results])

    def _lexical_rows(self, query: str, where: Optional[dict]) -> tuple[list[dict], dict]:
        """Rows to score, and the collection statistics when they are a subset."""
        self._ensure_open()
        tokens = tokenize(query)
        if not tokens:
            return self._rows(ids=[]), {}  # nothing can match; still checks the table
        if _is_text_filter(where):
            try:
                if self._client.has_token_counts(self._table):
                    rows, size, total = self._client.lexical_candidates(
                        self._table, tokens=tokens, where=where
                    )
                    return rows, {
                        "corpus_size": size,
                        "corpus_avgdl": total / size if size else None,
                    }
            except Exception:  # noqa: BLE001 - the full read answers instead
                logger.debug("pgvector lexical filter failed; reading all rows", exc_info=True)
        return self._rows(where=where), {}

    def close(self) -> None:
        self._closed = True

    def health(self) -> HealthStatus:
        if self._closed or self._backend._closed:
            return HealthStatus.unhealthy("collection closed")
        try:
            if not self._table_exists():
                return HealthStatus.unhealthy("pgvector table not found")
        except Exception as exc:  # noqa: BLE001 - backend health should summarize
            return HealthStatus.unhealthy(str(exc))
        return HealthStatus.healthy()

    def maintenance_state(self) -> dict:
        empty = {
            "row_count": 0,
            "vector_index": None,
            "index_build_complete": False,
            "lexical_pushdown": False,
            "lexical_uncounted_rows": None,
        }
        self._ensure_open()
        try:
            if not self._table_exists():
                return empty
            rows = self._client.count_rows(self._table)
            has_index = self._client.has_vector_index(self._table)
        except Exception:  # noqa: BLE001 - state report must not raise
            logger.debug("pgvector maintenance state probe failed", exc_info=True)
            return empty
        # Every lexical search fetches the uncounted rows, so their number says
        # how much of the filter's saving is lost. None: no count columns yet,
        # and every search reads the whole table.
        uncounted = None
        try:
            if self._client.has_token_counts(self._table):
                uncounted = self._client.uncounted_rows(self._table)
        except Exception:  # noqa: BLE001 - keep the values read above
            logger.debug("pgvector lexical state probe failed", exc_info=True)
        return {
            "row_count": rows,
            "vector_index": "hnsw" if has_index else None,
            "index_build_complete": has_index,
            "lexical_pushdown": uncounted is not None,
            "lexical_uncounted_rows": uncounted,
        }

    def run_maintenance(self, kind: str):
        from .base import MaintenanceResult, UnsupportedMaintenanceKindError

        if kind not in PgVectorBackend.maintenance_kinds:
            raise UnsupportedMaintenanceKindError(
                f"pgvector does not support maintenance kind {kind!r}"
            )
        self._ensure_open()
        # Nothing to maintain on a not-yet-materialized table (collection opened
        # create=True but never written) — return noop rather than letting a
        # raw "relation does not exist" error escape.
        if not self._table_exists():
            return MaintenanceResult(kind=kind, status="noop", stats={"reason": "no table"})
        if kind == "analyze":
            self._client.analyze_table(self._table)
            return MaintenanceResult(kind="analyze", status="ran")
        if kind == "lexical":
            # A lock of its own: a running HNSW build must not answer for it.
            classid, objid = _MAINTENANCE_LOCK_CLASSID, _advisory_objid(f"{self._table}:lexical")
            if not self._client.try_advisory_lock(classid, objid):
                return MaintenanceResult(kind="lexical", status="already_running")
            try:
                stats = self._client.prepare_lexical(self._table)
            finally:
                self._client.advisory_unlock(classid, objid)
            status = "ran" if any(stats.values()) else "noop"
            return MaintenanceResult(kind="lexical", status=status, stats=stats)

        # reindex → build the optional HNSW index. Opt-in: it makes search
        # approximate, trading the exact-scan 100%-recall default for scale.
        # Serialized with a session advisory lock so concurrent daemon writers
        # learn "already_running" instead of each stacking an ACCESS EXCLUSIVE
        # index build.
        if self._client.has_vector_index(self._table):
            return MaintenanceResult(kind="reindex", status="noop", stats={"vector_index": "hnsw"})
        classid, objid = _MAINTENANCE_LOCK_CLASSID, _advisory_objid(self._table)
        if not self._client.try_advisory_lock(classid, objid):
            return MaintenanceResult(kind="reindex", status="already_running")
        try:
            if self._client.has_vector_index(self._table):  # re-check under lock
                return MaintenanceResult(
                    kind="reindex", status="noop", stats={"vector_index": "hnsw"}
                )
            self._client.create_hnsw_index(self._table)
            return MaintenanceResult(kind="reindex", status="ran", stats={"vector_index": "hnsw"})
        finally:
            self._client.advisory_unlock(classid, objid)


class PgVectorBackend(RemoteMarkerMixin, BaseBackend):
    name = "pgvector"
    marker_filename = _MARKER_FILENAME
    marker_hint = "keep MEMPALACE_PGVECTOR_DSN and namespace consistent"
    capabilities = frozenset(
        {
            "requires_explicit_embeddings",
            "supports_embeddings_in",
            "supports_embeddings_passthrough",
            "supports_embeddings_out",
            "supports_metadata_filters",
            "supports_lexical_search",
            "supports_metadata_facets",
            "supports_recency_order",
            "supports_namespace_isolation",
            "supports_server_side_indexes",
            "server_mode",
        }
    )
    # "compact" is omitted: Postgres autovacuum reclaims space automatically,
    # so a manual VACUUM kind would be redundant. "reindex" builds the optional
    # HNSW index — an opt-in scale lever, NOT on by default, because it makes
    # vector search approximate (the exact ``<=>`` scan is the 100%-recall path).
    # "lexical" prepares a table made by an older version for the lexical filter:
    # token counts and the trigram index. New tables have both from the start.
    maintenance_kinds = frozenset({"analyze", "lexical", "reindex"})

    def __init__(self):
        self._clients: dict[_PgVectorConfig, _PgVectorClient] = {}
        self._collections_by_palace: dict[str, list[PgVectorCollection]] = {}
        self._lock = threading.RLock()
        self._closed = False

    # ------------------------------------------------------------------
    # Marker / mismatch protection (mirrors the Qdrant local marker).
    # ------------------------------------------------------------------
    @staticmethod
    def _palace_hash(palace: PalaceRef) -> str:
        return sha256(palace.id.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]

    def _table_prefix(self, *, palace: PalaceRef, config: _PgVectorConfig) -> str:
        """Table-name prefix for one palace: ``mempalace[_<namespace>]_<key>``.

        ``<key>`` is normally :meth:`_palace_hash` — a hash of the palace's local
        path — which keeps two palaces on one host apart. When
        ``shared_namespace`` is configured it takes that slot instead, and the
        prefix stops depending on the local path entirely: every node that sets
        the same ``pgvector_shared_namespace`` against the same DSN resolves the
        same tables, which is what makes a fleet share one memory store rather
        than silently shard into a private table set per machine.

        That substitution is deliberate and opt-in: within one shared namespace,
        distinct local palace paths are declared to *be* the same logical palace,
        so the per-palace partition no longer applies to them. Palaces that must
        stay apart need distinct namespaces (or no shared namespace at all).
        ``namespace`` — the tenant dimension — still partitions either way, and
        :func:`_shared_namespace_key` carries a digest of the pair so the
        variable-length join cannot smear the two dimensions into each other.
        """
        parts = ["mempalace"]
        namespace_slug = _slug(config.namespace, "namespace") if config.namespace else ""
        if namespace_slug:
            parts.append(namespace_slug)
        if config.shared_namespace:
            parts.append(_shared_namespace_key(namespace_slug, config.shared_namespace))
        else:
            parts.append(self._palace_hash(palace))
        return "_".join(parts)

    def _table_name(
        self, *, palace: PalaceRef, collection_name: str, config: _PgVectorConfig
    ) -> str:
        config = _PgVectorConfig(
            dsn=config.dsn,
            namespace=palace.namespace or config.namespace,
            shared_namespace=config.shared_namespace,
        )
        prefix = self._table_prefix(palace=palace, config=config)
        return _pg_identifier(f"{prefix}_{_slug(collection_name, 'collection')}")

    def _sanitized_dsn(self, dsn: str) -> dict:
        try:
            parsed = urlparse.urlparse(dsn)
        except Exception:  # pragma: no cover - defensive
            return {"raw": ""}
        return {
            "host": parsed.hostname or "",
            "port": parsed.port or 5432,
            "dbname": (parsed.path or "").lstrip("/"),
        }

    def _marker_target(self, palace: PalaceRef, config: _PgVectorConfig) -> dict:
        target = self._sanitized_dsn(config.dsn)
        target.update(
            {
                "namespace": config.namespace,
                # Recorded even when a shared namespace displaces it from the
                # table name, so a marker still identifies the node that wrote
                # it. Absent from pre-existing markers, "shared_namespace"
                # compares equal to the unset default, so old markers keep
                # validating; setting one changes "table_prefix" too and is
                # correctly reported as a target change.
                "shared_namespace": config.shared_namespace,
                "palace_hash": self._palace_hash(palace),
                "table_prefix": self._table_prefix(palace=palace, config=config),
            }
        )
        return target

    # Embedder identity lives in a sidecar, NOT the backend marker: the marker's
    # presence signals "palace initialized" (reads raise CollectionNotInitialized
    # when the marker exists but the remote table doesn't), so recording identity
    # at first empty open must not create it. The sidecar is unguarded — like the
    # chroma sidecar — so a brand-new palace can record identity immediately.
    @staticmethod
    def _embedder_sidecar_path(palace: PalaceRef) -> Optional[str]:
        if not palace.local_path:
            return None
        return os.path.join(palace.local_path, EMBEDDER_SIDECAR_FILENAME)

    def _get_embedder_identity(self, palace: PalaceRef, collection_name: str):
        return read_embedder_sidecar(self._embedder_sidecar_path(palace), collection_name)

    def _set_embedder_identity(self, palace: PalaceRef, collection_name: str, identity) -> None:
        write_embedder_sidecar(self._embedder_sidecar_path(palace), collection_name, identity)

    # ------------------------------------------------------------------
    def _client(self, config: _PgVectorConfig) -> _PgVectorClient:
        with self._lock:
            # Checked under the lock so a client cannot be created and stored
            # concurrently with close() clearing the registry (mirrors
            # SQLiteExactBackend._connect).
            if self._closed:
                raise BackendClosedError("PgVectorBackend has been closed")
            client = self._clients.get(config)
            if client is None:
                client = _PgVectorClient(config)
                self._clients[config] = client
            return client

    def get_collection(self, *args, **kwargs) -> PgVectorCollection:
        palace, collection_name, create, options = self._normalize_args(args, kwargs)
        config = _PgVectorConfig.from_options(options)
        if palace.namespace and palace.namespace != config.namespace:
            config = _PgVectorConfig(
                dsn=config.dsn,
                namespace=palace.namespace,
                shared_namespace=config.shared_namespace,
            )
        client = self._client(config)
        if palace.local_path:
            marker_path = self._marker_path(palace.local_path)
            if os.path.isfile(marker_path):
                self._validate_marker_target(palace, config)
            elif not create:
                raise PalaceNotFoundError(marker_path)
        else:
            # The local marker is this backend's only mismatch-protection
            # anchor. With no local_path (pure-remote / hosted mode) we can
            # neither write nor validate it, so opening would silently drop
            # protection against DSN/namespace drift. Refuse loudly. A remote
            # marker store for pure-remote palaces is tracked as a follow-up.
            raise BackendError(
                "pgvector backend requires a local palace path to anchor mismatch "
                "protection; pure-remote palaces (local_path=None) are not "
                "supported yet"
            )
        table = self._table_name(palace=palace, collection_name=collection_name, config=config)
        if not create and not client.table_exists(table):
            raise CollectionNotInitializedError(collection_name)
        collection = PgVectorCollection(
            backend=self,
            client=client,
            config=config,
            palace=palace,
            collection_name=collection_name,
            table=table,
        )
        with self._lock:
            self._collections_by_palace.setdefault(palace.id, []).append(collection)
        return collection

    @staticmethod
    def _normalize_args(args, kwargs):
        if "palace" in kwargs:
            palace = kwargs.pop("palace")
            if not isinstance(palace, PalaceRef):
                raise TypeError("palace= must be a PalaceRef instance")
            collection_name = kwargs.pop("collection_name")
            create = bool(kwargs.pop("create", False))
            options = kwargs.pop("options", None)
            if args or kwargs:
                raise TypeError("unexpected arguments to get_collection")
            return palace, collection_name, create, options
        if args:
            palace_path = args[0]
            rest = list(args[1:])
            collection_name = kwargs.pop("collection_name", None) or (rest.pop(0) if rest else None)
            if collection_name is None:
                raise TypeError("collection_name is required")
            create = kwargs.pop("create", False)
            if rest:
                create = rest.pop(0)
            options = kwargs.pop("options", None)
            if rest or kwargs:
                raise TypeError("unexpected arguments to get_collection")
            return (
                PalaceRef(id=palace_path, local_path=palace_path),
                collection_name,
                bool(create),
                options,
            )
        if "palace_path" in kwargs:
            palace_path = kwargs.pop("palace_path")
            collection_name = kwargs.pop("collection_name")
            create = bool(kwargs.pop("create", False))
            options = kwargs.pop("options", None)
            if kwargs:
                raise TypeError("unexpected arguments to get_collection")
            return (
                PalaceRef(id=palace_path, local_path=palace_path),
                collection_name,
                create,
                options,
            )
        raise TypeError("get_collection requires palace= or a positional palace_path")

    def close_palace(self, palace: PalaceRef | str) -> None:
        palace_id = palace.id if isinstance(palace, PalaceRef) else palace
        with self._lock:
            collections = self._collections_by_palace.pop(palace_id, [])
        for collection in collections:
            collection.close()

    def close(self) -> None:
        with self._lock:
            collections = [
                collection
                for palace_collections in self._collections_by_palace.values()
                for collection in palace_collections
            ]
            clients = list(self._clients.values())
            self._collections_by_palace.clear()
            self._clients.clear()
            self._closed = True
        for collection in collections:
            collection.close()
        for client in clients:
            client.close()

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        if self._closed:
            return HealthStatus.unhealthy("backend closed")
        try:
            self._client(_PgVectorConfig.from_options()).ping()
        except Exception as exc:  # noqa: BLE001 - user-facing health status
            return HealthStatus.unhealthy(str(exc))
        if (
            palace
            and palace.local_path
            and not os.path.isfile(self._marker_path(palace.local_path))
        ):
            return HealthStatus.unhealthy("pgvector marker not found")
        return HealthStatus.healthy()

    @classmethod
    def detect(cls, path: str) -> bool:
        return os.path.isfile(os.path.join(path, _MARKER_FILENAME))

    def create_collection(self, palace_path: str, collection_name: str) -> PgVectorCollection:
        return self.get_collection(palace_path, collection_name, create=True)

    def get_or_create_collection(self, palace_path: str, collection_name: str):
        return self.get_collection(palace_path, collection_name, create=True)

    def delete_collection(self, palace_path: str, collection_name: str) -> None:
        palace = PalaceRef(id=palace_path, local_path=palace_path)
        config = _PgVectorConfig.from_options()
        table = self._table_name(palace=palace, collection_name=collection_name, config=config)
        self._client(config).drop_table(table)
