"""Per-source mining state: one record per source stream (the RFC 007 ``source_head``).

This is a regular module, not one of the fragments ``mempalace.palace``
execs into its namespace, and it depends only on the standard library.

A *source stream* is one miner's view of one source file: the path, the
producer that files it (``project``, ``convo``, ``format``, ...), the
extraction mode and the destination wing. Its record says how many drawers
the last complete filing produced (``chunk_total``), which snapshot of the
file it read (``source_fingerprint`` / ``source_mtime``), which normalizer and
chunker revisions produced it, and whether that filing finished
(``pending`` / ``complete``). A convo transcript's record can also hold a
verified append cursor (``cursor``, see :mod:`mempalace.convo_cursor`), so the
next mine reads only from its resume point.

Before this record, that bookkeeping lived on every drawer row, so a re-mine
that changed one drawer still rewrote all of them to restamp it. With the
record, a re-mine writes only drawers that changed, then flips the one record.

Crash safety (no source may read as mined while drawers are missing): a writer marks the record
``pending`` before its first drawer write and ``complete`` in one transaction
only after its drawers are durable and the stale ones are pruned. A crash in
between leaves it pending, which reads as "not mined", so the next mine redoes
the file. The cursor is set only by the complete mark, in the same
transaction; the pending mark keeps the old one, which a pending record never
lets a mine use.

A record never proves a source mined on its own. The readers in
``mempalace.palace`` also count the stream's drawers and require at least
``chunk_total`` of them, so drawers deleted behind the record's back (delete
by source, a wing move, a recreated palace) still read as "not mined".

The record is also bound to the drawer text it proves. Every content drawer
the record path writes carries :data:`TEXT_HASH_KEY`, the SHA-256 of its
text, and a complete record stores ``drawer_digest``, a digest over the
stream's drawers of each hash bound to the drawer's place in the source
(:class:`DrawerDigest`). The readers fold the same digest from the metadata
they already scan and require it to match. The records and the drawers live
in different files, so restoring ``chroma.sqlite3`` from a backup can roll
the drawers back underneath a record; the digest then no longer matches and
the source is filed again instead of being vouched for with the old text,
or with the right text at its old chunk index or line range. A complete record without a
digest (a backfill, or one from before the digest) never decides alone: the
per-row stamps do, as they did before records existed.

Records live in ``source_state.sqlite3`` in the palace directory, beside the
drawers and in the same privacy domain. Each call opens and closes its own
connection: concurrent hook mines file different sources into the same
database, and a lingering handle keeps files locked on Windows.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from ..timeutil import utc_now_iso

logger = logging.getLogger(__name__)

SOURCE_STATE_FILENAME = "source_state.sqlite3"

PENDING = "pending"
COMPLETE = "complete"

_DDL = """
CREATE TABLE IF NOT EXISTS source_head (
    source_file TEXT NOT NULL,
    owner TEXT NOT NULL,
    extract_mode TEXT NOT NULL,
    wing TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'complete')),
    chunk_total INTEGER,
    source_fingerprint TEXT,
    source_mtime REAL,
    normalize_version INTEGER,
    chunker_version INTEGER,
    updated_at TEXT NOT NULL,
    cursor TEXT,
    drawer_digest TEXT,
    PRIMARY KEY (source_file, owner, extract_mode, wing)
);
"""

# Added after the first records were written; _connect adds it to an older table.
_DIGEST_COLUMN = "drawer_digest"

_COLUMNS = (
    "source_file",
    "owner",
    "extract_mode",
    "wing",
    "state",
    "chunk_total",
    "source_fingerprint",
    "source_mtime",
    "normalize_version",
    "chunker_version",
    "updated_at",
    "cursor",
    "drawer_digest",
)
# Columns a database written before the cursor existed still lacks.
_ADDED_COLUMNS = (("cursor", "TEXT"), (_DIGEST_COLUMN, "TEXT"))

# Drawer metadata key: the hex SHA-256 of the drawer's text as the miner filed
# it. Unlike an earlier unread hash key, this one has a reader: the mined-set
# checks fold it into a DrawerDigest and compare that with the source
# record's ``drawer_digest``. Written only with the text it hashes (or, once,
# as a metadata-only stamp on a legacy drawer a re-file keeps), so it rolls
# back with the drawers when ``chroma.sqlite3`` is restored on its own.
TEXT_HASH_KEY = "text_sha256"

# The drawer metadata each digest term binds the text hash to: where the
# drawer sits in its source, and the date its closet pointers quote. An edit
# that only moves chunk-aligned text keeps the set of drawer texts, so a
# digest of the hashes alone would still match drawers restored to their old
# places. Every mined-set reader must scan these keys.
DIGEST_BOUND_KEYS = ("chunk_index", "line_start", "line_end", "content_date")

_DIGEST_MODULUS = 1 << 256


def text_sha256(document) -> Optional[str]:
    """The :data:`TEXT_HASH_KEY` value for ``document``; None for a non-string."""
    if not isinstance(document, str):
        return None
    return hashlib.sha256(document.encode("utf-8", "surrogatepass")).hexdigest()


class DrawerDigest:
    """Order-independent digest of one stream's content drawers.

    Each drawer contributes one term: the SHA-256 of its text hash together
    with its :data:`DIGEST_BOUND_KEYS` values, so the same text at another
    chunk index or line range is another term. The value is
    ``"<count>:<sum>"``: how many drawers were folded and the sum of their
    terms modulo 2**256, so a reader folds drawers in whatever order its
    metadata scan yields them, keeping one integer per source instead of
    every hash. The sum keeps duplicates, and the count keeps an extra
    drawer from cancelling. It detects drawers rolled back or moved
    underneath a record; it is not an integrity seal against someone who can
    write the palace.

    :meth:`add` takes the drawer's metadata with its declared types applied
    (``mempalace.metadata_types.coerce_metadata_types``), as the backends
    store it, so the writer and the readers fold the same values.

    A drawer without a well-formed hash makes the digest unknown (``None``),
    which matches no record: such a source is filed again and its drawers get
    their hashes.
    """

    __slots__ = ("count", "_sum", "unhashed")

    def __init__(self):
        self.count = 0
        self._sum = 0
        self.unhashed = False

    def add(self, meta) -> None:
        text_hash = meta.get(TEXT_HASH_KEY)
        if not isinstance(text_hash, str) or len(text_hash) != 64:
            self.unhashed = True
            return
        try:
            int(text_hash, 16)
        except ValueError:
            self.unhashed = True
            return
        # repr of a tuple of str / int / float / None values is unambiguous
        # (a string's quotes and escapes delimit it) and costs half a JSON dump.
        term = repr((text_hash.lower(), *[meta.get(key) for key in DIGEST_BOUND_KEYS]))
        self.count += 1
        self._sum += int.from_bytes(
            hashlib.sha256(term.encode("utf-8", "surrogatepass")).digest(), "big"
        )

    @property
    def value(self) -> Optional[str]:
        if self.unhashed:
            return None
        return f"{self.count}:{self._sum % _DIGEST_MODULUS:064x}"


# The producer each conversation-style extract mode belongs to, so a reader
# that scopes by extract mode alone (the convo miner passes no owner to its
# mined-set checks) names the same stream its writer does.
_MODE_OWNERS = {"exchange": "convo", "general": "convo", "format": "format"}


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    have = {row[1] for row in conn.execute("PRAGMA table_info(source_head)")}
    for name, kind in _ADDED_COLUMNS:
        if name not in have:
            try:
                conn.execute(f"ALTER TABLE source_head ADD COLUMN {name} {kind}")
            except sqlite3.OperationalError as exc:
                # Another writer added it first.
                if "duplicate column" not in str(exc):
                    raise


@dataclass(frozen=True)
class SourceStream:
    """The key of one source stream. Build it with :func:`source_stream`."""

    source_file: str
    owner: str
    extract_mode: str
    wing: str


def source_stream(
    source_file: str,
    *,
    owner: Optional[str] = None,
    extract_mode: Optional[str] = None,
    wing: Optional[str] = None,
) -> SourceStream:
    """The stream key a writer and every reader of one source must share.

    ``owner`` defaults to the producer of ``extract_mode``; ``None`` values
    are stored as empty strings so the key is always a plain tuple.
    """
    if owner is None:
        owner = _MODE_OWNERS.get(extract_mode or "", "")
    return SourceStream(str(source_file), owner, extract_mode or "", wing or "")


@dataclass(frozen=True)
class SourceHead:
    """One stream's record."""

    stream: SourceStream
    state: str
    chunk_total: Optional[int]
    source_fingerprint: Optional[str]
    source_mtime: Optional[float]
    normalize_version: Optional[int]
    chunker_version: Optional[int]
    updated_at: str
    cursor: Optional[str] = None
    drawer_digest: Optional[str] = None

    @property
    def complete(self) -> bool:
        return self.state == COMPLETE


