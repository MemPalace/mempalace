"""Delete expired drawers (``mempalace purge-expired``).

Deleting is not enough for mined text. The miners decide what to file by what
is already in the palace, so removing a file's drawers would make the next mine
file the same text again with a new ``filed_at``. Before it deletes, a purge
therefore leaves the marker each miner already understands, a row holding no
text that records the source state last mined. An unchanged source then stays
purged, and one that changed is mined again as new.

A mined file is purged only once every drawer it has is expired. Its miner
counts them to tell a finished file from an interrupted one, so removing some
would start a re-mine that brings the expired ones back. Until then they stay
hidden and are reported as ``held``.
"""

import logging
from collections import defaultdict
from typing import Callable, Optional, TypedDict

from .expiry import Expiry
from .ids import make_convo_sentinel_id, make_expired_marker_id
from .metadata_types import is_bookkeeping
from .palace import drawers_removed, get_closets_collection, get_collection, mine_palace_lock
from .retention import drawer_producer
from .search_util import palace_wing_aliases
from .sync import _iter_drawer_metadata, _purge_emptied_closets
from .timeutil import recency_key, utc_now_iso

logger = logging.getLogger(__name__)
_BATCH = 500

# What the miners' "already mined" checks read, plus the source identity
# ``sync`` compares. Nothing here describes a drawer's text.
_MARKER_KEYS = (
    "wing",
    "source_file",
    "source_dir_ino",
    "source_mtime",
    "source_fingerprint",
    "extract_mode",
    "ingest_mode",
    "normalize_version",
    "convo_chunker_version",
    "general_extractor_version",
    "added_by",
    "id_recipe",
)


class PurgeReport(TypedDict):
    scanned: int
    expired: int
    held: int
    removed_drawers: int
    removed_closets: int
    dry_run: bool
    by_wing: dict[str, int]


def _mined_file(meta: dict) -> Optional[tuple]:
    """``(producer, source_file)`` when a miner tracks this drawer's file.

    A drawer without ``source_mtime`` (a live-filed exchange, or one older than
    the field) is not evidence a mine skips its file by.
    """
    producer = drawer_producer(meta)
    if producer not in ("project", "format", "convo") or meta.get("source_mtime") is None:
        return None
    return (producer, meta["source_file"]) if meta.get("source_file") else None


def _marker(meta: dict) -> dict:
    """The part of ``meta`` that says what was mined, as a bookkeeping row."""
    marker = {key: meta[key] for key in _MARKER_KEYS if meta.get(key) is not None}
    marker.update(filed_at=utc_now_iso(), is_sentinel=True)
    return marker


def _file_markers(producer: str, rows: list, registered: set) -> list:
    """Marker rows that keep one fully expired file from being mined again.

    One per wing and extraction mode, because a mine that names a wing only
    looks at that wing's rows. ``registered`` holds the ``(source_file, mode,
    wing)`` the convo miner's own registry rows already cover.
    """
    newest: dict = {}
    for _, meta in sorted(rows, key=lambda row: recency_key(row[1].get("filed_at"))):
        mode = (meta.get("extract_mode") or "exchange") if producer == "convo" else None
        newest[(mode, meta.get("wing"))] = meta
    markers = []
    for (mode, wing), meta in newest.items():
        source = meta["source_file"]
        if (source, mode, wing) in registered:
            continue
        marker = _marker(meta)
        marker_id = make_expired_marker_id(producer, mode, wing, source)
        if producer == "convo":
            marker.update(room="_registry", ingest_mode="registry", extract_mode=mode)
            if not any(key[:2] == (source, mode) for key in registered):
                marker_id = make_convo_sentinel_id(source, mode)
                registered.add((source, mode, wing))
        else:
            marker["room"] = meta.get("room") or "general"
        markers.append((marker_id, f"[expired] {source}", marker))
    return markers


def _sweep_markers(rows: list) -> list:
    """One marker per swept session, holding how far its purge reached."""
    last: dict = {}
    for _, meta in rows:
        session, timestamp = meta.get("session_id"), meta.get("timestamp")
        if session and timestamp and timestamp > last.get(session, {}).get("timestamp", ""):
            last[session] = meta
    markers = []
    for session, meta in last.items():
        marker = _marker(meta)
        marker.update(room="_registry", session_id=session, timestamp=meta["timestamp"])
        marker_id = make_expired_marker_id("sweep", session)
        markers.append((marker_id, f"[expired] {session}", marker))
    return markers


