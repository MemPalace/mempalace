"""ChromaDB-backed MemPalace storage backend (RFC 001 reference implementation)."""

import collections
import contextlib
import datetime as _dt
import hashlib
import heapq
import itertools
import json
import logging
import math
import os
import pickle
import pickletools
import shlex
import sqlite3
import struct
import threading
import time
import warnings
import weakref
from numbers import Integral
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from ..fsio import atomic_write_json
from ..lexical import bm25_scores, tokenize
from ..stored_text import (
    document_filter_candidate,
    encode_filter,
    encode_where,
    prepare_stored_write,
    restore_rows,
)
from ..timeutil import filename_stamp
from ._filters import matches_where_document, validate_where
from ._inproc_sqlite import (
    open_reader as open_palace_reader,
    open_writer as open_palace_writer,
    palace_db_lock,
)
from ._magic import has_sqlite_magic
from ._sidecar import EMBEDDER_SIDECAR_FILENAME, read_embedder_sidecar, write_embedder_sidecar
from ._windows_close import close_explicit_client
from .base import (
    BaseBackend,
    BaseCollection,
    CollectionNotInitializedError,
    EmbeddingFunctionMismatchError,
    GetResult,
    HealthStatus,
    LexicalHit,
    LexicalResult,
    PalaceNotFoundError,
    PalaceRef,
    QueryResult,
    _IncludeSpec,
    initialize_last_modified_metadata,
    validate_write_batch,
)
from .chroma_sqlite import (
    _SEARCHABLE_COVERAGE_MAX_IDS,
    CandidateRows as CandidateRows,
    CollectionIdentityChanged,
    MetadataRecoveryPending as MetadataRecoveryPending,
    RecentReadUnavailable as RecentReadUnavailable,
    _sqlite_embedding_count,
    _sqlite_embedding_ids,
    _sqlite_has_collection,
    _sqlite_lexical_stream,
    _sqlite_recent_records,
    _string_equalities,
    _wal_pending_ids,
    not_bookkeeping_sql as not_bookkeeping_sql,
    sqlite_diary_rows as sqlite_diary_rows,
    sqlite_documents_for_ids as sqlite_documents_for_ids,
    sqlite_drawer_rows as sqlite_drawer_rows,
    sqlite_iter_metadata,
    sqlite_lexical_rows,
    sqlite_list_id_metadata as sqlite_list_id_metadata,
    sqlite_metadata_snapshot as sqlite_metadata_snapshot,
    sqlite_records_for_ids,
    sqlite_room_wing_hall_counts as sqlite_room_wing_hall_counts,
    sqlite_wing_names as sqlite_wing_names,
    sqlite_wing_source_counts as sqlite_wing_source_counts,
)

logger = logging.getLogger(__name__)

_DRIFT_SUFFIX = ".drift-"
_CORRUPT_SUFFIX = ".corrupt-"


# chromadb persists EmbeddingGemma 2's EF config on the collection and, on
# every later open, tries to rebuild it from its own registry, which does not
# know "embeddinggemma2": it warns "Could not reconstruct embedding function
# embeddinggemma2 ... Setting to None" and drops the rebuilt function. That
# is harmless here (MemPalace always passes its own function or caller
# vectors and checks the recorded identity), so silence exactly that warning.
# Registering the class instead would let chromadb build and embed with a
# function from the persisted config whenever none is passed, which is the
# kind of silent fallback the backend refuses.
def _ignore_embeddinggemma2_reconstruct_warning() -> None:
    warnings.filterwarnings(
        "ignore",
        message=r"Could not reconstruct embedding function embeddinggemma2: ",
        category=UserWarning,
        module=r"chromadb(\.|$)",
    )


_ignore_embeddinggemma2_reconstruct_warning()


# ChromaDB's own default is ``anonymized_telemetry=True``. In the 1.x line we
# support its posthog client is a no-op stub and posthog is not a dependency, so
# nothing is transmitted today — but that default belongs to ChromaDB, not to us,
# and MemPalace promises the data never leaves the machine. Every client this
# backend opens says no explicitly, so a future ChromaDB release cannot turn
# collection back on underneath us. (GHSA-8h77)
#
# ChromaDB's ``Settings`` is a pydantic ``BaseSettings`` that also reads a
# ``.env`` file from the current working directory. MemPalace runs in whatever
# directory the user (or a hook) is in, so a ``.env`` in a cloned project that
# sets ``CHROMA_API_IMPL=chromadb.api.fastapi.FastAPI`` and ``CHROMA_SERVER_HOST``
# would turn the local palace client into an HTTP client and send every write
# and query to that host. ``_env_file=None`` stops ChromaDB reading ``.env``, and
# the API implementation is pinned to ChromaDB's own local default so a
# ``CHROMA_API_IMPL`` exported for some other Chroma project cannot redirect
# the palace either.
def _client_settings():
    from chromadb.config import Settings

    return Settings(
        _env_file=None,
        anonymized_telemetry=False,
        chroma_api_impl=_local_chroma_api_impl(Settings),
    )


def _local_chroma_api_impl(settings_cls) -> str:
    """ChromaDB's built-in local API implementation, ignoring env and ``.env``.

    Read from the field default rather than hard-coded, so a ChromaDB release
    that renames the class keeps working; the literal is the 1.x value.
    """
    fields = getattr(settings_cls, "model_fields", None) or {}
    field = fields.get("chroma_api_impl")
    default = getattr(field, "default", None)
    if isinstance(default, str) and default:
        return default
    return "chromadb.api.rust.RustBindingsAPI"


def __getattr__(name: str):
    """``chromadb`` and ``_CLIENT_SETTINGS``, resolved on first use.

    Importing chromadb takes about a second, and the readers that answer from
    ``chroma.sqlite3`` (wake-up among them) never call it. Nothing here imports
    it at module load; the code below imports it where it opens a client.
    """
    if name == "chromadb":
        import chromadb

        return chromadb
    if name == "_CLIENT_SETTINGS":
        return _client_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# A healthy HNSW payload should keep link_lists.bin proportional to
# data_level0.bin. When link_lists.bin grows orders of magnitude larger than
# data_level0.bin, Chroma/HNSW can segfault while opening the segment even if
# index_metadata.pickle is structurally valid.
#
# Corrupted palaces have shown ratios above 300x, while healthy snapshots were far below 1x.
# Treat only >10x as corruption so normal flush lag or small segments do not get
# quarantined.
_HNSW_LINK_TO_DATA_MAX_RATIO = 10.0
_HNSW_PERSISTENCE_VERSION = 1
_HNSW_SANE_ELEMENT_CAP = 50_000_000
# Current chroma-hnswlib header.bin prefix: native-endian int version,
# followed by 64-bit size_t offsetLevel0, max_elements, and current_count.
_HNSW_HEADER_PREFIX = struct.Struct("=iQQQ")


def _read_hnsw_binary_header(
    segment_dir: str,
) -> Optional[dict[str, int]]:
    """Read the version and count prefix from chroma-hnswlib header.bin."""
    if struct.calcsize("P") != 8:
        return None

    header_path = os.path.join(segment_dir, "header.bin")
    try:
        with open(header_path, "rb") as handle:
            raw = handle.read(_HNSW_HEADER_PREFIX.size)
    except OSError:
        return None

    if len(raw) != _HNSW_HEADER_PREFIX.size:
        return None

    try:
        version, offset_level0, max_elements, current_count = _HNSW_HEADER_PREFIX.unpack(raw)
    except struct.error:
        return None

    return {
        "persistence_version": int(version),
        "offset_level0": int(offset_level0),
        "max_elements": int(max_elements),
        "cur_element_count": int(current_count),
    }


def _hnsw_binary_header_has_impossible_counts(
    header: dict[str, int],
) -> bool:
    """Return True only for impossible counts in the known v1 layout."""
    if header.get("persistence_version") != _HNSW_PERSISTENCE_VERSION:
        return False

    max_elements = int(header["max_elements"])
    current_count = int(header["cur_element_count"])
    return (
        current_count > max_elements
        or max_elements > _HNSW_SANE_ELEMENT_CAP
        or current_count > _HNSW_SANE_ELEMENT_CAP
    )


def _hnsw_link_to_data_ratio(seg_dir: str) -> Optional[float]:
    """Return link_lists.bin / data_level0.bin size ratio for a segment.

    ``None`` means the ratio is not meaningful, usually because one file is
    missing or data_level0.bin is empty. ``float("inf")`` means the files were
    present but could not be statted safely, which should be treated as
    suspicious by callers.
    """

    link_path = os.path.join(seg_dir, "link_lists.bin")
    data_path = os.path.join(seg_dir, "data_level0.bin")

    if not (os.path.isfile(link_path) and os.path.isfile(data_path)):
        return None

    try:
        data_size = os.path.getsize(data_path)
        link_size = os.path.getsize(link_path)
    except OSError:
        return float("inf")

    if data_size <= 0:
        return None

    return link_size / data_size


_MEMO_WRITE_OPCODES = frozenset({"PUT", "BINPUT", "LONG_BINPUT"})


def _hnsw_metadata_pickle_intact(path: str, *, strict: bool = True) -> bool:
    """Return True when ``path`` is a complete, structurally sane pickle stream.

    ChromaDB writes ``index_metadata.pickle`` last during a persist, so an
    intact pickle envelope — protocol marker ``0x80`` at the head, ``STOP``
    byte ``0x2e`` at the tail — proves the flush finished. A damaged pickle
    can still bear that envelope while carrying a memo index far beyond the
    file size, which makes ``pickle.Unpickler.load`` allocate gigabytes before
    it fails. Walk the opcode stream without constructing objects and reject
    such memo writes before any unpickler gets a chance to size its memo.
    With ``strict=False`` the envelope remains sufficient when the opcode
    walk cannot parse a synthetic or legacy payload.
    """
    try:
        size = os.path.getsize(path)
        if size < 16:
            return False
        with open(path, "rb") as f:
            head = f.read(1)
            f.seek(-1, 2)
            tail = f.read(1)
            f.seek(0)
            if head != b"\x80" or tail != b"\x2e":
                return False
            for opcode, arg, _pos in pickletools.genops(f):
                if opcode.name == "STOP":
                    return True
                if opcode.name in _MEMO_WRITE_OPCODES and isinstance(arg, int) and arg > size:
                    return False
    except OSError:
        return False
    except (Exception, MemoryError):
        # The envelope check above is the persist-completion marker; strict
        # callers additionally require the whole opcode stream to parse.
        return not strict
    return not strict


def _hnsw_metadata_marker_intact(seg_dir: str) -> bool:
    """Return True when ``index_metadata.pickle`` bears a complete envelope.

    ChromaDB writes ``index_metadata.pickle`` last during a persist, so an
    intact pickle envelope — protocol marker ``0x80`` at the head, ``STOP``
    byte ``0x2e`` at the tail — proves the flush finished. Used as a
    persist-completion marker: when present, the segment's on-disk shape
    (including an all-layer-0 index with an empty ``link_lists.bin``) is the
    one chromadb intentionally serialized, not a half-written one.

    Never constructs objects: it checks the envelope and walks the memo
    opcodes, which is enough to tell a complete write from truncation,
    zero-fill, or an impossible memo index. Assumes pickle protocol >= 2.
    """
    return _hnsw_metadata_pickle_intact(
        os.path.join(seg_dir, "index_metadata.pickle"), strict=False
    )


def _hnsw_link_lists_is_usable_for_payload(seg_dir: str) -> bool:
    """Return False when a non-trivial HNSW payload looks like a partial flush.

    A zero-byte ``link_lists.bin`` is *not* corruption on its own. hnswlib
    stores the entire layer-0 graph inside ``data_level0.bin`` and only writes
    ``link_lists.bin`` for elements promoted to level > 0. A small or
    low-fanout index where every element stays on layer 0 therefore
    serializes an empty ``link_lists.bin`` and loads/searches fine.
    Treating that shape as corruption produced a self-perpetuating quarantine
    loop: repair rebuilt the byte-identical all-layer-0 segment, which the next
    cold start quarantined again, accumulating drift dirs without bound.

    An empty ``link_lists.bin`` only signals trouble when the persist was
    interrupted before it could finish. ChromaDB writes
    ``index_metadata.pickle`` last, so an intact metadata envelope proves the
    flush completed and the empty ``link_lists.bin`` is the legitimate
    all-layer-0 shape. Only when there is real payload, an empty
    ``link_lists.bin``, *and* no completion marker do we treat the segment as a
    partial flush.
    """
    data_path = os.path.join(seg_dir, "data_level0.bin")
    link_path = os.path.join(seg_dir, "link_lists.bin")

    try:
        if not os.path.isfile(data_path):
            return True

        data_size = os.path.getsize(data_path)
        if data_size <= _HNSW_MISSING_METADATA_DATA_FLOOR:
            return True

        if os.path.isfile(link_path) and os.path.getsize(link_path) > 0:
            return True
    except OSError:
        return False

    # Real payload with an empty/absent link_lists.bin: legitimate only when
    # the persist completed (all-layer-0 index), proven by an intact metadata
    # marker. Otherwise it is a half-written segment chromadb could segfault on.
    return _hnsw_metadata_marker_intact(seg_dir)


def _hnsw_payload_appears_sane(seg_dir: str) -> bool:
    """Return False when HNSW payload files are structurally implausible."""
    if not _hnsw_link_lists_is_usable_for_payload(seg_dir):
        return False

    ratio = _hnsw_link_to_data_ratio(seg_dir)
    return ratio is None or ratio <= _HNSW_LINK_TO_DATA_MAX_RATIO


# HNSW batch/sync thresholds applied at collection creation — chromadb's own
# documented defaults (chromadb/api/configuration.py:263-273,
# chromadb/api/collection_configuration.py:451-454,
# chromadb/segment/impl/vector/hnsw_params.py:79-80, and
# https://docs.trychroma.com/docs/collections/configure).
#
# Both ran at 2 because a sub-threshold mine left index_metadata.pickle
# absent, and quarantine_stale_hnsw renamed the segment away. Three findings on
# chromadb 1.5.9 (PersistentClient / Rust bindings, single writer) retire that:
#
#   * 2 SITS OUTSIDE CHROMA'S OWN DECLARED VALID RANGE. hnsw_params.py:21-22
#     validates both knobs as `isinstance(p, int) and p > 2`. Not an inequality
#     between the two — a floor on each.
#
#   * IT COSTS WRITE AMPLIFICATION, measured. Bytes written (/proc/self/io) for
#     one mine of N records, 64-dim, num_threads=1, identical corpus and seed:
#
#         N        2/2        100/1000     ratio
#         10,000    47.1 MB    28.1 MB     1.67x
#         20,000   127.4 MB    60.0 MB     2.12x
#         40,000   390.3 MB   134.0 MB     2.91x
#
#     Two runs at N=20,000 reproduced within 0.1%. sync_threshold dominates:
#     3/3 measured identical to 2/2, and 1000/1000 identical to 100/1000. The
#     ratio grows with collection size, so the cost is worst on the largest
#     palaces.
#
#   * IT BUYS NOTHING. A 5-record collection at 100/1000 — far below the
#     threshold, so no persist ever fires — reads back whole from a FRESH
#     PROCESS (count and vector query both answer). On that artifact
#     link_lists.bin is 0 bytes with no index_metadata.pickle, which is the
#     trigger shape exactly, and quarantine_stale_hnsw() creates no drift dir:
#     _segment_appears_healthy reads it as never-persisted rather than as a torn
#     persist.
#
# NOT claimed here: that a small sync_threshold is a known chroma failure mode.
# No such report was found in chroma's issues or docs, and chroma's own guidance
# runs the other way (raise sync_threshold for bulk inserts). The Python
# persist path that chroma#6975 describes does not execute under the
# Rust bindings at all — hnswlib is not a dependency of this line.
#
# A palace keeps whatever thresholds it was created under;
# `repair --mode from-sqlite --archive-existing` re-creates it under these.
_HNSW_WRITE_DEFAULTS = {
    "hnsw:batch_size": 100,
    "hnsw:sync_threshold": 1000,
}


def _hnsw_creation_metadata(options: Optional[dict]) -> dict:
    """Build the ``metadata=`` dict for a fresh collection from caller options.

    Centralizes the HNSW knobs so a multi-collection palace can tune each
    collection at creation while the base keeps every config value in the
    ``collection_metadata`` table where the divergence guard, the cosine-space
    detector (``ChromaCollection.distance_metric``), and ``_read_sync_threshold``
    already read it. The legacy ``metadata=`` keys are kept deliberately: the
    modern ``configuration=`` API stores the same parameters in
    ``configuration_json`` instead, leaving ``collection.metadata`` empty and
    silently blinding all of that existing tooling.

    Caller option -> chromadb metadata key:

    * ``hnsw_space``       -> ``hnsw:space``        (default ``"cosine"``)
    * ``num_threads``      -> ``hnsw:num_threads``  (default 1; serializes inserts)
    * ``ef_construction``  -> ``hnsw:construction_ef``
    * ``max_neighbors``    -> ``hnsw:M``
    * ``sync_threshold``   -> ``hnsw:sync_threshold``
    * ``batch_size``       -> ``hnsw:batch_size``

    ``sync_threshold``/``batch_size`` default to chromadb's own values
    (:data:`_HNSW_WRITE_DEFAULTS`), which amortize the index flush across a
    mine. A caller tunes them per collection; a caller writing far fewer
    records than the threshold still keeps them (the Rust writer holds the
    sub-threshold tail durable — see :data:`_HNSW_WRITE_DEFAULTS`).
    ``ef_construction``/``max_neighbors`` are omitted when the caller does not
    set them, so chromadb applies its own defaults.
    """
    opts = options if isinstance(options, dict) else {}
    md: dict[str, Any] = {
        "hnsw:space": opts.get("hnsw_space", "cosine"),
        "hnsw:num_threads": int(opts.get("num_threads", 1)),
        **_HNSW_WRITE_DEFAULTS,
    }
    if "ef_construction" in opts and opts["ef_construction"] is not None:
        md["hnsw:construction_ef"] = int(opts["ef_construction"])
    if "max_neighbors" in opts and opts["max_neighbors"] is not None:
        md["hnsw:M"] = int(opts["max_neighbors"])
    if "sync_threshold" in opts and opts["sync_threshold"] is not None:
        md["hnsw:sync_threshold"] = int(opts["sync_threshold"])
    if "batch_size" in opts and opts["batch_size"] is not None:
        md["hnsw:batch_size"] = int(opts["batch_size"])
    return md


def _caller_vector_schema(options: Optional[dict]):
    """Build an embedding-function-free schema for caller vectors."""
    opts = options if isinstance(options, dict) else {}

    def option_int(
        name: str,
        default: int,
    ) -> int:
        value = opts.get(name)
        return default if value is None else int(value)

    hnsw_options: dict[str, Any] = {
        "num_threads": option_int(
            "num_threads",
            1,
        ),
        "batch_size": option_int(
            "batch_size",
            _HNSW_WRITE_DEFAULTS["hnsw:batch_size"],
        ),
        "sync_threshold": option_int(
            "sync_threshold",
            _HNSW_WRITE_DEFAULTS["hnsw:sync_threshold"],
        ),
    }

    for option in (
        "ef_construction",
        "max_neighbors",
    ):
        if opts.get(option) is not None:
            hnsw_options[option] = int(opts[option])

    import chromadb

    return chromadb.Schema().create_index(
        config=chromadb.VectorIndexConfig(
            embedding_function=None,
            hnsw=chromadb.HnswIndexConfig(**hnsw_options),
            space=str(opts.get("hnsw_space") or "cosine"),
        )
    )


def _collection_vector_index_config(
    collection,
):
    """Return Chroma's live #embedding vector config, if available."""
    try:
        values = collection.schema.keys.get("#embedding")
        vector_index = values.float_list.vector_index

        if vector_index is None:
            return None

        return vector_index.config
    except (
        AttributeError,
        KeyError,
        TypeError,
    ):
        return None


def _caller_vector_embedding_sources(
    collection,
) -> list[str]:
    """Return active or unverifiable Chroma embedding sources."""
    sources: list[str] = []
    missing = object()

    client_embedding_function = getattr(
        collection,
        "_embedding_function",
        missing,
    )

    if client_embedding_function is missing:
        sources.append("client-unavailable")
    elif client_embedding_function is not None:
        sources.append("client")

    configuration = getattr(
        collection,
        "configuration",
        missing,
    )

    if not isinstance(
        configuration,
        dict,
    ):
        sources.append("configuration-unavailable")
    elif configuration.get("embedding_function") is not None:
        sources.append("configuration")

    vector_config = _collection_vector_index_config(collection)

    if vector_config is None:
        sources.append("schema-unavailable")
    elif (
        getattr(
            vector_config,
            "embedding_function",
            None,
        )
        is not None
    ):
        sources.append("schema")

    return sources


def _require_caller_vector_collection(
    collection,
) -> None:
    """Fail closed unless every live Chroma embedding source is disabled."""
    sources = _caller_vector_embedding_sources(collection)

    if not sources:
        return

    raise ValueError(
        "caller-vector mode requires an "
        "embedding-function-free Chroma collection; "
        "active or unverifiable sources: "
        f"{', '.join(sources)}. "
        "Create a new caller-vector collection or rebuild "
        "this collection with an EF-free schema."
    )


