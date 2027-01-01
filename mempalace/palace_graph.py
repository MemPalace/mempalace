"""
palace_graph.py — Graph traversal layer for MemPalace
======================================================

Builds a navigable graph from the palace structure:
  - Nodes = rooms (named ideas)
  - Edges = shared rooms across wings (tunnels)
  - Edge types = halls (the corridors)

Enables queries like:
  "Start at chromadb-setup in wing_code, walk to wing_myproject"
  "Find all rooms connected to riley-college-apps"
  "What topics bridge wing_hardware and wing_myproject?"

No external graph DB needed — built from ChromaDB metadata.
"""

# PEP 604 (``str | None``) needs 3.10+ at runtime; the project still
# supports 3.9, so defer annotation evaluation to keep the union syntax
# working on the older interpreter.
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager

from . import paths
from .backends.base import BaseCollection, PalaceNotFoundError
from .config import MempalaceConfig, normalize_wing_name
from .dynamics import initialize_dynamics_fields, potentiate
from .fsio import (
    atomic_write_json as _atomic_write_json,
    read_json_for_update as _read_json_for_update,
)
from .palace import get_collection as _get_palace_collection, mine_lock
from .timeutil import recency_key, utc_now_iso

logger = logging.getLogger(__name__)


def _normalize_wing(wing: str | None) -> str | None:
    """Normalize a wing name for consistent lookup.

    ``init`` stores wing names with hyphens and spaces replaced by underscores
    (e.g. ``mempalace_public``).  Callers that pass the raw directory name
    (``mempalace-public``) would silently miss.  This helper aligns the lookup
    key with the stored metadata.

    Non-string inputs (from corrupt or hand-edited ``tunnels.json``) return
    ``None`` rather than raising, so a single malformed record cannot break
    the read-path filters that iterate the whole file.
    """
    if not isinstance(wing, str):
        return None
    wing = wing.strip()
    if not wing:
        return None
    return normalize_wing_name(wing)


# Module-level graph cache with TTL and write-invalidation.
# Warm cache serves build_graph() in O(1); invalidate_graph_cache() clears on writes.
_graph_cache_lock = threading.Lock()
_graph_cache_nodes = None
_graph_cache_edges = None
_graph_cache_time = 0.0
_graph_cache_generation = 0
_GRAPH_CACHE_TTL = 60.0  # seconds — graph changes less often than metadata


def sqlite_grouped_counts_reader(config=None):
    """Return the backend's grouped-counts function, or ``None``.

    ``None`` means the sqlite path cannot serve this palace and the caller
    should use the collection — which is also how a missing or unreadable
    palace keeps reporting a real diagnostic instead of an empty graph.

    The backend is resolved from *configuration*, not by sniffing the palace
    directory for db files: a directory holding artifacts for two backends is
    a ``BackendMismatchError`` on every normal path, and sniffing would quietly
    pick one instead of surfacing that.
    """
    config = config or MempalaceConfig()
    if not config.palace_path:
        return None
    try:
        from .palace import resolve_backend_name

        backend = resolve_backend_name(
            config.palace_path, explicit=os.environ.get("MEMPALACE_BACKEND_EXPLICIT")
        )
        if backend == "chroma":
            from .backends.chroma_sqlite import sqlite_room_wing_hall_counts

            db_name = "chroma.sqlite3"
        elif backend in {"sqlite_exact", "rust_exact"}:
            from .backends.sqlite_exact import _DB_FILENAME as db_name, sqlite_room_wing_hall_counts
        else:
            return None
        if not os.path.isfile(os.path.join(config.palace_path, db_name)):
            return None
        return sqlite_room_wing_hall_counts
    except Exception:
        logger.debug("backend resolution for the sqlite graph path failed", exc_info=True)
    return None


def _try_sqlite_nodes_edges(config=None):
    """Build graph nodes/edges from backend sqlite metadata, no HNSW.

    Returns ``(nodes, edges)`` or ``None`` when the palace is not a sqlite
    backend we know how to read, so the caller falls back to client paging.
    """
    config = config or MempalaceConfig()
    reader = sqlite_grouped_counts_reader(config)
    if reader is None:
        return None
    try:
        rows = reader(config.palace_path, config.collection_name)
    except Exception:
        logger.debug("sqlite graph path failed; falling back to client paging", exc_info=True)
        return None
    if rows is None:
        return None
    return _nodes_edges_from_grouped_rows(rows)


def _nodes_edges_from_grouped_rows(rows):
    """Mirror ``build_graph``'s per-drawer filter from grouped rows.

    Rows are ``(room, wing, hall, n)`` with an optional fifth ``last_date``
    column — backends that cannot supply a date still work, they just leave
    ``dates`` empty as the client path does for undated drawers.
    """
    room_data = defaultdict(lambda: {"wings": set(), "halls": set(), "count": 0, "dates": set()})
    for row in rows:
        room, wing, hall, n = row[0], row[1], row[2], row[3]
        last_date = row[4] if len(row) > 4 else ""
        if not room or not wing:
            continue
        node = room_data[str(room)]
        node["wings"].add(str(wing))
        if hall:
            node["halls"].add(str(hall))
        if last_date:
            node["dates"].add(str(last_date))
        node["count"] += int(n)
    edges = []
    nodes = {}
    for room, data in room_data.items():
        wings = sorted(data["wings"])
        halls = sorted(data["halls"])
        nodes[room] = {
            "wings": wings,
            "halls": halls,
            "count": data["count"],
            "dates": sorted(data["dates"])[-5:] if data["dates"] else [],
        }
        if len(wings) >= 2:
            for i, wa in enumerate(wings):
                for wb in wings[i + 1 :]:
                    for hall in halls:
                        edges.append(
                            {
                                "room": room,
                                "wing_a": wa,
                                "wing_b": wb,
                                "hall": hall,
                                "count": data["count"],
                            }
                        )
    return nodes, edges


def invalidate_graph_cache():
    """Clear the room graph and keep in-flight scans from repopulating the cache."""
    with _graph_cache_lock:
        _clear_graph_cache_locked()


def _clear_graph_cache_locked():
    global _graph_cache_nodes, _graph_cache_edges, _graph_cache_time, _graph_cache_generation
    _graph_cache_generation += 1
    _graph_cache_nodes = None
    _graph_cache_edges = None
    _graph_cache_time = 0.0


def _cache_graph(generation: int, nodes: dict, edges: list) -> None:
    """Keep the first successful scan unless an overlapping scan disagrees."""
    global _graph_cache_nodes, _graph_cache_edges, _graph_cache_time
    with _graph_cache_lock:
        if generation != _graph_cache_generation:
            return
        if not nodes:
            # Never cache an empty graph or let another scan restore deleted rooms.
            _clear_graph_cache_locked()
            return
        published = _graph_cache_nodes
        if published is None:
            _graph_cache_nodes = nodes
            _graph_cache_edges = edges
            _graph_cache_time = time.time()
            return

    # Neither start nor completion order tells us which snapshot is newer.
    # Compare outside the lock. Equal scans keep the original expiry time.
    if nodes != published:
        with _graph_cache_lock:
            if generation == _graph_cache_generation:
                _clear_graph_cache_locked()