def _scan(col, expiry: Expiry, wings: Optional[set]):
    """Sort the palace into rows to delete, files to mark, and a report.

    The whole palace is read even for one wing: a file mined into two wings is
    only finished once its drawers in both have expired.
    """
    report: PurgeReport = {
        "scanned": 0,
        "expired": 0,
        "held": 0,
        "removed_drawers": 0,
        "removed_closets": 0,
        "dry_run": True,
        "by_wing": {},
    }
    loose: list = []
    files: dict = defaultdict(list)
    unfinished: set = set()
    registered: set = set()
    for drawer_id, meta in _iter_drawer_metadata(col, None):
        meta = meta or {}
        if is_bookkeeping(meta, drawer_id):
            if meta.get("ingest_mode") == "registry":
                mode = meta.get("extract_mode") or "exchange"
                registered.add((meta.get("source_file"), mode, meta.get("wing")))
            continue
        in_scope = wings is None or meta.get("wing") in wings
        report["scanned"] += in_scope
        expired = in_scope and expiry.is_expired(meta)
        report["expired"] += expired
        mined_file = _mined_file(meta)
        if not expired:
            if mined_file:
                unfinished.add(mined_file)
        elif mined_file:
            files[mined_file].append((drawer_id, meta))
        else:
            loose.append((drawer_id, meta))

    doomed = loose
    markers = _sweep_markers([row for row in loose if drawer_producer(row[1]) == "sweep"])
    for mined_file, rows in files.items():
        if mined_file in unfinished:
            report["held"] += len(rows)
            continue
        doomed.extend(rows)
        markers.extend(_file_markers(mined_file[0], rows, registered))
    for _, meta in doomed:
        wing = meta.get("wing") or "unknown"
        report["by_wing"][wing] = report["by_wing"].get(wing, 0) + 1
    return report, doomed, markers


def purge_expired(
    palace_path: str,
    *,
    wing: Optional[str] = None,
    dry_run: bool = True,
    expiry: Optional[Expiry] = None,
    wal_log: Optional[Callable] = None,
) -> PurgeReport:
    """Delete expired drawers, and what was derived from them.

    A dry run by default. ``removed_drawers`` counts deletions, so it is 0 on a
    dry run; ``expired - held`` is what applying would delete. Holds the
    palace write lock from the scan to the last delete, and raises
    ``MineAlreadyRunning`` when another writer has it. An interrupted purge
    is finished by running it again: markers go in before anything is deleted.
    """
    expiry = expiry or Expiry.load()
    with mine_palace_lock(palace_path):
        col = get_collection(palace_path, create=False)
        wings = set(palace_wing_aliases(wing, col)) if wing else None
        report, doomed, markers = _scan(col, expiry, wings)
        report["dry_run"] = dry_run
        if dry_run or not doomed:
            return report

        for start in range(0, len(markers), _BATCH):
            ids, documents, metadatas = zip(*markers[start : start + _BATCH])
            col.upsert(ids=list(ids), documents=list(documents), metadatas=list(metadatas))

        for start in range(0, len(doomed), _BATCH):
            batch = doomed[start : start + _BATCH]
            doomed_ids = [drawer_id for drawer_id, _ in batch]
            if wal_log is not None:
                wal_log("purge_expired", {"drawer_ids": doomed_ids})
            col.delete(ids=doomed_ids)
            report["removed_drawers"] += len(doomed_ids)
            # A chunked drawer's revisions are kept under its logical id.
            parents = {m.get("parent_drawer_id") for _, m in batch} - {None, ""}
            derived = [*doomed_ids, *sorted(parents)]
            drawers_removed(palace_path, aaak_ids=derived, revision_ids=derived)

        sources = {m["source_file"] for _, m in doomed if m.get("source_file")}
        if sources:
            try:
                closets = get_closets_collection(palace_path, create=False)
                report["removed_closets"] = _purge_emptied_closets(col, closets, sources)
            except Exception:
                # The drawers are gone; a closet left behind only loses its target.
                logger.warning("closet purge failed after purge-expired", exc_info=True)
    return report