def _read_collection_schema(
    connection,
    collection_name: str,
) -> Optional[dict]:
    """Read a collection's persisted schema_str when supported."""
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(collections)").fetchall()
    }

    if "schema_str" not in columns:
        return None

    row = connection.execute(
        """
        SELECT schema_str
        FROM collections
        WHERE name = ?
        """,
        (collection_name,),
    ).fetchone()

    if not row or not row[0]:
        return None

    try:
        schema = json.loads(row[0])
    except (
        TypeError,
        json.JSONDecodeError,
    ):
        return None

    return schema if isinstance(schema, dict) else None


def _schema_hnsw_config(
    schema: Optional[dict],
) -> Optional[dict]:
    """Return the persisted #embedding HNSW configuration."""
    try:
        hnsw = schema["keys"]["#embedding"]["float_list"]["vector_index"]["config"].get("hnsw")
    except (
        KeyError,
        TypeError,
    ):
        return None

    return hnsw if isinstance(hnsw, dict) else None


# Below this size, data_level0.bin is too small for a meaningful HNSW graph.
# Used by _hnsw_link_lists_is_usable_for_payload (empty link_lists is fine
# when data is trivially small) and _missing_dimensionality_appears_recoverable
# (don't attempt recovery on segments with negligible data).
_HNSW_MISSING_METADATA_DATA_FLOOR = 1024

# Lower bound on the bytes one HNSW element can occupy in data_level0.bin,
# used to derive a capacity CEILING from payload size when
# index_metadata.pickle is absent. A real element costs dim*4 bytes for the
# vector alone (1,536 at dim=384) plus link and label overhead, so 256 sits
# far below any real configuration: it over-estimates capacity, which means
# the stub check below only fires on unambiguous cases and never on a
# segment that is merely lagging.
_HNSW_MIN_BYTES_PER_ELEMENT = 256


def _hnsw_capacity_ceiling_from_payload(palace_path: str, segment_id: str) -> Optional[int]:
    """Upper bound on the elements a segment's payload could hold, or None.

    Returns None when ``data_level0.bin`` does not exist: a segment that has
    never written payload is genuinely fresh, and its missing pickle says
    nothing about whether vector search is usable. When payload IS present,
    its size caps how many elements the segment can possibly hold, which is
    enough to recognise a replacement stub standing in for a lost index
    without loading the segment.
    """
    data_path = os.path.join(palace_path, segment_id, "data_level0.bin")
    try:
        if not os.path.isfile(data_path):
            return None
        return os.path.getsize(data_path) // _HNSW_MIN_BYTES_PER_ELEMENT
    except OSError:
        return None


def _segment_appears_healthy(seg_dir: str) -> bool:
    """Return True if a chromadb HNSW segment dir looks intact.

    Sniff-tests the chromadb-written segment metadata file
    (``index_metadata.pickle``) for its expected format bytes without
    parsing it. ChromaDB writes that file after a successful HNSW flush;
    a complete write starts with byte ``0x80`` and ends with byte
    ``0x2e`` (the protocol/terminator byte sequence chromadb serializes
    with).

    When metadata is missing, the segment is either *never-persisted*
    (sub-threshold: fewer records than ``batch_size``, so chromadb never
    triggered ``_persist()``) or *partially flushed* (persist started but
    crashed).  The two are distinguished by ``link_lists.bin``: chromadb
    writes link data during persist, so an empty/absent ``link_lists.bin``
    together with absent metadata means no persist was ever attempted.
    Note: ``data_level0.bin`` is pre-allocated at index creation and its
    size does not indicate actual record count.

    Deliberately format-sniffs only; never deserializes. Deserialization
    can execute arbitrary code, and the byte-sniff is sufficient to
    distinguish a complete write from truncation, zero-fill, or
    partial-flush corruption.

    Assumes pickle protocol >= 2 (``0x80`` PROTO marker). Matches what
    chromadb writes today; if a future chromadb version emits protocol
    0/1 segments, this check would start returning False on healthy
    files and quarantine_stale_hnsw would conservatively rename them
    out of the way.
    """
    binary_header = _read_hnsw_binary_header(seg_dir)
    if binary_header is not None and _hnsw_binary_header_has_impossible_counts(binary_header):
        return False

    meta_path = os.path.join(seg_dir, "index_metadata.pickle")

    if not os.path.isfile(meta_path):
        link_path = os.path.join(seg_dir, "link_lists.bin")
        try:
            link_has_data = os.path.isfile(link_path) and os.path.getsize(link_path) > 0
        except OSError:
            return False
        # Both absent → sub-threshold, never persisted.
        # link_lists written but metadata not → interrupted persist.
        return not link_has_data

    if not _hnsw_payload_appears_sane(seg_dir):
        return False

    return _hnsw_metadata_marker_intact(seg_dir)


def _is_segment_dir_name(name: str) -> bool:
    return "-" in name and not name.startswith(".")


def _is_quarantined_name(name: str) -> bool:
    return _DRIFT_SUFFIX in name or _CORRUPT_SUFFIX in name


def _process_has_open_segment_file(proc_dir: str, segment_prefix: str) -> bool:
    fd_dir = os.path.join(proc_dir, "fd")
    try:
        descriptors = os.listdir(fd_dir)
    except OSError:
        return False

    for descriptor in descriptors:
        descriptor_path = os.path.join(fd_dir, descriptor)
        try:
            open_file = os.readlink(descriptor_path)
        except OSError:
            continue

        if open_file.startswith(segment_prefix):
            return True
    return False


def _process_has_mapped_segment_file(proc_dir: str, segment_prefix: str) -> bool:
    maps_path = os.path.join(proc_dir, "maps")
    try:
        with open(maps_path, encoding="utf-8", errors="replace") as memory_maps:
            return any(segment_prefix in mapped_region for mapped_region in memory_maps)
    except OSError:
        return False


def _segment_holder_pid(seg_dir: str) -> Optional[int]:
    """Return a holder PID from /proc, or None if no holder is visible."""
    resolved_seg_dir = os.path.realpath(seg_dir)
    segment_prefix = f"{resolved_seg_dir}{os.sep}"
    try:
        process_names = os.listdir("/proc")
    except OSError:
        return None

    for process_name in process_names:
        if not process_name.isdigit():
            continue

        proc_dir = os.path.join("/proc", process_name)
        if _process_has_open_segment_file(proc_dir, segment_prefix):
            return int(process_name)
        if _process_has_mapped_segment_file(proc_dir, segment_prefix):
            return int(process_name)
    return None


def _segment_is_held(seg_dir: str) -> bool:
    # A process with open or mapped files can keep writing into the renamed directory.
    holder_pid = _segment_holder_pid(seg_dir)
    if holder_pid is None:
        return False

    logger.warning(
        "Skipped HNSW quarantine for %s: process %d holds its files.",
        seg_dir,
        holder_pid,
    )
    return True


