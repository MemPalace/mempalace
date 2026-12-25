"""Small search helpers with no storage or embedding imports.

``mempalace.layers`` needs these on the wake-up path. Importing them from
``mempalace.searcher`` would load the backend stack.
"""

import math
import os
import time
from typing import Optional


def _first_or_empty(results, key: str) -> list:
    """Return the first inner list of a query result field, or [].

    Accepts both the typed :class:`QueryResult` (attribute access) and the
    pre-typed chroma dict shape; this polymorphism is retained so test mocks
    still work and callers mid-migration do not crash. When no queries
    returned hits the outer list may be empty, and indexing ``[0]`` would raise.
    """
    outer = getattr(results, key, None) if not isinstance(results, dict) else results.get(key)
    if not outer:
        return []
    return outer[0] or []


_KNOWN_WINGS_TTL = 30.0
_known_wings_cache: dict = {}


def _chroma_stamp(palace_path):
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    stamps = []
    for path in (db_path, db_path + "-wal"):
        try:
            st = os.stat(path)
        except OSError:
            stamps.append(None)
        else:
            stamps.append((st.st_mtime_ns, st.st_size))
    return tuple(stamps)


def _cached_wings(key, stamp, read) -> frozenset:
    now = time.monotonic()
    hit = _known_wings_cache.get(key)
    if hit is not None and hit[1] == stamp and now - hit[0] < _KNOWN_WINGS_TTL:
        return hit[2]
    try:
        names = frozenset(read() or ())
    except Exception:
        names = frozenset()
    _known_wings_cache[key] = (now, stamp, names)
    return names


def chroma_known_wings(palace_path: str) -> frozenset:
    """:func:`known_wings` for a Chroma palace, read without opening it."""
    from .backends.chroma_sqlite import sqlite_wing_names

    return _cached_wings(
        ("chroma", palace_path),
        _chroma_stamp(palace_path),
        lambda: sqlite_wing_names(palace_path),
    )


def known_wings(col) -> frozenset:
    """The wing names ``col``'s palace holds drawers under.

    One metadata read, as ``list_wings`` does: Chroma's from the sqlite
    metadata index, a backend with metadata facets from ``facet_counts``.
    Kept for 30 seconds, and for Chroma until the database changes, so a hot
    path does not pay a read per query. Empty when neither read is available,
    which leaves ``wing_aliases`` to the spellings it derives.
    """
    if col is None:
        return frozenset()
    inner = getattr(col, "_inner", col)
    palace_path = getattr(inner, "_palace_path", None)
    from .backends.chroma import ChromaCollection, ChromaRecentReader

    if isinstance(inner, (ChromaCollection, ChromaRecentReader)):
        if isinstance(palace_path, str):
            return chroma_known_wings(palace_path)
        return frozenset()
    capabilities = getattr(getattr(inner, "_backend", None), "capabilities", None)
    if not isinstance(capabilities, (set, frozenset)):
        return frozenset()
    if "supports_metadata_facets" not in capabilities:
        return frozenset()
    key = (type(inner).__name__, palace_path if isinstance(palace_path, str) else id(inner))
    return _cached_wings(key, None, lambda: inner.facet_counts("wing", limit=10_000))


def palace_wing_aliases(wing: str, col=None, known=None) -> list:
    """``wing_aliases`` for ``wing``, with ``col``'s stored wing names
    (or ``known``, when the caller already has them)."""
    from .config import wing_aliases

    return wing_aliases(wing, known_wings(col) if known is None else known)


_STRUCTURAL_FILTER_KEYS = ("wing", "room", "source_file")


