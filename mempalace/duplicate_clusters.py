"""Read-only discovery of near-duplicate logical drawers."""

from .metadata_types import is_bookkeeping
from .search_util import (
    _cosine_scale_distance,
    _first_or_empty,
    _metric_for_collection,
    build_where_filter,
)

DEFAULT_THRESHOLD = 0.15
FIND_DUPLICATES_INITIAL_K = 32
FIND_DUPLICATES_MAX_NEIGHBORS = 512
FIND_DUPLICATES_SCAN_LIMIT = 500
_SCAN_BATCH_SIZE = 128
_VECTOR_BATCH_SIZE = 64
_VECTOR_CAPABILITIES = {"supports_embeddings_out", "supports_embeddings_passthrough"}


class DuplicateVectorsUnavailableError(RuntimeError):
    """Stored vectors cannot be read or queried by this duplicate audit."""


def _field(result, name):
    return result.get(name) if isinstance(result, dict) else getattr(result, name, None)


def _logical_drawer_id(row_id, metadata):
    metadata = metadata if isinstance(metadata, dict) else {}
    for key in ("parent_drawer_id", "parent_entry_id"):
        parent_id = metadata.get(key)
        if isinstance(parent_id, str) and parent_id.strip():
            return parent_id
    return row_id


def _fetch_duplicate_rows(col, where):
    rows = []
    offset = 0
    while offset < FIND_DUPLICATES_SCAN_LIMIT:
        limit = min(_SCAN_BATCH_SIZE, FIND_DUPLICATES_SCAN_LIMIT - offset)
        batch = col.get(
            where=where,
            include=["documents", "metadatas"],
            limit=limit,
            offset=offset,
        )
        ids = _field(batch, "ids") or []
        documents = _field(batch, "documents") or [None] * len(ids)
        metadatas = _field(batch, "metadatas") or [{}] * len(ids)
        for row_id, document, metadata in zip(ids, documents, metadatas):
            metadata = metadata if isinstance(metadata, dict) else {}
            if is_bookkeeping(metadata, row_id):
                continue
            rows.append(
                {
                    "row_id": row_id,
                    "document": document,
                    "logical_id": _logical_drawer_id(row_id, metadata),
                }
            )
        offset += len(ids)
        if len(ids) < limit:
            return rows, offset, False

    # One IDs-only lookahead distinguishes an exact fit from an oversized scope.
    extra = col.get(where=where, include=[], limit=1, offset=offset)
    return rows, offset, bool(_field(extra, "ids"))


def _represent_logical_drawers(rows):
    by_logical = {}
    row_to_logical = {}
    for item in rows:
        row_to_logical[item["row_id"]] = item["logical_id"]
        document = item.get("document") or ""
        if not document:
            continue
        current = by_logical.get(item["logical_id"])
        if current is None or len(document) > len(current.get("document") or ""):
            by_logical[item["logical_id"]] = item
    return list(by_logical.values()), row_to_logical


def _stored_vectors(col, row_ids):
    try:
        batch = col.get(ids=row_ids, include=["embeddings"])
    except (NotImplementedError, TypeError) as exc:
        raise DuplicateVectorsUnavailableError("Backend cannot fetch stored vectors") from exc
    embeddings = _field(batch, "embeddings")
    if embeddings is None:
        raise DuplicateVectorsUnavailableError("Missing stored vectors for duplicate audit")
    by_id = {
        row_id: list(vector)
        for row_id, vector in zip(_field(batch, "ids") or [], embeddings)
        if vector is not None and len(vector)
    }
    if any(row_id not in by_id for row_id in row_ids):
        raise DuplicateVectorsUnavailableError("Missing stored vectors for duplicate audit")
    return by_id


def _component_root(parent, node):
    while parent[node] != node:
        parent[node] = parent[parent[node]]
        node = parent[node]
    return node


def _component_union(parent, a, b):
    root_a = _component_root(parent, a)
    root_b = _component_root(parent, b)
    if root_a != root_b:
        parent[root_b] = root_a


