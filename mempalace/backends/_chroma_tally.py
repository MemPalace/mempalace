"""Wing/room drawer counts that survive this process's own Chroma writes.

:func:`._sqlite_wing_room_counts` visits every drawer. Status and
``list_wings`` need its result, and any commit to ``chroma.sqlite3`` used to
make them run it again, even one that filed a single diary entry or wrote to
another collection.

This module keeps the last count of a collection together with the position it
was taken at: the collection's row in Chroma's ``max_seq_id``, which every
write to that collection advances, by one per record.

* A read whose position still matches reuses the count.
* A write through ``ChromaCollection`` looks up the wing and room of the ids it
  touches before and after, and moves the count by the difference
  (:func:`track_write`).
* Any other write (another process, a raw Chroma client) moves the position
  without moving the count, so the next read counts again.

The position is always read before the rows it vouches for. A commit that lands
in between leaves the stored position behind the database, which costs a
recount and never returns a wrong count.
"""

import contextlib
import logging
import os
from collections import Counter
from typing import Callable, Iterable, NamedTuple, Optional

from . import chroma_sqlite
from ._inproc_sqlite import _key, palace_db_lock

logger = logging.getLogger(__name__)


class _Position(NamedTuple):
    file: tuple  # (device, inode): a restored or rebuilt database is another file
    segment: str  # a recreated collection has a new metadata segment
    seq: int  # last log record applied to that segment
    log_seq: int  # last log record applied to any collection


class _Tally(NamedTuple):
    position: _Position
    counts: Counter  # {(wing, room): drawers}


# Only read and replaced under the palace's ``palace_db_lock``.
_tallies: dict[tuple[str, str], _Tally] = {}


def _db_path(palace_path: str) -> str:
    return os.path.join(palace_path, "chroma.sqlite3")


def _tally_key(palace_path: str, collection_name: str) -> tuple[str, str]:
    return _key(_db_path(palace_path)), collection_name


def _read_position(conn, palace_path: str, collection_name: str) -> Optional[_Position]:
    """Where the collection's log stands, or ``None`` when that is unclear.

    Unclear is a collection without exactly one metadata segment that has
    applied a write, or a ``seq_id`` still in the BLOB form of old palaces.
    """
    rows = conn.execute(
        """
        SELECT s.id, m.seq_id, (SELECT MAX(seq_id) FROM max_seq_id)
        FROM collections c
        JOIN segments s ON s.collection = c.id AND s.scope = 'METADATA'
        JOIN max_seq_id m ON m.segment_id = s.id
        WHERE c.name = ?
        """,
        (collection_name,),
    ).fetchall()
    if len(rows) != 1 or not all(isinstance(seq, int) for seq in rows[0][1:]):
        return None
    st = os.stat(_db_path(palace_path))
    return _Position((st.st_dev, st.st_ino), *rows[0])


def _same_place(a: _Position, b: _Position) -> bool:
    """Whether no write reached the collection between ``a`` and ``b``."""
    return a[:3] == b[:3]


def _nested(counts: Counter) -> tuple[int, dict[str, dict[str, int]]]:
    wing_rooms: dict[str, dict[str, int]] = {}
    for (wing, room), n in counts.items():
        wing_rooms.setdefault(wing, {})[room] = n
    return sum(counts.values()), wing_rooms


def wing_room_counts(
    palace_path: str, collection_name: str
) -> Optional[tuple[int, dict[str, dict[str, int]]]]:
    """``_sqlite_wing_room_counts``, counting again only when it has to.

    Same result and same ``None`` contract. The caller owns the returned dicts.
    """
    key = _tally_key(palace_path, collection_name)
    with palace_db_lock(_db_path(palace_path)):
        try:
            position = chroma_sqlite._read_db(
                palace_path,
                lambda conn: _read_position(conn, palace_path, collection_name),
                busy=True,
            )
        except OSError:
            position = None
        tally = _tallies.get(key)
        if tally is not None and position is not None and _same_place(tally.position, position):
            return _nested(tally.counts)
        _tallies.pop(key, None)
        result = chroma_sqlite._sqlite_wing_room_counts(palace_path, collection_name)
        if result is not None and position is not None:
            counts = Counter(
                {(wing, room): n for wing, rooms in result[1].items() for room, n in rooms.items()}
            )
            _tallies[key] = _Tally(position, counts)
        return result


def forget(palace_path: str) -> None:
    """Drop the palace's counts, so the next read of each collection recounts."""
    db_key = _key(_db_path(palace_path))
    with palace_db_lock(_db_path(palace_path)):
        for key in list(_tallies):
            if key[0] == db_key:
                del _tallies[key]


def _snapshot(palace_path: str, collection_name: str, ids: list[str]):
    """``(position, {(wing, room): n} of ids)``, or ``None`` when unreadable."""

    def read(conn):
        position = _read_position(conn, palace_path, collection_name)
        if position is None:
            return None
        return position, chroma_sqlite.wing_rooms_of_ids(conn, position.segment, ids)

    return chroma_sqlite._read_db(palace_path, read, busy=True)


@contextlib.contextmanager
def track_write(
    palace_path: str, collection_name: Optional[str], touched_ids: Callable[[], Iterable[str]]
):
    """Move the collection's count along with the write in the ``with`` body.

    The caller holds the palace's writer lock and ``palace_db_lock``.
    ``touched_ids`` returns the id of every record the write logs. It is called
    only when there is a count to keep, so a process nobody asks for counts
    (a CLI mine) pays nothing.

    Never fails the write: whatever goes wrong here drops the count. A write
    that raises is not followed either; if part of it was committed, the
    position moved and the next read counts again.
    """
    if not _tallies or collection_name is None:
        yield
        return
    key = _tally_key(palace_path, collection_name)
    tally = _tallies.get(key)
    before = None
    if tally is not None:
        try:
            ids = list(touched_ids())
            before = _snapshot(palace_path, collection_name, ids)
        except Exception:
            logger.debug("drawer counts not tracked for this write", exc_info=True)
        if before is not None and not _same_place(tally.position, before[0]):
            before = None
        if before is None:
            _tallies.pop(key, None)

    yield

    if tally is None or before is None:
        return
    # Out of the table until the new count is known to be right.
    _tallies.pop(key, None)
    try:
        after = _snapshot(palace_path, collection_name, ids)
        if after is None:
            return
        start, old = before
        end, new = after
        # Exactly our records were logged. More means that someone else wrote
        # too, or that Chroma applied a backlog along with this write. An empty
        # id list logs nothing here, so another collection advancing the shared
        # log does not disturb this collection's position.
        if ids:
            ours = end[:2] == start[:2] and end.seq == start.log_seq + len(ids)
        else:
            ours = _same_place(start, end)
        counts = Counter(tally.counts)
        counts.update(new)
        counts.subtract(old)
        if ours and min(counts.values(), default=0) >= 0:
            _tallies[key] = _Tally(end, +counts)
    except Exception:
        logger.debug("drawer counts dropped after this write", exc_info=True)