class GraphUnavailable(RuntimeError):
    """The palace exists but its drawers could not be read.

    A palace with no drawers collection yet is not this error: the graph is
    empty. A lock, a corrupt database or any other failure is, so a caller
    can say the palace is unavailable instead of reporting no rooms.
    """

    def __init__(self, palace_path=None):
        where = f" at {palace_path}" if palace_path else ""
        super().__init__(f"palace{where} could not be read")


def _get_collection(config=None):
    """The drawers collection opened read-only, or ``None`` when the palace
    or its drawers collection does not exist yet."""
    config = config or MempalaceConfig()
    try:
        return _get_palace_collection(
            config.palace_path,
            collection_name=config.collection_name,
            create=False,
            read_only=True,
        )
    except PalaceNotFoundError:
        return None
    except Exception as exc:
        logger.warning("Graph read of the palace at %s failed", config.palace_path, exc_info=True)
        raise GraphUnavailable(config.palace_path) from exc


def _iter_all_metadata(col):
    """Yield every drawer's metadata using the backend's own cursor.

    ``get_all_metadata`` is a single pass on every backend; the
    offset loop it replaces is O(n^2) on qdrant, where each page re-walks the
    collection from the start. The loop is kept only for collection objects
    that predate the contract method.
    """
    if isinstance(col, BaseCollection):
        yield from col.get_all_metadata()
        return
    total = col.count()
    offset = 0
    while offset < total:
        batch = col.get(limit=1000, offset=offset, include=["metadatas"])
        yield from batch["metadatas"]
        if not batch["ids"]:
            break
        offset += len(batch["ids"])


def build_graph(col=None, config=None):
    """
    Build the palace graph from ChromaDB metadata.

    Returns cached result if fresh (within TTL). Cache is invalidated
    on writes via invalidate_graph_cache(). Thread-safe via _graph_cache_lock.
    If overlapping scans disagree, the next read rebuilds the graph.
    External writes can still go unnoticed until expiry or explicit invalidation.

    Note: warm cache ignores ``col`` and ``config`` arguments — this is
    intentional for the MCP server's single-palace use case. Callers
    switching collections should call ``invalidate_graph_cache()`` first.

    Returns:
        nodes: dict of {room: {wings: set, halls: set, count: int}}
        edges: list of {room, wing_a, wing_b, hall} — one per tunnel crossing
    """
    now = time.time()
    # NOTE: warm cache ignores col/config args — intentional for the MCP server's
    # single-palace use case. Callers switching collections must invalidate first.
    with _graph_cache_lock:
        if _graph_cache_nodes is not None:
            if now - _graph_cache_time < _GRAPH_CACHE_TTL:
                return _graph_cache_nodes, _graph_cache_edges
            _clear_graph_cache_locked()
        # Scan outside the lock. A concurrent write must be able to invalidate
        # the graph without waiting for a full metadata read.
        generation = _graph_cache_generation

    # Only when the caller did not pass a collection: MCP tools. Tests that
    # inject ``col=`` keep the client paging path against that collection.
    if col is None:
        sqlite_graph = _try_sqlite_nodes_edges(config)
        if sqlite_graph is not None:
            _cache_graph(generation, *sqlite_graph)
            return sqlite_graph
        col = _get_collection(config)
    if not col:
        _cache_graph(generation, {}, [])
        return {}, []

    room_data = defaultdict(lambda: {"wings": set(), "halls": set(), "count": 0, "dates": set()})

    try:
        for meta in _iter_all_metadata(col):
            # ChromaDB can return ``None`` for drawers without metadata
            # (legacy data, partial writes). Skip them rather than fail the
            # whole graph build: one bare drawer must not take down every
            # caller of build_graph.
            if meta is None:
                continue
            room = meta.get("room", "")
            wing = meta.get("wing", "")
            hall = meta.get("hall", "")
            date = meta.get("date", "")
            if room and wing:
                room_data[room]["wings"].add(wing)
                if hall:
                    room_data[room]["halls"].add(hall)
                if date:
                    room_data[room]["dates"].add(date)
                room_data[room]["count"] += 1
    except Exception as exc:
        palace_path = (config or MempalaceConfig()).palace_path
        logger.warning("Graph read of the palace at %s failed", palace_path, exc_info=True)
        raise GraphUnavailable(palace_path) from exc

    # Build edges from rooms that span multiple wings
    edges = []
    for room, data in room_data.items():
        wings = sorted(data["wings"])
        if len(wings) >= 2:
            for i, wa in enumerate(wings):
                for wb in wings[i + 1 :]:
                    for hall in data["halls"]:
                        edges.append(
                            {
                                "room": room,
                                "wing_a": wa,
                                "wing_b": wb,
                                "hall": hall,
                                "count": data["count"],
                            }
                        )

    # Convert sets to lists for JSON serialization
    nodes = {}
    for room, data in room_data.items():
        nodes[room] = {
            "wings": sorted(data["wings"]),
            "halls": sorted(data["halls"]),
            "count": data["count"],
            "dates": sorted(data["dates"])[-5:] if data["dates"] else [],
        }

    _cache_graph(generation, nodes, edges)
    return nodes, edges


def traverse(start_room: str, col=None, config=None, max_hops: int = 2):
    """
    Walk the graph from a starting room. Find connected rooms
    through shared wings.

    Returns list of paths: [{room, wing, hall, hop_distance}]
    """
    nodes, edges = build_graph(col, config)

    if start_room not in nodes:
        return {
            "error": f"Room '{start_room}' not found",
            "suggestions": _fuzzy_match(start_room, nodes),
        }

    start = nodes[start_room]
    visited = {start_room}
    results = [
        {
            "room": start_room,
            "wings": start["wings"],
            "halls": start["halls"],
            "count": start["count"],
            "hop": 0,
        }
    ]

    # BFS traversal
    limit = 50
    frontier = [(start_room, 0)]
    while frontier:
        current_room, depth = frontier.pop(0)
        if depth >= max_hops:
            break

        current = nodes.get(current_room, {})
        current_wings = set(current.get("wings", []))

        # Find all rooms that share a wing with current room
        for room, data in nodes.items():
            if room in visited:
                continue
            shared_wings = current_wings & set(data["wings"])
            if shared_wings:
                visited.add(room)
                results.append(
                    {
                        "room": room,
                        "wings": data["wings"],
                        "halls": data["halls"],
                        "count": data["count"],
                        "hop": depth + 1,
                        "connected_via": sorted(shared_wings),
                    }
                )
                if len(results) == limit:
                    # Finish this hop: a later room may have a higher count.
                    # More distant rooms cannot rank in the returned results.
                    max_hops = depth + 1
                if depth + 1 < max_hops:
                    frontier.append((room, depth + 1))

    # Sort by relevance (hop distance, then count)
    results.sort(key=lambda x: (x["hop"], -x["count"]))
    return results[:limit]