def find_duplicate_clusters(
    col,
    *,
    wing=None,
    room=None,
    threshold=DEFAULT_THRESHOLD,
    max_clusters=None,
    initial_k=FIND_DUPLICATES_INITIAL_K,
    max_neighbors=FIND_DUPLICATES_MAX_NEIGHBORS,
):
    """Return read-only connected components of near-duplicate logical drawers.

    Candidate rows are fetched through the backend interface and collapsed by
    ``parent_drawer_id`` (or legacy ``parent_entry_id``) before clustering, so
    chunks from the same logical drawer never duplicate each other. The longest
    chunk's stored vector is queried against any chunk in scope.
    Neighbor search grows K while the boundary result is still under
    ``threshold`` and stops at ``min(physical_rows, max_neighbors)``.
    """
    threshold = float(threshold)
    if not 0 <= threshold <= 2:
        raise ValueError("threshold must be between 0 and 2")
    capabilities = getattr(getattr(col, "_backend", None), "capabilities", None)
    if isinstance(capabilities, (set, frozenset)) and not _VECTOR_CAPABILITIES <= capabilities:
        raise DuplicateVectorsUnavailableError("Backend cannot fetch and query stored vectors")
    metric = _metric_for_collection(col)
    if max_clusters is not None:
        max_clusters = int(max_clusters)
    where = build_where_filter(wing, room, col=col) or None
    rows, physical_rows, scan_truncated = _fetch_duplicate_rows(col, where=where)
    neighbor_bound = min(physical_rows, int(max_neighbors), FIND_DUPLICATES_MAX_NEIGHBORS)
    params = {
        "wing": wing,
        "room": room,
        "threshold": threshold,
        "max_clusters": max_clusters,
        "initial_k": int(initial_k),
        "neighbor_bound": neighbor_bound,
        "physical_rows_scanned": physical_rows,
        "scan_limit": FIND_DUPLICATES_SCAN_LIMIT,
    }
    if scan_truncated:
        # The backend query API cannot restrict the index to the scanned IDs.
        return {
            "clusters": [],
            "params": params,
            "truncated": True,
            "truncation_reasons": ["scan_limit"],
            "hint": "Narrow the audit with a wing or room filter.",
        }

    candidates, row_to_logical = _represent_logical_drawers(rows)
    if len(candidates) < 2 or neighbor_bound < 2:
        return {"clusters": [], "params": params}

    parent = {item["logical_id"]: item["logical_id"] for item in candidates}
    edges = {}
    initial_k = max(2, int(initial_k))
    neighbor_truncated = False
    vectors = {}

    for index, item in enumerate(candidates):
        if index % _VECTOR_BATCH_SIZE == 0:
            batch = candidates[index : index + _VECTOR_BATCH_SIZE]
            vectors = _stored_vectors(col, [candidate["row_id"] for candidate in batch])
        query_id = item["logical_id"]
        k = min(initial_k, neighbor_bound)
        while True:
            try:
                results = col.query(
                    query_embeddings=[vectors[item["row_id"]]],
                    n_results=k,
                    include=["distances"],
                    where=where,
                )
            except (NotImplementedError, TypeError) as exc:
                raise DuplicateVectorsUnavailableError(
                    "Backend cannot query stored vectors"
                ) from exc
            result_ids = _first_or_empty(results, "ids")
            distances = [
                _cosine_scale_distance(float(distance), metric)
                for distance in _first_or_empty(results, "distances")
            ]
            for neighbor_row_id, distance in zip(result_ids, distances):
                neighbor_id = row_to_logical.get(neighbor_row_id)
                if neighbor_id is None or neighbor_id == query_id or not distance < threshold:
                    continue
                a, b = sorted((query_id, neighbor_id))
                previous = edges.get((a, b))
                if previous is None or distance < previous:
                    edges[(a, b)] = distance
                if neighbor_id not in parent:
                    parent[neighbor_id] = neighbor_id
                _component_union(parent, query_id, neighbor_id)

            if len(distances) < k or not distances[-1] < threshold:
                break
            if k < neighbor_bound:
                k = min(neighbor_bound, k * 2)
                continue
            neighbor_truncated |= neighbor_bound < physical_rows
            break

    components = {}
    for (a, b), distance in sorted(edges.items()):
        root = _component_root(parent, a)
        drawer_ids, pairs = components.setdefault(root, (set(), []))
        drawer_ids.update((a, b))
        pairs.append({"a": a, "b": b, "distance": distance})

    clusters = [
        {"drawer_ids": sorted(drawer_ids), "pairs": pairs, "size": len(drawer_ids)}
        for drawer_ids, pairs in components.values()
    ]
    clusters.sort(key=lambda cluster: (-cluster["size"], cluster["drawer_ids"]))
    reasons = ["neighbor_limit"] if neighbor_truncated else []
    if max_clusters is not None:
        max_clusters = max(0, max_clusters)
        if len(clusters) > max_clusters:
            reasons.append("max_clusters")
        clusters = clusters[:max_clusters]

    result = {"clusters": clusters, "params": params}
    if reasons:
        result["truncated"] = True
        result["truncation_reasons"] = reasons
    return result
