"""Rust exact-vector backend for MemPalace.

High-performance native backend powered by crates/mempalace-core and PyO3.
Stores data in the same sqlite_exact.sqlite3 database as SQLiteExactBackend,
with an immutable Rust-owned base matrix plus an incremental delta segment.
Complex filters and embedding returns use read-only NumPy views over the
native segments. The Python backend also works without the extension.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Optional

from ..stored_text import encode_filter
from . import sqlite_exact as _sqlite_exact
from ._numpy import np
from .base import (
    DimensionMismatchError,
    QueryResult,
    _IncludeSpec,
)
from .sqlite_exact import (
    SQLiteExactBackend,
    SQLiteExactCollection,
    _as_vector_array,
    _cosine_distances,
    _Segment,
    _SegmentedVectors,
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


# A path-only wheel must not open the live database via a second SQLite.
# Keep the Python exact backend available until the matching wheel is installed.
if _NativeVectorIndex is not None and not hasattr(_NativeVectorIndex, "load_from_rows"):
    logger.warning("Native wheel lacks load_from_rows; using SQLite exact search")
    _NativeVectorIndex = None


class _NativeIds:
    """Resolve just the selected IDs without copying all the Rust strings."""

    def __init__(self, index):
        self.index = index

    def __len__(self):
        return self.index.len()

    def __getitem__(self, row):
        return self.index.id_at(int(row))


class _NativeBaseIds:
    """Resolve base-segment IDs on a two-segment native index."""

    def __init__(self, index):
        self.index = index

    def __len__(self):
        return self.index.base_len()

    def __getitem__(self, row):
        return self.index.base_id_at(int(row))


class _NativeDeltaIds:
    """Resolve delta-segment IDs on a two-segment native index."""

    def __init__(self, index):
        self.index = index

    def __len__(self):
        return self.index.delta_len()

    def __getitem__(self, row):
        return self.index.delta_id_at(int(row))


@dataclass
class _NativeSnapshot:
    version: Optional[tuple]
    index: Any
    view: Optional[_SegmentedVectors] = None
    collection_id: Optional[int] = None
    schema_version: Optional[int] = None


def _compute_norms(matrix: np.ndarray, scratch_bytes: Optional[int] = None) -> np.ndarray:
    """Match linalg.norm(axis=1) on float32 rows using one bounded scratch buffer."""
    norms = np.empty(len(matrix), dtype=np.float32)
    if len(matrix) == 0:
        return norms
    budget = _NORM_SCRATCH_BYTES if scratch_bytes is None else scratch_bytes
    row_bytes = matrix.shape[1] * matrix.itemsize
    rows = max(1, budget // max(1, row_bytes))
    scratch = np.empty_like(matrix[: min(rows, len(matrix))])
    with np.errstate(over="ignore", under="ignore"):
        for start in range(0, len(matrix), rows):
            batch = matrix[start : start + rows]
            squares = scratch[: len(batch)]
            out = norms[start : start + len(batch)]
            np.multiply(batch, batch, out=squares)
            np.add.reduce(squares, axis=1, out=out)
            np.sqrt(out, out=out)
    return norms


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
    norms = _compute_norms(matrix, _NORM_SCRATCH_BYTES)
    return _NativeIds(index), matrix, norms, _VectorFacets.from_columns(index.filter_columns())


def _supports_incremental(index: Any) -> bool:
    return (
        hasattr(index, "apply_delta")
        and hasattr(index, "watermark")
        and hasattr(index, "with_watermark")
    )


def _supports_segmented_view(index: Any) -> bool:
    return (
        hasattr(index, "base_view")
        and hasattr(index, "delta_view")
        and hasattr(index, "base_rowids_bytes")
        and hasattr(index, "base_ptr")
    )


def _can_export_view(index: Any) -> bool:
    # Inspect the class descriptor rather than calling hasattr(index, "__array_interface__")
    # on an instance: __array_interface__ raises ValueError when has_delta() is True.
    return _supports_segmented_view(index) or hasattr(type(index), "__array_interface__")


def _build_native_view(
    index: Any, prev_view: Optional[_SegmentedVectors] = None
) -> _SegmentedVectors:
    """Wrap native base/delta storage in a zero-copy ``_SegmentedVectors``."""
    if not _supports_segmented_view(index):
        ids, matrix, norms, facets = _numpy_view(index)
        base = _Segment(
            rowids=np.arange(len(matrix), dtype=np.int64),
            ids=ids,
            matrix=matrix,
            norms=norms,
            facets=facets,
        )
        return _SegmentedVectors(base=base, delta=None)

    has_delta = bool(index.has_delta())
    base_ptr = int(index.base_ptr())
    base_filter_gen = tuple(int(v) for v in index.base_filter_gen())
    tombstone_count = int(index.tombstone_count())
    reuse_base = prev_view is not None and prev_view.base_ptr == base_ptr

    if not has_delta and not reuse_base:
        base_ids, base_matrix, base_norms, base_facets = _numpy_view(index)
        base_rowids = np.frombuffer(index.base_rowids_bytes(), dtype="<i8")
    else:
        if not has_delta:
            base_owner = index
            base_ids_seq: Sequence[str] = _NativeIds(index)
        else:
            base_owner = index.base_view()
            base_ids_seq = _NativeBaseIds(index)
        base_ids = base_ids_seq
        base_matrix = np.asarray(base_owner)
        if (
            base_matrix.base is not base_owner
            or base_matrix.flags.writeable
            or not base_matrix.flags.c_contiguous
            or base_matrix.dtype != np.float32
            or base_matrix.shape != (index.base_len(), index.dim())
        ):
            raise ValueError("expected a read-only float32 view of the native base segment")
        if reuse_base and prev_view is not None:
            base_norms = prev_view.base.norms
            base_rowids = prev_view.base.rowids
            if prev_view.base_filter_gen == base_filter_gen:
                base_facets = prev_view.base.facets
            else:
                base_facets = _VectorFacets.from_columns(index.base_filter_columns())
        else:
            base_norms = _compute_norms(base_matrix, _NORM_SCRATCH_BYTES)
            base_rowids = np.frombuffer(index.base_rowids_bytes(), dtype="<i8")
            base_facets = _VectorFacets.from_columns(index.base_filter_columns())

    tb_bytes = index.base_tombstones_bytes()
    base_tombstones = np.frombuffer(tb_bytes, dtype=np.bool_) if tb_bytes is not None else None
    base_seg = _Segment(
        rowids=base_rowids,
        ids=base_ids,
        matrix=base_matrix,
        norms=base_norms,
        facets=base_facets,
        tombstones=base_tombstones,
        tombstone_count=tombstone_count,
    )

    delta_len = int(index.delta_len())
    if delta_len > 0:
        delta_owner = index.delta_view()
        delta_matrix = np.asarray(delta_owner)
        if (
            delta_matrix.base is not delta_owner
            or delta_matrix.flags.writeable
            or not delta_matrix.flags.c_contiguous
            or delta_matrix.dtype != np.float32
            or delta_matrix.shape != (delta_len, index.dim())
        ):
            raise ValueError("expected a read-only float32 view of the native delta segment")
        delta_norms = _compute_norms(delta_matrix, _NORM_SCRATCH_BYTES)
        delta_rowids = np.frombuffer(index.delta_rowids_bytes(), dtype="<i8")
        delta_facets = _VectorFacets.from_columns(index.delta_filter_columns())
        delta_seg: Optional[_Segment] = _Segment(
            rowids=delta_rowids,
            ids=_NativeDeltaIds(index),
            matrix=delta_matrix,
            norms=delta_norms,
            facets=delta_facets,
        )
    else:
        delta_seg = None

    return _SegmentedVectors(
        base=base_seg,
        delta=delta_seg,
        watermark=index.watermark(),
        base_ptr=base_ptr,
        base_filter_gen=base_filter_gen,
    )


# Cap the expected payload as well as the row count for wide embeddings.
_NATIVE_PAGE_BYTES = 4 * 1024 * 1024


def _native_vector_pages(collection, cur, collection_id: int, count: int, dim: int):
    """Keep sqlite3_step (and its GIL hand-off) per page, not per vector.

    fetchmany() still steps once per input row. Aggregate an ordered keyset
    page on the existing Python connection instead. Both aggregates consume
    the same rows. Keep the embeddings binary, not hex or JSON, and frame
    them by their actual byte lengths so a bad row cannot shift its peers.
    """
    locus = collection._handle.has_locus_columns
    wing = _sqlite_exact._json_field_sql("wing", locus_columns=locus)
    room = _sqlite_exact._json_field_sql("room", locus_columns=locus)
    page_size = min(_sqlite_exact._LOAD_CHUNK_ROWS, max(1, _NATIVE_PAGE_BYTES // max(1, dim * 4)))
    last = None
    remaining = count
    while remaining:
        size = min(remaining, page_size)
        seek = "" if last is None else "AND rowid > ?"
        args = (collection_id, size) if last is None else (collection_id, last, size)
        frame, payload = cur.execute(
            f"""
            SELECT json_group_array(json_array(
                       rid, id, CASE WHEN typeof(embedding)='blob' THEN length(embedding) END, w, r, src
                   )), CAST(group_concat(embedding, '') AS BLOB)
            FROM (
                SELECT rowid AS rid, id, embedding, {wing} AS w, {room} AS r,
                       json_extract(metadata_json, '$.source_file') AS src
                FROM documents WHERE collection_id = ? {seek}
                ORDER BY rowid LIMIT ?
            )
            """,
            args,
        ).fetchone()
        headers = json.loads(frame)
        if (
            len(headers) != size
            or payload is None
            or any(row[2] is None for row in headers)
            or sum(row[2] for row in headers) != len(payload)
        ):
            raise ValueError("invalid native vector page")
        offset = 0
        for rid, key, length, w, r, src in headers:
            yield rid, key, payload[offset : offset + length], w, r, src
            offset += length
        last = headers[-1][0]
        remaining -= size
        del payload, headers, frame


def _load_native_index(collection, cur, collection_id: int) -> Any:
    """Stream one snapshot from the handle that also validates and hydrates it.

    The extension bundles its own SQLite. A second runtime opening the same
    live WAL in this process does not share Python's SQLite lock registry.
    """
    conn = cur.connection
    started_tx = not conn.in_transaction
    if started_tx:
        cur.execute("BEGIN")
    try:
        watermark = None
        if collection._is_changelog_ready(cur):
            probe = collection._probe_changelog(cur, collection_id)
            if probe is not None:
                epoch, _, seq, _, first, last = probe
                watermark = (epoch, seq, first, last)
        dim = collection._collection_dimension(cur, collection_id)
        if dim is None:
            # Pre-dimension migrations leave a nullable collections.dimension.
            row = cur.execute(
                "SELECT length(embedding) / 4 FROM documents "
                "WHERE collection_id = ? ORDER BY rowid LIMIT 1",
                (collection_id,),
            ).fetchone()
            dim = row[0] if row else 0
        count = cur.execute(
            "SELECT COUNT(*) FROM documents WHERE collection_id = ?", (collection_id,)
        ).fetchone()[0]
        rows = _native_vector_pages(collection, cur, collection_id, count, dim)
        return _NativeVectorIndex.load_from_rows(rows, count, dim, watermark)
    finally:
        if started_tx and conn.in_transaction:
            conn.commit()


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

    def _try_incremental_native_sync(
        self, cur, collection_id: int, cached: _NativeSnapshot
    ) -> Optional[Any]:
        watermark = cached.index.watermark()
        if watermark is None:
            return None
        status, payload, tx_snapshot, post_ok = self._read_delta_from_sqlite(
            cur, collection_id, watermark, cached.schema_version
        )
        if status == "full_reload":
            return None
        stamped = tx_snapshot if post_ok else None
        cache = self._handle._native_cache
        if status == "noop":
            updated = cached.index.with_watermark(*payload)
            new_view = (
                _build_native_view(updated, cached.view) if _can_export_view(updated) else None
            )
            cache[self._collection_name] = _NativeSnapshot(
                stamped, updated, new_view, collection_id, cached.schema_version
            )
            self._record_cache_stat("noop_syncs")
            return updated

        upserts, meta_updates, delete_rowids, new_watermark = payload
        try:
            updated = cached.index.apply_delta(upserts, meta_updates, delete_rowids, new_watermark)
        except Exception as e:
            logger.warning("Failed to apply incremental delta to Rust vector index: %s", e)
            return None
        if updated is None:
            return None

        base_len = int(updated.base_len())
        delta_rows = int(updated.delta_len())
        dim = int(updated.dim())
        delta_bytes = delta_rows * dim * 4
        tombstones = int(updated.tombstone_count())
        if _sqlite_exact._needs_consolidation(base_len, delta_rows, delta_bytes, tombstones):
            base_bytes = base_len * dim * 4
            if base_bytes <= _sqlite_exact._COMPACT_BASE_BYTES_LIMIT:
                try:
                    updated = updated.compact()
                except Exception as e:
                    logger.warning("Failed to compact Rust vector index: %s", e)
                    return None
                self._record_cache_stat("compactions")
            else:
                # Strictly 1x full-matrix RAM: drop before full reload.
                del updated
                self._record_cache_stat("compactions")
                return None

        try:
            new_view = (
                _build_native_view(updated, cached.view) if _can_export_view(updated) else None
            )
        except Exception as e:
            logger.warning("Failed to build NumPy view after incremental sync: %s", e)
            return None

        cache[self._collection_name] = _NativeSnapshot(
            stamped, updated, new_view, collection_id, cached.schema_version
        )
        self._record_cache_stat("incremental_syncs")
        if not upserts and not delete_rowids and meta_updates:
            self._record_cache_stat("metadata_only_syncs")
        return updated

    def _full_reload_native(self, cur, collection_id: int, snapshot: tuple) -> Optional[Any]:
        cache = self._handle._native_cache
        try:
            index = _load_native_index(self, cur, collection_id)
            schema_version = self._handle._changelog_schema_version
            view = _build_native_view(index, None) if _can_export_view(index) else None
        except Exception as e:
            logger.warning("Failed to load Rust native vector index: %s", e)
            try:
                stamped = snapshot if self._index_version(cur) == snapshot else None
            except _SnapshotChanged:
                stamped = None
            cache[self._collection_name] = _NativeSnapshot(
                stamped, None, collection_id=collection_id
            )
            return None
        try:
            stamped = snapshot if self._index_version(cur) == snapshot else None
        except _SnapshotChanged:
            stamped = None
        cache[self._collection_name] = _NativeSnapshot(
            stamped, index, view, collection_id, schema_version
        )
        self._record_cache_stat("full_reloads")
        return index

    def _ensure_native_index(self, cur):
        if not hasattr(_NativeVectorIndex, "load_from_rows"):
            return None
        version = self._index_version(cur)
        collection_id = self._collection_id(cur)
        cache = self._handle._native_cache
        cached = cache.get(self._collection_name)
        if (
            cached is not None
            and cached.collection_id == collection_id
            and cached.version == version
        ):
            return cached.index

        if (
            cached is not None
            and cached.collection_id == collection_id
            and cached.index is not None
            and _supports_incremental(cached.index)
            and cached.index.watermark() is not None
        ):
            synced = self._try_incremental_native_sync(cur, collection_id, cached)
            if synced is not None:
                return synced

        # Release the previous allocation before loading its replacement (1x RAM).
        cache.pop(self._collection_name, None)
        del cached
        self._handle._vector_cache.pop(collection_id, None)
        return self._full_reload_native(cur, collection_id, version)

    def _vector_snapshot(self, cur, collection_id):
        # A room filter or include=embeddings can be the very first query.
        if hasattr(_NativeVectorIndex, "__array_interface__"):
            self._ensure_native_index(cur)
        cached = self._handle._native_cache.get(self._collection_name)
        if cached is not None and cached.collection_id == collection_id and cached.view is not None:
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
        if not wings and sys.platform == "darwin":
            has_delta = bool(hasattr(native, "has_delta") and native.has_delta())
            can_rank_segments = has_delta and hasattr(native, "rank_segment_distances")
            can_rank_single = (not has_delta) and hasattr(native, "rank_distances")
            cached_entry = self._handle._native_cache.get(self._collection_name)
            view = cached_entry.view if cached_entry is not None else None
            if (
                view is not None
                and (can_rank_segments or can_rank_single)
                and hasattr(native, "len")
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
                base_dists = _cosine_distances(view.base.matrix, q, view.base.norms)
                if can_rank_segments:
                    delta_dists = (
                        _cosine_distances(view.delta.matrix, q, view.delta.norms)
                        if view.delta is not None
                        else np.zeros((0,), dtype=np.float32)
                    )
                    return native.rank_segment_distances(
                        base_dists.tobytes(), delta_dists.tobytes(), k
                    )
                return native.rank_distances(base_dists.tobytes(), k)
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

    def exact_cache_status(self, palace_path: str, *, detailed: bool = False) -> dict:
        return {
            "native_available": _NativeVectorIndex is not None,
            "shared_matrices": 0,
            **super().exact_cache_status(palace_path, detailed=detailed),
        }

    def get_collection(self, *args, **kwargs) -> RustExactCollection:
        collection = super().get_collection(*args, **kwargs)
        return RustExactCollection(collection._handle, collection._collection_name, backend=self)

    @classmethod
    def detect(cls, path: str) -> bool:
        """Native acceleration is selected explicitly, not a separate disk format."""
        return False
