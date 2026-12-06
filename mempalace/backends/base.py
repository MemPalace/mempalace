"""Storage backend contract for MemPalace (RFC 001).

This module defines the surface every storage backend must implement:

* ``BaseCollection`` — the per-collection read/write interface, kwargs-only.
* ``BaseBackend`` — the per-palace factory, addressed by ``PalaceRef``.
* ``QueryResult`` / ``GetResult`` — typed result dataclasses that replace the
  Chroma dict shape as the canonical return type.
* Error classes + ``HealthStatus`` — uniform across backends.

This is the v1 cleanup from RFC 001 §10: full typed results, ``PalaceRef``,
registry-ready ABC. Embedder injection, maintenance hooks, and the full
conformance suite land in follow-up PRs.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import ClassVar, Iterable, Optional, Protocol, runtime_checkable

from ..timeutil import recency_key

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BackendError(Exception):
    """Base class for every storage-backend error raised by core."""


class PalaceNotFoundError(BackendError, FileNotFoundError):
    """Raised when ``get_collection(create=False)`` is called on a missing palace.

    Subclass of ``FileNotFoundError`` so legacy callers that catch the latter
    (the pre-plugin seam) keep working unchanged.
    """


class CollectionNotInitializedError(PalaceNotFoundError):
    """Raised when the palace exists on disk but the requested collection has
    never been created (e.g. ``init`` ran but ``mine`` has not).

    Distinct from :class:`PalaceNotFoundError`: the palace dir and DB are
    present and valid, only the collection has not been bootstrapped yet.
    Subclass of :class:`PalaceNotFoundError` (and therefore
    :class:`FileNotFoundError`) so legacy callers catching either parent
    keep working unchanged.
    """


class BackendClosedError(BackendError):
    """Raised when a backend method is called after ``close()``."""


class UnsupportedFilterError(BackendError):
    """Raised when a where-clause uses an operator the backend does not implement.

    Silent dropping of unknown operators is forbidden by spec (RFC 001 §1.4).
    """


class UnsupportedCapabilityError(BackendError):
    """Raised when a backend does not implement an optional capability."""


class UnsupportedMaintenanceKindError(BackendError):
    """Raised when ``run_maintenance(kind)`` is called with an unadvertised kind.

    A backend MUST advertise a kind in ``maintenance_kinds`` before it accepts
    it (RFC 001). Advertising a kind it does not implement is a conformance
    failure; a kind it has no analogue for MUST be omitted, not no-op'd.
    """


class BackendMismatchError(BackendError):
    """Raised when a selected backend does not match existing palace artifacts."""


class DimensionMismatchError(BackendError):
    """Raised when the embedding dimension on write does not match the collection."""


class EmbedderIdentityMismatchError(BackendError):
    """Raised when the stored embedder model name differs from the current one."""


class EmbeddingFunctionMismatchError(BackendError, ValueError):
    """Raised when a backend's persisted embedding function differs from the current one.

    Chroma stores the embedding function's name on each collection and
    refuses to open it with another. A ``ValueError`` subclass, as the bare
    error used to be, so existing ``except ValueError`` callers still see it.
    """


# ``error`` values of tool and search results for the three mismatch errors
# above. MCP flags results carrying one of them with ``isError``.
EMBEDDER_IDENTITY_MISMATCH_ERROR = "Embedder identity mismatch"
EMBEDDING_DIMENSION_MISMATCH_ERROR = "Embedding dimension mismatch"
EMBEDDING_MODEL_MISMATCH_ERROR = "Embedding model mismatch"


class EmbedderIdentityRecordError(BackendError):
    """The embedder identity could not be recorded for a collection.

    Raised on write paths only (a brand-new collection's first write open,
    ``palace set-embedder``): writing on without a recorded identity would
    leave the palace unprotected against a later same-dimension model swap.
    Reads never record an identity, so they never raise it.
    """


EMBEDDER_IDENTITY_NOT_RECORDED_ERROR = "Embedder identity not recorded"


def model_mismatch_error_kind(exc: BaseException) -> Optional[str]:
    """The result ``error`` value for a model mismatch error, else None."""
    if isinstance(exc, EmbedderIdentityRecordError):
        return EMBEDDER_IDENTITY_NOT_RECORDED_ERROR
    if isinstance(exc, EmbedderIdentityMismatchError):
        return EMBEDDER_IDENTITY_MISMATCH_ERROR
    if isinstance(exc, DimensionMismatchError):
        return EMBEDDING_DIMENSION_MISMATCH_ERROR
    if isinstance(exc, EmbeddingFunctionMismatchError):
        return EMBEDDING_MODEL_MISMATCH_ERROR
    return None


# Re-embedding with the current model: in place (archives the original), or
# into a separate palace from the original's SQLite.
_RE_EMBED_HINT = (
    "re-embed with the current model: `mempalace repair rebuild-index` (in place; "
    "archives the original palace first) or `mempalace --palace <new-palace> repair "
    "--mode from-sqlite --source <palace>` (into a separate palace)"
)


class EmbedderIdentityUnknownWarning(UserWarning):
    """Emitted on first open of a collection with no recorded embedder identity.

    Legacy palaces created before identity tracking carry no model name. Per
    RFC 001 the right behavior is warn-not-fail: the identity is recorded on
    the next write and subsequent opens become strict.
    """


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DrawerCount:
    """A set of stored rows counted in both logical and physical units.

    ``drawers`` counts logical drawers and ``chunks`` the child rows attached to
    them, matching what the drawer-listing tools show. ``rows`` is what the
    backend physically stores, and is what a bulk move or delete actually
    touches. Reporting all three is what keeps "how many drawers" from meaning
    two different things in two different tools.

    ``rows`` is counted rather than derived: a backend that stores both a legacy
    logical row and its chunks can drop the duplicate, so ``rows`` is not always
    ``drawers + chunks``.
    """

    drawers: int
    chunks: int
    rows: int

    def __add__(self, other: "DrawerCount") -> "DrawerCount":
        """Sum two counts, so a caller can aggregate across wings or rooms."""
        return DrawerCount(
            drawers=self.drawers + other.drawers,
            chunks=self.chunks + other.chunks,
            rows=self.rows + other.rows,
        )

    def as_dict(self) -> dict[str, int]:
        """Flat form, for embedding in an existing tool response."""
        return {"drawers": self.drawers, "chunks": self.chunks, "rows": self.rows}


DRAWER_COUNT_ZERO = DrawerCount(drawers=0, chunks=0, rows=0)


@dataclass(frozen=True)
class PalaceRef:
    """A handle to a palace, consumed by backends.

    ``id`` is always present and is the key backends use to cache handles.
    ``local_path`` is populated for filesystem-rooted palaces.
    ``namespace`` is used by server-mode backends for tenant / prefix routing.

    Isolation contract (RFC 001 §2.1, conformance: ``tests/test_backend_conformance.py``)
    -----------------------------------------------------------------------------------
    ``id`` is the *required* isolation key. Within a single backend instance:

        A record written for one ``PalaceRef.id`` MUST NOT be returned,
        modified, or deleted by an operation issued for a different
        ``PalaceRef.id``. Cross-palace access is a spec violation.

    ``namespace`` is *additional* partitioning, honored only by backends that
    advertise the ``supports_namespace_isolation`` capability. For those
    backends the same guarantee extends to namespaces:

        A record written under one ``namespace`` MUST NOT be returned,
        modified, or deleted by an operation issued under a different
        ``namespace`` within the same backend instance. Cross-namespace
        access is a spec violation.

    Backends that do not advertise ``supports_namespace_isolation`` (e.g.
    path-rooted ``chroma`` / ``sqlite_exact``) MUST NOT silently accept and
    ignore a populated ``namespace`` — they MUST raise
    :class:`UnsupportedCapabilityError` (same spirit as
    :class:`UnsupportedFilterError`). Callers targeting those backends MUST
    leave ``namespace`` as ``None``. Isolation conformance lives in
    ``tests/_backend_conformance.py`` (cross-id arm for every backend;
    same-id / different-namespace arm for advertisers only).
    """

    id: str
    local_path: Optional[str] = None
    namespace: Optional[str] = None


@dataclass(frozen=True)
class EmbedderIdentity:
    """Identity of the embedder that produced a collection's vectors (RFC 001).

    ``model_name`` is the stable identity persisted alongside a collection and
    checked on subsequent opens. ``dimension`` is the vector width. A
    ``dimension`` of ``0`` means *unknown / not probed* — comparisons treat it
    as "no dimension signal" rather than a real zero-width vector, so a cheap
    read-path check can compare model names without loading the model.
    """

    model_name: str
    dimension: int = 0


@dataclass(frozen=True)
class MaintenanceResult:
    """Observable outcome of ``run_maintenance(kind)`` (RFC 001).

    Maintenance is *not* fire-and-forget: a backend MUST serialize concurrent
    same-kind runs and report the outcome so a caller can learn it must not
    re-trigger. ``status`` is one of:

    * ``"ran"`` — this call performed the maintenance.
    * ``"already_running"`` — another caller holds the work; this call did
      nothing and the caller MUST NOT re-trigger (the production index-build
      wedge: concurrent writers each issuing the build stacked exclusive locks).
    * ``"noop"`` — nothing needed doing (e.g. the index already exists).

    ``stats`` is free-form per kind (rows analyzed, bytes reclaimed, index
    build time) for benchmark/operator reporting.
    """

    kind: str
    status: str
    stats: dict = field(default_factory=dict)


@runtime_checkable
class Embedder(Protocol):
    """Minimal embedder contract (RFC 001, normative for identity checking).

    The fuller embedder RFC (batching/async/pooling) is additive; identity
    enforcement depends only on these three members.
    """

    model_name: str
    dimension: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def check_embedder_identity(
    stored: Optional[EmbedderIdentity],
    current: Optional[EmbedderIdentity],
    *,
    force_model_swap: bool = False,
) -> str:
    """Three-state embedder-identity check (RFC 001).

    Returns the resolved state and raises on a hard, unforced conflict:

    * ``"unknown"`` — no identity recorded yet (legacy collection), or the
      current embedder is nameless. The caller warns and records on write.
    * ``"known_match"`` — stored name (and dimension, when both known) equal
      the current embedder. Proceed normally.
    * ``"known_mismatch"`` — names or dimensions differ. Without
      ``force_model_swap`` this raises (:class:`EmbedderIdentityMismatchError`
      for a model swap, :class:`DimensionMismatchError` for a width change,
      which is checked first because mismatched vectors are physically
      unusable). With ``force_model_swap`` it returns the state so the caller
      can re-record the identity and log the swap.

    A ``dimension`` of ``0`` on either side means "unknown" and is skipped, so
    a model-name-only check (cheap read path) still works.
    """
    if current is None or not current.model_name:
        return "unknown"
    if stored is None:
        return "unknown"

    dim_conflict = bool(stored.dimension and current.dimension) and (
        stored.dimension != current.dimension
    )
    name_conflict = stored.model_name != current.model_name

    if not dim_conflict and not name_conflict:
        return "known_match"

    if force_model_swap:
        return "known_mismatch"

    if dim_conflict:
        raise DimensionMismatchError(
            f"collection was built with a {stored.dimension}-dim embedder "
            f"({stored.model_name!r}) but the current embedder is "
            f"{current.dimension}-dim ({current.model_name!r}); the stored "
            "vectors are incompatible. Set embedding_model back to the model "
            f"the palace was built with, or {_RE_EMBED_HINT}."
        )
    raise EmbedderIdentityMismatchError(
        f"collection was built with embedder {stored.model_name!r} but the "
        f"current embedder is {current.model_name!r}. Searching across a model "
        "swap silently degrades recall. Set embedding_model (config.json or "
        "MEMPALACE_EMBEDDING_MODEL) back to the model the palace was built with, "
        f"or {_RE_EMBED_HINT}."
    )


@dataclass(frozen=True)
class HealthStatus:
    ok: bool
    detail: str = ""

    @classmethod
    def healthy(cls, detail: str = "") -> "HealthStatus":
        return cls(ok=True, detail=detail)

    @classmethod
    def unhealthy(cls, detail: str) -> "HealthStatus":
        return cls(ok=False, detail=detail)


_TYPED_RESULT_FIELDS = ("ids", "documents", "metadatas", "distances", "embeddings")


class _DictCompatMixin:
    """Transitional dict-protocol access for typed results.

    RFC 001 §1.3 spec is attribute access (``result.ids``). The ``result["ids"]``
    and ``result.get("ids")`` forms are retained as a migration shim for callers
    that predate the typed interface and are scheduled for removal in a follow-
    up cleanup. New code MUST use attribute access.
    """

    def __getitem__(self, key: str):
        if key in _TYPED_RESULT_FIELDS:
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default=None):
        if key in _TYPED_RESULT_FIELDS:
            val = getattr(self, key, default)
            return default if val is None else val
        return default

    def __contains__(self, key: object) -> bool:
        return key in _TYPED_RESULT_FIELDS and getattr(self, key, None) is not None


@dataclass(frozen=True)
class QueryResult(_DictCompatMixin):
    """Typed return from ``BaseCollection.query``.

    Outer list dimension = number of query vectors / texts.
    Inner list dimension = hits per query (may be zero).

    Fields not in ``include=`` at the call site are populated with empty lists
    of the correct outer shape (never ``None``), except ``embeddings`` which
    is ``None`` when not requested.
    """

    ids: list[list[str]]
    documents: list[list[str]]
    metadatas: list[list[dict]]
    distances: list[list[float]]
    embeddings: Optional[list[list[list[float]]]] = None

    @classmethod
    def empty(cls, num_queries: int = 1, embeddings_requested: bool = False) -> "QueryResult":
        """Construct an all-empty result preserving outer dimension.

        When ``embeddings_requested`` is True, ``embeddings`` preserves the outer
        query dimension with empty hit lists (matching the spec's rule that fields
        requested via ``include=`` carry the outer shape even when empty). When
        False, ``embeddings`` stays ``None`` to signal the field was not requested.
        """
        empty_outer = [[] for _ in range(num_queries)]
        return cls(
            ids=[[] for _ in range(num_queries)],
            documents=[[] for _ in range(num_queries)],
            metadatas=[[] for _ in range(num_queries)],
            distances=[[] for _ in range(num_queries)],
            embeddings=empty_outer if embeddings_requested else None,
        )


@dataclass(frozen=True)
class GetResult(_DictCompatMixin):
    """Typed return from ``BaseCollection.get``."""

    ids: list[str]
    documents: list[str]
    metadatas: list[dict]
    embeddings: Optional[list[list[float]]] = None

    @classmethod
    def empty(cls) -> "GetResult":
        return cls(ids=[], documents=[], metadatas=[], embeddings=None)


@dataclass(frozen=True)
class LexicalHit:
    """One hit from backend lexical candidate search."""

    id: str
    document: str
    metadata: dict
    score: float


@dataclass(frozen=True)
class LexicalResult:
    """Typed return from ``BaseCollection.lexical_search``."""

    hits: list[LexicalHit]


def recency_sort_key(meta: Optional[dict], order_field: str = "filed_at") -> tuple:
    """Sort key for newest-first ordering on an ISO-8601 metadata field.

    Orders by the parsed instant (:func:`timeutil.recency_key`), so naive
    local values from older writers and UTC values interleave correctly;
    with ``reverse=True`` records missing the field sort last. Backends that
    implement :meth:`BaseCollection.get_recent` MUST produce this order. Text
    order is chronological only within one form, so a SQL top-N read fetches
    the UTC-suffixed values and the rest separately and merges them by this
    key.
    """
    return recency_key((meta or {}).get(order_field))


def _recency_order(metadatas: list[dict], order_field: str) -> list[int]:
    """Indices into ``metadatas``, newest first, missing timestamps last."""
    return sorted(
        range(len(metadatas)),
        key=lambda i: recency_sort_key(metadatas[i], order_field),
        reverse=True,
    )


# ---------------------------------------------------------------------------
# Collection contract
# ---------------------------------------------------------------------------


def initialize_last_modified_metadata(metadatas):
    """Initialize last_modified from filed_at without mutating caller data."""
    if metadatas is None:
        return None

    items = [metadatas] if isinstance(metadatas, dict) else list(metadatas)
    result = []

    for metadata in items:
        if not isinstance(metadata, dict):
            result.append(metadata)
            continue

        updated = dict(metadata)
        filed_at = updated.get("filed_at")

        if filed_at and not updated.get("last_modified"):
            updated["last_modified"] = filed_at

        result.append(updated)

    return result


def validate_write_batch(ids, *, unique_ids: bool = False, **columns) -> None:
    """Raise ``ValueError`` for a malformed write batch.

    Each column passed (``None`` is skipped) must match ``ids`` in length,
    checked in the order given; ``unique_ids`` also refuses repeated ids, as
    ``add`` does on backends that report a duplicate instead of overwriting.
    """
    n = len(ids)
    for label, value in columns.items():
        if value is not None and len(value) != n:
            raise ValueError(f"{label} length {len(value)} does not match ids length {n}")
    if unique_ids and len(set(ids)) != n:
        raise ValueError("add ids must be unique")


class BaseCollection(ABC):
    """Per-collection read/write surface every backend must implement."""

    # Chroma retains omitted metadata fields on upsert; replacing backends do not.
    upsert_merges_metadata = False

    @abstractmethod
    def add(
        self,
        *,
        documents: list[str],
        ids: list[str],
        metadatas: Optional[list[dict]] = None,
        embeddings: Optional[list[list[float]]] = None,
    ) -> None: ...

    @abstractmethod
    def upsert(
        self,
        *,
        documents: list[str],
        ids: list[str],
        metadatas: Optional[list[dict]] = None,
        embeddings: Optional[list[list[float]]] = None,
    ) -> None: ...

    @abstractmethod
    def query(
        self,
        *,
        query_texts: Optional[list[str]] = None,
        query_embeddings: Optional[list[list[float]]] = None,
        n_results: int = 10,
        where: Optional[dict] = None,
        where_document: Optional[dict] = None,
        include: Optional[list[str]] = None,
    ) -> QueryResult: ...

    @abstractmethod
    def get(
        self,
        *,
        ids: Optional[list[str]] = None,
        where: Optional[dict] = None,
        where_document: Optional[dict] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        include: Optional[list[str]] = None,
    ) -> GetResult: ...

    @abstractmethod
    def delete(
        self,
        *,
        ids: Optional[list[str]] = None,
        where: Optional[dict] = None,
    ) -> None: ...

    @abstractmethod
    def count(self) -> int: ...

    # ------------------------------------------------------------------
    # Optional methods with ABC defaults (spec §1.2)
    # ------------------------------------------------------------------

    def estimated_count(self) -> int:
        return self.count()

    def close(self) -> None:
        return None

    def health(self) -> HealthStatus:
        return HealthStatus.healthy()

    @property
    def distance_metric(self) -> str:
        """The space this collection's ``distances`` are reported in.

        Defaults to the owning backend's declared metric (cosine for all
        in-tree backends). Collections that can vary per-collection — e.g. a
        legacy Chroma palace built without ``hnsw:space=cosine`` — override
        this to report their actual space so core ranking converts correctly.
        """
        return "cosine"

    def get_stored_embedder_identity(self) -> Optional[EmbedderIdentity]:
        """Return the embedder identity recorded for this collection, if any.

        Returns ``None`` when nothing is recorded — a legacy collection, or a
        backend that does not yet persist identity. Core treats ``None`` as the
        ``unknown`` state (warn, do not fail). Backends override this and
        :meth:`set_embedder_identity` against their own metadata store.
        """
        return None

    def set_embedder_identity(self, identity: EmbedderIdentity) -> None:
        """Persist this collection's embedder identity. Default: no-op.

        A backend without an identity slot inherits the no-op default and so
        stays permanently ``unknown`` (safe — it simply never enforces). The
        enforcement choke point calls this when recording on first write or
        on an explicit, forced model swap.
        """
        return None

    def effective_embedder_identity(self) -> Optional[EmbedderIdentity]:
        """The identity of the embedder this collection actually uses.

        For ``server_embedder`` backends that ignore the injected embedder,
        this reports the server-side embedder so the same identity rules apply
        (RFC 001). Defaults to ``None`` — the collection is embedded by the
        injected/core embedder, and the caller supplies the current identity.
        """
        return None

    def get_all_metadata(self, where: Optional[dict] = None) -> list[dict]:
        """Return every matching record's metadata in one logical pass.

        Default implementation pages through :meth:`get` using
        ``limit``/``offset`` -- correct for backends with a real server-side
        cursor (e.g. Chroma's SQL OFFSET), and the same shape callers already
        relied on before this method existed.

        Backends whose ``get(limit=, offset=)`` is implemented by fully
        materializing a result set and then Python-slicing it (no true
        server-side cursor) MUST override this method to walk their native
        cursor exactly once instead. Calling the default implementation on
        such a backend is O(n^2) in collection size: each page re-walks the
        entire collection just to discard everything outside the requested
        slice.
        """
        all_meta: list[dict] = []
        offset = 0
        page_size = 1000
        while True:
            kwargs: dict = {"include": ["metadatas"], "limit": page_size, "offset": offset}
            if where:
                kwargs["where"] = where
            batch = self.get(**kwargs)
            batch_meta = batch.metadatas if hasattr(batch, "metadatas") else batch.get("metadatas")
            if not batch_meta:
                break
            all_meta.extend(batch_meta)
            if len(batch_meta) < page_size:
                break
            offset += len(batch_meta)
        return all_meta

    def get_all_rows(
        self, where: Optional[dict] = None, include: Optional[list[str]] = None
    ) -> GetResult:
        """Return every matching record -- ids plus the ``include``d fields --
        in one logical pass.

        The ids-carrying sibling of :meth:`get_all_metadata`, for callers that
        need to know *which* rows they got (``list_drawers`` collapses chunk
        rows into logical drawers by id). ``include`` defaults to
        ``["metadatas"]``; ``documents``/``metadatas`` come back aligned with
        ``ids`` when requested and empty otherwise. Same contract as
        ``get_all_metadata``: the default pages through :meth:`get` with
        ``limit``/``offset``, and backends without a real server-side cursor
        MUST override it with a single native walk, or every page re-scans
        the whole collection (O(n^2)).
        """
        include = list(include) if include else ["metadatas"]
        want_docs = "documents" in include
        want_meta = "metadatas" in include
        ids: list[str] = []
        documents: list = []
        metadatas: list = []
        offset = 0
        page_size = 1000
        while True:
            kwargs: dict = {"include": include, "limit": page_size, "offset": offset}
            if where:
                kwargs["where"] = where
            batch = self.get(**kwargs)
            batch_ids = batch.ids if hasattr(batch, "ids") else batch.get("ids")
            if not batch_ids:
                break
            ids.extend(batch_ids)
            if want_docs:
                batch_docs = (
                    batch.documents if hasattr(batch, "documents") else batch.get("documents")
                )
                documents.extend(batch_docs or [])
            if want_meta:
                batch_meta = (
                    batch.metadatas if hasattr(batch, "metadatas") else batch.get("metadatas")
                )
                metadatas.extend(batch_meta or [])
            if len(batch_ids) < page_size:
                break
            offset += len(batch_ids)
        return GetResult(ids=ids, documents=documents, metadatas=metadatas, embeddings=None)

    def get_recent(
        self,
        *,
        limit: int,
        where: Optional[dict] = None,
        order_field: str = "filed_at",
        include: Optional[list[str]] = None,
    ) -> GetResult:
        """Return up to ``limit`` records, newest first by ``order_field``.

        ``order_field`` names a metadata key holding an ISO-8601 timestamp
        string (``filed_at`` for drawers). Ordering is descending on the
        instant it names; see :func:`recency_sort_key`.
        Records whose value is missing, empty, or not a string sort last.

        The default implementation pages through :meth:`get` in storage order
        up to ``limit`` records and sorts that window locally. That is exact
        when the collection holds no more than ``limit`` records matching
        ``where``, and *approximate* above that: the window is whatever the
        backend hands back first, so the genuinely newest records can fall
        outside it (a known limitation for Layer 1 wake-up).
        Backends able to push the ordering into storage MUST override this and
        advertise the ``supports_recency_order`` capability token. What that
        token promises, exactly:

        * The returned records really are the top ``limit`` under the ordering
          above, at any collection size, **whenever the backend can also
          evaluate ``where`` in storage** (including ``where=None``).
        * The ordering is by instant (:func:`recency_sort_key`), so naive
          local and UTC timestamps interleave correctly; an override that
          orders text in storage must read each timestamp form separately.
        * A filter the backend cannot push into storage has to be evaluated
          record by record, so a backend MAY bound how far it walks and return
          fewer than ``limit`` records rather than read the whole collection.
          A backend that bounds it MUST document the bound on its override.
          pgvector does; see :meth:`PgVectorCollection._scroll_recent_local`.

        Callers that need the guarantee should check the token rather than
        assume it, and should read it as covering the filters the backend can
        push down. The default is always available so no backend breaks.

        ``include`` follows the same contract as :meth:`get`: projections the
        caller did not ask for come back empty. ``metadatas`` is fetched
        regardless because the sort reads ``order_field`` from it, but it is
        only *returned* when requested.
        """
        if limit <= 0:
            return GetResult.empty()
        include = ["documents", "metadatas"] if include is None else list(include)
        want_documents = "documents" in include
        want_metadatas = "metadatas" in include
        # The local sort needs order_field, so metadatas always come back from
        # the backend even when the caller projected them out of the result.
        fetch_include = include if want_metadatas else [*include, "metadatas"]

        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[dict] = []
        offset = 0
        fetched = 0
        page_size = min(500, limit)
        while fetched < limit:
            kwargs: dict = {"include": fetch_include, "limit": page_size, "offset": offset}
            if where:
                kwargs["where"] = where
            batch = self.get(**kwargs)
            batch_ids = list(batch.get("ids") or [])
            batch_docs = list(batch.get("documents") or [])
            batch_metas = list(batch.get("metadatas") or [])
            page_len = max(len(batch_ids), len(batch_docs), len(batch_metas))
            if not page_len:
                break
            # Pad the projections the caller did not request so the three
            # lists stay index-aligned for the sort below.
            ids.extend(batch_ids or [""] * page_len)
            documents.extend(batch_docs or [""] * page_len)
            metadatas.extend(batch_metas or [{}] * page_len)
            offset += page_len
            fetched += page_len
            if page_len < page_size:
                break

        n = min(len(ids), len(documents), len(metadatas))
        ids, documents, metadatas = ids[:n], documents[:n], metadatas[:n]
        order = _recency_order(metadatas, order_field)[:limit]
        return GetResult(
            ids=[ids[i] for i in order],
            documents=[documents[i] for i in order] if want_documents else [],
            metadatas=[metadatas[i] for i in order] if want_metadatas else [],
            embeddings=None,
        )

    def facet_counts(
        self,
        field: str,
        where: Optional[dict] = None,
        limit: int = 1000,
    ) -> dict[str, int]:
        """Return counts for each distinct value of a metadata field."""
        raise UnsupportedCapabilityError("backend does not support facet_counts")

    def maintenance_state(self) -> dict:
        """Return a structured snapshot of this collection's maintenance state.

        Free-form per backend (e.g. row count, whether a vector index exists,
        last-analyze age). Used by benchmark harnesses to record state
        alongside each latency/recall measurement so an un-analyzed store is
        not compared against a settled one (RFC 001). Backends should include
        a JSON-compatible ``consistency_token`` when they can cheaply detect
        writes that preserve the row count. Defaults to empty.
        """
        return {}

    def run_maintenance(self, kind: str) -> "MaintenanceResult":
        """Run a maintenance ``kind`` and return an observable result (RFC 001).

        Backends advertise supported kinds in ``BaseBackend.maintenance_kinds``
        and override this. The default supports nothing, so every kind raises
        :class:`UnsupportedMaintenanceKindError`. Implementations MUST serialize
        concurrent same-kind runs and report ``already_running`` rather than
        stacking the work.
        """
        raise UnsupportedMaintenanceKindError(f"backend does not support maintenance kind {kind!r}")

    def lexical_search(
        self,
        *,
        query: str,
        n_results: int = 10,
        where: Optional[dict] = None,
    ) -> LexicalResult:
        raise UnsupportedCapabilityError("backend does not support lexical_search")

    def update(
        self,
        *,
        ids: list[str],
        documents: Optional[list[str]] = None,
        metadatas: Optional[list[dict]] = None,
        embeddings: Optional[list[list[float]]] = None,
    ) -> None:
        """Default non-atomic update: get + merge + upsert.

        Ids that do not exist are skipped, as on every built-in backend; an
        update never creates a record. Stored embeddings are kept when the
        caller passes none and the backend returns one for every row; if any
        row has none, the whole batch is re-embedded in the same single upsert.

        Backends advertising ``supports_update`` MUST override with an atomic
        single-round-trip implementation.
        """
        if documents is None and metadatas is None and embeddings is None:
            raise ValueError("update requires at least one of documents, metadatas, embeddings")

        validate_write_batch(ids, documents=documents, metadatas=metadatas, embeddings=embeddings)

        existing = self.get(ids=list(ids), include=["documents", "metadatas", "embeddings"])
        stored_embeddings = existing.embeddings
        by_id = {
            rid: (
                existing.documents[i],
                existing.metadatas[i],
                stored_embeddings[i] if stored_embeddings is not None else None,
            )
            for i, rid in enumerate(existing.ids)
        }
        out_ids, out_docs, out_metas, out_embeddings = [], [], [], []
        for i, rid in enumerate(ids):
            if rid not in by_id:
                continue
            prev_doc, prev_meta, prev_embedding = by_id[rid]
            out_ids.append(rid)
            out_docs.append(documents[i] if documents is not None else prev_doc)
            new_meta = dict(prev_meta or {})
            if metadatas is not None:
                new_meta.update(metadatas[i] or {})
            out_metas.append(new_meta)
            out_embeddings.append(embeddings[i] if embeddings is not None else prev_embedding)
        if not out_ids:
            return
        # One upsert, so the batch lands whole or not at all. If any row came
        # back without a stored vector, the backend re-embeds the whole batch.
        if any(vector is None for vector in out_embeddings):
            out_embeddings = None
        self.upsert(
            documents=out_docs,
            ids=out_ids,
            metadatas=out_metas,
            embeddings=out_embeddings,
        )


# ---------------------------------------------------------------------------
# Backend contract
# ---------------------------------------------------------------------------


@runtime_checkable
class RecentReader(Protocol):
    """Reads the newest records of a collection without opening it.

    What :meth:`BaseBackend.recent_reader` returns. Both methods follow the
    :class:`BaseCollection` contract of the same name, with one addition:
    ``metadata_keys`` limits ``get_recent`` to those metadata keys (no
    documents), so a caller can rank a wide window cheaply and then ``get``
    the few records it keeps. A read the reader cannot answer raises; the
    caller falls back to the collection.
    """

    def get_recent(
        self,
        *,
        limit: int,
        where: Optional[dict] = None,
        order_field: str = "filed_at",
        include: Optional[list[str]] = None,
        metadata_keys: Optional[Iterable[str]] = None,
    ) -> GetResult: ...

    def get(self, *, ids: list[str], include: Optional[list[str]] = None) -> GetResult: ...


class BaseBackend(ABC):
    """Long-lived factory serving many palaces (RFC 001 §2).

    Instances are lightweight on construction — no I/O, no network. All
    connection work is deferred to ``get_collection``. Instances are thread-
    safe for concurrent ``get_collection`` calls across different palaces.

    Every backend MUST satisfy the per-``PalaceRef.id`` isolation guarantee in
    :class:`PalaceRef`. Backends that additionally isolate by
    ``PalaceRef.namespace`` (multi-tenant / hosted deployments) MUST advertise
    the ``supports_namespace_isolation`` capability token; doing so is a
    promise to satisfy the cross-namespace guarantee and to pass the namespace
    arm of the conformance suite. Backends without the token MUST raise
    :class:`UnsupportedCapabilityError` when ``PalaceRef.namespace`` is
    non-``None`` rather than silently accept-and-ignore (RFC 001 §4.4).
    """

    name: ClassVar[str]
    spec_version: ClassVar[str] = "1.0"
    capabilities: ClassVar[frozenset[str]] = frozenset()
    #: The space ``query()`` reports ``distances`` in (RFC 001 §2.1).
    #: One of ``"cosine"`` | ``"l2"`` | ``"ip"``. The contract for the
    #: ``distances`` field is *lower = closer* regardless of metric; core
    #: search converts distance→similarity off this declaration rather than
    #: assuming cosine. All in-tree backends are cosine today.
    distance_metric: ClassVar[str] = "cosine"
    #: Maintenance kinds this backend implements (RFC 001). Reserved names:
    #: ``"analyze"`` (refresh planner/query statistics), ``"compact"`` (reclaim
    #: space, rewrite storage), ``"reindex"`` (build/rebuild secondary indexes).
    #: A backend with no analogue for a kind MUST omit it rather than declare a
    #: no-op, so a benchmark harness can trust the set. Backends MAY add their
    #: own kinds. ``run_maintenance`` raises ``UnsupportedMaintenanceKindError``
    #: for anything not listed here.
    maintenance_kinds: ClassVar[frozenset[str]] = frozenset()

    def require_namespace_support(self, palace: PalaceRef) -> None:
        """Raise if ``palace.namespace`` is set but this backend does not isolate by it.

        Call at the start of ``get_collection`` (and any other entry that
        accepts a :class:`PalaceRef`) so non-advertising backends never
        silently drop a tenant namespace (RFC 001 §4.4).
        """
        if palace.namespace is None:
            return
        if "supports_namespace_isolation" not in self.capabilities:
            raise UnsupportedCapabilityError(
                f"{type(self).name} does not advertise supports_namespace_isolation; "
                f"leave PalaceRef.namespace as None (got {palace.namespace!r})"
            )

    @abstractmethod
    def get_collection(
        self,
        *,
        palace: PalaceRef,
        collection_name: str,
        create: bool = False,
        options: Optional[dict] = None,
    ) -> BaseCollection: ...

    def recent_reader(self, *, palace: PalaceRef, collection_name: str) -> "Optional[RecentReader]":
        """A :class:`RecentReader` over ``collection_name``, or ``None``.

        For a backend whose collection open costs far more than a read of the
        newest records (Chroma: importing chromadb and building a client). A
        short-lived caller that needs nothing else, such as wake-up, reads
        through it and never opens the collection. ``None``, the default,
        means there is no cheaper way in than :meth:`get_collection`.

        Raises as ``get_collection(create=False)`` does for a palace or
        collection that is not there.
        """
        return None

    def close_palace(self, palace: PalaceRef) -> None:
        """Evict cached handles for a single palace. Default: no-op."""
        return None

    def close(self) -> None:
        """Shut down the entire backend. Default: no-op."""
        return None

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        return HealthStatus.healthy()

    # Optional detection hint used by selection priority (RFC 001 §3.3 (4)):
    @classmethod
    def detect(cls, path: str) -> bool:  # pragma: no cover - default hook
        return False


# ---------------------------------------------------------------------------
# Adapter utilities
# ---------------------------------------------------------------------------


# Keys the Chroma ``include=`` parameter accepts.
_VALID_INCLUDE_KEYS = frozenset({"documents", "metadatas", "distances", "embeddings"})


@dataclass
class _IncludeSpec:
    """Resolve an ``include=`` parameter with spec-mandated defaults."""

    documents: bool = True
    metadatas: bool = True
    distances: bool = True  # only meaningful for query
    embeddings: bool = False

    @classmethod
    def resolve(
        cls, include: Optional[list[str]], *, default_distances: bool = True
    ) -> "_IncludeSpec":
        if include is None:
            return cls(
                documents=True,
                metadatas=True,
                distances=default_distances,
                embeddings=False,
            )
        keys = {k for k in include if k in _VALID_INCLUDE_KEYS}
        return cls(
            documents="documents" in keys,
            metadatas="metadatas" in keys,
            distances="distances" in keys,
            embeddings="embeddings" in keys,
        )