def find_tunnels(wing_a: str = None, wing_b: str = None, col=None, config=None):
    """
    Find rooms that connect two wings (or all tunnel rooms if no wings specified).
    These are the "hallways" — same named idea appearing in multiple domains.
    """
    nodes, edges = build_graph(col, config)

    norm_a = _normalize_wing(wing_a)
    norm_b = _normalize_wing(wing_b)

    tunnels = []
    for room, data in nodes.items():
        wings = data["wings"]
        if len(wings) < 2:
            continue

        if norm_a and norm_a not in wings:
            continue
        if norm_b and norm_b not in wings:
            continue

        tunnels.append(
            {
                "room": room,
                "wings": wings,
                "halls": data["halls"],
                "count": data["count"],
                "recent": data["dates"][-1] if data["dates"] else "",
            }
        )

    if not tunnels and (wing_a or wing_b):
        logger.warning(
            "No tunnels found for wing filter(s): wing_a=%r (normalized=%r), wing_b=%r (normalized=%r)",
            wing_a,
            norm_a,
            wing_b,
            norm_b,
        )

    tunnels.sort(key=lambda x: -x["count"])
    return tunnels[:50]


def graph_stats(col=None, config=None):
    """Summary statistics about the palace graph.

    ``total_rooms`` keeps its historical meaning: unique room-name nodes in
    the passive graph. ``total_room_instances`` counts distinct (wing, room)
    placements, which is the number users naturally compare with ``status``.
    Explicit tunnel records are reported separately so the overview does not
    silently omit agent-created graph connections.
    """
    nodes, edges = build_graph(col, config)

    passive_tunnel_rooms = sum(1 for n in nodes.values() if len(n["wings"]) >= 2)
    total_room_instances = sum(len(n["wings"]) for n in nodes.values())
    explicit_tunnel_count = len(_load_tunnels(config))
    wing_counts = Counter()
    for data in nodes.values():
        for wing in data["wings"]:
            wing_counts[wing] += 1

    return {
        "total_rooms": len(nodes),
        "total_room_instances": total_room_instances,
        "tunnel_rooms": passive_tunnel_rooms,
        "passive_tunnel_rooms": passive_tunnel_rooms,
        "explicit_tunnels": explicit_tunnel_count,
        "total_edges": len(edges),
        "total_connections": len(edges) + explicit_tunnel_count,
        "rooms_per_wing": dict(wing_counts.most_common()),
        "top_tunnels": [
            {"room": room, "wings": data["wings"], "count": data["count"]}
            for room, data in sorted(nodes.items(), key=lambda item: -len(item[1]["wings"]))[:10]
            if len(data["wings"]) >= 2
        ],
    }


def _fuzzy_match(query: str, nodes: dict, n: int = 5):
    """Find rooms that approximately match a query string."""
    query_lower = query.lower()
    scored = []
    for room in nodes:
        # Simple substring matching
        if query_lower in room:
            scored.append((room, 1.0))
        elif any(word in room for word in query_lower.split("-")):
            scored.append((room, 0.5))
    scored.sort(key=lambda x: -x[1])
    return [r for r, _ in scored[:n]]


# =============================================================================
# EXPLICIT TUNNELS — agent-created cross-wing links
# =============================================================================
# Passive tunnels are discovered from shared room names across wings.
# Explicit tunnels are created by agents when they notice a connection
# between two specific drawers or rooms in different wings/projects.
#
# Stored as a JSON file based on MempalaceConfig.palace_path (where the
# palace itself lives) so they persist across palace rebuilds (not in
# ChromaDB which can be recreated).


def _get_tunnel_file(config=None) -> str:
    """Return the path to the tunnels.json file, derived from MempalaceConfig.palace_path."""
    config = config or MempalaceConfig()
    return config.tunnel_file


def _legacy_tunnel_file() -> str:
    """The pre-3.3.6 hardcoded path. Kept only for one-time orphan detection."""
    return str(paths.state_path("tunnels.json"))


def _valid_tunnel_endpoint(endpoint) -> bool:
    return isinstance(endpoint, dict) and all(
        isinstance(endpoint.get(key), str) and bool(endpoint[key].strip())
        for key in ("wing", "room")
    )


def _is_tunnel_record(record) -> bool:
    """Whether ``record`` has the minimum shape every tunnel reader relies on."""
    return (
        isinstance(record, dict)
        and isinstance(record.get("id"), str)
        and bool(record["id"].strip())
        and _valid_tunnel_endpoint(record.get("source"))
        and _valid_tunnel_endpoint(record.get("target"))
    )


def _validated_tunnel_records(data, path) -> list[dict]:
    """Keep the minimum traversable legacy shape without logging contents."""
    if not isinstance(data, list):
        logger.warning("Mempalace tunnels file '%s': expected a JSON list.", path)
        return []
    kept = [record for record in data if _is_tunnel_record(record)]
    skipped = len(data) - len(kept)
    if skipped:
        logger.warning("Mempalace tunnels file '%s': ignored %d invalid record(s).", path, skipped)
    return kept