def metadata_filter_clauses(metadata_filter, explicit_keys=()) -> list:
    """Validate a ``metadata_filter`` and split it into one clause per key.

    ``metadata_filter`` is the caller's own metadata constraint — anything the
    structural ``wing``/``room``/``source_file`` arguments do not express
    (``{"corridor": "c1", "status": {"$ne": "retired"}}``). Each key becomes
    its own single-key clause so the caller can merge them with the structural
    clauses.

    Raises ``ValueError`` for a shape ChromaDB would reject or silently
    answer differently from :func:`mempalace.backends._filters.matches_where`:

    * not a dict, or a key that is not a non-empty string;
    * an operator key (``$and``, ``$or``, ...) — the filter is a mapping of
      metadata keys, and ``$and`` is how ``build_where_filter`` merges
      clauses itself;
    * a key that collides with an explicit structural filter, which would
      silently override it;
    * an empty operand dict, or one holding more than one operator
      (``{"$gte": 2020, "$lte": 2025}``);
    * ``$in`` / ``$nin`` without a non-empty list operand, or with values of
      more than one type;
    * an operator other than ``$eq``, ``$ne``, ``$in``, ``$nin``, ``$gt``,
      ``$gte``, ``$lt`` and ``$lte`` (``$contains`` included: ChromaDB does
      not match substrings of a stored string);
    * a range operand that is not a number (``{"date": {"$gte": "2026-01-01"}}``);
    * any other value that is not a string, boolean, finite float or signed
      64-bit integer.

    An empty or ``None`` filter yields no clauses.
    """
    if metadata_filter is None:
        return []
    if not isinstance(metadata_filter, dict):
        raise ValueError(
            "metadata_filter must be a dict of metadata keys to values, "
            f"got {type(metadata_filter).__name__}"
        )
    clauses = []
    for key, value in metadata_filter.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"metadata_filter keys must be non-empty strings, got {key!r}")
        if key.startswith("$"):
            raise ValueError(
                f"metadata_filter key {key!r} is an operator; pass metadata keys "
                "(build_where_filter merges them with $and)"
            )
        if key in explicit_keys:
            raise ValueError(f"metadata_filter key {key!r} collides with the explicit {key} filter")
        clauses.append({key: _validated_metadata_operand(key, value)})
    return clauses


_EQUALITY_OPERATORS = ("$eq", "$ne")
_LIST_OPERATORS = ("$in", "$nin")
_RANGE_OPERATORS = ("$gt", "$gte", "$lt", "$lte")


def _metadata_scalar_type(label: str, value) -> type:
    """The metadata type of ``value``; ``ValueError`` when it cannot be compared."""
    # ``bool`` first: it is a subclass of ``int``.
    for kind in (bool, int, float, str):
        if isinstance(value, kind):
            break
    else:
        raise ValueError(f"{label} needs a string, number or boolean, got {value!r}")
    if kind is float and not math.isfinite(value):
        raise ValueError(f"{label} needs a finite number, got {value!r}")
    if kind is int and not -(2**63) <= value < 2**63:
        raise ValueError(f"{label} needs a signed 64-bit integer, got {value!r}")
    return kind


def _validated_metadata_operand(key: str, value):
    """``value``, or its single-operator dict, checked against the filter rules."""
    if not isinstance(value, dict):
        _metadata_scalar_type(f"metadata_filter[{key!r}]", value)
        return value
    if not value:
        raise ValueError(f"metadata_filter[{key!r}] is an empty operator dict")
    if len(value) > 1:
        raise ValueError(
            f"metadata_filter[{key!r}] allows one operator per key, got {sorted(value)}"
        )
    op, operand = next(iter(value.items()))
    supported = (*_EQUALITY_OPERATORS, *_LIST_OPERATORS, *_RANGE_OPERATORS)
    if op not in supported:
        raise ValueError(
            f"metadata_filter[{key!r}] operator {op!r} is not supported; "
            f"use one of {', '.join(supported)}"
        )
    label = f"metadata_filter[{key!r}]{op}"
    if op in _LIST_OPERATORS:
        if not isinstance(operand, list) or not operand:
            raise ValueError(f"{label} needs a non-empty list of values")
        if len({_metadata_scalar_type(label, item) for item in operand}) > 1:
            raise ValueError(f"{label} needs values of one type, got {operand!r}")
    elif _metadata_scalar_type(label, operand) in (bool, str) and op in _RANGE_OPERATORS:
        raise ValueError(f"{label} compares numbers only, got {operand!r}")
    return {op: operand}