def _head(values: dict) -> SourceHead:
    values = {column: values.get(column) for column in _COLUMNS}
    stream = SourceStream(
        values.pop("source_file"),
        values.pop("owner"),
        values.pop("extract_mode"),
        values.pop("wing"),
    )
    return SourceHead(stream=stream, **values)


class SourceStateStore:
    """The palace's ``source_head`` table.

    ``read_only`` stores (dry runs) never create the database and never
    write: their writes are no-ops and a missing database reads as empty.
    """

    def __init__(self, palace_path: str, *, read_only: bool = False):
        self.path = os.path.join(str(palace_path), SOURCE_STATE_FILENAME)
        self.read_only = read_only

    # -- connections -------------------------------------------------------

    def _connect(self, *, write: bool) -> Optional[sqlite3.Connection]:
        if not write and not os.path.exists(self.path):
            return None
        if write:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            if not os.path.exists(self.path):
                # Paths of the user's sources: private to the palace owner.
                os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_DDL)
            _add_missing_columns(conn)
        else:
            uri = Path(os.path.abspath(self.path)).as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _read(self, sql: str, params: tuple) -> list:
        """Rows as ``{column: value}``; a column an older table lacks is absent."""
        conn = self._connect(write=False)
        if conn is None:
            return []
        try:
            cursor = conn.execute(sql, params)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]
        except sqlite3.OperationalError as exc:
            # A writer creates the file before its table.
            if "no such table" in str(exc):
                return []
            raise
        finally:
            conn.close()

    def _write(self, sql: str, rows: list) -> None:
        if self.read_only or not rows:
            return
        conn = self._connect(write=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(sql, rows)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    # -- reads -------------------------------------------------------------

    def get(self, stream: SourceStream) -> Optional[SourceHead]:
        rows = self._read(
            "SELECT * FROM source_head "
            "WHERE source_file = ? AND owner = ? AND extract_mode = ? AND wing = ?",
            (stream.source_file, stream.owner, stream.extract_mode, stream.wing),
        )
        return _head(rows[0]) if rows else None

    def get_many(
        self,
        *,
        owner: Optional[str] = None,
        extract_mode: Optional[str] = None,
        wing: Optional[str] = None,
        source_files: Optional[Iterable[str]] = None,
    ) -> dict[str, SourceHead]:
        """``source_file -> record`` for every stream in one scope."""
        scope = source_stream("", owner=owner, extract_mode=extract_mode, wing=wing)
        rows = self._read(
            "SELECT * FROM source_head WHERE owner = ? AND extract_mode = ? AND wing = ?",
            (scope.owner, scope.extract_mode, scope.wing),
        )
        wanted = None if source_files is None else {str(path) for path in source_files}
        heads = {}
        for row in rows:
            head = _head(row)
            if wanted is None or head.stream.source_file in wanted:
                heads[head.stream.source_file] = head
        return heads

    # -- writes ------------------------------------------------------------

    @staticmethod
    def _row(stream: SourceStream, state: str, fields: dict) -> tuple:
        return (
            stream.source_file,
            stream.owner,
            stream.extract_mode,
            stream.wing,
            state,
            fields.get("chunk_total"),
            fields.get("source_fingerprint"),
            fields.get("source_mtime"),
            fields.get("normalize_version"),
            fields.get("chunker_version"),
            utc_now_iso(),
            fields.get("cursor"),
            fields.get("drawer_digest"),
        )

    _UPSERT = f"INSERT OR REPLACE INTO source_head ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})"
    # The pending mark keeps whatever cursor the record has.
    _UPSERT_KEEP_CURSOR = (
        f"INSERT INTO source_head ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))}) "
        "ON CONFLICT (source_file, owner, extract_mode, wing) DO UPDATE SET "
        + ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS[4:] if c != "cursor")
    )
    _INSERT_IF_ABSENT = f"INSERT OR IGNORE INTO source_head ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})"

    def mark_pending(self, stream: SourceStream, **fields) -> None:
        """Record that a filing of ``stream`` has started and is not durable yet."""
        fields.pop("cursor", None)
        self._write(self._UPSERT_KEEP_CURSOR, [self._row(stream, PENDING, fields)])

    def mark_complete(self, stream: SourceStream, **fields) -> None:
        """Record a finished filing, in one transaction.

        Call only after the stream's drawers are written and its stale ones
        pruned. ``drawer_digest`` (see :class:`DrawerDigest`) binds the record
        to the drawer text it proves; without one the record never decides
        on its own. Omitting the cursor clears it.
        """
        self._write(self._UPSERT, [self._row(stream, COMPLETE, fields)])

    def backfill(self, records: Iterable[tuple]) -> None:
        """Insert complete records proven from legacy drawer rows.

        ``records`` is ``(stream, fields)`` pairs. A stream that already has
        a record keeps it: a writer's record always wins over a backfill, so
        this is idempotent and safe to race with a mine. Failures are logged
        and dropped; a missing record only means the legacy rows are read
        again next time.
        """
        rows = [self._row(stream, COMPLETE, fields) for stream, fields in records]
        try:
            self._write(self._INSERT_IF_ABSENT, rows)
        except (OSError, sqlite3.Error):
            logger.warning("could not backfill %d source records", len(rows), exc_info=True)

    def delete_source(self, source_file: str) -> int:
        """Delete every stream's record for ``source_file``; returns how many.

        For deleting a source's drawers: a record left behind would outlive
        what it describes. A missing database or a read-only store deletes
        nothing.
        """
        if self.read_only or not os.path.exists(self.path):
            return 0
        conn = self._connect(write=True)
        try:
            cursor = conn.execute(
                "DELETE FROM source_head WHERE source_file = ?", (str(source_file),)
            )
            return max(cursor.rowcount, 0)
        finally:
            conn.close()
