# Loaded into mempalace.searcher via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.searcher":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.searcher")


def _scoped_source_filter(source_file: str, parent_drawer_id=None) -> dict:
    """Build a Chroma ``where`` clause that scopes a query to ``source_file``,
    additionally constrained by ``parent_drawer_id`` when one is supplied.

    Two unrelated oversized ``tool_add_drawer`` writes (the chunked path)
    can pass the same ``source_file`` (e.g. two pastes tagged
    ``"chat.log"``); each call stores its own ``parent_drawer_id`` group
    of chunks but the bare ``source_file`` filter pulls chunks from both
    groups as if they were siblings. When the matched chunk
    carries a ``parent_drawer_id`` the filter narrows to that logical
    group. Otherwise (drawers without ``parent_drawer_id``, single-chunk writes, and
    ``diary_ingest`` drawers grouped by real file path) the original
    file-global shape is preserved. Mirrors the conditional-``$and``
    precedent in ``build_where_filter``.
    """
    if parent_drawer_id:
        return {
            "$and": [
                {"source_file": source_file},
                {"parent_drawer_id": parent_drawer_id},
            ]
        }
    return {"source_file": source_file}


def _warn_if_legacy_metric(col) -> None:
    """Print a one-line notice if the palace was created without
    ``hnsw:space=cosine``.

    ChromaDB's default is L2 (Euclidean), under which cosine-based
    similarity interpretation falls apart — distances routinely exceed
    1.0 and the display ``max(0, 1 - dist)`` floors every result to 0.
    Legacy palaces (mined before this metadata was consistently set)
    need ``mempalace repair`` to rebuild with the correct metric.

    The warning fires only for palaces that clearly have the wrong
    metric; palaces with no metadata table at all (empty dict) also
    fall under this check since that is the signal of a pre-metadata
    palace.
    """
    try:
        meta = getattr(col, "metadata", None)
    except Exception:
        return
    if not isinstance(meta, dict):
        return
    space = meta.get("hnsw:space")
    if space == "cosine":
        return
    # Either missing or set to something else — both are suspect.
    import sys as _sys

    detail = f"hnsw:space={space!r}" if space else "no hnsw:space metadata"
    print(
        f"\n  NOTICE: this palace was created without cosine distance ({detail}).\n"
        "          Semantic similarity scores will not be meaningful.\n"
        "          Run `mempalace repair` to rebuild the index with the correct metric.",
        file=_sys.stderr,
    )


def _hnsw_capacity_diverged(palace_path: str) -> bool:
    """Return True if HNSW divergence is severe enough to crash ChromaDB.

    Thin, exception-safe wrapper around
    :func:`mempalace.backends.chroma.hnsw_capacity_status`. Used by the
    CLI search path to short-circuit to the BM25-only fallback before
    opening a Chroma client. Client construction and collection identity
    checks can themselves touch the damaged index, so guarding only
    ``col.query()`` is too late (the MCP path is covered by the module-level
    ``_vector_disabled`` flag; this covers the CLI path).

    A probe that raises falls through to ``False`` so the caller proceeds
    to the normal vector path — the underlying query then either succeeds
    (probe was a false negative) or raises its own diagnostic error. The
    probe itself must never be the thing that crashes search.
    """
    try:
        from ..backends.chroma import hnsw_capacity_status
        from ..config import get_configured_collection_name

        info = hnsw_capacity_status(palace_path, get_configured_collection_name())
        return bool(info.get("diverged"))
    except Exception:
        logger.debug("HNSW capacity probe raised; proceeding to vector path", exc_info=True)
        return False


_OPEN_PROBE_CACHE_MAX_AGE_SECONDS = 300.0
_OPEN_PROBE_CACHE_MAX_ENTRIES = 32
_WINDOWS_NATIVE_CRASH_MIN_CODE = 0xC0000000
_open_probe_cache: dict = {}


def _is_native_crash_returncode(returncode: int) -> bool:
    """Return True for POSIX signal deaths (<0) and Windows NTSTATUS crashes (>=0xC0000000)."""
    return returncode < 0 or returncode >= _WINDOWS_NATIVE_CRASH_MIN_CODE


def _probe_disk_cache_path(palace_path: str, collection_name: str) -> Path:
    real_path = os.path.realpath(palace_path)
    digest = hashlib.sha256(f"{real_path}\0{collection_name}".encode("utf-8")).hexdigest()[:24]
    return Path(tempfile.gettempdir()) / f"mempalace-hnsw-probe-{digest}.json"