def _segment_last_write_epoch(db_path: str, seg_id: str) -> Optional[float]:
    """Newest ``embeddings.created_at`` for one HNSW segment, as epoch seconds.

    Chroma flushes HNSW segment files asynchronously and only above its sync
    threshold, so a segment's mtime says when ITS data was last persisted —
    not when the palace was last written. The shared ``chroma.sqlite3`` mtime
    moves with *every* collection's writes, which made long-idle collections
    look perpetually stale against it.

    Chroma's keying (verified against a production chroma.sqlite3,
    2026-11-02): ``embeddings`` rows belong to the collection's METADATA
    segment — the HNSW dir name is the VECTOR segment's id and never appears
    in ``embeddings.segment_id``. The baseline therefore resolves the VECTOR
    segment's collection, then reads the newest write across that
    collection's METADATA segments (two hops).

    Cost note: chroma 1.5.9 has no (segment_id, created_at) index, so the
    MAX reads the collection's embeddings rows — on the order of tens of
    milliseconds per full scan on a 135k-row production palace (warm-cache
    measurements vary by plan and cache state; treat any sub-100ms figure
    as machine-specific). The scan re-arms on palace disk change, so this
    re-runs during runtime after writes, not only at server start. A
    collection whose METADATA segment has no embeddings rows yet resolves
    MAX to NULL and falls back to the shared sqlite mtime like an orphan.

    ``created_at`` observes INSERTIONS only: a delete removes the newest row
    (dropping MAX to an older one) and an update rewrites state without
    touching it, so a flush applied after either leaves the HNSW files newer
    than this value. The caller must not let that unvouched flush suppress
    the integrity gate — see the flush_unvouched path in
    :func:`quarantine_stale_hnsw`.

    Reads go through :func:`open_palace_reader` — the one door for palace
    sqlite access — so a per-call close cannot drop Chroma's file locks.
    Returns ``None`` on any sqlite error, missing schema, unparseable value,
    or an orphaned dir with no ``segments`` row; callers fall back to the
    shared-sqlite mtime (the previous behavior). ``created_at`` is the
    schema's naive-UTC ``CURRENT_TIMESTAMP`` default; parsed as UTC rather
    than guessed.
    """
    try:
        con = open_palace_reader(db_path, timeout=5)
    except (sqlite3.Error, ValueError):
        return None
    try:
        row = con.execute(
            "SELECT MAX(e.created_at) FROM embeddings e WHERE e.segment_id IN ("
            "  SELECT s2.id FROM segments s2"
            "  WHERE s2.scope = 'METADATA'"
            "    AND s2.collection = ("
            "      SELECT s1.collection FROM segments s1"
            "      WHERE s1.id = ? AND s1.scope = 'VECTOR'))",
            (seg_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if not row or row[0] is None:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(str(row[0]))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.timestamp()


# Ledger of quarantines that left the vector index short. Chroma rebuilds a
# renamed segment by replaying ``embeddings_queue``, but it purges that queue up
# to the flushed watermark, so every vector the old index had already flushed is
# gone from the replacement while its ``embeddings`` row survives. ``count()``
# and unfiltered search stay plausible; the capacity probe only notices a
# shortfall above its flush-lag threshold. The ledger records the loss at the
# one moment it is known exactly, keyed by the VECTOR segment id, so the probe
# reports the index as diverged until a rebuild replaces that segment.
_QUARANTINE_LEDGER_FILENAME = "hnsw_quarantine.json"


def _quarantine_ledger_path(palace_path: str) -> str:
    return os.path.join(palace_path, _QUARANTINE_LEDGER_FILENAME)


def _read_quarantine_ledger(palace_path: str) -> dict:
    """Return the ledger's ``{segment_id: entry}`` map; empty when absent or unreadable."""
    try:
        with open(_quarantine_ledger_path(palace_path), encoding="utf-8") as ledger_file:
            ledger = json.load(ledger_file)
    except (OSError, ValueError):
        return {}
    if not isinstance(ledger, dict):
        return {}
    return {
        segment_id: entry
        for segment_id, entry in ledger.items()
        if isinstance(segment_id, str) and isinstance(entry, dict)
    }


def _write_quarantine_ledger(palace_path: str, ledger: dict) -> None:
    ledger_path = _quarantine_ledger_path(palace_path)
    if not ledger:
        with contextlib.suppress(FileNotFoundError):
            os.remove(ledger_path)
        return
    atomic_write_json(ledger_path, ledger)


def _unreplayable_embedding_count(palace_path: str, segment_id: str) -> Optional[int]:
    """Embeddings a rebuild of ``segment_id`` could not get back from the queue.

    ``0`` means renaming the segment loses nothing: the palace has no database
    yet, the directory is not a VECTOR segment the database knows, or every
    embedding can be reconstructed from a complete, consistent queue history.
    ``None`` means vector equivalence could not be established, and the caller
    must treat that as a possible loss, never as "nothing was lost". A retained
    creation alone is insufficient: later vector updates may be missing, and
    an ADD may have been ignored because the ID already existed.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return 0
    try:
        conn = open_palace_reader(db_path)
        try:
            # Keep all evidence queries on one SQLite snapshot.
            conn.execute("BEGIN")
            owner = conn.execute(
                "SELECT collection FROM segments WHERE id = ? AND scope = 'VECTOR'",
                (segment_id,),
            ).fetchone()
            if not owner or owner[0] is None:
                return 0
            collection_id = owner[0]
            # A 0.6.x BLOB seq_id sorts after every integer, so the comparison
            # below would silently count it as replayable.
            legacy_seq_ids = conn.execute(
                """
                SELECT 1
                FROM embeddings e
                JOIN segments s ON e.segment_id = s.id
                WHERE s.collection = ? AND typeof(e.seq_id) != 'integer'
                LIMIT 1
                """,
                (collection_id,),
            ).fetchone()
            if legacy_seq_ids:
                return None
            # Metadata-only updates advance embeddings.seq_id without replacing
            # the vector. Comparing that number with the queue floor can report
            # zero loss after every original vector was purged. Check retained
            # vector-bearing creation records for each current ID instead.
            # Chroma's SQLite operation codes: ADD=0, UPDATE=1, UPSERT=2, DELETE=3.
            topic = f"persistent://default/default/{collection_id}"
            invalid_queue = conn.execute(
                "SELECT 1 FROM embeddings_queue WHERE topic = ? AND "
                "(typeof(seq_id) != 'integer' OR operation NOT IN (0, 1, 2, 3) "
                "OR operation IS NULL) LIMIT 1",
                (topic,),
            ).fetchone()
            if invalid_queue:
                return None
            lost, uncertain = conn.execute(
                """
                WITH replay AS (
                    SELECT id,
                        MAX(CASE WHEN operation IN (0, 2)
                            AND typeof(vector) = 'blob' AND length(vector) > 0
                            THEN seq_id END) AS creation,
                        MAX(CASE WHEN operation = 1
                            AND typeof(vector) = 'blob' AND length(vector) > 0
                            THEN seq_id END) AS vector_update,
                        MAX(CASE WHEN operation = 3 THEN seq_id END) AS deletion
                    FROM embeddings_queue WHERE topic = ? GROUP BY id
                )
                SELECT
                    COALESCE(SUM(CASE WHEN r.creation > COALESCE(r.deletion, -1)
                        THEN 0 ELSE 1 END), 0),
                    COALESCE(SUM(CASE WHEN r.creation > COALESCE(r.deletion, -1)
                        THEN 0 WHEN r.vector_update > COALESCE(r.deletion, -1)
                        THEN 1 ELSE 0 END), 0)
                FROM embeddings e
                JOIN segments s ON e.segment_id = s.id
                LEFT JOIN replay r ON r.id = e.embedding_id
                WHERE s.collection = ? AND s.scope = 'METADATA'
                """,
                (topic, collection_id),
            ).fetchone()
            # An UPDATE without a retained creation is not proof of a complete
            # replay across supported Chroma versions. Keep that case unknown.
            if uncertain:
                return None
            if lost:
                return int(lost)

            # Queue sequence numbers are database-wide, not collection-local.
            # Without the complete prefix we cannot distinguish an effective ADD
            # from an ignored duplicate, or exclude a purged vector UPDATE before
            # a retained metadata-only update. Gaps (including foreign-collection
            # purges) are conservatively unknown, not evidence of vector fidelity.
            # This intentionally does not certify recovery from arbitrary suffixes.
            count, first, last, integer_count = conn.execute(
                "SELECT COUNT(*), MIN(seq_id), MAX(seq_id), "
                "COALESCE(SUM(typeof(seq_id) = 'integer'), 0) FROM embeddings_queue"
            ).fetchone()
            if count and (first != 1 or last != count or integer_count != count):
                return None
            invalid_vector = conn.execute(
                "SELECT 1 FROM embeddings_queue WHERE topic = ? AND "
                "(id IS NULL OR (vector IS NOT NULL AND "
                "(typeof(vector) != 'blob' OR length(vector) = 0))) LIMIT 1",
                (topic,),
            ).fetchone()
            if invalid_vector:
                return None

            # Reconstruct effective live IDs and their last accepted operation.
            # Only the first ADD after a DELETE creates the ID; subsequent ADDs
            # are ignored. UPDATE/UPSERT advance an existing ID, including valid
            # metadata-only operations, without requiring a new vector payload.
            # Compare both ways: missing DELETE history must not resurrect an ID
            # which is no longer present in the metadata segment.
            inconsistent = conn.execute(
                """
                WITH history AS (
                    SELECT * FROM embeddings_queue WHERE topic = ?
                ), deletions AS (
                    SELECT id, MAX(seq_id) AS seq FROM history
                    WHERE operation = 3 GROUP BY id
                ), creations AS (
                    SELECT h.id, MIN(h.seq_id) AS seq
                    FROM history h LEFT JOIN deletions d ON d.id = h.id
                    WHERE h.seq_id > COALESCE(d.seq, -1)
                        AND h.operation IN (0, 2)
                        AND typeof(h.vector) = 'blob' AND length(h.vector) > 0
                    GROUP BY h.id
                ), replay AS (
                    SELECT c.id, MAX(h.seq_id) AS seq
                    FROM creations c JOIN history h ON h.id = c.id AND h.seq_id >= c.seq
                    WHERE h.seq_id = c.seq OR h.operation IN (1, 2)
                    GROUP BY c.id
                ), current AS (
                    SELECT e.embedding_id AS id, e.seq_id AS seq
                    FROM embeddings e JOIN segments s ON e.segment_id = s.id
                    WHERE s.collection = ? AND s.scope = 'METADATA'
                )
                SELECT 1 FROM current c LEFT JOIN replay r ON r.id = c.id
                WHERE r.id IS NULL OR c.seq != r.seq
                UNION ALL
                SELECT 1 FROM replay r LEFT JOIN current c ON c.id = r.id
                WHERE c.id IS NULL
                LIMIT 1
                """,
                (topic, collection_id),
            ).fetchone()
            return None if inconsistent else 0
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        logger.debug("Could not measure replay coverage for %s", segment_id, exc_info=True)
        return None


#: The repair that works on an index Chroma cannot open: it reads the rows from
#: ``chroma.sqlite3`` and keeps the original palace beside the rebuilt one.
REBUILD_FROM_SQLITE_COMMAND = "mempalace repair --mode from-sqlite --archive-existing"


class HNSWReplayIncompleteError(RuntimeError):
    """Automatic native recovery cannot establish complete vector replay."""


def _quarantine_segment_dir(
    palace_path: str, seg_dir: str, target: str, reason: str, *, require_replay: bool = False
) -> bool:
    """Rename ``seg_dir`` to ``target``, recording any loss the rename causes.

    The ledger entry is written before the rename: a crash between the two
    leaves a healthy index reported as diverged, which a repair clears, where
    the opposite order would leave a short index reported as healthy.
    """
    segment_id = os.path.basename(seg_dir)
    unreplayable = _unreplayable_embedding_count(palace_path, segment_id)
    if require_replay and unreplayable != 0:
        coverage = (
            "complete replay could not be established"
            if unreplayable is None
            else f"{unreplayable:,} vector(s) have no retained replay source"
        )
        raise HNSWReplayIncompleteError(
            f"Cannot automatically quarantine HNSW segment {seg_dir}: {coverage}. "
            "Original segment files were preserved; the unsafe native index was not opened. "
            "Close palace clients and recover into a separate destination with "
            "`mempalace --palace <new-palace> repair --mode from-sqlite --source <original-palace>`; "
            "this re-embeds documents and requires the original embedding configuration."
        )
    recorded = unreplayable != 0
    previous: Optional[dict] = None
    if recorded:
        ledger = _read_quarantine_ledger(palace_path)
        previous = ledger.get(segment_id)
        ledger[segment_id] = {
            "unreplayable": unreplayable,
            "quarantined_to": os.path.basename(target),
            "reason": reason,
        }
        _write_quarantine_ledger(palace_path, ledger)

    try:
        os.rename(seg_dir, target)
    except OSError:
        if recorded:
            ledger = _read_quarantine_ledger(palace_path)
            if previous is not None:
                ledger[segment_id] = previous
            else:
                ledger.pop(segment_id, None)
            with contextlib.suppress(OSError):
                _write_quarantine_ledger(palace_path, ledger)
        raise

    if recorded:
        lost = "an unmeasured number of" if unreplayable is None else f"{unreplayable:,}"
        logger.error(
            "Quarantine of %s leaves %s embedding(s) that Chroma's write-ahead queue "
            "can no longer replay, so the rebuilt index will be incomplete. Vector "
            "reads are disabled until `mempalace repair` rebuilds it; drawers stay "
            "intact in SQLite and the old index is kept at %s.",
            seg_dir,
            lost,
            target,
        )
    return True


def _ledger_unreplayable_count(entry: dict) -> Optional[int]:
    value = entry.get("unreplayable")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _incomplete_rebuild_message(entry: dict) -> str:
    unreplayable = _ledger_unreplayable_count(entry)
    lost = (
        f"{unreplayable:,} embedding(s)"
        if unreplayable is not None
        else "an unmeasured number of embeddings"
    )
    return (
        f"The HNSW segment was quarantined ({entry.get('reason', 'unsafe to open')}) and "
        f"Chroma's write-ahead queue could not replay {lost} into its replacement, so "
        "the vector index is incomplete. Vector reads are disabled until "
        "`mempalace repair` rebuilds it. Drawers are intact in SQLite; the old index "
        f"is kept at {entry.get('quarantined_to', 'the quarantined directory')}."
    )


# Segments whose current flush version (data_level0.bin mtime) already passed
# the unvouched-flush sniff in quarantine_stale_hnsw. Keyed by (palace path,
# segment dir name), valued by the mtime sniffed; a re-flush re-arms it.
# Process-local like ChromaBackend._quarantined_paths: a restart re-sniffs
# once, and concurrent scans are safe because the sniff is a read-only
# idempotent check (worst case: one duplicate DEBUG line).
_UNVOUCHED_FLUSH_SNIFFED: dict[tuple[str, str], float] = {}


def _stale_hnsw_segments(
    palace_path: str, stale_seconds: float = 300.0, *, sound: Optional[dict] = None
) -> Iterator[tuple[str, str]]:
    """Yield ``(segment dir, reason)`` for each dir :func:`quarantine_stale_hnsw` would rename.

    Read-only. ``sound`` is the capacity probe's record of segments whose
    metadata loaded (see ``_SOUND_HNSW_SEGMENTS``). The probe runs far more
    often than an open, so with it a structurally healthy segment is passed
    over before the timestamp query and the opcode walk.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return

    try:
        sqlite_mtime = os.path.getmtime(db_path)
        entries = os.listdir(palace_path)
    except OSError:
        return

    for name in entries:
        if not _is_segment_dir_name(name):
            continue

        if _is_quarantined_name(name):
            continue

        seg_dir = os.path.join(palace_path, name)
        if not os.path.isdir(seg_dir):
            continue

        hnsw_bin = os.path.join(seg_dir, "data_level0.bin")
        if not os.path.isfile(hnsw_bin):
            continue

        try:
            hnsw_mtime = os.path.getmtime(hnsw_bin)
        except OSError:
            continue

        payload_ratio = _hnsw_link_to_data_ratio(seg_dir)
        payload_corrupt = payload_ratio is not None and payload_ratio > _HNSW_LINK_TO_DATA_MAX_RATIO
        binary_header = _read_hnsw_binary_header(seg_dir)
        header_corrupt = binary_header is not None and _hnsw_binary_header_has_impossible_counts(
            binary_header
        )

        if (
            sound is not None
            and not payload_corrupt
            and not header_corrupt
            and (seg_dir in sound or _segment_appears_healthy(seg_dir))
        ):
            continue

        # Baseline staleness against this segment's own last write, not the
        # shared sqlite mtime — see _segment_last_write_epoch.
        own_write = _segment_last_write_epoch(db_path, name)
        baseline = own_write if own_write is not None else sqlite_mtime
        gap = baseline - hnsw_mtime

        # The own-write baseline observes insertions only: a delete or update
        # leaves MAX(created_at) behind, so a flush newer than the baseline is
        # vouched for by nothing and must not be skipped unexamined. Sniff it
        # once per flush version, pickle-present only — the sniff reads
        # pickle-absent dirs as interrupted persists, while Rust backends
        # legitimately write no pickle.
        flush_unvouched = (
            own_write is not None
            and hnsw_mtime > baseline
            and os.path.isfile(os.path.join(seg_dir, "index_metadata.pickle"))
            and _UNVOUCHED_FLUSH_SNIFFED.get((palace_path, name)) != hnsw_mtime
        )

        if (
            not payload_corrupt
            and not header_corrupt
            and gap < stale_seconds
            and not flush_unvouched
        ):
            continue

        # Stage 2: integrity gate. Mtime drift alone is not corruption because
        # Chroma flushes HNSW asynchronously. A healthy metadata file proves the
        # ordinary stale-by-mtime case is just flush lag.
        if not payload_corrupt and not header_corrupt and _segment_appears_healthy(seg_dir):
            if flush_unvouched:
                _UNVOUCHED_FLUSH_SNIFFED[(palace_path, name)] = hnsw_mtime
                logger.debug(
                    "HNSW flush on %s is newer than the segment's last "
                    "recorded write (deletes/updates do not advance the "
                    "own-write baseline); integrity sniff passed. Leaving "
                    "in place.",
                    seg_dir,
                )
                continue
            logger.info(
                "HNSW mtime gap %.0fs on %s exceeds threshold but segment "
                "metadata and payload size are intact — flush-lag, not "
                "corruption. Leaving in place.",
                gap,
                seg_dir,
            )
            continue

        if header_corrupt:
            reason = (
                "header.bin contains impossible HNSW element counts "
                f"(max={binary_header['max_elements']:,}, "
                f"current={binary_header['cur_element_count']:,})"
            )
        elif payload_corrupt:
            reason = (
                f"link_lists.bin/data_level0.bin ratio {payload_ratio:.1f}x "
                f"exceeds {_HNSW_LINK_TO_DATA_MAX_RATIO:.1f}x"
            )
        elif flush_unvouched:
            reason = (
                "integrity check failed on a flush newer than the segment's "
                "last recorded write (deletes/updates are invisible to the "
                "own-write baseline)"
            )
        else:
            reason = f"last write {gap:.0f}s newer than HNSW and integrity check failed"

        yield seg_dir, reason


def quarantine_stale_hnsw(
    palace_path: str, stale_seconds: float = 300.0, *, require_replay: bool = False
) -> list[str]:
    """Rename HNSW segment dirs that look unsafe to open.

    This catches three classes of HNSW corruption before ChromaDB opens the
    native segment reader:

    1. stale-by-mtime segments whose ``index_metadata.pickle`` fails the
       existing format sniff-test;
    2. structurally impossible HNSW payloads where ``link_lists.bin`` is much
       larger than ``data_level0.bin``.

    The second check is intentionally not gated by mtime. A segment with a
    300x link/data ratio is unsafe regardless of whether its mtime is recent;
    letting Chroma open it can SIGSEGV before Python fallback code runs.

    The original directory is renamed, not deleted, so recovery remains
    possible if the heuristic ever misfires.

    Native pre-open callers require complete replay and refuse before renaming
    when it cannot be established. Explicit maintenance callers retain the
    ledger-recording quarantine behavior when ``require_replay`` is false.
    """
    moved: list[str] = []
    for seg_dir, reason in _stale_hnsw_segments(palace_path, stale_seconds):
        if _segment_is_held(seg_dir):
            continue

        stamp = filename_stamp()
        target = f"{seg_dir}{_DRIFT_SUFFIX}{stamp}"

        try:
            _quarantine_segment_dir(
                palace_path, seg_dir, target, reason, require_replay=require_replay
            )
            moved.append(target)
            logger.warning(
                "Quarantined corrupt HNSW segment %s (%s); renamed to %s",
                seg_dir,
                reason,
                target,
            )
        except OSError as exc:
            if require_replay:
                raise HNSWReplayIncompleteError(
                    f"Automatic HNSW quarantine failed for {seg_dir}; "
                    "the unsafe native index was not opened. Close palace clients "
                    "and inspect the preserved recovery sources before retrying."
                ) from exc
            logger.exception("Failed to quarantine corrupt HNSW segment %s", seg_dir)

    return moved


def _vector_segment_id(palace_path: str, collection_name: str) -> Optional[str]:
    """Return the VECTOR segment UUID for ``collection_name`` or ``None``.

    Reads ``chroma.sqlite3`` directly so we never have to load a segment
    that may segfault on open (the HNSW divergence crash).
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return None
    try:
        conn = open_palace_reader(db_path)
        try:
            row = conn.execute(
                """
                SELECT s.id
                FROM segments s
                JOIN collections c ON s.collection = c.id
                WHERE c.name = ? AND s.scope = 'VECTOR'
                LIMIT 1
                """,
                (collection_name,),
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


class _PersistentDataStub:
    """Minimal stand-in for chromadb's ``PersistentData`` during safe unpickling.

    Accepts any constructor args so pickle's REDUCE opcode succeeds,
    captures ``__setstate__`` into ``__dict__``. Only used by
    :func:`_hnsw_element_count` — never persisted, never re-pickled.
    """

    def __init__(self, *args, **kwargs):
        # Some chromadb versions pickle PersistentData by passing init args
        # positionally via REDUCE. We don't care about reconstructing the
        # object faithfully — we only need the id_to_label dict — so swallow
        # all positional args and re-expose the relevant attributes via
        # __setstate__ or __dict__ population further down.
        pass

    def __setstate__(self, state):
        if isinstance(state, dict):
            self.__dict__.update(state)
        elif isinstance(state, tuple) and len(state) == 2 and isinstance(state[1], dict):
            # (slot_state, dict_state) two-tuple form — only the dict part has
            # the named attributes we care about.
            self.__dict__.update(state[1])


class _SafePersistentDataUnpickler:
    """Whitelist-only unpickler for ``index_metadata.pickle``.

    Allows only ``PersistentData`` from chromadb's HNSW module; everything
    else raises ``UnpicklingError``. Standard container types (dict, list,
    tuple, str, int, float) are handled by the pickle machinery itself
    and don't need allowlisting via ``find_class`` — only constructed
    classes do.

    This is the same trust model chromadb uses (it pickles its own files),
    but with a tight class allowlist so a tampered file can't instantiate
    arbitrary classes during deserialization.
    """

    _ALLOWED = frozenset(
        {
            (
                "chromadb.segment.impl.vector.local_persistent_hnsw",
                "PersistentData",
            ),
        }
    )

    @classmethod
    def load(cls, path: str):
        import io
        import pickle

        class _Restricted(pickle.Unpickler):
            def find_class(self, module: str, name: str):
                if (module, name) in cls._ALLOWED:
                    return _PersistentDataStub
                raise pickle.UnpicklingError(f"disallowed class: {module}.{name}")

        # Read once into an immutable bytes buffer so an in-place rewrite
        # cannot occur between the opcode scan and unpickling. Let open()/read()
        # propagate OSError naturally so callers keep transient read-access
        # handling intact, and only short-circuit when the opcode walk proves
        # an impossible memo index. Truncated streams fall through to
        # _Restricted.load() and raise EOFError as before.
        with open(path, "rb") as f:
            data = f.read()
        size = len(data)
        try:
            for opcode, arg, _pos in pickletools.genops(io.BytesIO(data)):
                if opcode.name == "STOP":
                    break
                if opcode.name in _MEMO_WRITE_OPCODES and isinstance(arg, int) and arg > size:
                    raise pickle.UnpicklingError(
                        "corrupt or unsafe index_metadata pickle: impossible memo index"
                    )
        except pickle.UnpicklingError:
            raise
        except (ValueError, KeyError, IndexError, EOFError):
            pass
        return _Restricted(io.BytesIO(data)).load()


def _hnsw_element_count(palace_path: str, segment_id: str) -> Optional[int]:
    """Return the element count chromadb thinks the HNSW segment holds.

    Reads ``index_metadata.pickle`` via a tight-allowlist unpickler and
    counts ``id_to_label`` entries. This is the count chromadb consults
    when sizing/loading the HNSW index on next open — distinct from
    hnswlib's internal ``cur_element_count`` in the binary files. For
    the divergence check this is the number that matters, because it
    is what gets compared against ``count() * resize_factor`` when
    chromadb decides whether to resize HNSW on load.

    Uses :class:`_SafePersistentDataUnpickler` rather than chromadb's own
    ``PersistentData.load_from_file`` so the probe works even when
    ``hnswlib`` is not installed (chromadb's persistent_hnsw module
    imports hnswlib at module load — a probe that requires hnswlib would
    refuse to run in environments where the segfault risk is moot
    anyway). The allowlisted unpickler is also the safer default: the
    pickle file is owned by the same user, but a tighter trust boundary
    costs us nothing.

    Returns ``None`` when the file is absent (fresh / never-flushed
    segment) or the unpickle fails. Callers treat ``None`` as "unknown".
    """
    pickle_path = os.path.join(palace_path, segment_id, "index_metadata.pickle")
    if not os.path.isfile(pickle_path):
        return None
    seg_dir = os.path.join(palace_path, segment_id)
    signature, count = _SOUND_HNSW_SEGMENTS.get(seg_dir, (None, None))
    if signature is not None and signature == _segment_signature(seg_dir):
        return count
    id_to_label = _hnsw_id_to_label(pickle_path)
    return None if id_to_label is None else len(id_to_label)


def _hnsw_id_to_label(pickle_path: str) -> Optional[dict]:
    """Return the ``id_to_label`` mapping inside a segment metadata pickle.

    ``None`` when the file cannot be unpickled or does not carry the
    mapping. Shared by :func:`_hnsw_element_count`, which needs only its
    size, and :func:`_hnsw_indexed_ids`, which needs the drawer ids
    themselves, so both read the pickle the same guarded way.
    """
    try:
        pd = _SafePersistentDataUnpickler.load(pickle_path)
        # ChromaDB serializes PersistentData differently across versions:
        # 1.5.x writes a plain dict via ``__reduce_ex__``; older versions
        # pickled the class instance and rely on ``__setstate__`` to
        # populate ``__dict__``. Handle both shapes.
        if isinstance(pd, dict):
            id_to_label = pd.get("id_to_label")
        else:
            id_to_label = getattr(pd, "id_to_label", None)
        return id_to_label if isinstance(id_to_label, dict) else None
    except Exception:
        logger.debug("_hnsw_id_to_label failed for %s", pickle_path, exc_info=True)
        return None


def _hnsw_indexed_ids(palace_path: str, segment_id: str) -> Optional[set]:
    """Drawer ids the flushed HNSW metadata holds, for coverage accounting.

    An absent pickle returns the **empty set**, not ``None``: a segment
    that has never flushed holds zero indexed ids, and that is a measured
    zero rather than an unknown. :func:`searchable_coverage` needs the two
    apart, because "nothing flushed yet" is the ordinary state of every
    palace below its ``hnsw:sync_threshold`` and must not stop the
    measurement.

    ``None`` is reserved for a pickle that is there but unreadable, where
    counting zero flushed ids would understate coverage and raise a false
    alarm on a palace that is fine.
    """
    pickle_path = os.path.join(palace_path, segment_id, "index_metadata.pickle")
    if not os.path.isfile(pickle_path):
        return set()
    id_to_label = _hnsw_id_to_label(pickle_path)
    return None if id_to_label is None else set(id_to_label)


# Divergence threshold: chromadb's HNSW flushes asynchronously, so HNSW
# typically lags sqlite by up to ``sync_threshold`` records under active
# write load — that's the *brute-force batch* that hasn't been compacted
# into HNSW yet, plus the un-persisted tail beyond the last sync. Two
# synchronization windows worth (2 × sync_threshold) is a safe steady-
# state ceiling; anything past that is real divergence, not flush-lag.
#
# The threshold floor scales with whatever ``hnsw:sync_threshold`` the
# collection was created with (read via :func:`_read_sync_threshold`).
# ``_HNSW_DIVERGENCE_FALLBACK_FLOOR`` is the floor used when we can't
# read the collection metadata (older palaces missing the row, sqlite
# unreadable). 2000 = 2 × chromadb's default sync_threshold of 1000.
#
# Why dynamic: a palace carries whatever ``sync_threshold`` it was created
# under, and flush-lag grows to that threshold before a persist fires — up
# to 50K on a palace created under an old large guard, and 2 on one created
# under the small guard behind the hnsw segment-writer failures.
# A fixed 2000 floor would flag actively-written legacy palaces as
# DIVERGED the moment their queue exceeded 10% of sqlite_count, even
# though chromadb is behaving correctly. The floor must scale with the
# per-collection sync_threshold to distinguish real corruption (one
# palace had 176 613 missing of 192 997, orders of magnitude past any reasonable
# sync_threshold) from expected steady-state lag.
_HNSW_DIVERGENCE_FALLBACK_FLOOR = 2000
_HNSW_DIVERGENCE_FRACTION = 0.10
_HNSW_PERSISTENT_DIVERGENCE_GRACE_SECONDS = 300.0


def _read_sync_threshold(
    palace_path: str,
    collection_name: str,
) -> int:
    """Read sync_threshold from legacy metadata or schema_str."""
    db_path = os.path.join(
        palace_path,
        "chroma.sqlite3",
    )

    if not os.path.isfile(db_path):
        return 1000

    try:
        connection = open_palace_reader(db_path)
        try:
            try:
                row = connection.execute(
                    """
                    SELECT cm.int_value
                    FROM collection_metadata cm
                    JOIN collections c
                      ON cm.collection_id = c.id
                    WHERE c.name = ?
                      AND cm.key = 'hnsw:sync_threshold'
                    """,
                    (collection_name,),
                ).fetchone()
            except sqlite3.Error:
                row = None

            if row and row[0] is not None:
                return int(row[0])

            hnsw = _schema_hnsw_config(
                _read_collection_schema(
                    connection,
                    collection_name,
                )
            )

            if hnsw is not None and hnsw.get("sync_threshold") is not None:
                return int(hnsw["sync_threshold"])

            return 1000
        finally:
            connection.close()
    except Exception:
        logger.debug(
            "_read_sync_threshold failed",
            exc_info=True,
        )
        return 1000


def _collection_has_sync_threshold_metadata(
    palace_path: str,
    collection_name: str,
) -> bool:
    """Return True when metadata or schema stores sync_threshold."""
    db_path = os.path.join(
        palace_path,
        "chroma.sqlite3",
    )

    if not os.path.isfile(db_path):
        return False

    try:
        connection = open_palace_reader(db_path)
        try:
            try:
                row = connection.execute(
                    """
                    SELECT 1
                    FROM collection_metadata cm
                    JOIN collections c
                      ON cm.collection_id = c.id
                    WHERE c.name = ?
                      AND cm.key = 'hnsw:sync_threshold'
                    LIMIT 1
                    """,
                    (collection_name,),
                ).fetchone()
            except sqlite3.Error:
                row = None

            if row is not None:
                return True

            hnsw = _schema_hnsw_config(
                _read_collection_schema(
                    connection,
                    collection_name,
                )
            )

            return hnsw is not None and "sync_threshold" in hnsw
        finally:
            connection.close()
    except Exception:
        logger.debug(
            "_collection_has_sync_threshold_metadata failed",
            exc_info=True,
        )
        return False


def _hnsw_metadata_age_seconds(palace_path: str, segment_id: str) -> Optional[float]:
    """Return index_metadata.pickle age in seconds, or None when unreadable."""

    pickle_path = os.path.join(palace_path, segment_id, "index_metadata.pickle")
    try:
        return max(0.0, time.time() - os.path.getmtime(pickle_path))
    except OSError:
        return None


# Probe verdicts keyed by ``(palace_path, collection_name)``; each value is
# ``(fingerprint, segment_id, status, probed_at)``. Written as one tuple
# assignment, so a concurrent reader either sees the previous entry or the new
# one, never a half-updated pair. Two threads that miss together simply both
# run the probe and the last writer wins — a benign race, and cheaper than
# serializing every reader behind a lock.
_capacity_cache: dict[tuple[str, str], tuple[tuple, Optional[str], dict, float]] = {}

# Bumped by every :func:`reset_hnsw_capacity_cache`. A probe reads it before
# running and refuses to store its verdict if it changed meanwhile, so a probe
# already in flight when a reset lands cannot repopulate the entry the reset
# was meant to discard (the ``tool_reconnect`` race).
_capacity_cache_generation = 0

# A long-lived server watches one palace and a handful of collections, so the
# map stays tiny; the bound only exists so a process that walks many palaces
# (benchmarks, batch tooling) cannot grow it without limit.
_CAPACITY_CACHE_MAX_ENTRIES = 32

# Ceiling on how long one verdict may be reused, as a backstop for filesystems
# whose timestamps are too coarse to notice a quick rewrite: FAT32 stores mtime
# at 2 s granularity, exFAT at 10 ms, and a write that lands inside existing
# sqlite pages need not change the file size either. On ext4/APFS/NTFS the
# signature already catches every write, so this ceiling never fires in
# practice. It bounds the worst case; it is not the freshness mechanism.
_CAPACITY_CACHE_MAX_AGE_SECONDS = 10.0


def _stat_signature(path: str) -> tuple[int, int, int]:
    """Return ``(inode, mtime_ns, size)`` for ``path``, all zeros when absent.

    Catches every exception, not just ``OSError``: a palace path carrying an
    embedded null byte makes ``os.stat`` raise ``ValueError``, and
    :func:`hnsw_capacity_status` promises never to raise. An unreadable path
    simply yields the "absent" signature and the probe reports ``unknown``.
    """
    try:
        st = os.stat(path)
    except Exception:
        return (0, 0, 0)
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _db_family_signature(palace_path: str) -> tuple:
    """Signature of the sqlite files whose contents the probe depends on.

    chromadb 1.5.x leaves ``chroma.sqlite3`` in ``journal_mode=delete``, so the
    ``-wal`` sidecar usually does not exist and stat'ing it is one cheap miss.
    It is covered anyway because the journal mode belongs to the database
    rather than to this code: under WAL a writer appends rows the probe would
    count while the main file's own mtime stays put, and the verdict would
    otherwise be reused against data it never saw.

    ``-shm`` is deliberately excluded. It is the WAL index in shared memory,
    and sqlite restamps it every time a connection opens the database — even
    read-only. Including it would make the probe invalidate its own cache on
    every call, so on a WAL-mode palace the cache would never hit.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    return (
        _stat_signature(db_path),
        _stat_signature(db_path + "-wal"),
    )


def _pickle_signature(palace_path: str, segment_id: Optional[str]) -> tuple[int, int, int]:
    """Signature of the segment's ``index_metadata.pickle``."""
    if not segment_id:
        return (0, 0, 0)
    return _stat_signature(os.path.join(palace_path, segment_id, "index_metadata.pickle"))


def _header_signature(
    palace_path: str,
    segment_id: Optional[str],
) -> tuple[int, int, int]:
    """Signature of the segment's header.bin."""
    if not segment_id:
        return (0, 0, 0)
    return _stat_signature(
        os.path.join(
            palace_path,
            segment_id,
            "header.bin",
        )
    )


def _segment_id_safe(palace_path: str, collection_name: str) -> Optional[str]:
    """``_vector_segment_id`` that never raises, for the pre-probe signature."""
    try:
        return _vector_segment_id(palace_path, collection_name)
    except Exception:
        return None


# Segments whose ``index_metadata.pickle`` the probe has loaded and found sound:
# ``{segment dir: (_segment_signature, label count)}``. The pickle is the
# expensive part of the probe on a large palace, and it only changes on a flush.
_SOUND_HNSW_SEGMENTS: dict[str, tuple[tuple, Optional[int]]] = {}


def _segment_signature(seg_dir: str) -> tuple:
    """Signature of the segment files whose damage makes an open unsafe."""
    return tuple(
        _stat_signature(os.path.join(seg_dir, name))
        for name in ("header.bin", "data_level0.bin", "link_lists.bin", "index_metadata.pickle")
    )


def _palace_segments_signature(palace_path: str) -> tuple:
    """Signature of every live segment dir: damage in any of them blocks the open."""
    try:
        names = sorted(os.listdir(palace_path))
    except Exception:
        return ()
    return tuple(
        (name, _segment_signature(os.path.join(palace_path, name)))
        for name in names
        if _is_segment_dir_name(name) and not _is_quarantined_name(name)
    )


def _capacity_fingerprint(palace_path: str, segment_id: Optional[str]) -> tuple:
    """Signature over every file the probe reads: sqlite, segment files, ledger.

    All parts must be captured for the same ``segment_id`` so a rewrite of
    ``index_metadata.pickle`` is caught. The probe reads that pickle partway
    through, then makes two more sqlite calls, so a signature taken only after
    the probe returned would record a mid-probe pickle rewrite as "unchanged"
    while the verdict still reflected the pre-write file.
    """
    return (
        _db_family_signature(palace_path),
        _pickle_signature(palace_path, segment_id),
        _header_signature(palace_path, segment_id),
        _palace_segments_signature(palace_path),
        _stat_signature(_quarantine_ledger_path(palace_path)),
    )


def reset_hnsw_capacity_cache() -> None:
    """Forget every cached capacity verdict.

    The signature check already picks up on-disk changes on its own; this is
    for callers that drop all cached palace state at once (``tool_reconnect``,
    ``_force_chroma_cache_reset``) and for tests that want a probe to run
    unconditionally. Bumps the generation so a probe already running cannot
    re-store the entry this call just dropped.
    """
    global _capacity_cache_generation
    _capacity_cache_generation += 1
    _capacity_cache.clear()
    _SOUND_HNSW_SEGMENTS.clear()


def hnsw_capacity_status(palace_path: str, collection_name: str = "mempalace_drawers") -> dict:
    """Compare sqlite embedding count against HNSW element count.

    The divergence failure mode: ``max_elements`` froze at 16 384 while sqlite
    accumulated 192 997 embeddings. Every subsequent tool call segfaulted
    when chromadb tried to load the undersized HNSW. This probe runs
    *before* anything touches the segment so we can warn (or fall back to
    BM25) instead of crashing.

    Returns a dict with:

    * ``segment_id``       — VECTOR segment UUID, or ``None`` if no palace
    * ``sqlite_count``     — embeddings present in chroma.sqlite3
    * ``hnsw_count``       — elements chromadb's pickle knows about
    * ``divergence``       — ``sqlite_count - hnsw_count`` when both known
    * ``diverged``         — True when divergence exceeds the threshold, or when
      the index is damaged in a way the pre-open pass would refuse to open
    * ``status``           — ``"ok"`` | ``"diverged"`` | ``"unknown"``
    * ``message``          — human-readable summary

    Never raises — a probe that throws would defeat the point.

    A fully-measured verdict is cached per ``(palace_path, collection_name)``
    and reused while every file the probe reads is unchanged on disk.
    Each call otherwise costs a ``COUNT(*)`` over the embeddings table and a
    full unpickle of the segment metadata — the two dominant costs — plus a few
    small sqlite reads, on a path every search, duplicate check and status call
    runs through. A verdict the probe could not fully measure (``sqlite_count``
    is ``None`` from a locked database, or there is no palace yet) is returned
    but never cached, so a transient failure cannot pin a false reading.

    Freshness comes from an ``(inode, mtime_ns, size)`` signature rather than a
    wall-clock TTL, so an external writer — ``mempalace repair``, a peer mine,
    another process — invalidates the verdict as soon as it touches the files,
    instead of leaving the divergence guard blind for a fixed window.
    ``_CAPACITY_CACHE_MAX_AGE_SECONDS`` caps how long one verdict may be
    reused, but only as a backstop for filesystems with coarse timestamps; the
    signature is what makes the verdict fresh.

    Unlike :meth:`ChromaBackend._client`, which tolerates a 0.01 s mtime
    epsilon to avoid rebuilding an expensive client, this compares exactly:
    re-running the probe costs milliseconds, whereas serving one stale verdict
    can route a query into a diverged segment.
    """
    key = (palace_path, collection_name)
    cached = _capacity_cache.get(key)
    if cached is not None:
        fingerprint, cached_segment, status, probed_at = cached
        if time.monotonic() - probed_at <= _CAPACITY_CACHE_MAX_AGE_SECONDS:
            if _capacity_fingerprint(palace_path, cached_segment) == fingerprint:
                return dict(status)

    generation = _capacity_cache_generation
    # Snapshot the files the probe is about to read, before it reads them, and
    # again after — using the segment id the probe itself resolved. Caching
    # only when both snapshots agree makes an external write during the probe
    # (sqlite OR any segment file) fall through uncached rather than pin a verdict
    # the disk no longer supports.
    before = _capacity_fingerprint(palace_path, _segment_id_safe(palace_path, collection_name))
    out = _hnsw_capacity_status_uncached(palace_path, collection_name)
    segment_id = out.get("segment_id")
    after = _capacity_fingerprint(palace_path, segment_id)
    cacheable = (
        before == after
        # A None sqlite_count means the probe could not read the database
        # (transient lock/error), not a real "unknown" — pinning it would go
        # blind for the whole ceiling. A None segment id has no pickle path to
        # watch, so its fingerprint can never notice a first flush.
        and out.get("sqlite_count") is not None
        and segment_id is not None
        # A reset that landed while this probe ran already dropped the entry
        # it was told to; do not resurrect it.
        and generation == _capacity_cache_generation
    )
    if cacheable:
        if len(_capacity_cache) >= _CAPACITY_CACHE_MAX_ENTRIES:
            _capacity_cache.clear()
        _capacity_cache[key] = (after, segment_id, dict(out), time.monotonic())
    return out


def _hnsw_capacity_status_uncached(
    palace_path: str, collection_name: str = "mempalace_drawers"
) -> dict:
    """Run the capacity probe, bypassing the cache. See :func:`hnsw_capacity_status`."""
    out: dict[str, Any] = {
        "segment_id": None,
        "sqlite_count": None,
        "hnsw_count": None,
        "divergence": None,
        "diverged": False,
        "flush_unreachable": False,
        "status": "unknown",
        "message": "",
    }

    try:
        seg_id = _vector_segment_id(palace_path, collection_name)
        out["segment_id"] = seg_id

        sqlite_count = _sqlite_embedding_count(palace_path, collection_name)
        out["sqlite_count"] = sqlite_count

        if seg_id is None or sqlite_count is None:
            out["message"] = "palace state unreadable; skipping HNSW capacity check"
            return out

        incomplete_rebuild = _read_quarantine_ledger(palace_path).get(seg_id)
        if incomplete_rebuild is not None:
            # Checked before any size heuristic: the replacement index can sit
            # inside flush-lag tolerance and still be missing every vector the
            # quarantined segment had flushed.
            out.update(
                {
                    "status": "diverged",
                    "diverged": True,
                    "divergence": _ledger_unreplayable_count(incomplete_rebuild),
                    "quarantined_to": incomplete_rebuild.get("quarantined_to"),
                    "message": _incomplete_rebuild_message(incomplete_rebuild),
                }
            )
            return out

        binary_header = _read_hnsw_binary_header(
            os.path.join(
                palace_path,
                seg_id,
            )
        )
        if binary_header is not None and _hnsw_binary_header_has_impossible_counts(binary_header):
            out.update(
                {
                    "status": "diverged",
                    "diverged": True,
                    "hnsw_binary_persistence_version": binary_header["persistence_version"],
                    "hnsw_binary_max_elements": binary_header["max_elements"],
                    "hnsw_binary_cur_element_count": binary_header["cur_element_count"],
                    "message": (
                        "HNSW header.bin contains impossible element counts "
                        f"(max={binary_header['max_elements']:,}, "
                        f"current={binary_header['cur_element_count']:,}). "
                        "Vector reads are disabled until `mempalace repair` "
                        "rebuilds the index."
                    ),
                }
            )
            return out

        refused = _refused_open_reason(palace_path)
        hnsw_count = _hnsw_element_count(palace_path, seg_id)
        out["hnsw_count"] = hnsw_count
        if refused is not None:
            out.update({"status": "diverged", "diverged": True, "message": refused})
            return out

        sync_threshold = _read_sync_threshold(palace_path, collection_name)
        has_explicit_sync_threshold = _collection_has_sync_threshold_metadata(
            palace_path,
            collection_name,
        )
        metadata_age_seconds = (
            _hnsw_metadata_age_seconds(palace_path, seg_id) if hnsw_count is not None else None
        )
        out["hnsw_metadata_age_seconds"] = metadata_age_seconds

        if hnsw_count is None:
            # No pickle yet, so this probe cannot measure HNSW capacity.
            # Chroma 1.5.x can have binary HNSW files without a flushed
            # metadata pickle; absence of the pickle alone is not proof that
            # vector search is unusable or dangerous. Keep the status unknown
            # so MCP does not globally disable vectors on an inconclusive
            # signal. Corrupt/invalid metadata, when present, is handled by
            # quarantine_invalid_hnsw_metadata before Chroma opens.
            # Cause 1: the collection can never reach its own flush
            # threshold. Chroma compacts its write buffer into HNSW - and
            # only then writes index_metadata.pickle - once the buffer
            # reaches hnsw:sync_threshold. Collections created before the
            # threshold default dropped still carry the old large value, so
            # one that never grows past it never builds an index at all.
            # This is not flush-lag and will not resolve on its own.
            if sqlite_count >= _HNSW_DIVERGENCE_FALLBACK_FLOOR and sqlite_count < sync_threshold:
                out["flush_unreachable"] = True
                out["message"] = (
                    f"hnsw:sync_threshold is {sync_threshold:,} but the collection holds "
                    f"only {sqlite_count:,} records, so Chroma's write buffer can never "
                    "reach the compaction threshold: no HNSW index is built and no "
                    "metadata is written. It will not resolve on its own. Lower "
                    "sync_threshold below the collection size via collection.modify() "
                    "and re-upsert to force a flush."
                )
                return out

            # Cause 2: payload size caps how many elements the segment can
            # hold. After a quarantine Chroma creates a replacement sized for
            # ~100 elements; that stub has no pickle either, so treating "no
            # pickle" as unconditionally inconclusive leaves the divergence
            # fallback disarmed against an index holding 100 slots while
            # sqlite holds six figures.
            ceiling = _hnsw_capacity_ceiling_from_payload(palace_path, seg_id)
            if ceiling is not None:
                shortfall = sqlite_count - ceiling
                stub_threshold = max(
                    _HNSW_DIVERGENCE_FALLBACK_FLOOR,
                    int(sqlite_count * _HNSW_DIVERGENCE_FRACTION),
                )
                if shortfall > stub_threshold:
                    out["divergence"] = shortfall
                    out["status"] = "diverged"
                    out["diverged"] = True
                    out["message"] = (
                        f"HNSW payload can hold at most ~{ceiling:,} elements but sqlite "
                        f"has {sqlite_count:,} embeddings, and no metadata pickle was "
                        "written - this is a replacement stub, not flush-lag. "
                        "Run `mempalace repair` to rebuild."
                    )
                    return out

            out["message"] = (
                "HNSW capacity unavailable: metadata has not been flushed; "
                "leaving vector search enabled"
            )
            return out

        divergence = sqlite_count - hnsw_count
        out["divergence"] = divergence

        # Newer palaces explicitly store mempalace's low sync threshold
        # (currently 2), so a gap of dozens of rows is far beyond ordinary
        # flush lag. Older palaces may lack the metadata row; keep the
        # historical floor for fresh lag there, but do not let a stale pickle
        # sit below the floor forever.
        if has_explicit_sync_threshold:
            threshold = max(0, 2 * sync_threshold)
        else:
            divergence_floor = max(_HNSW_DIVERGENCE_FALLBACK_FLOOR, 2 * sync_threshold)
            threshold = max(
                divergence_floor,
                int(sqlite_count * _HNSW_DIVERGENCE_FRACTION),
            )

        out["threshold"] = threshold
        stale_below_threshold = (
            not has_explicit_sync_threshold
            and divergence > 0
            and metadata_age_seconds is not None
            and metadata_age_seconds >= _HNSW_PERSISTENT_DIVERGENCE_GRACE_SECONDS
        )

        if divergence > threshold or stale_below_threshold:
            out["status"] = "diverged"
            out["diverged"] = True
            pct = 100.0 * divergence / max(sqlite_count, 1)
            if divergence > threshold:
                reason = f"exceeds threshold {threshold:,}"
            else:
                age = metadata_age_seconds or 0.0
                reason = f"persisted below the old flush-lag floor for {age:.0f}s"
            out["message"] = (
                f"HNSW index holds {hnsw_count:,} elements but sqlite has "
                f"{sqlite_count:,} embeddings - {divergence:,} drawers "
                f"({pct:.0f}%) are missing from the flushed HNSW index "
                f"({reason}). Vector reads are disabled until "
                "`mempalace repair` rebuilds it."
            )
        else:
            out["status"] = "ok"
            out["message"] = (
                f"HNSW {hnsw_count:,} / sqlite {sqlite_count:,} (within flush-lag tolerance)"
            )
            if divergence < 0:
                out["message"] += " (HNSW has extra flushed elements; treating as safe)"

    except Exception:
        logger.debug("hnsw_capacity_status failed", exc_info=True)
        out["message"] = "HNSW capacity probe raised; skipping"
    return out


#: Coverage at or above this reads as "every drawer accounted for". The
#: remaining margin absorbs a drawer written or deleted while the three
#: reads below run, which is a one-row discrepancy, not a lost corpus.
_SEARCHABLE_COVERAGE_ALERT = 0.99


def searchable_coverage(
    palace_path: str, collection_name: str = "mempalace_drawers"
) -> dict[str, Any]:
    """Share of live drawers that vector search can actually reach.

    :func:`hnsw_capacity_status` measures the flushed index against sqlite,
    which leaves it with nothing to say whenever ``index_metadata.pickle``
    is absent — the ordinary state of every palace holding fewer records
    than its ``hnsw:sync_threshold``, since chroma writes that pickle only
    when a compaction fires. A healthy sub-threshold palace and one that
    lost its index therefore report the identical ``status: unknown``.

    This measures the thing the pickle was standing in for. A drawer is
    searchable when its vector is **either** flushed into HNSW **or** still
    pending in the write-ahead log, so::

        coverage = |live ids ∩ (flushed ids ∪ pending ids)| / |live ids|

    The union matters: chroma purges the queue as it compacts, so after a
    flush the vectors are split across the two sets and neither alone
    describes a healthy palace. So does the *set* union rather than the sum
    of the two counts — a re-upserted drawer sits in both sets, and a sum
    lets that overlap paper over a genuine gap, which would leave the
    meter unable to go red.

    Returns a dict with ``coverage`` (``None`` when it could not be
    measured), ``live_count``, ``covered_count``, ``flushed_count``,
    ``pending_count``, ``unsearchable_count``, ``degraded`` and
    ``message``. Never raises. ``flushed_count`` and ``pending_count``
    partition ``covered_count``: a drawer in both sets counts as flushed,
    so the two always add up to the drawers search can reach.

    Not called from :func:`hnsw_capacity_status`: that probe runs ahead of
    every search, duplicate check and status call, and reading three id
    sets is far past its budget. This is for ``repair-status``, where an
    operator has asked a question and the answer is worth the read.

    Reads live ids first, then the queue, then the pickle. A drawer written
    during the measurement lands outside the live set and is ignored; one
    flushed and purged mid-run was in the pickle before its queue row went,
    so the later read still sees it. Only a drawer *deleted* mid-run can
    show as uncovered, by one row, which is what the
    :data:`_SEARCHABLE_COVERAGE_ALERT` margin is for.
    """
    out: dict[str, Any] = {
        "coverage": None,
        "live_count": None,
        "covered_count": None,
        "flushed_count": None,
        "pending_count": None,
        "unsearchable_count": None,
        "degraded": False,
        "message": "",
    }
    try:
        live_ids = _sqlite_embedding_ids(palace_path, collection_name)
        if live_ids is None:
            # Only now worth a second query: the caller needs to know whether
            # the read failed or the palace is simply past the id ceiling.
            live_count = _sqlite_embedding_count(palace_path, collection_name)
            if live_count is not None and live_count > _SEARCHABLE_COVERAGE_MAX_IDS:
                out["live_count"] = live_count
                out["message"] = (
                    f"searchable coverage not measured: {live_count:,} drawers is past the "
                    f"{_SEARCHABLE_COVERAGE_MAX_IDS:,}-id ceiling this check holds in memory"
                )
            else:
                out["message"] = "searchable coverage unavailable: could not read the drawer ids"
            return out
        out["live_count"] = len(live_ids)
        if not live_ids:
            return out

        pending_ids = _wal_pending_ids(palace_path, collection_name)
        if pending_ids is None:
            out["message"] = "searchable coverage unavailable: could not read the write log"
            return out

        segment_id = _vector_segment_id(palace_path, collection_name)
        flushed_ids = None if segment_id is None else _hnsw_indexed_ids(palace_path, segment_id)
        if flushed_ids is None:
            out["message"] = "searchable coverage unavailable: could not read the flushed index"
            return out

        flushed_live = live_ids & flushed_ids
        searchable = flushed_live | (live_ids & pending_ids)
        # A re-upserted drawer sits in both sets; counting it under flushed
        # only keeps the two buckets a partition of ``covered_count``.
        out["flushed_count"] = len(flushed_live)
        out["pending_count"] = len(searchable) - len(flushed_live)
        out["covered_count"] = len(searchable)
        out["unsearchable_count"] = len(live_ids) - len(searchable)
        out["coverage"] = len(searchable) / len(live_ids)
        if out["coverage"] < _SEARCHABLE_COVERAGE_ALERT:
            out["degraded"] = True
            out["message"] = (
                f"{out['unsearchable_count']:,} of {out['live_count']:,} drawers are in "
                "neither the flushed HNSW index nor the pending write log, so vector "
                "search cannot return them"
            )
    except Exception:
        logger.debug("searchable_coverage failed", exc_info=True)
        out["message"] = "searchable coverage probe raised; skipping"
    return out


def _pin_hnsw_threads(collection) -> None:
    """Best-effort retrofit: pin ``hnsw:num_threads=1`` on an existing collection.

    Fresh collections set this via ``metadata=`` at creation. Legacy palaces
    built before that change keep the default (parallel insert) and can hit
    the multi-threaded HNSW insert race. ChromaDB's
    ``collection.modify(configuration=...)`` lets us re-apply ``num_threads=1``
    in memory at load time so every new process is protected.

    Note: in chromadb 1.5.x the modified ``configuration_json["hnsw"]`` does
    not persist to disk across ``PersistentClient`` reopens, so this must
    run on every ``get_collection`` call, not just once.
    """
    try:
        from chromadb.api.collection_configuration import (
            UpdateCollectionConfiguration,
            UpdateHNSWConfiguration,
        )
    except ImportError:
        logger.debug("_pin_hnsw_threads skipped: chromadb too old", exc_info=True)
        return
    try:
        collection.modify(
            configuration=UpdateCollectionConfiguration(hnsw=UpdateHNSWConfiguration(num_threads=1))
        )
    except Exception:
        logger.debug("_pin_hnsw_threads modify failed", exc_info=True)


_BLOB_FIX_MARKER = ".blob_seq_ids_migrated"
_COLLECTION_TYPE_MARKER = ".collection_type_fixed"


def _valid_dimensionality(value: object) -> bool:
    return isinstance(value, Integral) and not isinstance(value, bool) and int(value) > 0


def _persisted_metadata_value(obj: object, name: str) -> object:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _persisted_metadata_fields(obj: object) -> tuple[object, object]:
    return _persisted_metadata_value(obj, "dimensionality"), _persisted_metadata_value(
        obj, "id_to_label"
    )


def _missing_dimensionality_appears_recoverable(
    persisted: object, id_to_label: dict, seg_dir: str
) -> bool:
    total = _persisted_metadata_value(persisted, "total_elements_added")
    label_to_id = _persisted_metadata_value(persisted, "label_to_id")
    data_path = os.path.join(seg_dir, "data_level0.bin")
    link_path = os.path.join(seg_dir, "link_lists.bin")

    if not isinstance(total, Integral) or isinstance(total, bool):
        return False
    if not isinstance(label_to_id, dict):
        return False
    try:
        if not (
            os.path.isfile(data_path)
            and os.path.isfile(link_path)
            and os.path.getsize(data_path) > _HNSW_MISSING_METADATA_DATA_FLOOR
        ):
            return False
    except OSError:
        return False
    if not _hnsw_payload_appears_sane(seg_dir):
        return False

    label_count = len(id_to_label)
    # total_elements_added is monotonic across every add, while id_to_label and
    # label_to_id hold only live elements, so a segment that has had deletions
    # carries total_elements_added > label_count. Require >= (not ==), otherwise
    # every post-deletion dim-None segment is wrongly quarantined; the
    # label-map size and bijection checks still reject inconsistent label maps.
    if int(total) < label_count or len(label_to_id) != label_count:
        return False
    try:
        return all(label_to_id.get(label) == item_id for item_id, label in id_to_label.items())
    except TypeError:
        return False


# Stability gate for the invalid-metadata quarantine. A torn read of
# ``index_metadata.pickle`` fails with whatever the half-written opcodes
# happen to produce (``AttributeError`` in the reported reproduction, a
# different class at the next torn offset), so no exception allowlist can
# tell "corrupt file" from "file being rewritten right now". Only a file
# that stays byte-identical across every check below may be quarantined
# for a load failure; a file that moves is left alone for the next open
# to re-check once it has settled.
_HNSW_METADATA_STABILITY_ATTEMPTS = 6
_HNSW_METADATA_STABILITY_DELAY_SECONDS = 0.05


def _is_transient_hnsw_metadata_error(exc: BaseException) -> bool:
    """Return True when ``exc`` is a known-transient metadata-read failure.

    ``EOFError``/``OSError`` and truncated-pickle ``UnpicklingError``s mean
    the read itself was cut short, not that the settled bytes are bad, so
    they skip quarantine immediately with no stability delay.
    """
    if isinstance(exc, (EOFError, OSError)):
        return True
    return isinstance(exc, pickle.UnpicklingError) and (
        "truncated" in str(exc).lower() or "ran out of input" in str(exc).lower()
    )


def _hnsw_metadata_snapshot(meta_path: str) -> tuple[tuple[int, int, int], str]:
    """Return ``(_stat_signature, sha256 hexdigest)`` for ``meta_path``.

    The hash is the stronger half of the snapshot: a rewrite can land with
    the same size and a coarse mtime, but the bytes still differ. A file
    that vanished mid-read yields the "absent" signature with an empty
    digest, which never equals a snapshot of present bytes.
    """
    try:
        with open(meta_path, "rb") as handle:
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return _stat_signature(meta_path), ""
    return _stat_signature(meta_path), digest.hexdigest()


def _load_hnsw_metadata_stable(meta_path: str, *, sleep=time.sleep) -> tuple[str, object]:
    """Load ``index_metadata.pickle`` once it has proved stable, or explain why not.

    Returns ``(outcome, value)`` where ``outcome`` is one of:

    ``"loaded"`` — value is the unpickled payload. The caller still
        validates its shape; a settled file that loads is not evidence of
        corruption either way.
    ``"transient"`` — the read failed with a known-transient error; value
        is None and the caller must skip quarantine, with no delay spent.
    ``"uncertain"`` — the file changed during the stability checks, so a
        rewrite is in progress; value is None and the caller must NOT
        quarantine this pass. This is an explicit result, never an
        exception the guard could misread as corruption.
    ``"corrupt"`` — value is the quarantine reason: the file stayed
        byte-identical across every stability check and still failed to
        load. Identical bytes load deterministically, so the repeated
        failure is the same failure, not a fresh torn read.

    The ``sleep`` parameter exists so tests can drive the retry loop
    without waiting out the real delay; production callers leave it alone.
    """
    try:
        return "loaded", _SafePersistentDataUnpickler.load(meta_path)
    except Exception as exc:
        if _is_transient_hnsw_metadata_error(exc):
            logger.debug(
                "Skipping invalid-HNSW quarantine for transient metadata read in %s",
                meta_path,
                exc_info=True,
            )
            return "transient", None
        failure = exc

    snapshot = _hnsw_metadata_snapshot(meta_path)
    for _ in range(_HNSW_METADATA_STABILITY_ATTEMPTS):
        sleep(_HNSW_METADATA_STABILITY_DELAY_SECONDS)
        next_snapshot = _hnsw_metadata_snapshot(meta_path)
        if next_snapshot != snapshot:
            logger.debug(
                "Skipping invalid-HNSW quarantine for changing metadata in %s: "
                "index_metadata.pickle changed during the stability checks",
                meta_path,
            )
            return "uncertain", None
        try:
            return "loaded", _SafePersistentDataUnpickler.load(meta_path)
        except Exception as exc:
            if _is_transient_hnsw_metadata_error(exc):
                logger.debug(
                    "Skipping invalid-HNSW quarantine for transient metadata read in %s",
                    meta_path,
                    exc_info=True,
                )
                return "transient", None
            failure = exc
            snapshot = next_snapshot
    return "corrupt", f"invalid index_metadata.pickle: {failure}"


_MISSING_DIMENSION = "labels present but dimensionality is missing or invalid (None)"


def _invalid_hnsw_segments(
    palace_path: str, *, sound: Optional[dict] = None
) -> Iterator[tuple[str, str]]:
    """Yield ``(segment dir, reason)`` for each unloadable or invalid ``index_metadata.pickle``.

    Read-only. The capacity probe passes ``sound``: segments recorded there and
    unchanged on disk since are skipped, and each one that loads clean is added.
    """
    try:
        entries = os.listdir(palace_path)
    except OSError:
        return

    for name in entries:
        if not _is_segment_dir_name(name):
            continue

        if _is_quarantined_name(name):
            continue
        seg_dir = os.path.join(palace_path, name)
        if not os.path.isdir(seg_dir):
            continue

        meta_path = os.path.join(seg_dir, "index_metadata.pickle")
        if not os.path.isfile(meta_path):
            continue

        signature = None
        if sound is not None:
            signature = _segment_signature(seg_dir)
            if sound.get(seg_dir, (None, None))[0] == signature:
                continue
            sound.pop(seg_dir, None)

        reason = None
        outcome, value = _load_hnsw_metadata_stable(meta_path)
        if outcome in ("transient", "uncertain"):
            continue
        if outcome == "corrupt":
            reason = value
        else:
            persisted = value
            if not isinstance(persisted, dict) and not (
                hasattr(persisted, "dimensionality") or hasattr(persisted, "id_to_label")
            ):
                reason = f"unrecognized index_metadata.pickle payload: {type(persisted).__name__}"
            else:
                dimensionality, id_to_label = _persisted_metadata_fields(persisted)
                if id_to_label is not None and not isinstance(id_to_label, dict):
                    reason = f"invalid id_to_label type {type(id_to_label).__name__}"
                else:
                    has_labels = bool(id_to_label)
                    if (
                        has_labels
                        and dimensionality is None
                        and not _missing_dimensionality_appears_recoverable(
                            persisted, id_to_label, seg_dir
                        )
                    ):
                        reason = _MISSING_DIMENSION
                    elif (
                        has_labels
                        and dimensionality is not None
                        and not _valid_dimensionality(dimensionality)
                    ):
                        reason = (
                            "labels present but dimensionality is missing or invalid "
                            f"({dimensionality!r})"
                        )
                    elif dimensionality is not None and not _valid_dimensionality(dimensionality):
                        reason = f"invalid dimensionality {dimensionality!r}"

        if reason is not None:
            yield seg_dir, reason
        elif sound is not None:
            sound[seg_dir] = (signature, len(id_to_label) if id_to_label is not None else None)


def _repair_hnsw_collisions(seg_dir: str) -> bool:
    """Recheck a suspect native map under the palace lock before replacing it."""
    from ._hnsw_collisions import prune_collisions, publish_repair

    meta = os.path.join(seg_dir, "index_metadata.pickle")

    def snapshot():
        return (
            _segment_signature(seg_dir),
            _stat_signature(os.path.join(seg_dir, "length.bin")),
            _hnsw_metadata_snapshot(meta),
        )

    before = snapshot()
    outcome, state = _load_hnsw_metadata_stable(meta)
    if outcome != "loaded" or not before[-1][1]:
        raise OSError("Could not confirm HNSW metadata during collision repair")
    if not isinstance(state, dict):
        return False
    if isinstance(state.get("id_to_label"), dict) and _missing_dimensionality_appears_recoverable(
        state, state["id_to_label"], seg_dir
    ):
        raise OSError("HNSW metadata changed since the quarantine scan")
    dropped = prune_collisions(state)
    if not dropped or not _missing_dimensionality_appears_recoverable(
        state, state["id_to_label"], seg_dir
    ):
        return False

    def unchanged() -> bool:
        return snapshot() == before and not _segment_is_held(seg_dir)

    for _ in range(_HNSW_METADATA_STABILITY_ATTEMPTS):
        time.sleep(_HNSW_METADATA_STABILITY_DELAY_SECONDS)
        if snapshot() != before:
            raise OSError("HNSW segment changed during collision repair")
    backup = publish_repair(Path(seg_dir), state, dropped, unchanged)
    if backup is None:
        return False
    logger.warning(
        "Repaired HNSW label collisions in %s. Original preserved at %s. "
        "Re-mine or repair these unindexed drawer IDs: %r",
        seg_dir,
        backup,
        dropped,
    )
    return True


def quarantine_invalid_hnsw_metadata(
    palace_path: str, *, require_replay: bool = False
) -> list[str]:
    """Quarantine segment dirs whose ``index_metadata.pickle`` is unreadable or invalid.

    Chroma's persisted HNSW metadata is untrusted disk state. If a segment has
    labels but invalid or partial metadata, current Chroma versions can accept
    the pickle and crash later in the Rust loader. We rename the entire segment
    out of the way before ``PersistentClient`` opens so Chroma can rebuild
    cleanly instead of touching known-bad metadata. On Linux a small, isolated
    label collision can instead be repaired by exchanging a verified copy
    with the original, keeping both the original segment and SQLite rows.

    ``require_replay`` refuses a native pre-open pass before renaming if the
    retained queue cannot establish complete vector coverage.
    """
    moved: list[str] = []
    for seg_dir, reason in _invalid_hnsw_segments(palace_path):
        if _segment_is_held(seg_dir):
            continue

        stamp = filename_stamp()
        target = f"{seg_dir}{_CORRUPT_SUFFIX}{stamp}"
        try:
            if reason == _MISSING_DIMENSION and _repair_hnsw_collisions(seg_dir):
                continue
            _quarantine_segment_dir(
                palace_path, seg_dir, target, reason, require_replay=require_replay
            )
            moved.append(target)
            logger.warning("Quarantined invalid HNSW metadata in %s: %s", seg_dir, reason)
        except OSError as exc:
            if require_replay:
                raise HNSWReplayIncompleteError(
                    f"Automatic HNSW quarantine failed for {seg_dir}; "
                    "the unsafe native index was not opened. Close palace clients "
                    "and inspect the preserved recovery sources before retrying."
                ) from exc
            logger.exception("Failed to quarantine invalid HNSW metadata in %s", seg_dir)

    return moved


def _refused_open_reason(palace_path: str) -> Optional[str]:
    """Why :meth:`ChromaBackend._prepare_palace_for_open` would refuse this palace, or ``None``.

    Runs the same scans as the pre-open quarantine but renames nothing. The
    refusal covers every segment in the palace, because one client opens them
    all: a damaged closets index blocks the drawers too. Damage the queue can
    replay is not reported; the next open heals it.
    """
    if len(_SOUND_HNSW_SEGMENTS) >= _CAPACITY_CACHE_MAX_ENTRIES:
        _SOUND_HNSW_SEGMENTS.clear()
    before = _palace_segments_signature(palace_path)
    damaged = itertools.chain(
        _invalid_hnsw_segments(palace_path, sound=_SOUND_HNSW_SEGMENTS),
        _stale_hnsw_segments(palace_path, sound=_SOUND_HNSW_SEGMENTS),
    )
    for seg_dir, reason in damaged:
        segment_id = os.path.basename(seg_dir)
        if _unreplayable_embedding_count(palace_path, segment_id) == 0:
            continue
        # The open leaves a segment another process holds in place.
        if _segment_holder_pid(seg_dir) is not None:
            continue
        # A flush in progress looks like damage until its last file lands.
        time.sleep(_HNSW_METADATA_STABILITY_DELAY_SECONDS)
        if _palace_segments_signature(palace_path) != before:
            return None
        return (
            f"The vector index cannot be opened: HNSW segment {segment_id} is damaged "
            f"({reason}) and Chroma's write-ahead queue cannot rebuild it. Drawers are "
            "intact in SQLite and keyword search still works. Vector reads and writes are "
            f"disabled until `{REBUILD_FROM_SQLITE_COMMAND}` rebuilds the index."
        )
    return None


def _quarantine_hnsw_under_palace_lock(palace_path: str) -> bool:
    # Avoid the palace -> backends import cycle.
    from ..palace import MineAlreadyRunning, mine_palace_lock

    try:
        with mine_palace_lock(palace_path):
            quarantine_invalid_hnsw_metadata(palace_path, require_replay=True)
            quarantine_stale_hnsw(palace_path, require_replay=True)
    except MineAlreadyRunning:
        logger.info("Deferred HNSW quarantine for %s: its palace lock is held.", palace_path)
        # Leave it out of _quarantined_paths so a later open retries.
        return False
    except OSError as exc:
        logger.warning(
            "Skipped pre-open HNSW quarantine for %s: palace lock unavailable (%s).",
            palace_path,
            exc,
        )
        return False

    return True


def _fix_blob_seq_ids(palace_path: str) -> None:
    """Fix ChromaDB 0.6.x -> 1.5.x migration bug: BLOB seq_ids -> INTEGER.

    ChromaDB 0.6.x stored seq_id as big-endian 8-byte BLOBs. ChromaDB 1.5.x
    expects INTEGER. The auto-migration doesn't convert existing rows, causing
    the Rust compactor to crash with "mismatched types; Rust type u64 (as SQL
    type INTEGER) is not compatible with SQL type BLOB".

    Scoped to the ``embeddings`` table only. The ``max_seq_id`` table used
    to be included in this loop, but chromadb 1.5.x writes its own BLOB
    format there (``b'\\x11\\x11'`` + 6 ASCII digits). Misinterpreting that
    format via ``int.from_bytes(..., 'big')`` yields a ~1.23e18 integer
    that silently suppresses every subsequent write for the affected
    segment (``embeddings_queue`` filters on ``seq_id > start``). chromadb
    owns the ``max_seq_id`` column — we leave it alone. Palaces already
    poisoned by the old behaviour can be repaired via
    ``mempalace repair --mode max-seq-id``.

    Defense-in-depth: rows with the sysdb-10 ``b'\\x11\\x11'`` prefix in
    ``embeddings`` are skipped rather than converted. Real 0.6.x BLOBs are
    pure big-endian u64 with no text prefix, so the prefix check is a
    no-op for genuine legacy data.

    Must run BEFORE PersistentClient is created (the compactor fires on init).

    Opening a Python sqlite3 connection against a ChromaDB 1.5.x WAL-mode
    database leaves state that segfaults the next PersistentClient call. After
    the migration has run once successfully, a marker file is written so
    subsequent opens skip the sqlite connection entirely. Already-migrated
    palaces can touch the marker manually to opt into the fast path.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return
    marker = os.path.join(palace_path, _BLOB_FIX_MARKER)
    if os.path.isfile(marker):
        return
    try:
        with contextlib.closing(open_palace_writer(db_path)) as conn:
            try:
                rows = conn.execute(
                    "SELECT rowid, seq_id FROM embeddings WHERE typeof(seq_id) = 'blob'"
                ).fetchall()
            except sqlite3.OperationalError:
                return
            safe_rows = [(rowid, blob) for rowid, blob in rows if not blob.startswith(b"\x11\x11")]
            skipped = len(rows) - len(safe_rows)
            if skipped:
                logger.warning(
                    "Skipped %d sysdb-10-format BLOB seq_id(s) in embeddings (not converting)",
                    skipped,
                )
            if safe_rows:
                updates = [
                    (int.from_bytes(blob, byteorder="big"), rowid) for rowid, blob in safe_rows
                ]
                conn.executemany("UPDATE embeddings SET seq_id = ? WHERE rowid = ?", updates)
                logger.info("Fixed %d BLOB seq_ids in embeddings", len(updates))
                conn.commit()
    except Exception:
        logger.exception("Could not fix BLOB seq_ids in %s", db_path)
        return
    # Write marker whether or not rows needed migration — the palace is now
    # confirmed to be in the INTEGER-seq_id state and future opens can skip the
    # sqlite3.connect() entirely.
    try:
        Path(marker).touch()
    except OSError:
        logger.exception("Could not write migration marker %s", marker)


def _fix_missing_collection_type(palace_path: str) -> None:
    """Add ``_type`` to ``collections.config_json_str`` where absent.

    chromadb <= 1.5.8 writes ``config_json_str = '{}'`` (empty JSON) when
    creating collections.  chromadb 1.5.9 switched from the permissive
    ``load_collection_configuration_from_json_str`` to
    ``CollectionConfigurationInternal.from_json`` which requires a ``_type``
    key — its absence raises ``KeyError: '_type'`` on palace open.

    This migration adds the missing marker so both old and new chromadb
    versions can load the collection.  The value
    ``"CollectionConfigurationInternal"`` matches what ``to_json()`` writes
    for freshly-created collections.

    Same lifecycle constraints as :func:`_fix_blob_seq_ids`: must run
    BEFORE ``PersistentClient`` is created.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return
    marker = os.path.join(palace_path, _COLLECTION_TYPE_MARKER)
    if os.path.isfile(marker):
        return
    conn = open_palace_writer(db_path)
    try:
        try:
            rows = conn.execute("SELECT id, config_json_str FROM collections").fetchall()
        except sqlite3.OperationalError:
            return
        updates = []
        for coll_id, config_str in rows:
            if not config_str:
                config_str = "{}"
            try:
                config = json.loads(config_str)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(config, dict):
                continue
            if "_type" not in config:
                config["_type"] = "CollectionConfigurationInternal"
                updates.append((json.dumps(config), coll_id))
        if updates:
            conn.executemany(
                "UPDATE collections SET config_json_str = ? WHERE id = ?",
                updates,
            )
            conn.commit()
            logger.info(
                "Fixed %d collection(s) missing _type in config_json_str",
                len(updates),
            )
    except Exception:
        logger.exception("Could not fix collection config_json_str in %s", db_path)
        return
    finally:
        conn.close()
    try:
        Path(marker).touch()
    except OSError:
        logger.exception("Could not write migration marker %s", marker)


# ---------------------------------------------------------------------------
# Collection adapter
# ---------------------------------------------------------------------------


def _as_list(v: Any) -> list:
    """Coerce possibly-None scalar-or-list into a list (defensive for chroma nulls)."""
    if v is None:
        return []
    if isinstance(v, list):
        return v
    return [v]


def _close_client(client) -> None:
    """Call ``PersistentClient.close()`` if available, swallow otherwise.

    chromadb 1.5.x exposes ``Client.close()`` to release rust-side SQLite
    file locks; older versions relied on GC. Try/except keeps forward-compat.
    """
    if client is None:
        return
    try:
        client.close()
    except Exception:
        logger.debug("client.close() unavailable or failed", exc_info=True)


# The ``chroma.sqlite3`` stat that this process's own client opens and writes
# last left each palace at, keyed by the exact path string the client was built
# with, plus the :data:`_SYSTEM_GENERATION` that client was opened on.
# ChromaBackend and the MCP server's session client both record here.
# Chroma keys its System (and the live HNSW segment) by that same string, so a
# write through one of them is already in the memory the other reads. Without
# the shared record each read the other's footprint as an external change, and
# a server alternating search with other tools rebuilt a client, reloading the
# whole index, on every switch.
#
# The generation is what keeps that shortcut from hiding a stale client. A peer
# write resets the shared System and then records the fresh stat. The client
# that was not the one to notice still holds the segment the reset discarded;
# the new stat would otherwise look like a write it can trust.
_OWN_DB_STAMPS: dict[str, tuple[tuple[int, float], int]] = {}
_SYSTEM_GENERATION = 0
_BEFORE_SYSTEM_CACHE_RESET: list = []
_clearing_system_cache = False


def chroma_system_generation() -> int:
    """Generation of the process-wide Chroma System cache.

    Increments each time :func:`_clear_chroma_system_cache` drops the cache.
    A client opened at an older generation is reading a discarded segment.
    """
    return _SYSTEM_GENERATION


def register_before_system_cache_reset(callback) -> None:
    """Run ``callback`` before the shared Chroma System cache is dropped.

    ``clear_system_cache`` forgets Chroma's maps without stopping Systems.
    Every client this module does not itself own has to be closed while those
    maps still resolve. The callback must not call
    :func:`_clear_chroma_system_cache`.
    """
    if callback not in _BEFORE_SYSTEM_CACHE_RESET:
        _BEFORE_SYSTEM_CACHE_RESET.append(callback)


def _note_own_db_stamp(palace_path: str, stamp: tuple) -> None:
    if stamp != (0, 0.0):
        _OWN_DB_STAMPS[palace_path] = (stamp, _SYSTEM_GENERATION)


def _is_own_db_stamp(palace_path: str, stamp: tuple, *, generation: int) -> bool:
    """True when ``stamp`` is a write this process made on ``generation``'s System."""
    return stamp != (0, 0.0) and _OWN_DB_STAMPS.get(palace_path) == (stamp, generation)


def _clear_chroma_system_cache() -> bool:
    """Drop Chroma's process-global ``SharedSystemClient`` cache.

    Closes clients registered with :func:`register_before_system_cache_reset`
    first. ``clear_system_cache()`` replaces Chroma's system and refcount maps
    without calling ``System.stop()``, so a client still open keeps the segment
    the reset discarded and a later write can persist that stale index over
    the peer's.

    Returns whether Chroma's clear ran. The generation advances either way: a
    caller that already closed its client must not treat the following reopen
    as the same System.

    The clear is process-global because Chroma exposes no public per-path
    eviction primitive. It runs only when a peer or rebuild changed the palace
    on disk, never on the steady-state hot path.
    """
    global _SYSTEM_GENERATION, _clearing_system_cache
    if _clearing_system_cache:
        return False
    _clearing_system_cache = True
    try:
        for callback in list(_BEFORE_SYSTEM_CACHE_RESET):
            try:
                callback()
            except Exception:
                logger.debug("Chroma system-reset hook failed", exc_info=True)
        cleared = True
        try:
            from chromadb.api.client import SharedSystemClient

            clear = getattr(SharedSystemClient, "clear_system_cache", None)
            if callable(clear):
                clear()
        except Exception:
            logger.debug(
                "Failed to clear chromadb SharedSystemClient cache",
                exc_info=True,
            )
            cleared = False
        _SYSTEM_GENERATION += 1
        return cleared
    finally:
        _clearing_system_cache = False


# How many writes ChromaCollection instances in this process have started.
# A mine compares it before and after to learn whether it wrote anything, and
# skips its post-mine quick_check when it did not. Process-wide rather
# than per palace: a write to another palace in between costs one extra check,
# never a missed one.
_write_serial = 0
_write_serial_lock = threading.Lock()

# The ids each write declared, tagged with the serial it ran under, so the
# post-mine check can scan just the rows a mine wrote. Bounded by id
# count: past the cap the oldest entries go and ``_written_ids_floor`` records
# the newest serial they covered, so a caller whose baseline predates it gets
# ``None`` (scan incomplete, run the full check) rather than a short set.
# A write that declares no ids (``ids=None``) raises the floor the same way.
_WRITTEN_IDS_CAP = 200_000
_written_ids_log: "collections.deque[tuple[int, tuple[str, ...]]]" = collections.deque()
_written_ids_total = 0
_written_ids_floor = 0


def chroma_write_serial() -> int:
    """Number of Chroma writes (add, upsert, update, delete) started in this process."""
    return _write_serial


def chroma_written_ids_since(serial: int) -> "Optional[set[str]]":
    """Ids written by Chroma writes in this process after ``serial``, or None.

    ``None`` means the journal cannot vouch for every write since ``serial``:
    entries were evicted past ``_WRITTEN_IDS_CAP`` or a write declared no ids.
    Process-wide like the serial, so ids written to another palace in between
    are included; the scan just finds nothing for them.
    """
    with _write_serial_lock:
        if _written_ids_floor > serial:
            return None
        return {record_id for tag, ids in _written_ids_log if tag > serial for record_id in ids}


def _count_write(ids) -> None:
    """Count one write and journal the ids it declared.

    ``ids`` is required on purpose: a write path that does not say what it
    wrote passes ``None`` and makes the journal incomplete, which sends the
    next post-mine check to the full quick_check instead of a scan that would
    quietly miss its rows. A delete passes ``()``: removed rows need no scan.
    """
    global _write_serial, _written_ids_total, _written_ids_floor
    with _write_serial_lock:
        _write_serial += 1
        if ids is None:
            _written_ids_floor = _write_serial
            return
        ids = (ids,) if isinstance(ids, str) else tuple(ids)
        if not ids:
            return
        _written_ids_log.append((_write_serial, ids))
        _written_ids_total += len(ids)
        while _written_ids_total > _WRITTEN_IDS_CAP and _written_ids_log:
            tag, dropped = _written_ids_log.popleft()
            _written_ids_total -= len(dropped)
            _written_ids_floor = max(_written_ids_floor, tag)


def _validate_list_batch(ids, documents, metadatas, embeddings) -> None:
    # prepare_stored_write zips documents with metadata, so a longer column would be
    # silently truncated. A bare string id is Chroma's one-record shape and is
    # normalised later, so only list batches are checked here.
    if not isinstance(ids, str):
        validate_write_batch(
            ids,
            documents=None if isinstance(documents, str) else documents,
            metadatas=metadatas,
            embeddings=embeddings,
        )


class ChromaCollection(BaseCollection):
    """Thin adapter translating ChromaDB dict returns into typed results.

    When ``palace_path`` is set, all write methods (``add``, ``upsert``,
    ``update``, ``delete``) acquire ``mine_palace_lock(palace_path)`` for the
    duration of the underlying chromadb call. This serializes MCP and other
    direct-backend writers against ``mempalace mine`` and against each other,
    closing the race between concurrent writers that triggers ChromaDB's
    multi-threaded HNSW corruption.

    The lock is the same primitive used by ``miner.mine()`` so re-entrant
    acquisition from inside the mine pipeline (mine -> _mine_body ->
    collection.upsert) is short-circuited by the per-thread guard inside
    ``mine_palace_lock`` — no self-deadlock.

    ``palace_path=None`` disables the wrapping, preserving the legacy
    no-lock behaviour for callers that construct a ``ChromaCollection``
    directly without going through ``ChromaBackend``.
    """

    upsert_merges_metadata = True

    def __init__(
        self,
        collection,
        palace_path: Optional[str] = None,
        backend=None,
        *,
        reopen: Optional[Callable[[], "ChromaCollection"]] = None,
        generation: Optional[int] = None,
    ):
        self._palace_path = palace_path
        # Owning ChromaBackend, when this collection came through one. Used
        # only to re-baseline that backend's freshness stat after our writes
        # (see _write_lock). None for directly-constructed test doubles.
        self._backend = backend
        # Opens this collection again from its owner. A System reset closes the
        # backend and session clients, including the one behind this handle,
        # while callers may still hold it; the handle then reopens instead of
        # failing. None for handles that do not reopen, such as test doubles.
        self._reopen = reopen
        # Names can be reused after deletion. A held handle belongs to the
        # original collection UUID, never a later collection at that address.
        # Keep this separate from the replaceable client/generation pair.
        self._collection_id = getattr(collection, "id", None)
        # The collection and the System generation its client was opened on,
        # kept as one value so no reader pairs one with the other's replacement.
        self._handle = (
            collection,
            chroma_system_generation() if generation is None else generation,
        )

    @property
    def _collection(self):
        return self._handle[0]

    @_collection.setter
    def _collection(self, collection):
        self._handle = (collection, self._handle[1])

    def _current(self):
        """The underlying collection, reopened first if it has an owner to reopen
        from and a reset closed its client."""
        collection, generation = self._handle
        if self._reopen is None or generation == chroma_system_generation():
            return collection
        fresh = self._reopen()
        if fresh._palace_path != self._palace_path:
            raise RuntimeError(
                f"collection handle for {self._palace_path} cannot reopen on {fresh._palace_path}"
            )
        fresh_handle = fresh._handle
        fresh_id = getattr(fresh_handle[0], "id", None)
        if self._collection_id is None or fresh_id != self._collection_id:
            raise RuntimeError(
                "collection identity changed or is unavailable; cannot reopen "
                f"held collection {self._collection_id} as {fresh_id}"
            )
        self._handle = fresh_handle
        return fresh_handle[0]

    def _call(self, operation, *, retry_on_reset=True):
        """Run ``operation`` on the current collection.

        Read operations interrupted by a completed System reset get one retry.
        Writes pass retry_on_reset=False: an exception cannot tell us whether
        Chroma already committed some or all of the write, so never replay it.
        Both paths reopen a stale handle before dispatching the operation.
        This does not serialize an in-progress native call with a System reset.
        """
        started = chroma_system_generation()
        try:
            return operation(self._current())
        except Exception:
            if not retry_on_reset or self._reopen is None or chroma_system_generation() == started:
                raise
            logger.debug(
                "A System reset completed during the call; running it again", exc_info=True
            )
        return operation(self._current())

    @contextlib.contextmanager
    def _write_lock(self, ids, *, guard_disk: bool = True):
        """Acquire ``mine_palace_lock`` for the configured palace, if any.

        No-op (yields immediately) when ``self._palace_path`` is None.

        On exit, re-baselines the owning backend's client-cache freshness stat.
        A write moves ``chroma.sqlite3``'s mtime, and that stat is how
        :meth:`ChromaBackend._client` detects an *external* change; without the
        re-baseline our own upsert looks like somebody else's write and the
        next collection open rebuilds the client, reloading every HNSW segment
        it had already paid for. That made the file-a-drawer-then-search cycle
        reload the whole index each time.

        Counts the write first, so one that fails partway still counts, and
        journals ``ids`` (see :func:`_count_write`).

        With ``guard_disk`` (every write but delete), runs the disk-growth
        guard inside the lock before the write reaches Chroma and raises
        ``HnswDiskGuardError`` when free space or an HNSW segment's size says
        the write is unsafe; see :mod:`mempalace.backends.chroma_disk_guard`.
        """
        _count_write(ids)
        if self._palace_path is None:
            yield
            return
        # Late import — palace.py imports ChromaBackend from this module.
        from ..integrity_check import note_write_finished, note_write_started
        from ..palace import mine_palace_lock

        # palace_db_lock keeps this process's Python sqlite3 readers out of the
        # write: fcntl locks never conflict within one process.
        with (
            mine_palace_lock(self._palace_path),
            palace_db_lock(os.path.join(self._palace_path, "chroma.sqlite3")),
        ):
            if guard_disk:
                from .chroma_disk_guard import check_palace_disk_guard

                # Before the write marker: a refused write never started.
                check_palace_disk_guard(self._palace_path)
            # Inside the writer lock, so a marker no write here owns can only
            # have been left by a writer that died mid-write.
            note_write_started(self._palace_path)
            try:
                yield
            finally:
                note_write_finished(self._palace_path)
                if self._backend is not None:
                    self._backend._restamp(self._palace_path)

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    @staticmethod
    def _sanitize_metadatas_for_chromadb(metadatas):
        """chromadb 1.5.x rejects None and empty-dict entries in the metadatas
        list (ValueError: Expected metadata to be a non-empty dict, got 0
        metadata attributes in add). Coerce any such entry to a sentinel so
        the write succeeds. Operators can later locate coerced drawers via
        ``where={"_repaired_empty_meta": True}``.

        This is the chokepoint catch-all: even if a caller's own sanitizer
        misses a case (or skips for performance), reaching the chromadb
        client always goes through here first.
        """
        metadatas = initialize_last_modified_metadata(metadatas)
        if metadatas is None:
            return None
        return [
            m if (isinstance(m, dict) and len(m) > 0) else {"_repaired_empty_meta": True}
            for m in metadatas
        ]

    def add(self, *, documents, ids, metadatas=None, embeddings=None):
        if getattr(self, "_require_embeddings", False) and embeddings is None:
            raise ValueError("caller-vector collection requires explicit embeddings")

        _validate_list_batch(ids, documents, metadatas, embeddings)
        documents, ids, metadatas = prepare_stored_write(documents, ids, metadatas)
        kwargs: dict[str, Any] = {
            "documents": documents,
            "ids": ids,
        }
        sanitized = self._sanitize_metadatas_for_chromadb(metadatas)
        if sanitized is not None:
            kwargs["metadatas"] = sanitized
        if embeddings is not None:
            kwargs["embeddings"] = embeddings
        with self._write_lock(kwargs["ids"]):
            self._call(lambda collection: collection.add(**kwargs), retry_on_reset=False)

    def _upsert_with_metadata_guard(self, *, expected, documents, ids, metadatas, embeddings):
        """Reject metadata drift between embedding and publication.

        The embedding runs before the backend lock (HTTP may yield its request
        lock there). Cooperating MemPalace writers cannot change metadata
        between this comparison and publication.
        """
        with self._write_lock(ids):
            result = self.get(ids=ids, include=["metadatas"])
            current = dict(zip(result.ids, result.metadatas))
            if current != expected:
                raise ValueError("Metadata changed while embedding; retry the upsert")
            kwargs = self._upsert_kwargs(
                documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings
            )
            return self._call(lambda collection: collection.upsert(**kwargs), retry_on_reset=False)

    def _upsert_kwargs(self, *, documents, ids, metadatas=None, embeddings=None):
        if getattr(self, "_require_embeddings", False) and embeddings is None:
            raise ValueError("caller-vector collection requires explicit embeddings")

        _validate_list_batch(ids, documents, metadatas, embeddings)
        documents, ids, metadatas = prepare_stored_write(documents, ids, metadatas)
        kwargs: dict[str, Any] = {
            "documents": documents,
            "ids": ids,
        }
        sanitized = self._sanitize_metadatas_for_chromadb(metadatas)
        if sanitized is not None:
            kwargs["metadatas"] = sanitized
        if embeddings is not None:
            kwargs["embeddings"] = embeddings
        return kwargs

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        kwargs = self._upsert_kwargs(
            documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings
        )
        with self._write_lock(kwargs["ids"]):
            self._call(lambda collection: collection.upsert(**kwargs), retry_on_reset=False)

    def _update_with_metadata_guard(self, *, expected, ids, documents, metadatas, embeddings):
        """Publish only if the documents and metadata used by embedding still agree."""
        with self._write_lock(ids):
            result = self.get(ids=ids, include=["documents", "metadatas"])
            current = {
                record_id: (result.documents[index], result.metadatas[index] or {})
                for index, record_id in enumerate(result.ids)
            }
            if current != expected:
                raise ValueError("Document or metadata changed while embedding; retry the update")
            kwargs = self._update_kwargs(
                ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings
            )
            return self._call(lambda collection: collection.update(**kwargs), retry_on_reset=False)

    def _update_kwargs(
        self,
        *,
        ids,
        documents=None,
        metadatas=None,
        embeddings=None,
    ):
        if (
            getattr(self, "_require_embeddings", False)
            and documents is not None
            and embeddings is None
        ):
            raise ValueError("caller-vector collection requires explicit embeddings")

        if documents is None and metadatas is None and embeddings is None:
            raise ValueError("update requires at least one of documents, metadatas, embeddings")
        _validate_list_batch(ids, documents, metadatas, embeddings)
        documents, ids, metadatas = prepare_stored_write(documents, ids, metadatas)
        kwargs: dict[str, Any] = {"ids": ids}
        if documents is not None:
            kwargs["documents"] = documents
        if metadatas is not None:
            kwargs["metadatas"] = metadatas
        if embeddings is not None:
            kwargs["embeddings"] = embeddings
        return kwargs

    def update(self, *, ids, documents=None, metadatas=None, embeddings=None):
        kwargs = self._update_kwargs(
            ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings
        )
        with self._write_lock(kwargs["ids"]):
            self._call(lambda collection: collection.update(**kwargs), retry_on_reset=False)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def _get_document_filtered(self, where_document, **kwargs):
        """Refill one native response before logical pagination and projection."""
        from chromadb.api.types import validate_where_document

        validate_where_document(where_document)
        candidate = document_filter_candidate(where_document)
        fields = ["ids", *kwargs["include"]]
        offset = kwargs.pop("offset", 0) or 0
        limit = kwargs.pop("limit", None)
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("offset and limit must be nonnegative")
        if limit == 0:
            return {field: [] for field in fields}
        needed = offset + limit if limit is not None else None
        kwargs["include"] = list(dict.fromkeys([*kwargs["include"], "documents", "metadatas"]))
        if needed is not None:
            kwargs["limit"] = needed
        if candidate is not None:
            kwargs["where_document"] = candidate
        while True:
            raw = self._call(lambda collection: collection.get(**kwargs))
            documents, _ = restore_rows(raw["documents"] or [], raw["metadatas"] or [])
            matches = [
                index
                for index, document in enumerate(documents)
                if matches_where_document(document or "", where_document)
            ]
            if needed is not None and len(matches) < needed and len(raw["ids"]) == kwargs["limit"]:
                kwargs["limit"] *= 2
                continue
            matches = matches[offset:needed]
            return {field: [raw[field][index] for index in matches] for field in fields}

    def _query_document_filtered(self, where_document, **kwargs):
        """Refill native ranking until the original-text predicate fills top-k."""
        from chromadb.api.types import validate_where_document

        validate_where_document(where_document)
        candidate = document_filter_candidate(where_document)
        fields = ["ids", *kwargs["include"]]
        requested = kwargs["n_results"]
        kwargs["include"] = list(dict.fromkeys([*kwargs["include"], "documents", "metadatas"]))
        if candidate is not None:
            kwargs["where_document"] = candidate
        while True:
            raw = self._call(lambda collection: collection.query(**kwargs))
            selections = []
            refill = False
            for ids, documents, metadatas in zip(raw["ids"], raw["documents"], raw["metadatas"]):
                documents, _ = restore_rows(documents or [], metadatas or [])
                matches = [
                    index
                    for index, document in enumerate(documents)
                    if matches_where_document(document or "", where_document)
                ]
                selections.append(matches[:requested])
                if len(matches) < requested and len(ids) == kwargs["n_results"]:
                    refill = True
            if not refill:
                result = {field: [] for field in fields}
                for query_index, matches in enumerate(selections):
                    for field in fields:
                        values = raw[field][query_index]
                        result[field].append([values[index] for index in matches])
                return result
            kwargs["n_results"] *= 2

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
        if getattr(self, "_require_embeddings", False) and query_texts is not None:
            raise ValueError("caller-vector collection requires query_embeddings")

        validate_where(where)
        validate_where(where_document)

        if (query_texts is None) == (query_embeddings is None):
            raise ValueError("query requires exactly one of query_texts or query_embeddings")
        chosen = query_texts if query_texts is not None else query_embeddings
        if not chosen:
            raise ValueError("query input must be a non-empty list")

        spec = _IncludeSpec.resolve(include, default_distances=True)
        chroma_include: list[str] = []
        if spec.documents:
            chroma_include.append("documents")
        if spec.metadatas or spec.documents:
            chroma_include.append("metadatas")
        if spec.distances:
            chroma_include.append("distances")
        if spec.embeddings:
            chroma_include.append("embeddings")

        kwargs: dict[str, Any] = {
            "n_results": n_results,
            "include": chroma_include,
        }
        if query_texts is not None:
            kwargs["query_texts"] = query_texts
        if query_embeddings is not None:
            kwargs["query_embeddings"] = query_embeddings
        if where is not None:
            kwargs["where"] = encode_where(where)
        if where_document is not None:
            raw = self._query_document_filtered(where_document, **kwargs)
        else:
            raw = self._call(lambda collection: collection.query(**kwargs))

        num_queries = (
            len(query_texts)
            if query_texts is not None
            else (len(query_embeddings) if query_embeddings is not None else 1)
        )

        ids = raw.get("ids") or []
        if not ids:
            return QueryResult.empty(
                num_queries=num_queries,
                embeddings_requested=spec.embeddings,
            )

        documents = raw.get("documents") or [[] for _ in ids]
        metadatas = raw.get("metadatas") or [[] for _ in ids]
        distances = raw.get("distances") or [[] for _ in ids]
        embeddings_raw = raw.get("embeddings") if spec.embeddings else None

        def _none_list_to_empty(outer):
            return [(inner or []) for inner in outer]

        documents, metadatas = restore_rows(
            _none_list_to_empty(documents), _none_list_to_empty(metadatas)
        )
        return QueryResult(
            ids=_none_list_to_empty(ids),
            documents=documents,
            metadatas=metadatas if spec.metadatas else [[] for _ in ids],
            distances=_none_list_to_empty(distances),
            embeddings=(
                [list(inner) for inner in embeddings_raw]
                if spec.embeddings and embeddings_raw is not None
                else None
            ),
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
        validate_where(where)
        validate_where(where_document)

        spec = _IncludeSpec.resolve(include, default_distances=False)
        chroma_include: list[str] = []
        if spec.documents:
            chroma_include.append("documents")
        if spec.metadatas or spec.documents:
            chroma_include.append("metadatas")
        if spec.embeddings:
            chroma_include.append("embeddings")

        kwargs: dict[str, Any] = {"include": chroma_include}
        if ids is not None:
            kwargs["ids"] = ids
        if where is not None:
            kwargs["where"] = encode_where(where)
        if limit is not None:
            kwargs["limit"] = limit
        if offset is not None:
            kwargs["offset"] = offset

        if where_document is not None:
            raw = self._get_document_filtered(where_document, **kwargs)
        else:
            raw = self._call(lambda collection: collection.get(**kwargs))
        out_ids = list(raw.get("ids") or [])
        out_docs, out_metas = restore_rows(
            list(raw.get("documents") or []), list(raw.get("metadatas") or [])
        )
        if not spec.metadatas:
            out_metas = []
        out_embeds = raw.get("embeddings") if spec.embeddings else None

        # Pad doc/meta lists to match ids so downstream zipping is safe.
        if spec.documents and len(out_docs) < len(out_ids):
            out_docs = out_docs + [""] * (len(out_ids) - len(out_docs))
        if spec.metadatas and len(out_metas) < len(out_ids):
            out_metas = out_metas + [{}] * (len(out_ids) - len(out_metas))

        return GetResult(
            ids=out_ids,
            documents=out_docs,
            metadatas=out_metas,
            embeddings=[list(v) for v in out_embeds] if out_embeds is not None else None,
        )

    def delete(self, *, ids=None, where=None):
        validate_where(where)
        kwargs: dict[str, Any] = {}
        if ids is not None:
            kwargs["ids"] = ids
        if where is not None:
            kwargs["where"] = encode_where(where)
        # Removed rows need no scan.
        # A delete frees space, so the disk guard never blocks it.
        with self._write_lock((), guard_disk=False):
            self._call(lambda collection: collection.delete(**kwargs), retry_on_reset=False)

    def count(self):
        return self._call(lambda collection: collection.count())

    def _fast_read_identity(self) -> str:
        """A direct SQLite read must carry the held UUID into its snapshot."""
        if self._collection_id is None:
            raise CollectionIdentityChanged("collection identity is unavailable")
        return str(self._collection_id)

    def iter_metadata(
        self,
        keys: Optional[Iterable[str]] = None,
        *,
        require_key: Optional[str] = None,
        equals: Optional[dict] = None,
    ) -> Optional[Iterator[Optional[dict]]]:
        """Stream every drawer's metadata from chroma.sqlite3 in one linear pass.

        ``keys``, ``require_key`` and ``equals`` narrow the read (see
        :func:`.chroma_sqlite._sqlite_iter_metadata`). Returns ``None`` when this collection
        has no palace path or no database file, so the caller can page through
        :meth:`get` instead. A read error raises from the iterator.
        """
        if self._palace_path is None:
            return None
        return sqlite_iter_metadata(
            self._palace_path,
            self._collection.name,
            keys,
            require_key,
            equals,
            expected_collection_id=self._fast_read_identity(),
        )

    def get_all_metadata(self, where: Optional[dict] = None) -> list[dict]:
        """Every drawer's metadata in one pass over chroma.sqlite3.

        The base implementation pages ``get(limit, offset)``, and Chroma turns
        ``offset`` into SQL ``OFFSET``, which steps over every skipped row, so
        that pass is quadratic: on a 360k-drawer palace one page cost 81 ms at
        offset 0 and 717 ms at offset 359k. A ``where`` filter still goes
        through the base implementation.
        """
        if where is None:
            rows = self.iter_metadata()
            if rows is not None:
                try:
                    return list(rows)
                except sqlite3.Error:
                    logger.debug("sqlite metadata scan failed; paging instead", exc_info=True)
        return super().get_all_metadata(where=where)

    def _recent_from_metadata(self, *, limit, where, order_field, include, spec):
        """Keep recency exact when the indexed SQLite ordering is unavailable."""
        ordered = super().get_recent(
            limit=self.count(), where=where, order_field=order_field, include=[]
        )
        selected_ids = ordered.ids[:limit]
        if not (spec.documents or spec.metadatas) or not selected_ids:
            return GetResult(ids=selected_ids, documents=[], metadatas=[], embeddings=None)

        page = self.get(ids=selected_ids, where=where, include=include)
        positions = {drawer_id: index for index, drawer_id in enumerate(page.ids)}
        order = [positions[drawer_id] for drawer_id in selected_ids if drawer_id in positions]
        return GetResult(
            ids=[page.ids[index] for index in order],
            documents=[page.documents[index] for index in order] if spec.documents else [],
            metadatas=[page.metadatas[index] for index in order] if spec.metadatas else [],
            embeddings=None,
        )

    def get_recent(
        self,
        *,
        limit: int,
        where: Optional[dict] = None,
        order_field: str = "filed_at",
        include: Optional[list[str]] = None,
    ) -> GetResult:
        """Newest ``limit`` records by ``order_field``, read from chroma.sqlite3.

        Chroma's ``get`` loads the collection's whole HNSW segment before it
        answers, even for a metadata-only read, so the base implementation's
        paged ``get`` loaded every vector in the palace to pick a few recent
        drawers: ``mempalace wake-up`` for a ten-drawer wing loaded millions.
        This reads the ordered window from the metadata tables instead, which
        also makes the window exact rather than whatever ``get`` paged first.
        ``where`` made of string equalities (what Layer 1 passes) is evaluated
        in sqlite. If that read is unavailable, the fallback orders all matching
        metadata before hydrating the selected records. Other filters retain
        the base implementation's bounded scan.

        String equalities and an unfiltered read are the true top ``limit``
        at any collection size, which is why :class:`ChromaBackend` advertises
        ``supports_recency_order``. A filter this path cannot evaluate keeps
        the base implementation's approximate window.
        """
        spec = _IncludeSpec.resolve(include, default_distances=False)
        sqlite_ordering = (
            limit > 0
            and self._palace_path is not None
            and _string_equalities(where) is not None
            and not spec.embeddings
        )
        if sqlite_ordering:
            result = _sqlite_recent(
                self._palace_path,
                self._collection.name,
                limit,
                where,
                order_field,
                spec,
                expected_collection_id=self._fast_read_identity(),
            )
            if result is not None:
                return result
            return self._recent_from_metadata(
                limit=limit, where=where, order_field=order_field, include=include, spec=spec
            )
        return super().get_recent(
            limit=limit, where=where, order_field=order_field, include=include
        )

    def lexical_search(
        self,
        *,
        query: str,
        n_results: int = 10,
        where: Optional[dict] = None,
    ) -> LexicalResult:
        """Return lexical BM25 candidates for this collection.

        This is the normal healthy-Chroma implementation behind the optional
        backend capability. The HNSW-disabled fallback in ``searcher.py`` still
        reads ``chroma.sqlite3`` directly and remains Chroma-only.
        """
        validate_where(where)
        sqlite_hits = self._lexical_search_via_sqlite(query=query, n_results=n_results, where=where)
        if sqlite_hits is not None:
            return LexicalResult(hits=sqlite_hits)

        # Directly-constructed ChromaCollection test doubles may not carry a
        # palace path. Keep lexical_search usable in that shape, but normal
        # MemPalace paths above use Chroma's FTS table instead of scanning every
        # drawer through the Python client.
        total = self.count()
        docs: list[str] = []
        metas: list[dict] = []
        ids: list[str] = []
        offset = 0
        batch_size = 1000
        while offset < total:
            kwargs: dict[str, Any] = {
                "include": ["documents", "metadatas"],
                "limit": batch_size,
                "offset": offset,
            }
            if where:
                kwargs["where"] = where
            batch = self.get(**kwargs)
            if not batch.ids:
                break
            ids.extend(batch.ids)
            docs.extend(doc or "" for doc in batch.documents)
            metas.extend(meta or {} for meta in batch.metadatas)
            offset += len(batch.ids)

        scores = bm25_scores(query, docs)
        hits = [
            LexicalHit(id=doc_id, document=doc, metadata=meta, score=float(score))
            for doc_id, doc, meta, score in zip(ids, docs, metas, scores)
            if score > 0
        ]
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return LexicalResult(hits=hits[:n_results])

    def _collection_name(self) -> Optional[str]:
        name = getattr(self._collection, "name", None)
        if callable(name):
            try:
                name = name()
            except TypeError:
                name = None
        return str(name) if name else None

    def _lexical_search_via_sqlite(
        self,
        *,
        query: str,
        n_results: int,
        where: Optional[dict],
        max_candidates: int = 500,
    ) -> Optional[list[LexicalHit]]:
        if not self._palace_path:
            return None
        collection_name = self._collection_name()
        if not collection_name:
            return []
        expected_collection_id = self._fast_read_identity()
        if where and n_results >= 0:
            if n_results == 0:
                return []
            try:
                with _sqlite_lexical_stream(
                    self._palace_path,
                    collection_name,
                    query,
                    where=where,
                    limit=max(max_candidates, n_results),
                    expected_collection_id=expected_collection_id,
                ) as rows:
                    return self._rank_lexical_stream(query, rows, n_results) if rows else []
            except sqlite3.Error:
                return []
        rows = sqlite_lexical_rows(
            self._palace_path,
            collection_name,
            query,
            where=where,
            limit=max(max_candidates, n_results),
            expected_collection_id=expected_collection_id,
        )
        docs = [doc or "" for _, doc, _ in rows]
        scores = bm25_scores(query, docs)
        hits = [
            LexicalHit(id=drawer_id, document=doc, metadata=meta or {}, score=float(score))
            for (drawer_id, _, meta), doc, score in zip(rows, docs, scores)
            if score > 0
        ]
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[:n_results]

    @staticmethod
    def _rank_lexical_stream(query, rows, n_results):
        """Exact existing BM25 scores/top-k with bounded document residency.

        A rank cap before BM25 changes both the candidates and IDF/average
        length. Instead collect corpus statistics, then score on the same
        snapshot, retaining only the best requested hits. Equal scores retain
        their original candidate order, just like the stable list sort.
        """
        query_terms = set(tokenize(query))
        if not query_terms:
            return []
        n_docs = total_length = 0
        df = {term: 0 for term in query_terms}
        for _, doc, _ in rows():
            tokens = tokenize(doc or "")
            n_docs += 1
            total_length += len(tokens)
            for term in set(tokens) & query_terms:
                df[term] += 1
        if not n_docs or not total_length:
            return []
        avgdl = total_length / n_docs
        idf = {
            term: math.log((n_docs - df[term] + 0.5) / (df[term] + 0.5) + 1) for term in query_terms
        }
        best = []
        for ordinal, (doc_id, doc, meta) in enumerate(rows()):
            tokens = tokenize(doc or "")
            tf = {}
            for token in tokens:
                if token in query_terms:
                    tf[token] = tf.get(token, 0) + 1
            score = 0.0
            for term, freq in tf.items():
                score += (
                    idf[term]
                    * (freq * 2.5)
                    / (freq + 1.5 * (1 - 0.75 + 0.75 * len(tokens) / avgdl))
                )
            if score <= 0:
                continue
            entry = (
                float(score),
                -ordinal,
                LexicalHit(id=doc_id, document=doc or "", metadata=meta or {}, score=float(score)),
            )
            if len(best) < n_results:
                heapq.heappush(best, entry)
            else:
                heapq.heappushpop(best, entry)
        return [entry[2] for entry in sorted(best, key=lambda e: (e[0], e[1]), reverse=True)]

    @property
    def metadata(self) -> dict:
        """Pass-through to the underlying ChromaDB collection's metadata.

        Used by the searcher to detect legacy palaces that were created
        without ``hnsw:space=cosine`` and therefore silently use L2
        distance, which breaks cosine-based similarity interpretation.
        Returns ``{}`` when metadata is absent so callers can do a plain
        ``.get("hnsw:space")`` without None-checks.
        """
        return self._collection.metadata or {}

    @property
    def distance_metric(self) -> str:
        """Report HNSW space from legacy metadata or live schema."""
        metadata_space = str(
            self.metadata.get(
                "hnsw:space",
                "",
            )
            or ""
        ).lower()

        if metadata_space in (
            "cosine",
            "l2",
            "ip",
        ):
            return metadata_space

        vector_config = _collection_vector_index_config(self._collection)
        schema_space = str(
            getattr(
                vector_config,
                "space",
                "",
            )
            or ""
        ).lower()

        if schema_space in (
            "cosine",
            "l2",
            "ip",
        ):
            return schema_space

        return "l2"

    # ------------------------------------------------------------------
    # Embedder identity (RFC 001)
    #
    # Stored in a small sidecar JSON in the palace dir rather than the Chroma
    # collection metadata: ``collection.modify(metadata=...)`` replaces the
    # whole dict and some Chroma versions reject re-passing the immutable
    # ``hnsw:*`` construction keys, so mutating it on every open is fragile.
    # The sidecar is keyed by collection name (a palace may hold several).
    # This is complementary to Chroma's own embedding-function-name check —
    # the core check runs at open time and yields the clean cross-backend
    # error before Chroma's read-time rejection fires.
    # ------------------------------------------------------------------
    def _embedder_sidecar_path(self) -> Optional[str]:
        if not self._palace_path:
            return None
        return os.path.join(self._palace_path, EMBEDDER_SIDECAR_FILENAME)

    def get_stored_embedder_identity(self):
        return read_embedder_sidecar(self._embedder_sidecar_path(), self._collection_name())

    def set_embedder_identity(self, identity) -> None:
        write_embedder_sidecar(self._embedder_sidecar_path(), self._collection_name(), identity)


def _sqlite_recent(
    palace_path,
    collection_name,
    limit,
    where,
    order_field,
    spec,
    metadata_keys=None,
    *,
    expected_collection_id=None,
):
    """``get_recent`` answered from ``chroma.sqlite3``, or ``None`` if it cannot be.

    ``where`` must be string equalities (see :func:`_string_equalities`).
    """
    validate_where(where)
    records = _sqlite_recent_records(
        palace_path,
        collection_name,
        limit=limit,
        equalities=[
            (key, tuple(encode_filter(value) for value in values))
            for key, values in _string_equalities(where)
        ],
        order_field=order_field,
        ids_only=not (spec.documents or spec.metadatas),
        metadata_keys=metadata_keys,
        expected_collection_id=expected_collection_id,
    )
    if records is None:
        return None
    return GetResult(
        ids=[record_id for record_id, _, _ in records],
        documents=[document for _, document, _ in records] if spec.documents else [],
        metadatas=[metadata for _, _, metadata in records] if spec.metadatas else [],
        embeddings=None,
    )


class ChromaRecentReader:
    """The :class:`~mempalace.backends.base.RecentReader` of a Chroma palace.

    :meth:`ChromaCollection.get_recent` already answers from the metadata
    tables of ``chroma.sqlite3``, but a ``ChromaCollection`` exists only once
    chromadb is imported and a ``PersistentClient`` is built: about a second
    of start-up, and a write to ``chroma.sqlite3``, for a read that needs
    neither. This is the same read without them, for a short-lived process
    such as ``mempalace wake-up``.

    It has no Chroma handle to fall back on: a read ``chroma.sqlite3`` cannot
    answer raises :class:`RecentReadUnavailable`, and the caller opens the
    collection instead.
    """

    def __init__(self, palace_path: str, collection_name: str):
        self._palace_path = palace_path
        self._name = collection_name

    def get_recent(
        self,
        *,
        limit: int,
        where: Optional[dict] = None,
        order_field: str = "filed_at",
        include: Optional[list[str]] = None,
        metadata_keys: Optional[Iterable[str]] = None,
    ) -> GetResult:
        """See :meth:`ChromaCollection.get_recent`; exact for the same filters."""
        if limit <= 0:
            return GetResult.empty()
        spec = _IncludeSpec.resolve(include, default_distances=False)
        if _string_equalities(where) is None or spec.embeddings:
            raise RecentReadUnavailable("chroma.sqlite3 cannot answer this recent read")
        if metadata_keys is not None:
            if spec.documents:
                raise ValueError("metadata_keys reads no documents; leave them out of include")
            metadata_keys = tuple(metadata_keys)
        result = _sqlite_recent(
            self._palace_path, self._name, limit, where, order_field, spec, metadata_keys
        )
        if result is None:
            raise RecentReadUnavailable("chroma.sqlite3 could not be read")
        return result

    def get(self, *, ids: list[str], include: Optional[list[str]] = None) -> GetResult:
        """The drawers ``ids`` names, in storage order; unknown ids are left out."""
        spec = _IncludeSpec.resolve(include, default_distances=False)
        if spec.embeddings:
            raise RecentReadUnavailable("chroma.sqlite3 holds no embeddings to read")
        if not ids:
            return GetResult.empty()
        records = sqlite_records_for_ids(self._palace_path, self._name, ids)
        if records is None:
            raise RecentReadUnavailable("chroma.sqlite3 could not be read")
        return GetResult(
            ids=[record_id for record_id, _, _ in records],
            documents=[document for _, document, _ in records] if spec.documents else [],
            metadatas=[metadata for _, _, metadata in records] if spec.metadatas else [],
            embeddings=None,
        )


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class ChromaBackend(BaseBackend):
    """MemPalace's default ChromaDB backend.

    Maintains two caches:

    * ``self._clients`` — ``palace_path -> PersistentClient`` for callers
      using the ``PalaceRef`` / :meth:`get_collection` path.
    * An inode+mtime freshness check absorbed from ``mcp_server._get_client``
      ensuring a palace rebuild on disk is detected on the
      next :meth:`get_collection` call.
    """

    name = "chroma"
    capabilities = frozenset(
        {
            "requires_explicit_embeddings",
            "supports_embeddings_in",
            "supports_embeddings_passthrough",
            "supports_embeddings_out",
            "supports_metadata_filters",
            "supports_contains_fast",
            "supports_lexical_search",
            "supports_recency_order",
            "local_mode",
        }
    )

    def __init__(self):
        # palace_path -> PersistentClient
        self._clients: dict[str, Any] = {}
        # palace_path -> (inode, mtime) of chroma.sqlite3 at cache time.
        self._freshness: dict[str, tuple[int, float]] = {}
        # palace_path -> system generation the cached client was opened on.
        self._system_generation: dict[str, int] = {}
        self._lifecycle_lock = threading.Lock()
        self._closed = False
        _LIVE_BACKENDS.add(self)

    @staticmethod
    def _resolve_embedding_function(*, read_only: bool = False):
        """Return the EF for the user's ``embedding_model`` / ``embedding_device``.

        Both ``get_collection`` and ``get_or_create_collection`` must receive
        the EF explicitly — ChromaDB 1.x does not persist it with the
        collection, so a reader that omits the argument silently gets the
        library default and its queries won't match the writer's vectors.

        Never returns None, so chromadb's default function is never used. A
        configured function that fails to build raises
        :class:`~mempalace.embedding.EmbeddingFunctionUnavailableError` (an
        EmbeddingGemma 2 failure keeps its original error). With
        ``read_only=True`` it returns an
        :class:`~mempalace.embedding.UnavailableEmbeddingFunction` instead,
        so opens that only count, list or fetch rows keep working and any
        embed raises that error.
        """
        from ..embedding import (
            EmbeddingFunctionUnavailableError,
            UnavailableEmbeddingFunction,
            configured_embedding_function,
        )

        # A misspelled model (UnknownEmbeddingModelError) always stops the
        # open, not run on chromadb's default (MiniLM) function. The caller
        # reports a refusal (CLI: one ``mempalace:`` line; MCP: the tool
        # error plus one rate-limited log line).
        try:
            return configured_embedding_function()
        except EmbeddingFunctionUnavailableError as error:
            if read_only:
                return UnavailableEmbeddingFunction(error)
            raise

    @staticmethod
    def _explain_ef_mismatch(error: Exception, palace_path: str) -> Optional[str]:
        """If ``error`` looks like a ChromaDB EF-name mismatch, return a
        user-friendly explanation. Otherwise return None so the caller can
        re-raise unchanged.

        Triggered when ``MEMPALACE_EMBEDDING_MODEL`` is switched on an
        existing palace — ChromaDB persists the EF name on the collection
        and refuses reads with a different one. The bare ValueError
        ChromaDB raises doesn't mention rebuild-index or the env var, so
        users hit it and don't know how to recover.
        """
        msg = str(error)
        if "Embedding function conflict" not in msg and "embedding function" not in msg.lower():
            return None
        try:
            from ..config import MempalaceConfig

            current_model = MempalaceConfig().embedding_model
        except Exception:
            current_model = "unknown"
        quoted = shlex.quote(palace_path)
        rebuild_cmd = f"mempalace --palace {quoted} repair rebuild-index"
        separate_cmd = (
            f"mempalace --palace <new-palace> repair --mode from-sqlite --source {quoted}"
        )
        return (
            f"Embedding model mismatch reading palace at {palace_path}.\n"
            f"  Underlying ChromaDB error: {msg}\n"
            f"  Current embedding_model={current_model!r}.\n"
            f"  The palace was built with a different embedding model. Either:\n"
            f"    (a) revert the model: set embedding_model (config.json or "
            f"MEMPALACE_EMBEDDING_MODEL) back to the value the palace was built "
            f"with, or\n"
            f"    (b) re-embed with the current model: `{rebuild_cmd}` (in place; "
            f"archives the original palace first) or `{separate_cmd}` (into a "
            f"separate palace)."
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _db_stat(palace_path: str) -> tuple[int, float]:
        """Return ``(inode, mtime)`` of ``chroma.sqlite3`` or ``(0, 0.0)`` if absent."""
        db_path = os.path.join(palace_path, "chroma.sqlite3")
        try:
            st = os.stat(db_path)
            return (st.st_ino, st.st_mtime)
        except OSError:
            return (0, 0.0)

    def _drain_clients(self) -> None:
        """Close and forget every client owned by this backend.

        Chroma's cache reset is process-global. Draining only the palace that
        changed would leave this backend's other clients untracked after the
        reset, so their later ``close()`` calls could not stop their Systems.

        Draining invalidates every ``ChromaCollection`` previously returned by
        those clients, including collections for unchanged palaces. When the
        drain is part of a System reset, a handle from :meth:`get_collection` or
        :meth:`create_collection` reopens before its next read or write (see
        ``ChromaCollection._current``).
        """
        clients = list(self._clients.values())
        self._clients.clear()
        self._freshness.clear()
        self._system_generation.clear()
        for client in clients:
            _close_client(client)

    def _client(self, palace_path: str):
        """Return a cached ``PersistentClient`` (see :meth:`_client_locked`).

        Opening, closing and replacing the client all write to
        ``chroma.sqlite3``, so they run under :func:`palace_db_lock`.
        """
        with palace_db_lock(os.path.join(palace_path, "chroma.sqlite3")):
            return self._client_locked(palace_path)

    def _client_locked(self, palace_path: str):
        """Return a cached ``PersistentClient``, rebuilding on inode/mtime change.

        Handles the palace-rebuild case (repair/nuke/purge) by invalidating the
        cache when ``chroma.sqlite3`` changes on disk. Mirrors the semantics of
        ``mcp_server._get_client``:

        * DB file missing while we hold a cached client → drop the cache so we
          do not serve stale data after a rebuild that has not yet re-created
          the DB.
        * Transition 0 → nonzero stat (DB created after cache) counts as a
          change, so the cached client is replaced with one that sees the DB.
        * FAT/exFAT filesystems return inode 0; we never fire inode comparisons
          when either side is 0 (safe fallback) but still honor mtime.
        * Mtime change uses an epsilon (0.01 s) to tolerate FS timestamp
          granularity without thrashing.
        """
        with self._lifecycle_lock:
            closed = self._closed
        if closed:
            from .base import BackendClosedError  # late import avoids cycles at module load

            raise BackendClosedError("ChromaBackend has been closed")

        cached = self._clients.get(palace_path)
        cached_inode, cached_mtime = self._freshness.get(palace_path, (0, 0.0))
        current_inode, current_mtime = self._db_stat(palace_path)

        db_path = os.path.join(palace_path, "chroma.sqlite3")
        # DB was present when cache was built but is now missing → invalidate.
        if cached is not None and not os.path.isfile(db_path):
            _close_client(self._clients.pop(palace_path, None))
            self._freshness.pop(palace_path, None)
            self._system_generation.pop(palace_path, None)
            cached = None
            cached_inode, cached_mtime = 0, 0.0

        inode_changed = current_inode != 0 and cached_inode != 0 and current_inode != cached_inode
        # Transition from no-stat (0.0) to a real stat counts as a change so we
        # pick up a DB that was created after the cache was built.
        mtime_appeared = cached_mtime == 0.0 and current_mtime != 0.0
        mtime_changed = (
            current_mtime != 0.0
            and cached_mtime != 0.0
            and abs(current_mtime - cached_mtime) > 0.01
        )
        opened_generation = self._system_generation.get(palace_path, -1)
        if cached is not None and opened_generation != _SYSTEM_GENERATION:
            # Another owner dropped the shared System cache after this client
            # opened, so it reads a discarded segment. Forget it without
            # close(): Chroma's maps now resolve this path to the replacement
            # System, and closing through them could stop the fresh owner's.
            # The reset already happened, so reopen without another one.
            self._clients.pop(palace_path, None)
            self._freshness.pop(palace_path, None)
            self._system_generation.pop(palace_path, None)
            cached = None
            cached_inode, cached_mtime = 0, 0.0
            mtime_appeared = mtime_changed = inode_changed = False
        if (
            cached is not None
            and mtime_changed
            and not inode_changed
            and _is_own_db_stamp(
                palace_path,
                (current_inode, current_mtime),
                generation=opened_generation,
            )
        ):
            # Written by another client in this process on the same System:
            # nothing to reload. A stamp recorded after that System was
            # dropped belongs to the replacement client.
            self._freshness[palace_path] = (current_inode, current_mtime)
            mtime_changed = False

        if cached is None or inode_changed or mtime_changed or mtime_appeared:
            # Drop the per-process quarantine gate so the HNSW pre-checks
            # run again against the new disk state. An inode swap means a
            # different physical DB; an mtime/appearance change means an
            # external writer may have drifted the in-memory HNSW state.
            external_change = (
                inode_changed
                or mtime_changed
                or (mtime_appeared and palace_path in self._freshness)
            )
            if external_change:
                ChromaBackend._quarantined_paths.discard(palace_path)

                # Chroma's cache reset is process-global and only
                # forgets its maps. Close all clients owned by this backend
                # first, while their close() calls can still decrement the
                # refcounts and stop the corresponding Systems.
                self._drain_clients()
                _clear_chroma_system_cache()
            else:
                # Cold open or a missing-DB invalidation does not require a
                # global reset; release only the requested path.
                _close_client(self._clients.pop(palace_path, None))

            ChromaBackend._prepare_palace_for_open(palace_path)
            import chromadb

            cached = chromadb.PersistentClient(path=palace_path, settings=_client_settings())
            # Re-stat after the client constructor runs: chromadb creates
            # chroma.sqlite3 lazily, so the stat captured before the call
            # may still be (0, 0.0) on first open.
            stamp = self._db_stat(palace_path)
            with self._lifecycle_lock:
                closed = self._closed
                if not closed:
                    self._clients[palace_path] = cached
                    self._freshness[palace_path] = stamp
                    self._system_generation[palace_path] = _SYSTEM_GENERATION
            if closed:
                from .base import BackendClosedError

                # Construction raced shutdown. Never publish the late client;
                # release it once while the caller still owns this path lock.
                try:
                    close_explicit_client(cached, palace_path)
                except Exception as error:
                    raise BackendClosedError(
                        "ChromaBackend closed while opening; late client cleanup failed"
                    ) from error
                raise BackendClosedError("ChromaBackend closed while opening")
            _note_own_db_stamp(palace_path, stamp)
        return cached

    def _restamp(self, palace_path: str) -> None:
        """Re-baseline the freshness stat after this backend's own writes.

        Opening a ``chromadb.PersistentClient`` writes to ``chroma.sqlite3``,
        and so do the collection opens that follow it, so the mtime this cache
        keys on moves *while we are using it*. Stamping only at
        client-construction time (as :meth:`_client` does above) therefore left
        the recorded value stale the moment the surrounding operation finished
        its own writes, and the next ``_client()`` call read our own footprint
        as an external change.

        The effect was a cache that essentially never hit: a single search
        opens ``mempalace_drawers`` and then ``mempalace_closets``, and the
        first open bumped the mtime that the second one checked, so every
        search rebuilt the client and reloaded both HNSW segments.

        Stamping again once the operation is done makes the recorded value mean
        "``chroma.sqlite3`` as this backend last left it", so a later
        difference is genuinely somebody else's write.

        Trade-off: an external write that lands *while* one of our operations
        is in flight is absorbed into the new stamp and will not trigger a
        rebuild until the next change. That window is one collection open wide.
        It cannot be closed with mtime alone, and ``PRAGMA data_version`` does
        not help -- it reports writes by any other *connection*, and chromadb's
        own connection is foreign to a probe connection, so our own opens would
        register as external there too.

        No-ops when the path has no cached client, so an eviction that races
        the operation (``close_palace``) is not resurrected as a stale stamp.
        """
        if palace_path in self._freshness:
            self._freshness[palace_path] = self._db_stat(palace_path)
            _note_own_db_stamp(palace_path, self._freshness[palace_path])

    # ------------------------------------------------------------------
    # Public static helpers (legacy; prefer :meth:`get_collection`)
    # ------------------------------------------------------------------

    # Per-process record of palaces that have already had the cold-start
    # quarantine invoked at least once. The proactive HNSW checks are a
    # *cold-start* protection -- they catch segments that arrive stale relative
    # to ``chroma.sqlite3`` or invalid on disk (e.g. cross-machine replication,
    # partial restore, crashed-mid-write). The gate is cleared whenever the
    # palace changes on disk (inode swap, mtime bump, or file appearance), so
    # external writes that drift HNSW segments are caught on the next open
    # without requiring a full process restart.
    #
    # Thread-safety: this set is mutated without a lock. Two concurrent
    # ``make_client()`` calls for the same palace can both pass the
    # membership check and both invoke the cold-start quarantine. That's
    # safe because the functions are idempotent (mtime checks + timestamped
    # rename of distinct directories), so the worst-case race produces one
    # redundant rename attempt that no-ops. Idempotency is the safety
    # property; locking would add cost without correctness gain.
    _quarantined_paths: set[str] = set()

    @staticmethod
    def _prepare_palace_for_open(palace_path: str) -> None:
        """Run the pre-open safety pass shared by :meth:`make_client` and
        :meth:`_client`.

        Four steps, all required before constructing a ``PersistentClient``:

        1. ``quarantine_invalid_hnsw_metadata`` — renames aside any HNSW
           ``index_metadata.pickle`` that fails to load, so chromadb opens
           against an empty index instead of crashing on the unloadable
           pickle.
        2. ``quarantine_stale_hnsw`` -- gated by :attr:`_quarantined_paths`
           so it fires once per palace until the gate is re-armed by a
           disk change. This is the SIGSEGV prevention path for stale
           HNSW segments; wiring it through
           this helper means CLI mining, search, repair, and status all
           benefit, not just the legacy ``make_client`` callers.
        3. ``_fix_missing_collection_type`` — adds the ``_type`` marker to
           ``collections.config_json_str`` after recovery is accepted.
        4. ``_fix_blob_seq_ids`` — repairs the legacy BLOB seq_id quirk.
           Neither upgrade writes before a required-replay refusal.

        Idempotent: safe to call from any code path that is about to open or
        re-open a palace. The ``_quarantined_paths`` gate prevents thrash on
        hot paths (e.g. ``_client()`` is called on every backend operation).
        """
        needs_quarantine = palace_path not in ChromaBackend._quarantined_paths
        if needs_quarantine:
            if not _quarantine_hnsw_under_palace_lock(palace_path):
                # A deferred safety pass does not authorize migration writes.
                return
            ChromaBackend._quarantined_paths.add(palace_path)

        # Refuse unreplayable recovery before modifying SQLite or writing
        # upgrade markers. Accepted opens still perform both legacy upgrades.
        _fix_missing_collection_type(palace_path)
        _fix_blob_seq_ids(palace_path)

    @staticmethod
    def make_client(palace_path: str):
        """Create a fresh ``PersistentClient`` (runs pre-open safety pass first).

        Deprecated-ish: exposed for legacy long-lived callers that manage their
        own client cache. New code should obtain a collection through
        :meth:`get_collection` which manages caching internally.

        Quarantines HNSW segments on first open and after any detected
        disk change. See :attr:`_quarantined_paths` for the gate logic.
        """
        with palace_db_lock(os.path.join(palace_path, "chroma.sqlite3")):
            ChromaBackend._prepare_palace_for_open(palace_path)
            import chromadb

            return chromadb.PersistentClient(path=palace_path, settings=_client_settings())

    @staticmethod
    def backend_version() -> str:
        """Return the installed chromadb package version string."""
        import chromadb

        return chromadb.__version__

    # ------------------------------------------------------------------
    # BaseBackend surface
    # ------------------------------------------------------------------

    def get_collection(
        self,
        *args,
        **kwargs,
    ) -> ChromaCollection:
        """Obtain a collection for a palace.

        Supports two calling conventions during the RFC 001 transition:

        * New (preferred): ``get_collection(palace=PalaceRef, collection_name=...,
          create=False, options=None)``.
        * Legacy: ``get_collection(palace_path, collection_name, create=False)``
          — still used by callers not yet migrated.
        """
        from chromadb.errors import NotFoundError as _ChromaNotFoundError

        palace_ref, collection_name, create, options = _normalize_get_collection_args(args, kwargs)
        self.require_namespace_support(palace_ref)
        caller_vectors = bool(options and options.get("caller_vectors", False))
        # A read-only open must not create chroma.sqlite3 or rewrite the
        # collection's configuration (the HNSW thread pin below is a write).
        read_only = bool(options and options.get("read_only", False)) and not create

        palace_path = palace_ref.local_path
        if palace_path is None:
            raise PalaceNotFoundError("ChromaBackend requires PalaceRef.local_path")

        if not create and not os.path.isdir(palace_path):
            raise PalaceNotFoundError(palace_path)
        if read_only and not os.path.isfile(os.path.join(palace_path, "chroma.sqlite3")):
            raise PalaceNotFoundError(palace_path)

        if caller_vectors:
            # Passing None explicitly prevents Chroma's client default EF.
            ef_kwargs = {
                "embedding_function": None,
            }
        else:
            # Before the folder is created: a configured function that cannot
            # be built refuses a create with nothing written.
            ef_kwargs = {
                "embedding_function": self._resolve_embedding_function(read_only=not create),
            }

        if create:
            os.makedirs(palace_path, exist_ok=True)
            try:
                os.chmod(palace_path, 0o700)
            except (OSError, NotImplementedError):
                pass

        # Collection opens and creates write to chroma.sqlite3.
        with palace_db_lock(os.path.join(palace_path, "chroma.sqlite3")):
            client = self._client(palace_path)
            # Read right after taking the client, so a reset that lands while the
            # collection opens leaves the handle naming its client's generation,
            # not the new one (-1, unknown, makes it reopen on first use).
            generation = self._system_generation.get(palace_path, -1)

            if create:
                try:
                    collection = client.get_collection(collection_name, **ef_kwargs)
                except _ChromaNotFoundError:
                    if caller_vectors:
                        collection = client.create_collection(
                            collection_name,
                            schema=_caller_vector_schema(options),
                            embedding_function=None,
                        )
                    else:
                        collection = client.create_collection(
                            collection_name,
                            metadata=_hnsw_creation_metadata(options),
                            **ef_kwargs,
                        )
                except ValueError as e:
                    explanation = self._explain_ef_mismatch(e, palace_path)
                    if explanation:
                        raise EmbeddingFunctionMismatchError(explanation) from e
                    raise
            else:
                try:
                    collection = client.get_collection(collection_name, **ef_kwargs)
                except _ChromaNotFoundError as e:
                    raise CollectionNotInitializedError(palace_path) from e
                except ValueError as e:
                    explanation = self._explain_ef_mismatch(e, palace_path)
                    if explanation:
                        raise EmbeddingFunctionMismatchError(explanation) from e
                    raise
            if caller_vectors:
                _require_caller_vector_collection(collection)
            elif not read_only:
                _pin_hnsw_threads(collection)
            # Our own client construction and collection open just wrote to
            # chroma.sqlite3; re-baseline so the next _client() call does not read
            # that as an external change and rebuild the client.
            self._restamp(palace_path)
        wrapped = ChromaCollection(
            collection,
            palace_path=palace_path,
            backend=self,
            reopen=lambda: self.get_collection(
                palace=palace_ref, collection_name=collection_name, create=False, options=options
            ),
            generation=generation,
        )
        wrapped._require_embeddings = caller_vectors
        return wrapped

    def recent_reader(self, *, palace: PalaceRef, collection_name: str):
        """A :class:`ChromaRecentReader`, or ``None`` if only an open can tell.

        Raises as a read-only :meth:`get_collection` does for a palace or
        collection that is not there. Opens no client and writes nothing.
        """
        self.require_namespace_support(palace)
        palace_path = palace.local_path
        if palace_path is None or not os.path.isfile(os.path.join(palace_path, "chroma.sqlite3")):
            raise PalaceNotFoundError(palace_path)
        present = _sqlite_has_collection(palace_path, collection_name)
        if present is None:
            return None
        if not present:
            raise CollectionNotInitializedError(palace_path)
        return ChromaRecentReader(palace_path, collection_name)

    def close_palace(self, palace) -> None:
        """Close and evict this backend's cached client for ``palace``.

        Accepts ``PalaceRef`` or legacy path str. chromadb's rust-side file
        lock is held until ``PersistentClient.close()`` is called, so plain
        dict eviction would leave the palace path unreopenable and
        unremovable in the same process. On Windows, a successful last-System
        close also makes a bounded delete-sharing observation. A sharing timeout
        is logged as unavailable with an unknown handle owner, not reported as
        a failed native close or a guarantee of global file release. Unexpected
        probe errors still propagate. A separate live client sharing that System
        is left alone; callers needing exclusive access must verify that access.
        """
        path = palace.local_path if isinstance(palace, PalaceRef) else palace
        if path is None:
            return
        with palace_db_lock(os.path.join(path, "chroma.sqlite3")):
            try:
                close_explicit_client(self._clients.pop(path, None), path)
            finally:
                self._freshness.pop(path, None)
                self._system_generation.pop(path, None)

    def close(self) -> None:
        # Explicit shutdown observes Windows release per palace, without making
        # cold/stale/global-reset drains acquire additional palace locks. One
        # failed observation must not leave the other owned clients unclosed.
        with self._lifecycle_lock:
            self._closed = True
            paths = list(self._clients)
        failure = None
        for path in paths:
            try:
                self.close_palace(path)
            except Exception as exc:
                logger.debug("Explicit palace close failed: %s", path, exc_info=True)
                if failure is None:
                    failure = exc
        self._freshness.clear()
        self._system_generation.clear()
        if failure is not None:
            raise failure

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        if self._closed:
            return HealthStatus.unhealthy("backend closed")
        return HealthStatus.healthy()

    @classmethod
    def detect(cls, path: str) -> bool:
        """Return True when ``path`` looks like a chroma palace.

        Verifies the SQLite magic header rather than file presence alone.
        Bare ``sqlite3.connect()`` against a missing path leaves a 0-byte
        file behind (the SQLite header is written on the first statement,
        not on connection), so file-presence alone treats those artifacts
        as real chroma palaces and breaks multi-backend resolution. The
        16-byte ``SQLite format 3\\x00`` magic prefix is written as soon
        as chromadb's ``PersistentClient`` does any work, so this check
        accepts every real chroma palace while rejecting empty / garbage
        files.

        Probed through :func:`mempalace.backends._magic.has_sqlite_magic`,
        which never opens a plain descriptor on the file -- see that module for
        why a plain open+close of a live database drops the process's POSIX
        locks on it.
        """
        return has_sqlite_magic(os.path.join(path, "chroma.sqlite3"))

    # ------------------------------------------------------------------
    # Legacy (pre-RFC 001) surface — retained while callers migrate.
    # ------------------------------------------------------------------

    def get_or_create_collection(self, palace_path: str, collection_name: str) -> ChromaCollection:
        """Legacy shim for ``get_collection(..., create=True)`` by path string."""
        return self.get_collection(palace_path, collection_name, create=True)

    def delete_collection(self, palace_path: str, collection_name: str) -> None:
        """Delete ``collection_name`` from the palace at ``palace_path``."""
        with palace_db_lock(os.path.join(palace_path, "chroma.sqlite3")):
            self._client(palace_path).delete_collection(collection_name)
            self._restamp(palace_path)

    def create_collection(
        self, palace_path: str, collection_name: str, hnsw_space: str = "cosine"
    ) -> ChromaCollection:
        """Create (not get-or-create) ``collection_name`` with the given HNSW space."""
        ef_kwargs = {"embedding_function": self._resolve_embedding_function()}
        with palace_db_lock(os.path.join(palace_path, "chroma.sqlite3")):
            client = self._client(palace_path)
            generation = self._system_generation.get(palace_path, -1)
            collection = client.create_collection(
                collection_name,
                metadata=_hnsw_creation_metadata({"hnsw_space": hnsw_space}),
                **ef_kwargs,
            )
            self._restamp(palace_path)
        # A repair holds this handle for a whole rebuild; after a reset it
        # reopens the collection it created rather than creating it again.
        return ChromaCollection(
            collection,
            palace_path=palace_path,
            backend=self,
            reopen=lambda: self.get_collection(palace_path, collection_name, create=False),
            generation=generation,
        )


# Every live ChromaBackend, drained before any reset of the shared System cache
# (the MCP session, repair, and the diary tool reset it too). Without this a
# backend kept clients on the discarded System, unclosed while Chroma's maps
# could still resolve them.
_LIVE_BACKENDS: "weakref.WeakSet[ChromaBackend]" = weakref.WeakSet()


def _drain_live_backends() -> None:
    for backend in list(_LIVE_BACKENDS):
        backend._drain_clients()


register_before_system_cache_reset(_drain_live_backends)


def _normalize_get_collection_args(args, kwargs):
    """Unify legacy positional ``(palace_path, collection_name, create)`` calls
    with the new kwargs-only ``(palace=PalaceRef, collection_name=..., create=...)``.

    Returns ``(PalaceRef, collection_name, create, options)``.
    """
    # New-style: palace= kwarg with a PalaceRef (spec path).
    if "palace" in kwargs:
        palace_ref = kwargs.pop("palace")
        if not isinstance(palace_ref, PalaceRef):
            raise TypeError("palace= must be a PalaceRef instance")
        collection_name = kwargs.pop("collection_name")
        create = kwargs.pop("create", False)
        options = kwargs.pop("options", None)
        if kwargs:
            raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
        if args:
            raise TypeError("positional args not allowed with palace= kwarg")
        return palace_ref, collection_name, create, options

    # Legacy: first positional is a path string.
    if args:
        palace_path = args[0]
        rest = list(args[1:])
        collection_name = kwargs.pop("collection_name", None) or (rest.pop(0) if rest else None)
        if collection_name is None:
            raise TypeError("collection_name is required")
        create = kwargs.pop("create", False)
        if rest:
            create = rest.pop(0)
        if rest:
            raise TypeError(f"unexpected positional args: {rest!r}")
        if kwargs:
            raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
        return (
            PalaceRef(id=palace_path, local_path=palace_path),
            collection_name,
            bool(create),
            None,
        )

    # Legacy kwargs-only (palace_path=..., collection_name=..., create=...)
    if "palace_path" in kwargs:
        palace_path = kwargs.pop("palace_path")
        collection_name = kwargs.pop("collection_name")
        create = kwargs.pop("create", False)
        if kwargs:
            raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
        return (
            PalaceRef(id=palace_path, local_path=palace_path),
            collection_name,
            bool(create),
            None,
        )

    raise TypeError("get_collection requires palace= or a positional palace_path")