def _load_tunnels(config=None, *, for_write=False):
    """Load explicit tunnels from disk.

    A read (``for_write=False``) returns an empty list if the file is
    missing or corrupt and leaves the file where it is. A write
    (``for_write=True``) returns that empty list only when the file is
    missing. A file that does not parse is moved aside and
    :class:`CorruptStateError` is raised, so the following save cannot
    publish a one-entry document over it.

    A read leaves out rows without a usable id and endpoints. A write gets
    every row, those included, so that saving the list puts them back
    unchanged; test a row with :func:`_is_tunnel_record` before using it.

    Backwards-compatibility: prior to 3.3.6 the tunnel file was hardcoded at
    ``~/.mempalace/tunnels.json`` regardless of the configured palace_path.
    If the configured tunnel file is missing but a legacy file exists at a
    different path, log a one-line warning naming both paths so users can
    move the file manually. We do NOT auto-migrate — auto-merging tunnel
    state across two locations is too magical for a bugfix and risks
    clobbering newer data.

    ``config`` may be passed in by the caller to avoid re-instantiating
    ``MempalaceConfig`` (which re-reads ``mempalace.yaml`` from disk) on
    every helper call within a single create_tunnel cycle.
    """
    current_tunnel_file = _get_tunnel_file(config)
    if for_write:
        data = _read_json_for_update(current_tunnel_file, expect=list) or []
        _validated_tunnel_records(data, current_tunnel_file)  # for its warning
        return data
    if os.path.exists(current_tunnel_file):
        try:
            with open(current_tunnel_file, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception:
            logger.warning(
                "Mempalace tunnels file '%s' is corrupt or unreadable; starting empty.",
                current_tunnel_file,
            )
            return []
        return _validated_tunnel_records(data, current_tunnel_file)

    legacy = _legacy_tunnel_file()
    if legacy != current_tunnel_file and os.path.exists(legacy):
        logger.warning(
            "Legacy tunnels file at '%s' is being ignored; configured location is '%s'. "
            "Move or copy the legacy file to the configured path to recover its tunnels.",
            legacy,
            current_tunnel_file,
        )
    return []


def _save_tunnels(tunnels, config=None):
    """Persist explicit tunnels atomically.

    The bytes are published by :func:`mempalace.fsio.atomic_write_json`, so
    a crash mid-write leaves the previous file in place. The parent
    directory is restricted to 0o700 and the file to 0o600 — tunnels
    reveal cross-wing connections and should not be world-readable.

    ``config`` may be passed in by the caller to avoid re-instantiating
    ``MempalaceConfig`` on every save.
    """
    tunnel_file = _get_tunnel_file(config)
    parent = os.path.dirname(tunnel_file)
    os.makedirs(parent, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except (OSError, NotImplementedError):
        # Windows / unsupported filesystems — tolerate.
        pass
    _atomic_write_json(tunnel_file, tunnels)


def _endpoint_key(wing: str, room: str) -> str:
    return f"{wing}/{room}"


def _canonical_tunnel_id(
    source_wing: str, source_room: str, target_wing: str, target_room: str
) -> str:
    """Compute a symmetric tunnel ID.

    Tunnels are conceptually undirected — "auth relates to users" is the
    same connection as "users relates to auth". Sort the two endpoints
    before hashing so ``create_tunnel(A, B)`` and ``create_tunnel(B, A)``
    resolve to the same ID and dedup into one record.
    """
    src = _endpoint_key(source_wing, source_room)
    tgt = _endpoint_key(target_wing, target_room)
    a, b = sorted((src, tgt))
    return hashlib.sha256(f"{a}↔{b}".encode()).hexdigest()[:16]


def _require_name(value: str, field: str) -> str:
    """Reject empty / non-string endpoint identifiers."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _check_room_exists(wing: str, room: str, col) -> bool:
    """Check if at least one drawer exists for the given wing/room.

    ``col`` is ``None`` only for a palace with no drawers yet, where there is
    nothing to check against. A read that fails raises :class:`GraphUnavailable`
    rather than letting an unverified tunnel through.
    """
    if col is None:
        return True
    try:
        results = col.get(where={"$and": [{"wing": wing}, {"room": room}]}, limit=1, include=[])
    except Exception as exc:
        logger.warning("Room check for %s/%s failed", wing, room, exc_info=True)
        raise GraphUnavailable() from exc
    return len(results["ids"]) > 0


# Per-thread map of open tunnel batches, keyed by the normalized tunnel file.
# Thread-local so a batch never leaks unsaved state into another thread: a
# second thread's create_tunnel still takes mine_lock and waits for the batch
# to persist, exactly as it waits for another per-call create today.
_TUNNEL_BATCH = threading.local()


def _tunnel_batch_key(tunnel_file: str) -> str:
    return os.path.normcase(os.path.abspath(tunnel_file))


class _TunnelBatchState:
    """Tunnels held in memory for one :func:`tunnel_batch`.

    The file is read on first use, not on entry, so a batch that ends up
    creating nothing (no shared topics, no entity links) costs no load and
    no save — the same as the per-call path, which never touched the file.
    """

    def __init__(self, config):
        self.config = config
        self.tunnels = None
        self.index = None
        self.dirty = False

    def load(self):
        if self.tunnels is None:
            self.tunnels = _load_tunnels(self.config, for_write=True)
            # setdefault keeps the first record for a duplicated id, matching
            # the per-call path's linear scan.
            self.index = {}
            for t in self.tunnels:
                if _is_tunnel_record(t):
                    self.index.setdefault(t["id"], t)
        return self.tunnels


def _active_tunnel_batch(tunnel_file: str):
    batches = getattr(_TUNNEL_BATCH, "batches", None)
    if not batches:
        return None
    return batches.get(_tunnel_batch_key(tunnel_file))


@contextmanager
def tunnel_batch(config=None):
    """Load tunnels once, mutate them in memory, persist once on exit.

    Inside the batch, :func:`create_tunnel` calls for the same tunnel file
    insert or update through an id index instead of loading, scanning and
    rewriting the whole file per tunnel. The mine's tunnel passes
    run inside one; outside a batch every call still loads, mutates and
    saves on its own, so MCP tools and explicit user tunnels are unchanged.

    The tunnel file's ``mine_lock`` is held for the whole batch. The save
    runs in ``finally``, so a crash mid-batch persists what was created
    before it, as the per-call save did. Nesting on the same file reuses
    the outer batch.

    Only ``create_tunnel`` reads the in-memory state. Other tunnel helpers
    (``list_tunnels``, ``follow_tunnels``, ``delete_tunnel``,
    ``record_tunnel_traversal``) read the file and must not be called for
    the same file inside a batch: they would see the pre-batch state, and
    the writers would block on the lock this batch holds.
    """
    config = config or MempalaceConfig()
    tunnel_file = _get_tunnel_file(config)
    if _active_tunnel_batch(tunnel_file) is not None:
        yield
        return
    key = _tunnel_batch_key(tunnel_file)
    with mine_lock(tunnel_file):
        state = _TunnelBatchState(config)
        batches = getattr(_TUNNEL_BATCH, "batches", None)
        if batches is None:
            batches = _TUNNEL_BATCH.batches = {}
        batches[key] = state
        try:
            yield
        finally:
            del batches[key]
            if state.dirty:
                _save_tunnels(state.tunnels, config)


def _upsert_tunnel(tunnels: list, existing, tunnel: dict) -> dict:
    """Insert ``tunnel`` into ``tunnels``, or refresh ``existing`` in place.

    Shared by the per-call and batched paths of :func:`create_tunnel` so
    both store identical records. Returns the stored dict.
    """
    if existing is not None:
        # Preserve original creation timestamp on label updates.
        tunnel["created_at"] = existing.get("created_at", tunnel["created_at"])
        tunnel["updated_at"] = utc_now_iso()
        # Preserve L7 dynamics fields across re-creation events.
        # Without this, a label update (or any re-create) would
        # reset the connection's strength / stability / access_count
        # — defeating the living-connection layer. Backfill any
        # still-missing fields so legacy records also pick up
        # defaults on next touch. One dict-update over the field list
        # keeps that list in one place, so a new field can't be dropped.
        _dyn_fields = ("strength", "stability", "last_activated", "access_count")
        tunnel.update({k: existing[k] for k in _dyn_fields if k in existing})
        initialize_dynamics_fields(tunnel)
        existing.clear()
        existing.update(tunnel)
        return existing
    # Brand-new tunnel — initialize dynamics from defaults.
    initialize_dynamics_fields(tunnel)
    tunnels.append(tunnel)
    return tunnel


def create_tunnel(
    source_wing: str,
    source_room: str,
    target_wing: str,
    target_room: str,
    label: str = "",
    source_drawer_id: str = None,
    target_drawer_id: str = None,
    kind: str = "explicit",
    config=None,
):
    """Create an explicit (symmetric) tunnel between two locations in the palace.

    Tunnels are undirected: ``create_tunnel(A, B)`` and ``create_tunnel(B, A)``
    resolve to the same canonical ID. A second call with the same endpoints
    updates the stored label (and drawer IDs, if provided) rather than
    creating a duplicate. Endpoints are compared **verbatim** — ``"my-wing"``
    and ``"my_wing"`` are distinct (see Note below).

    The ``source`` / ``target`` fields on the returned dict preserve the
    argument order the caller used, so callers can display it directionally
    if they like. The ID and dedup are symmetric.

    Args:
        source_wing: Wing of the source (e.g., "project_api").
        source_room: Room in the source wing.
        target_wing: Wing of the target (e.g., "project_database").
        target_room: Room in the target wing.
        label: Description of the connection.
        source_drawer_id: Optional specific drawer ID.
        target_drawer_id: Optional specific drawer ID.
        kind: Tunnel category — ``"explicit"`` (default, user-created link
            between real rooms) or ``"topic"`` (auto-generated cross-wing
            topical link where rooms are synthetic ``topic:<name>``
            identifiers). Preserved on the stored dict so readers can
            distinguish real-room traversals from topic connections.
        config: Optional ``MempalaceConfig`` selecting the palace and its
            tunnel sidecar. Explicit-path callers must pass the matching
            config instead of falling back to the ambient default palace.

    Returns:
        The stored tunnel dict.

    Raises:
        ValueError: if any wing or room is empty or non-string, or if an explicit
                    tunnel points to a nonexistent room.

    Note:
        Wing slugs are stored verbatim — passing ``"my-wing"`` and ``"my_wing"``
        produces two distinct tunnels (canonical IDs differ). Read-path helpers
        (``list_tunnels`` / ``follow_tunnels``) normalize both sides at compare
        time so legacy underscore data and explicit-flag hyphen data both
        match queries in either form.
    """
    source_wing = _require_name(source_wing, "source_wing")
    source_room = _require_name(source_room, "source_room")
    target_wing = _require_name(target_wing, "target_wing")
    target_room = _require_name(target_room, "target_room")

    # One MempalaceConfig() per call, reused by _get_tunnel_file /
    # _load_tunnels / _save_tunnels below: each instance re-reads its config
    # from disk.
    config = config or MempalaceConfig()

    # Validate room existence for explicit tunnels only. Use the verbatim wing
    # slugs here so the hyphen-preserving write path stays intact.
    if kind == "explicit":
        col = _get_collection(config)
        if not _check_room_exists(source_wing, source_room, col):
            raise ValueError(f"Source room '{source_room}' does not exist in wing '{source_wing}'")
        if not _check_room_exists(target_wing, target_room, col):
            raise ValueError(f"Target room '{target_room}' does not exist in wing '{target_wing}'")

    tunnel_id = _canonical_tunnel_id(source_wing, source_room, target_wing, target_room)

    tunnel = {
        "id": tunnel_id,
        "source": {"wing": source_wing, "room": source_room},
        "target": {"wing": target_wing, "room": target_room},
        "label": label,
        "kind": kind,
        "created_at": utc_now_iso(),
    }
    if source_drawer_id:
        tunnel["source"]["drawer_id"] = source_drawer_id
    if target_drawer_id:
        tunnel["target"]["drawer_id"] = target_drawer_id

    tunnel_file = _get_tunnel_file(config)
    batch = _active_tunnel_batch(tunnel_file)
    if batch is not None:
        # Inside tunnel_batch(): the batch already holds the lock and saves
        # on exit, so insert or update through the id index in O(1).
        tunnels = batch.load()
        stored = _upsert_tunnel(tunnels, batch.index.get(tunnel_id), tunnel)
        batch.index[tunnel_id] = stored
        batch.dirty = True
        # A copy, so a later update of the same id in this batch does not
        # rewrite a dict already handed back (per-call results are snapshots).
        return dict(stored)

    # Serialize the load → mutate → save cycle. Without this, two concurrent
    # create_tunnel calls can both read the same snapshot and the later
    # writer silently drops the earlier writer's tunnel.
    with mine_lock(tunnel_file):
        tunnels = _load_tunnels(config, for_write=True)
        existing = next((t for t in tunnels if _is_tunnel_record(t) and t["id"] == tunnel_id), None)
        stored = _upsert_tunnel(tunnels, existing, tunnel)
        _save_tunnels(tunnels, config)
    return stored


def list_tunnels(wing: str = None, config=None):
    """List all explicit tunnels, optionally filtered by wing.

    Returns tunnels where ``wing`` appears as either source or target
    (tunnels are symmetric, so either endpoint is a valid filter match).
    """
    norm_wing = _normalize_wing(wing)
    tunnels = _load_tunnels(config)
    if norm_wing:
        # Normalize stored wings too: older tunnels.json records hold the
        # underscore form (from the prior write-path normalization), while
        # newer records hold whatever the caller passed. Comparing
        # normalized-on-both-sides matches either.
        # ``t.get(k) or {}`` (not ``t.get(k, {})``) handles ``"source": null``
        # from a hand-edited file — ``.get`` defaults only on missing keys.
        tunnels = [
            t
            for t in tunnels
            if _normalize_wing((t.get("source") or {}).get("wing")) == norm_wing
            or _normalize_wing((t.get("target") or {}).get("wing")) == norm_wing
        ]
    return tunnels


def delete_tunnel(tunnel_id: str, config=None):
    """Delete an explicit tunnel by ID. Returns ``{"deleted": <id>}``.

    A row with this id goes even if its endpoints are unusable. Every other
    row stays, including rows the readers ignore.
    """
    config = config or MempalaceConfig()
    with mine_lock(_get_tunnel_file(config)):
        tunnels = _load_tunnels(config, for_write=True)
        remaining = [t for t in tunnels if not (isinstance(t, dict) and t.get("id") == tunnel_id)]
        if len(remaining) != len(tunnels):
            _save_tunnels(remaining, config)
    return {"deleted": tunnel_id}


def _merge_tunnels(dst: dict, src: dict) -> None:
    """Fold ``src`` into ``dst`` in place when two tunnels collapse onto the same
    canonical id after a re-key. Dynamics keep the stronger and more-recent
    signal so learned weights are not reset."""
    dst["strength"] = max(float(dst.get("strength", 1.0)), float(src.get("strength", 1.0)))
    dst["stability"] = max(float(dst.get("stability", 1.0)), float(src.get("stability", 1.0)))
    if recency_key(src.get("last_activated")) > recency_key(dst.get("last_activated")):
        dst["last_activated"] = src.get("last_activated")
    dst["access_count"] = int(dst.get("access_count", 0)) + int(src.get("access_count", 0))
    dst["updated_at"] = utc_now_iso()


def rekey_tunnel_wings(rename_map: dict, config=None) -> int:
    """Move entity/topic tunnel endpoints and canonical IDs after wing migration.

    Pure renames preserve all other fields. Only affected endpoint collisions
    merge dynamics; endpoints that become identical are removed. Returns the
    number of source records moved (including those merged or removed).
    """
    renames = {old: new for old, new in rename_map.items() if old != new}
    if not renames:
        return 0
    with mine_lock(_get_tunnel_file(config)):
        # Migration transforms storage, not the filtered traversal view. Keep
        # opaque non-dict values in place; they are not tunnel candidates.
        # Reject ambiguous dictionaries before changing any record, rather
        # than silently dropping them or guessing their endpoint identity.
        tunnels = list(_read_json_for_update(_get_tunnel_file(config), expect=list) or [])
        for index, tunnel in enumerate(tunnels):
            if isinstance(tunnel, dict) and not _is_tunnel_record(tunnel):
                raise OSError(
                    f"Ambiguous tunnel record at index {index} of {_get_tunnel_file(config)}; "
                    "refusing wing migration without changes"
                )
        groups = defaultdict(list)
        changed = 0
        removed = set()
        for index, tunnel in enumerate(tunnels):
            if not isinstance(tunnel, dict):
                continue
            source = dict(tunnel.get("source") or {})
            target = dict(tunnel.get("target") or {})
            moved = source.get("wing") in renames or target.get("wing") in renames
            if moved:
                changed += 1
                source["wing"] = renames.get(source.get("wing"), source.get("wing"))
                target["wing"] = renames.get(target.get("wing"), target.get("wing"))
                if (source.get("wing"), source.get("room")) == (
                    target.get("wing"),
                    target.get("room"),
                ):
                    removed.add(index)
                    continue
                tunnel["source"], tunnel["target"] = source, target
            # Compare endpoint identity even for legacy IDs/reversed endpoints.
            key = _canonical_tunnel_id(
                source.get("wing"), source.get("room"), target.get("wing"), target.get("room")
            )
            groups[key].append((index, tunnel, moved))
        for key, members in groups.items():
            if not any(moved for _, _, moved in members):
                continue
            members.sort(key=lambda member: member[2])
            index, survivor, _ = members[0]
            survivor["id"] = key
            for duplicate_index, other, _ in members[1:]:
                _merge_tunnels(survivor, other)
                removed.add(duplicate_index)
            tunnels[index] = survivor
        if changed:
            _save_tunnels([t for i, t in enumerate(tunnels) if i not in removed], config)
    return changed


def record_tunnel_traversal(tunnel_ids, config=None) -> int:
    """Potentiate the tunnels an agent just followed; returns how many.

    This is the only place a tunnel's ``access_count`` / ``strength`` rises,
    so a palace where nothing ever calls it shows every tunnel as never
    traversed. Best-effort: a lock or write failure is logged and the read
    that triggered it still returns.
    """
    wanted = {t for t in tunnel_ids if t}
    if not wanted:
        return 0
    touched = 0
    try:
        with mine_lock(_get_tunnel_file(config)):
            # Traversal is best-effort and must never quarantine or rewrite
            # unreadable state. A missing requested ID is a no-op, and rows the
            # readers ignore are written back unchanged.
            tunnel_file = _get_tunnel_file(config)
            with open(tunnel_file, "r", encoding="utf-8-sig") as source:
                tunnels = json.load(source)
            if not isinstance(tunnels, list):
                return 0
            for t in tunnels:
                if _is_tunnel_record(t) and t["id"] in wanted:
                    initialize_dynamics_fields(t)
                    potentiate(t)
                    touched += 1
            if touched:
                _save_tunnels(tunnels, config)
    except Exception:
        logger.debug("Recording tunnel traversal failed", exc_info=True)
        return 0
    return touched


def follow_tunnels(wing: str, room: str, col=None, config=None, record: bool = True):
    """Follow explicit tunnels from a room — returns connected drawers.

    Given a location (wing/room), finds all tunnels leading from or to it,
    and optionally fetches the connected drawer content. Following a tunnel
    is a traversal: unless ``record`` is off (a read-only server), each
    tunnel crossed is potentiated so navigation weights and the audit
    reflect real use.
    """
    # Fall back to raw ``wing`` so an empty/whitespace query string still
    # produces a value to compare with; ``_normalize_wing`` returns ``None``
    # for empty input. Stored wings are normalized on the read path so the
    # mempalace.yaml slug (underscore) and an explicit ``--wing`` slug
    # (verbatim) both resolve through the same comparison.
    norm_wing = _normalize_wing(wing) or wing
    tunnels = _load_tunnels(config)
    connections = []

    for t in tunnels:
        # ``or {}`` (not ``.get(k, {})``) handles ``"source": null`` from a
        # hand-edited file — ``.get`` defaults only on missing keys, not on
        # explicit ``null`` values.
        src = t.get("source") or {}
        tgt = t.get("target") or {}

        if _normalize_wing(src.get("wing")) == norm_wing and src.get("room") == room:
            connections.append(
                {
                    "direction": "outgoing",
                    "connected_wing": tgt["wing"],
                    "connected_room": tgt["room"],
                    "label": t.get("label", ""),
                    "drawer_id": tgt.get("drawer_id"),
                    "tunnel_id": t["id"],
                }
            )
        elif _normalize_wing(tgt.get("wing")) == norm_wing and tgt.get("room") == room:
            connections.append(
                {
                    "direction": "incoming",
                    "connected_wing": src["wing"],
                    "connected_room": src["room"],
                    "label": t.get("label", ""),
                    "drawer_id": src.get("drawer_id"),
                    "tunnel_id": t["id"],
                }
            )

    if not connections:
        logger.warning("No explicit tunnels found for %s/%s", wing, room)

    # If we have a collection, fetch drawer content for connected items
    if col and connections:
        drawer_ids = [c["drawer_id"] for c in connections if c.get("drawer_id")]
        if drawer_ids:
            try:
                results = col.get(ids=drawer_ids, include=["documents", "metadatas"])
                drawer_map = dict(zip(results["ids"], results["documents"]))
                for c in connections:
                    did = c.get("drawer_id")
                    if did and did in drawer_map:
                        c["drawer_preview"] = drawer_map[did][:300]
            except Exception:
                logger.debug("Drawer preview hydration failed", exc_info=True)

    if record and connections:
        record_tunnel_traversal([c["tunnel_id"] for c in connections], config)

    return connections


# =============================================================================
# TOPIC TUNNELS — auto-link wings that share confirmed TOPIC labels
# =============================================================================
# When two wings have one or more confirmed topics in common (e.g. both
# discuss "Angular" or "OpenAPI"), drop a symmetric tunnel between them.
# Topics come from the LLM-refined ``TOPIC`` bucket in the per-project
# ``entities.json`` and are persisted by wing in
# ``~/.mempalace/known_entities.json`` under ``topics_by_wing``.
#
# Tunnels are created via the existing ``create_tunnel`` API so they share
# storage and dedup with explicit tunnels. The room is a synthetic
# ``topic:<original-casing>`` identifier — the ``topic:`` prefix namespaces
# these tunnels away from literal folder-derived rooms so a wing with an
# auto-detected "Angular" folder room and a "shared topic: Angular" tunnel
# remain distinct at ``follow_tunnels`` / ``list_tunnels`` time. The prefix
# is also visible to any LLM scanning the tunnel list. The ``kind: "topic"``
# field on the stored dict gives callers a machine-readable discriminator.

TOPIC_ROOM_PREFIX = "topic:"


def _normalize_topic(name: str) -> str:
    """Lowercase + strip topics for case-insensitive overlap detection."""
    return str(name).strip().lower()


def topic_room(name: str) -> str:
    """Return the synthetic room identifier for a topic tunnel.

    Prefixing avoids collisions with literal folder-derived rooms of the
    same name (e.g. a wing that has both an "Angular" folder room and an
    "Angular" topic tunnel).
    """
    return f"{TOPIC_ROOM_PREFIX}{name}"


def compute_topic_tunnels(
    topics_by_wing: dict,
    min_count: int = 1,
    label_prefix: str = "shared topic",
    config=None,
) -> list[dict]:
    """Create tunnels for every pair of wings that share >= ``min_count`` topics.

    Args:
        topics_by_wing: ``{wing_name: [topic_name, ...]}`` mapping. Topic
            names are compared case-insensitively; the first observed
            casing is used for the tunnel room name.
        min_count: minimum number of overlapping topics required to drop
            any tunnel between a wing pair. ``1`` means a single shared
            topic is enough; bumping to e.g. ``2`` requires multiple
            overlaps and filters out coincidental single-topic links.
        label_prefix: human-readable string prefixed to the tunnel label.

    Returns:
        List of tunnel dicts as returned by ``create_tunnel`` — one per
        (wing_a, wing_b, topic) triple that crossed the threshold. A
        wing-pair below ``min_count`` produces no tunnels at all (not
        even for its single shared topic).

    No-op semantics:
      - empty/None ``topics_by_wing`` returns ``[]``.
      - wings whose topic list is empty are skipped.
      - ``min_count <= 0`` is clamped to 1.
    """
    if not topics_by_wing:
        return []

    min_count = max(1, int(min_count))

    # Build a normalized-topic -> first-seen casing map per wing so we
    # preserve display casing while still doing case-insensitive overlap.
    wing_topics: dict[str, dict[str, str]] = {}
    for wing, names in topics_by_wing.items():
        if not isinstance(wing, str) or not wing.strip():
            continue
        if not isinstance(names, (list, tuple)):
            continue
        bucket: dict[str, str] = {}
        for n in names:
            if not isinstance(n, str):
                continue
            key = _normalize_topic(n)
            if not key:
                continue
            bucket.setdefault(key, n.strip())
        if bucket:
            # Auto-generated topic tunnels normalize the wing key so repeated
            # mining runs with mixed slug forms (``my-wing`` vs ``my_wing``)
            # produce one canonical record, not two parallel ones. User-issued
            # ``create_tunnel`` calls (e.g. via MCP) preserve verbatim slugs;
            # only this auto-generation path canonicalizes the key.
            wing_topics[normalize_wing_name(wing.strip())] = bucket

    wings = sorted(wing_topics.keys())
    created: list[dict] = []
    # One load and one save for the whole pass, not one per tunnel.
    with tunnel_batch(config):
        for i, wa in enumerate(wings):
            topics_a = wing_topics[wa]
            for wb in wings[i + 1 :]:
                topics_b = wing_topics[wb]
                shared_keys = set(topics_a.keys()) & set(topics_b.keys())
                if len(shared_keys) < min_count:
                    continue
                # Stable sort for deterministic tunnel ordering across runs.
                for key in sorted(shared_keys):
                    # Prefer the casing from whichever wing sorts first — both
                    # are valid; this just keeps the displayed room consistent.
                    topic_name = topics_a[key] if topics_a[key] else topics_b[key]
                    room = topic_room(topic_name)
                    tunnel = create_tunnel(
                        source_wing=wa,
                        source_room=room,
                        target_wing=wb,
                        target_room=room,
                        label=f"{label_prefix}: {topic_name}",
                        kind="topic",
                        config=config,
                    )
                    created.append(tunnel)
    return created


def topic_tunnels_for_wing(
    wing: str,
    topics_by_wing: dict,
    min_count: int = 1,
    label_prefix: str = "shared topic",
    config=None,
) -> list[dict]:
    """Compute topic tunnels involving a single wing.

    Used by the miner to incrementally update tunnels for the wing that
    just finished mining without recomputing pairs that don't involve it.
    Returns the list of tunnels created or refreshed.
    """
    if not topics_by_wing or not isinstance(wing, str) or not wing.strip():
        return []

    # Canonicalize the lookup key so a hyphenated arg still finds an
    # underscore-normalized entry (and vice versa). ``compute_topic_tunnels``
    # canonicalizes the keys it writes, so callers can pass either form.
    wing = normalize_wing_name(wing.strip())
    own = topics_by_wing.get(wing)
    if own is None:
        # Fallback: caller may have built ``topics_by_wing`` with verbatim
        # keys (unusual but allowed). Try every entry, normalized, before
        # giving up.
        for k, v in topics_by_wing.items():
            if isinstance(k, str) and normalize_wing_name(k.strip()) == wing:
                own = v
                break
    if not isinstance(own, (list, tuple)) or not own:
        return []

    # Restrict the pair-wise computation to (wing, other) pairs only by
    # building a 2-wing slice for each other wing. Reusing
    # ``compute_topic_tunnels`` keeps the threshold and casing logic in
    # one place.
    created: list[dict] = []
    # One batch across every per-pair call; each nested compute_topic_tunnels
    # batch reuses this one instead of saving per other wing.
    with tunnel_batch(config):
        for other, other_topics in topics_by_wing.items():
            if not isinstance(other, str) or not other.strip():
                continue
            if normalize_wing_name(other.strip()) == wing:
                continue
            if not isinstance(other_topics, (list, tuple)) or not other_topics:
                continue
            slice_map = {wing: list(own), other: list(other_topics)}
            created.extend(
                compute_topic_tunnels(
                    slice_map,
                    min_count=min_count,
                    label_prefix=label_prefix,
                    config=config,
                )
            )
    return created


ENTITY_TUNNEL_MIN_COUNT = 3
ENTITY_TUNNEL_MAX_PER_WING = 25
# An entity present in more wings than this share of all wings (and in more
# than ENTITY_TUNNEL_UBIQUITY_MIN_WINGS) is vocabulary, not a link: ``Server``
# shows up in every project, ``block_num`` in the two chain-indexer ones.
ENTITY_TUNNEL_UBIQUITY_SHARE = 0.25
ENTITY_TUNNEL_UBIQUITY_MIN_WINGS = 3


def entity_tunnel_candidates(hallways: list, min_count: int = ENTITY_TUNNEL_MIN_COUNT) -> dict:
    """``{entity: {wing_norm: (display_wing, strength)}}`` for entities in ≥2 wings.

    Strength is the entity's strongest hallway co-occurrence in that wing.
    Left out: generic tokens (``content``, ``WebFetch``, ``compose.yml``),
    entities below ``min_count`` in a wing, and ubiquitous entities — present
    in more than a quarter of all wings (and in more than three). A tunnel
    on any of them links nothing.

    Spellings of one entity merge under :func:`canonical_spelling`
    (``ChatStore.swift`` / ``ChatStore`` → ``ChatStore``, ``src/main.zig`` /
    ``main.zig`` → ``src/main.zig``),
    resolved across every wing the same way the hallway miner resolves them
    inside one. Two files that only share a basename (``src/models/user.py``
    in one wing, ``tests/fixtures/user.py`` in another) are two entities: a
    tunnel between them would link unrelated code.
    """
    from .hallways import (
        _spelling_clusters,
        canonical_spelling,
        entity_spelling_key,
        hallway_count,
        is_generic_entity,
    )

    def usable(ent) -> bool:
        return isinstance(ent, str) and bool(ent.strip()) and not is_generic_entity(ent)

    spellings_by_base: dict = defaultdict(set)
    for h in hallways:
        if isinstance(h, dict):
            for ent in (h.get("entity_a"), h.get("entity_b")):
                if usable(ent):
                    spellings_by_base[entity_spelling_key(ent)].add(ent)
    canonical: dict = {}
    for spellings in spellings_by_base.values():
        for cluster in _spelling_clusters(sorted(spellings)):
            name = canonical_spelling(cluster)
            for spelling in cluster:
                canonical[spelling] = name

    by_key: dict = {}
    for h in hallways:
        if not isinstance(h, dict):
            continue
        h_wing = h.get("wing")
        if not isinstance(h_wing, str) or not h_wing.strip():
            continue
        wing_norm = normalize_wing_name(h_wing.strip())
        # A record without a count is hand-made or legacy; it passes the bar.
        count = hallway_count(h, default=min_count)
        for ent_key in ("entity_a", "entity_b"):
            ent = h.get(ent_key)
            if not usable(ent):
                continue
            key = canonical.get(ent)
            if key is None:
                continue  # an ambiguous name: it identifies no single file
            wings = by_key.setdefault(key, {})
            prev = wings.get(wing_norm)
            if prev is None or count > prev[1]:
                wings[wing_norm] = (h_wing, count)
    all_wings = {
        normalize_wing_name(str(h.get("wing")).strip())
        for h in hallways
        if isinstance(h, dict) and h.get("wing")
    }
    ubiquity_cap = max(
        ENTITY_TUNNEL_UBIQUITY_MIN_WINGS, int(len(all_wings) * ENTITY_TUNNEL_UBIQUITY_SHARE)
    )
    out = {}
    for key, wings in by_key.items():
        if len(wings) > ubiquity_cap:
            continue
        strong = {w: v for w, v in wings.items() if v[1] >= min_count}
        if len(strong) >= 2:
            out[key] = strong
    return out


def entity_tunnels_for_wing(
    wing: str,
    hallways: list,
    label_prefix: str = "shared entity",
    config=None,
    min_count: int = ENTITY_TUNNEL_MIN_COUNT,
    max_per_wing: int = ENTITY_TUNNEL_MAX_PER_WING,
) -> list:
    """Compute entity tunnels involving a single wing.

    An entity tunnel bridges two wings when the same entity (person,
    project, concept, interest) appears in within-wing hallways of both.
    This is the architectural counterpart to ``topic_tunnels_for_wing`` —
    same storage path (``create_tunnel`` → ``~/.mempalace/tunnels.json``),
    same dedup, same listing API — but the substrate is hallway records
    rather than raw topic words. See v4 architecture doc, Wing →
    Drawer-entities → Hallway → Tunnel.

    Endpoints use the synthetic room id ``entity:<name>`` (mirrors
    ``topic:<slug>``) so they can't collide with literal folder-derived
    rooms of the same name. Casing of the entity is preserved.

    Topic tunnels are NOT replaced — both systems coexist for one release
    cycle while entity tunnels prove out. Deprecation is a separate PR.
    """
    if not hallways or not isinstance(wing, str) or not wing.strip():
        return []

    wing_norm = normalize_wing_name(wing.strip())
    candidates = entity_tunnel_candidates(hallways, min_count=min_count)
    if not candidates:
        return []

    # The cap counts links, not entities: an entity shared by five wings is
    # four links from this one, and capping entity names let a wing exceed
    # its budget several times over. Each (entity, other wing) link ranks by
    # its weaker side; ties break on the names so tunnels.json stays
    # diff-able across runs.
    links = []
    for entity, wings_for_entity in candidates.items():
        own = wings_for_entity.get(wing_norm)
        if own is None:
            continue
        for other_norm, other in wings_for_entity.items():
            if other_norm != wing_norm:
                links.append((-min(own[1], other[1]), entity, other_norm))
    links.sort()

    created: list = []
    # One load and one save for the whole pass, not one per tunnel.
    with tunnel_batch(config):
        for _, entity, other_norm in links[: max(0, max_per_wing)]:
            wings_for_entity = candidates[entity]
            room = f"entity:{entity}"
            tunnel = create_tunnel(
                source_wing=wings_for_entity[wing_norm][0],
                source_room=room,
                target_wing=wings_for_entity[other_norm][0],
                target_room=room,
                label=f"{label_prefix}: {entity}",
                kind="entity",
                config=config,
            )
            created.append(tunnel)
    return created