def _signature_to_json(signature: tuple) -> list:
    segment_id, files = signature
    return [segment_id, [[name, list(stat)] for name, stat in files]]


def _read_disk_probe_cache(
    palace_path: str, collection_name: str, signature: tuple
) -> Optional[str]:
    cache_path = _probe_disk_cache_path(palace_path, collection_name)
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("signature") != _signature_to_json(signature):
        return None
    verdict = payload.get("status")
    return verdict if verdict in ("ok", "crash", "timeout") else None


def _write_disk_probe_cache(
    palace_path: str, collection_name: str, signature: tuple, status: str
) -> None:
    cache_path = _probe_disk_cache_path(palace_path, collection_name)
    tmp_path = cache_path.with_suffix(f".{os.getpid()}.tmp")
    payload = json.dumps({"signature": _signature_to_json(signature), "status": status})
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, cache_path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _probe_chromadb_open(palace_path: str, collection_name: str) -> str:
    """Run a throwaway read-only subprocess that opens and queries the Chroma HNSW graph.

    Returns ``"ok"``, ``"crash"``, or ``"timeout"``. Queries with a fixed vector
    (no embedding model loaded) so corrupt ``data_level0.bin`` neighbour links
    that survive ``count()`` still trip the probe safely out of process.
    """
    probe = (
        "import os, sqlite3, sys\n"
        "from mempalace.palace import get_collection\n"
        "palace_path, col_name = sys.argv[1], sys.argv[2]\n"
        "col = get_collection(palace_path, collection_name=col_name, create=False, read_only=True)\n"
        "n = col.count()\n"
        "if n > 0:\n"
        "    dim = 384\n"
        "    try:\n"
        "        db_uri = 'file:' + os.path.join(palace_path, 'chroma.sqlite3') + '?mode=ro'\n"
        "        con = sqlite3.connect(db_uri, uri=True)\n"
        "        row = con.execute('SELECT dimension FROM collections WHERE name = ?', (col_name,)).fetchone()\n"
        "        con.close()\n"
        "        if row and row[0]:\n"
        "            dim = int(row[0])\n"
        "    except Exception:\n"
        "        pass\n"
        "    col.query(query_embeddings=[[0.0] * dim], n_results=1)\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", probe, palace_path, collection_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "crash"
    if _is_native_crash_returncode(proc.returncode):
        return "crash"
    return "ok"


def _chromadb_open_status(palace_path: str, collection_name: str) -> str:
    """Return ``"ok"``, ``"crash"``, or ``"timeout"`` for probing a Chroma palace.

    Cached both in-process and in a temp-dir sidecar file keyed on
    :func:`hnsw_segment_signature`, so repeated CLI runs and long-lived MCP
    servers pay the subprocess probe once per unchanged segment.
    """
    from ..backends.chroma import hnsw_segment_signature

    key = (palace_path, collection_name)
    signature = hnsw_segment_signature(palace_path, collection_name)
    if signature is not None:
        cached = _open_probe_cache.get(key)
        if cached is not None:
            cached_signature, status, probed_at = cached
            if (
                time.monotonic() - probed_at <= _OPEN_PROBE_CACHE_MAX_AGE_SECONDS
                and cached_signature == signature
            ):
                return status
        disk_status = _read_disk_probe_cache(palace_path, collection_name, signature)
        if disk_status is not None:
            if len(_open_probe_cache) >= _OPEN_PROBE_CACHE_MAX_ENTRIES:
                _open_probe_cache.clear()
            _open_probe_cache[key] = (signature, disk_status, time.monotonic())
            return disk_status

    status = _probe_chromadb_open(palace_path, collection_name)

    if signature is not None and status != "timeout":
        if hnsw_segment_signature(palace_path, collection_name) == signature:
            if len(_open_probe_cache) >= _OPEN_PROBE_CACHE_MAX_ENTRIES:
                _open_probe_cache.clear()
            _open_probe_cache[key] = (signature, status, time.monotonic())
            _write_disk_probe_cache(palace_path, collection_name, signature, status)
    return status


def _chromadb_open_crashes(palace_path: str, collection_name: str) -> bool:
    """Return True if probing the Chroma palace crashes or times out."""
    return _chromadb_open_status(palace_path, collection_name) != "ok"
