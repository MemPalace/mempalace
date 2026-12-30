"""Rust exact-vector backend for MemPalace.

High-performance native backend powered by crates/mempalace-core and PyO3.
Stores data in the same sqlite_exact.sqlite3 database as SQLiteExactBackend,
with one contiguous Rust-owned matrix. Complex filters and embedding returns
use a read-only NumPy view. The Python backend also works without the extension.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from typing import Any, Optional

from ..stored_text import encode_filter
from ._numpy import np
from .base import (
    DimensionMismatchError,
    QueryResult,
    _IncludeSpec,
)
from .sqlite_exact import (
    _DB_FILENAME,
    SQLiteExactBackend,
    SQLiteExactCollection,
    _as_vector_array,
    _cosine_distances,
    _SnapshotChanged,
    _VectorFacets,
)

logger = logging.getLogger(__name__)

_NORM_SCRATCH_BYTES = 512 * 1024

try:
    from ..mempalace_core_rs import NativeVectorIndex as _NativeVectorIndex
except (ImportError, ValueError):
    try:
        from mempalace_core_rs import NativeVectorIndex as _NativeVectorIndex
    except (ImportError, ValueError):
        _NativeVectorIndex = None


class _NativeIds:
    """Resolve just the selected IDs without copying all the Rust strings."""

    def __init__(self, index):
        self.index = index

    def __len__(self):
        return self.index.len()

    def __getitem__(self, row):
        return self.index.id_at(int(row))


@dataclass
class _NativeSnapshot:
    version: tuple
    index: Any
    view: Optional[tuple] = None


def _numpy_view(index):
    matrix = np.asarray(index)
    if (
        matrix.base is not index
        or matrix.flags.writeable
        or not matrix.flags.c_contiguous
        or matrix.dtype != np.float32
        or matrix.shape != (index.len(), index.dim())
    ):
        raise ValueError("expected a read-only float32 view of the native index")
    # Match linalg.norm(axis=1) on real float32 rows. Reuse one bounded
    # scratch array even for the last, partial batch. Otherwise the changing
    # tail size can leave a new large malloc allocation behind after writes.
    norms = np.empty(len(matrix), dtype=np.float32)
    row_bytes = matrix.shape[1] * matrix.itemsize
    rows = max(1, _NORM_SCRATCH_BYTES // max(1, row_bytes))
    scratch = np.empty_like(matrix[:rows])
    for start in range(0, len(matrix), rows):
        batch = matrix[start : start + rows]
        squares = scratch[: len(batch)]
        out = norms[start : start + rows]
        np.multiply(batch, batch, out=squares)
        np.add.reduce(squares, axis=1, out=out)
        np.sqrt(out, out=out)
    return _NativeIds(index), matrix, norms, _VectorFacets.from_columns(index.filter_columns())


class _NativeUnavailable(Exception):
    """Leave the native cursor before entering the Python fallback."""


def _native_wings(where) -> Optional[tuple]:
    """The wings a native query keeps: ``()`` for all, ``None`` when it cannot.

    The native index takes no filter, ``{"wing": w}``, or ``{"wing": {"$in": [w, ...]}}``.
    """
    if not where:
        return ()
    if not isinstance(where, dict) or set(where) != {"wing"}:
        return None
    value = where["wing"]
    if isinstance(value, str):
        return (encode_filter(value),)
    if isinstance(value, dict) and set(value) == {"$in"}:
        wings = value["$in"]
        if isinstance(wings, list) and wings and all(isinstance(w, str) for w in wings):
            return tuple(dict.fromkeys(encode_filter(w) for w in wings))
    return None


class RustExactCollection(SQLiteExactCollection):
    """Collection wrapper that delegates vector scanning to mempalace_core_rs."""

    @property
    def _native_index(self) -> Optional[Any]:
        cached = self._handle._native_cache.get(self._collection_name)
        return cached.index if cached is not None else None

    def _ensure_native_index(self, cur):
        if _NativeVectorIndex is None:
            return None
        db_file = os.path.join(self._handle.palace_path, _DB_FILENAME)
        if not os.path.isfile(db_file):
            return None
        version = self._index_version(cur)
        cache = self._handle._native_cache
        cached = cache.get(self._collection_name)
        if cached is not None and cached.version == version:
            return cached.index

        # Release the previous allocation before loading its replacement.
        cache.pop(self._collection_name, None)
        del cached
        self._handle._vector_cache.pop(self._collection_id(cur), None)
        try:
            index = _NativeVectorIndex.load_from_sqlite(db_file, self._collection_name)
            view = _numpy_view(index) if hasattr(index, "__array_interface__") else None
            cache[self._collection_name] = _NativeSnapshot(version, index, view)
        except Exception as e:
            logger.warning("Failed to load Rust native vector index: %s", e)
            cache[self._collection_name] = _NativeSnapshot(version, None)
        return self._native_index

    def _vector_snapshot(self, cur, collection_id):
        # A room filter or include=embeddings can be the very first query.
        if hasattr(_NativeVectorIndex, "__array_interface__"):
            self._ensure_native_index(cur)
        cached = self._handle._native_cache.get(self._collection_name)
        if cached is not None and cached.view is not None:
            return cached.view
        if cached is not None and cached.index is not None:
            # Older extensions cannot export their storage. Keep just the
            # Python matrix for mixed queries until this snapshot changes.
            cached.index = None
        return super()._vector_snapshot(cur, collection_id)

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
                "rust_exact requires query_embeddings; use palace.get_collection wrapper"
            )
        if query_embeddings is None:
            raise ValueError("query requires query_embeddings")
        if not query_embeddings:
            raise ValueError("query input must be a non-empty list")

        spec = _IncludeSpec.resolve(include, default_distances=True)
        can_use_native = (
            _NativeVectorIndex is not None
            and not spec.embeddings
            and not where_document
            and _native_wings(where) is not None
        )
        if not can_use_native:
            # Fall back to base SQLiteExactCollection implementation
            return super()._query_once(
                query_embeddings=query_embeddings,
                n_results=n_results,
                where=where,
                where_document=where_document,
                include=include,
            )

        try:
            return self._query_native(query_embeddings, n_results, where, spec)
        except _NativeUnavailable:
            return super()._query_once(
                query_embeddings=query_embeddings,
                n_results=n_results,
                where=where,
                where_document=where_document,
                include=include,
            )

    def _native_hits(self, native, q, k, wings):
        if (
            not wings
            and sys.platform == "darwin"
            and hasattr(native, "rank_distances")
            and native.len() >= 10_000
        ):
            # On macOS, let NumPy use Accelerate for large dense scans while
            # Rust selects stable top-k. Only a float per row crosses back.
            if q.size != native.dim():
                raise DimensionMismatchError(
                    f"rust_exact expects embedding dimension {native.dim()}, got {q.size}"
                )
            if not np.isfinite(q).all():
                raise ValueError("query must contain finite floats")
            _, matrix, norms, _ = self._handle._native_cache[self._collection_name].view
            distances = _cosine_distances(matrix, q, norms)
            return native.rank_distances(distances.tobytes(), k)
        if len(wings) <= 1:
            return native.query_parallel(q.tolist(), k, wings[0] if wings else None)
        if hasattr(native, "query_wings"):
            return native.query_wings(q.tolist(), k, wings)
        # Old wheels accept just one wing. Merge their per-wing candidates.
        return sorted(
            (hit for wing in wings for hit in native.query_parallel(q.tolist(), k, wing)),
            key=lambda hit: float(hit[1]),
        )[:k]

    def _query_native(self, query_embeddings, n_results, where, spec) -> QueryResult:
        outer_ids: list[list[str]] = []
        outer_docs: list[list[str]] = []
        outer_metas: list[list[dict]] = []
        outer_dists: list[list[float]] = []
        n_results = max(0, int(n_results))

        with self._cursor() as cur:
            snapshot = self._index_version(cur)
            collection_id = self._collection_id(cur)
            expected_dim = self._collection_dimension(cur, collection_id)
            native = self._ensure_native_index(cur)
            if native is None:
                raise _NativeUnavailable()

            wings = _native_wings(where)
            for query_vector in query_embeddings:
                q = _as_vector_array(query_vector)
                if expected_dim is not None and int(q.size) != expected_dim:
                    raise DimensionMismatchError(
                        f"rust_exact collection {self._collection_name!r} expects "
                        f"embedding dimension {expected_dim}, got {int(q.size)}"
                    )
                if native.is_empty() or n_results == 0:
                    outer_ids.append([])
                    outer_docs.append([])
                    outer_metas.append([])
                    outer_dists.append([])
                    continue
                hits = self._native_hits(native, q, n_results, wings)
                top_ids = [h[0] for h in hits]
                top_dists = [float(h[1]) for h in hits]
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
                outer_dists.append(top_dists if spec.distances else [])

            # Both the loader and hydration use separate SQLite statements.
            # A commit anywhere between version capture and hydration requires
            # discarding all batch results, not merely refreshing the next call.
            if snapshot != self._index_version(cur):
                raise _SnapshotChanged()

        return QueryResult(
            ids=outer_ids,
            documents=outer_docs,
            metadatas=outer_metas,
            distances=outer_dists,
            embeddings=None,
        )


class RustExactBackend(SQLiteExactBackend):
    """Backend factory for rust_exact."""

    name = "rust_exact"

    def exact_cache_status(self, palace_path: str) -> dict:
        return {
            "native_available": _NativeVectorIndex is not None,
            "shared_matrices": 0,
            **super().exact_cache_status(palace_path),
        }

    def get_collection(self, *args, **kwargs) -> RustExactCollection:
        collection = super().get_collection(*args, **kwargs)
        return RustExactCollection(collection._handle, collection._collection_name, backend=self)

    @classmethod
    def detect(cls, path: str) -> bool:
        """Native acceleration is selected explicitly, not a separate disk format."""
        return False