def build_where_filter(
    wing: str = None,
    room: str = None,
    source_file: str = None,
    col=None,
    known=None,
    metadata_filter: Optional[dict] = None,
) -> dict:
    """Build a ChromaDB where filter from optional wing/room/source_file.

    ChromaDB needs a ``$and`` only when ≥2 clauses are present; a single
    clause is returned bare and zero clauses yield an empty filter. A wing
    matches every spelling its project was filed under (``wing_aliases``),
    including the stored wings of ``col``'s palace (or ``known``) that slug
    to it.

    ``metadata_filter`` is an optional caller-supplied metadata constraint
    (see :func:`metadata_filter_clauses`). Its keys become additional clauses
    merged with the structural ones under the same rules: zero clauses yield
    ``{}``, one clause is returned bare, and two or more go under one ``$and``
    — a singleton ``$and`` is never emitted, because some engines reject it.
    A key that collides with an explicit ``wing``/``room``/``source_file``
    argument raises ``ValueError`` instead of silently overriding it, and so
    does an unusable operand (``$in``/``$nin`` without a non-empty list).

    Missing-key semantics are ChromaDB's and are shared by
    :func:`mempalace.backends._filters.matches_where`, which is how backends
    without a metadata index evaluate the same filter: ``$ne`` and ``$nin``
    *match* a row that does not carry the key at all, while bare equality,
    ``$eq``, ``$in`` and the range operators do not.
    """
    explicit = {
        "wing": wing,
        "room": room,
        "source_file": source_file,
    }
    clauses = []
    if wing:
        clauses.append({"wing": {"$in": palace_wing_aliases(wing, col, known)}})
    if room:
        clauses.append({"room": room})
    if source_file:
        clauses.append({"source_file": source_file})
    clauses.extend(
        metadata_filter_clauses(
            metadata_filter,
            tuple(key for key in _STRUCTURAL_FILTER_KEYS if explicit[key]),
        )
    )
    if not clauses:
        return {}
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def _distance_to_similarity(distance, metric: str = "cosine") -> float:
    """Map a backend-reported ``distance`` to a [0, 1]-ish similarity.

    The backend contract for the ``distances`` field is *lower = closer*
    regardless of metric (RFC 001, backend metric declaration), so every
    mapping here is monotonic decreasing in ``distance``. The output stays
    bounded so it is
    commensurable with the min-max-normalized BM25 term in
    :func:`_hybrid_rank`.

    * ``cosine`` — distance ∈ [0, 2], 0 = identical: ``max(0, 1 - d)``.
    * ``l2`` — Chroma's squared Euclidean ∈ [0, ∞): ``1 / (1 + d)`` (1 at
      d=0, →0 as d→∞).
    * ``ip`` — Chroma's ``1 - dot`` (lower = closer), unbounded for
      non-unit vectors: logistic squash ``1 / (1 + e^d)``. Only legacy Chroma
      palaces created with ``hnsw:space=ip`` use it; pgvector, qdrant,
      sqlite_exact and milvus report cosine.

    ``distance is None`` (vector-unknown, e.g. a BM25-only candidate) maps to
    0.0 so the candidate scores on its BM25 contribution alone.
    """
    if distance is None:
        return 0.0
    m = (metric or "cosine").lower()
    if m == "l2":
        return 1.0 / (1.0 + max(0.0, distance))
    if m == "ip":
        # Clamp the exponent so a large positive distance can't overflow.
        return 1.0 / (1.0 + math.exp(min(60.0, distance)))
    # Cosine is the default metric.
    return max(0.0, 1.0 - distance)


def _cosine_scale_distance(distance: float, metric: str = "cosine") -> float:
    """Express a backend ``distance`` on the cosine scale (0 = identical, 2 = opposite).

    ``max_distance`` is documented on the cosine scale, so a cutoff means the
    same thing whatever metric the collection declares. Distances follow
    Chroma's conventions: ``l2`` is squared Euclidean, ``ip`` is ``1 - dot``.
    For unit-length embeddings, which every in-tree embedder produces,
    squared ``l2`` is ``2 * cos_dist`` and ``ip`` already equals ``cos_dist``.
    """
    m = (metric or "cosine").lower()
    if m == "l2":
        return distance / 2.0
    return distance


def _boosted_cosine_distance(distance: float, boost: float, metric: str = "cosine") -> float:
    """A closet-boosted distance on the cosine scale, clamped to ``[0, 2]``.

    Without the clamp a boost larger than the distance goes negative and
    sorts the best hybrid matches last.
    """
    return max(0.0, min(2.0, _cosine_scale_distance(distance, metric) - boost))


def _metric_scale_distance(distance: float, metric: str = "cosine") -> float:
    """Inverse of :func:`_cosine_scale_distance`: a cosine-scale distance back
    on ``metric``'s own scale."""
    m = (metric or "cosine").lower()
    if m == "l2":
        return distance * 2.0
    return distance


def _metric_for_collection(col) -> str:
    """Resolve a collection's declared distance metric, defaulting to cosine.

    Reads the ``distance_metric`` exposed by the backend collection (the
    RFC 001 backend metric declaration). ``EmbeddingCollection`` delegates the
    attribute to its inner collection; legacy Chroma palaces report their
    actual ``hnsw:space``.
    Any failure falls back to ``"cosine"`` — the value all in-tree backends
    use and the only metric MemPalace created palaces with historically.
    """
    try:
        metric = getattr(col, "distance_metric", "cosine")
    except Exception:
        return "cosine"
    metric = str(metric or "cosine").lower()
    return metric if metric in ("cosine", "l2", "ip") else "cosine"
