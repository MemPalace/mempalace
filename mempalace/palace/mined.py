# Loaded into mempalace.palace via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.palace":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.palace")


def _metadata_matches_extract_mode(meta: dict, extract_mode: Optional[str]) -> bool:
    """Scope a drawer to a convo-miner extraction mode.

    A missing ``extract_mode`` is treated as a legacy exchange-mode row
    ONLY when the drawer is otherwise convo_miner's own (no ``ingest_mode``
    at all -- pre-``ingest_mode``-schema convo drawers -- or the convo
    miner's own ``"convos"`` tag). A drawer from a different producer that
    never set ``extract_mode`` because it was never meant to carry one --
    e.g. the sweeper's ``ingest_mode="sweep"`` rows -- must not match: the
    legacy-compat rule otherwise scoops every sweeper drawer for a shared
    transcript into convo_miner's default "exchange" purge/idempotency
    scope and silently deletes them on the very next re-mine.
    """
    if extract_mode is None:
        return True
    stored_mode = meta.get("extract_mode")
    if stored_mode == extract_mode:
        return True
    if stored_mode is not None:
        return False
    return extract_mode == "exchange" and meta.get("ingest_mode") in (None, "convos")


def _meta_is_current(meta: dict, extract_mode: Optional[str]) -> bool:
    """True when a drawer was filed by the current pipeline for its scope.

    Pre-v2 drawers have no ``normalize_version`` and count as stale. In a
    convo scope with a ``CHUNKER_VERSIONS`` entry a missing or older stamp
    is stale too, so a chunker fix re-mines conversation files without
    touching project files.
    """
    # An explicit null (or any non-number) is stale, never a TypeError that
    # aborts the whole prefetch: file_already_mined treats it as stale too.
    version = meta.get("normalize_version", 1)
    if not _is_plain_number(version) or version < NORMALIZE_VERSION:
        return False
    if extract_mode in CHUNKER_VERSIONS:
        key, current = CHUNKER_VERSIONS[extract_mode]
        chunker = meta.get(key, 1)
        return _is_plain_number(chunker) and chunker >= current
    return True


def _is_plain_number(value) -> bool:
    # NaN compares unequal to itself and would never prove a match.
    return isinstance(value, (int, float)) and value == value


def _is_comparable(meta: dict, extract_mode: Optional[str] = None) -> bool:
    """True when every value the mined-set checks compare is a plain number.

    A source with any other value is "unprovable": every check answers "not
    mined" for it, whatever order its rows come back in.
    """
    keys = ["normalize_version", "source_mtime", "chunk_total"]
    if extract_mode in CHUNKER_VERSIONS:
        keys.append(CHUNKER_VERSIONS[extract_mode][0])
    return all(meta.get(key) is None or _is_plain_number(meta[key]) for key in keys)


# Every metadata key the mined-set checks below read.
_MINED_SCAN_KEYS = (
    "source_file",
    "source_mtime",
    "source_fingerprint",
    "chunk_total",
    "extract_mode",
    "ingest_mode",
    "normalize_version",
    "convo_chunker_version",
    "general_extractor_version",
    "wing",
    "text_sha256",
    # source_state.DIGEST_BOUND_KEYS: the drawer_digest binds each hash to them.
    "chunk_index",
    "line_start",
    "line_end",
    "content_date",
)


class MinedSetUnavailable(RuntimeError):
    """The palace could not be read to learn which sources are already filed.

    Raised instead of returning a partial registry: an incomplete one reads as
    "not mined yet" and "no duplicate", which cannot be told apart from a
    complete answer, so a mine would re-file sources or write duplicates blind.
    """


# A file that fails is recorded and the mine moves on; these mean the palace
# or the run is unusable, so every miner aborts on them instead.
MINE_ABORTS = (BackendError, CollisionError, MineAlreadyRunning, MinedSetUnavailable)


def _fast_collection_metadata(collection, keys, require_key=None, equals=None):
    """One-pass metadata stream from backends that implement ``iter_metadata``.

    Paging ``get(limit, offset)`` costs a SQL ``OFFSET`` (or repeated scroll
    from offset 0) per page, which re-walks every skipped row, and ``count()``
    on a fresh Chroma client loads the whole HNSW index first: on a 360k-drawer
    palace one such scan took 138 s, and it grows with the square of the palace.
    """
    from ..backends.base import BaseCollection

    inner = collection._inner if isinstance(collection, EmbeddingCollection) else collection
    if isinstance(inner, BaseCollection) and hasattr(inner, "iter_metadata"):
        if equals is None:
            return inner.iter_metadata(keys, require_key=require_key)
        return inner.iter_metadata(keys, require_key=require_key, equals=equals)
    return None


def _scan_collection_metadata(collection, keys, absorb, reset) -> None:
    """Feed every drawer's metadata to ``absorb``: completely, or raise.

    The fast sqlite read goes first. If it fails partway, what it gathered is
    discarded through ``reset`` and the collection is paged instead. If paging
    fails too, :class:`MinedSetUnavailable` stops the caller.
    """
    from ..backends.chroma_sqlite import MetadataRecoveryPending

    fast = _fast_collection_metadata(collection, keys)
    if fast is not None:
        try:
            for meta in fast:
                absorb(meta)
            return
        except MetadataRecoveryPending:
            logger.debug("metadata recovery pending; paging through the collection instead")
            reset()
        except Exception:
            logger.warning(
                "sqlite metadata scan failed; paging through the collection instead",
                exc_info=True,
            )
            reset()
        finally:
            close = getattr(fast, "close", None)
            if close is not None:
                close()
    try:
        for meta in _paged_metadata(collection):
            absorb(meta)
    except Exception as exc:
        raise MinedSetUnavailable(
            "could not read which sources are already mined; stopping rather than "
            f"mining against an incomplete registry ({exc!r})"
        ) from exc


def _paged_metadata(collection):
    total = collection.count()
    offset = 0
    while offset < total:
        batch = collection.get(limit=1000, offset=offset, include=["metadatas"])
        yield from batch["metadatas"]
        if not batch["ids"]:
            break
        offset += len(batch["ids"])


# Safe because the drawers keep everything the records summarize: without the
# file, the next mine re-checks each source once and writes it back.
_SOURCE_STATE_HINT = (
    "if source_state.sqlite3 in the palace directory is damaged, deleting it is "
    "safe: the next mine rebuilds it"
)


def _head_decides(head) -> bool:
    """True when ``head`` answers for its stream instead of the per-row stamps.

    A pending record always does (it reads as "not mined"). A complete one
    does only with a ``drawer_digest``: without one (a backfill, or a record
    from before the digest) nothing binds it to the drawers it describes, so
    the per-row stamps decide, as they did before records existed.
    """
    return head is not None and (not head.complete or head.drawer_digest is not None)


def _head_proves_mined(
    head,
    extract_mode: Optional[str],
    rows: int,
    *,
    registry_rows: int = 0,
    fingerprint: Optional[str] = None,
    mtime: Optional[float] = None,
    digest: Optional[str] = None,
) -> bool:
    """True when a source record proves its stream filed from this snapshot.

    The record must be complete and written by the current normalizer and
    chunker, its snapshot must match the one given (``fingerprint`` or
    ``mtime``; neither checks no snapshot), and the stream must still hold
    ``rows`` >= the record's ``chunk_total`` current drawers, so drawers
    removed behind the record's back read as "not mined". ``rows`` counts
    content drawers only: a convo registry row (``registry_rows``) holds no
    text, so it never stands in for a missing drawer. A record with no total
    (a file filed with no chunks) needs at least one row of either kind.

    ``digest`` is the :class:`~mempalace.palace.source_state.DrawerDigest`
    value of the stream's drawers as stored now; a record with a
    ``drawer_digest`` needs it to match, so drawer text rolled back or moved
    under the record (``chroma.sqlite3`` restored on its own) reads as "not
    mined".
    """
    if not head.complete:
        return False
    if head.drawer_digest is not None and head.drawer_digest != digest:
        return False
    version = head.normalize_version
    if not _is_plain_number(version) or version < NORMALIZE_VERSION:
        return False
    if extract_mode in CHUNKER_VERSIONS:
        chunker = head.chunker_version
        if not _is_plain_number(chunker) or chunker < CHUNKER_VERSIONS[extract_mode][1]:
            return False
    if fingerprint is not None and head.source_fingerprint != fingerprint:
        return False
    if mtime is not None and (
        not _is_plain_number(head.source_mtime) or abs(head.source_mtime - mtime) >= 0.001
    ):
        return False
    if head.chunk_total is None:
        return rows + registry_rows >= 1
    return rows >= head.chunk_total


def _backfill_fields(state_key, largest, untracked, *, fingerprints: bool, extract_mode) -> dict:
    """The record a complete legacy row group proves, for :meth:`SourceStateStore.backfill`."""
    fields = {
        "chunk_total": None if untracked else largest,
        "normalize_version": NORMALIZE_VERSION,
    }
    if fingerprints:
        fields["source_fingerprint"] = state_key
    else:
        fields["source_mtime"] = state_key
    if extract_mode in CHUNKER_VERSIONS:
        fields["chunker_version"] = CHUNKER_VERSIONS[extract_mode][1]
    return fields


def _collection_palace_path(collection) -> Optional[str]:
    """The palace directory ``collection`` lives in, when the backend says."""
    inner = collection._inner if isinstance(collection, EmbeddingCollection) else collection
    path = getattr(inner, "_palace_path", None)
    if path is None:
        path = getattr(getattr(inner, "_handle", None), "palace_path", None)
    return path if isinstance(path, str) and os.path.isdir(path) else None


# The producers whose filings keep a source record (the project and
# conversation miners). Another producer's stream never has one to read.
_RECORDING_OWNERS = frozenset({"project", "convo"})


def _palace_source_state(collection, source_state, owner: str):
    """``source_state``, or else the store of ``collection``'s palace.

    A caller that passes no store still reads the palace's records, since a
    re-file with a store leaves unchanged drawers with their old stamps.
    The store opened here is read-only (it never backfills). ``None`` when
    no palace path is known, or when ``owner`` (the stream's producer) never
    keeps a record: the per-row stamps then decide, and a damaged
    ``source_state.sqlite3`` cannot stop a mine that has nothing in it.
    """
    if source_state is not None or collection is None:
        return source_state
    if owner not in _RECORDING_OWNERS:
        return None
    path = _collection_palace_path(collection)
    if path is None:
        return None
    from .source_state import SourceStateStore

    return SourceStateStore(path, read_only=True)


def _stream(source_file, owner, extract_mode, wing):
    from .source_state import source_stream

    return source_stream(source_file, owner=owner, extract_mode=extract_mode, wing=wing)


def _digest_filter(owner: str):
    """``meta -> bool``: whether a stream's drawer belongs in its ``drawer_digest``.

    Writer and readers apply the same rule: content rows (never a registry
    row) that the stream's producer files. A row another producer filed under
    the same path is not the writer's to hash, so it is left out rather than
    making the digest unknown forever. Built once per scan: it runs per row.
    """
    from ..retention import OWNERS, owns

    if owner in OWNERS:
        return lambda meta: meta.get("ingest_mode") != "registry" and owns(owner, meta)
    return lambda meta: meta.get("ingest_mode") != "registry"


def _new_digest():
    from .source_state import DrawerDigest

    return DrawerDigest()


def _read_source_head(source_state, stream):
    source_file = stream.source_file
    head = None
    if source_state is not None:
        try:
            head = source_state.get(stream)
        except (OSError, sqlite3.Error) as exc:
            raise MinedSetUnavailable(
                f"could not read the mining state of {source_file}; stopping rather "
                f"than filing it again ({exc!r}); {_SOURCE_STATE_HINT}"
            ) from exc
    return head


def file_already_mined(
    collection,
    source_file: str,
    check_mtime: bool = False,
    extract_mode: Optional[str] = None,
    owner: Optional[str] = None,
    check_source_fingerprint: bool = False,
    *,
    wing: Optional[str] = None,
    source_state=None,
    prefix_digest=None,
) -> bool:
    """Check if a file has already been filed in the palace.

    ``source_state`` is the palace's
    :class:`~mempalace.palace.source_state.SourceStateStore`. When it holds a
    pending record for this source stream, or a complete one with a drawer
    digest, the record decides (see :func:`_head_proves_mined`): its
    completion state, snapshot and versions, plus a count of the stream's
    current drawers and the digest of their text hashes bound to their
    places, so drawers rolled back underneath the record read as "not
    mined". Per-row ``chunk_total``
    and snapshot stamps are then ignored, since a re-file that wrote only
    what changed leaves unchanged drawers with their old stamps. Without
    such a record the per-row rules below apply, and a source they prove
    filed that has no record at all gets one backfilled. ``None`` reads the
    store of the collection's palace (read-only, no backfill) for the
    producers that keep records (project, convo); for any other producer, or
    when no palace path is known, the per-row rules alone decide.

    ``owner`` (see :mod:`mempalace.retention`) counts only the drawers that
    miner filed: a conversation or format drawer stored under the same path
    is not proof the project miner indexed the file.

    Returns False (so the file gets re-mined) when:
      - no drawers exist for this source_file
      - the stored `normalize_version` is missing or older than the current
        schema (triggers silent rebuild after a normalization upgrade), or,
        for a convo extract_mode in CHUNKER_VERSIONS, its chunker stamp is
        missing or older than the current revision
      - `check_mtime=True` and the file's mtime differs from the stored one

    With check_source_fingerprint=True, the currentness check requires an
    exact source fingerprint instead of the legacy mtime tolerance. Rows
    without it are re-mined once to record a verified source snapshot.

    The project miner uses check_mtime=True, skipping this call only when
    prefetch_complete_mtimes() proves it would return True for the file.
    The conversation miner uses check_source_fingerprint=True for this
    lock-held recheck and requests the same fingerprints from
    prefetch_mined_set() for its bulk skip-check.

    When extract_mode is set (used by convo miner), idempotency is scoped to
    that extraction mode so exchange-mode and general-mode drawers can coexist
    for the same source transcript. Legacy drawers without extract_mode are
    treated as exchange-mode drawers.

    When ``wing`` is supplied, only that wing's drawers establish freshness
    and completion. Copies retained in other wings cannot complete a partial
    destination generation or prevent its legacy upgrade.

    A drawer whose metadata carries ``chunk_total`` is only
    counted toward a match once its stored_mtime group has accumulated at
    least that many drawers -- guarding against a mid-file crash between
    upsert batches, where the surviving drawers share the current mtime
    (the file itself was never touched) but are short of the full set. A
    drawer with no ``chunk_total`` (legacy rows, or a single-shot
    ``add_drawer()`` call with no partial-batch risk) is trusted on its own,
    exactly as before. A group is complete once it holds the largest
    ``chunk_total`` any of its drawers names, the rule
    :func:`prefetch_mined_set` and :func:`prefetch_complete_mtimes` use too.

    Raises :class:`MinedSetUnavailable` when the palace cannot be read: a
    read error that answered False would re-file the source as unmined.
    """
    current_mtime = None
    current_fingerprint = None
    check_mtime = check_mtime or check_source_fingerprint
    if check_mtime:
        try:
            if check_source_fingerprint:
                current_fingerprint = source_fingerprint(os.stat(source_file))
            else:
                current_mtime = os.path.getmtime(source_file)
        except OSError:
            return False
    # A source can hold several stored groups, one per mining pass, so every
    # matching drawer is walked and the answer is decided after the walk:
    # get() ordering is undefined. Per source-state group: [drawers seen,
    # largest chunk_total, whether some drawer has no chunk_total].
    groups: dict = {}
    unprovable = False
    in_scope = 0
    registry_rows = 0
    offset = 0
    stream = _stream(source_file, owner, extract_mode, wing)
    digest = _new_digest()
    in_digest = _digest_filter(stream.owner)
    source_state = _palace_source_state(collection, source_state, stream.owner)
    head = _read_source_head(source_state, stream)
    if owner is not None:
        from ..retention import owns
    while True:
        try:
            results = collection.get(
                where={"source_file": source_file},
                limit=1000,
                offset=offset,
                include=["metadatas"],
            )
        except Exception as exc:
            raise MinedSetUnavailable(
                f"could not read whether {source_file} is already mined; stopping "
                f"rather than filing it again ({exc!r})"
            ) from exc
        ids = results.get("ids") or []
        for meta in results.get("metadatas") or []:
            meta = coerce_metadata_types(meta or {})
            if wing is not None and meta.get("wing") != wing:
                continue
            if extract_mode is not None and not _metadata_matches_extract_mode(meta, extract_mode):
                continue
            if owner is not None and not owns(owner, meta):
                continue
            if not _is_comparable(meta, extract_mode):
                unprovable = True
                continue
            if not _meta_is_current(meta, extract_mode):
                continue
            if meta.get("ingest_mode") == "registry":
                registry_rows += 1
            else:
                in_scope += 1
            if in_digest(meta):
                digest.add(meta)
                if prefix_digest is not None:
                    prefix_digest.add(meta)
            stored_mtime = meta.get("source_mtime")
            if check_source_fingerprint:
                if meta.get("source_fingerprint") != current_fingerprint:
                    continue
            elif check_mtime and (
                stored_mtime is None or abs(stored_mtime - current_mtime) >= 0.001
            ):
                continue
            chunk_total = meta.get("chunk_total")
            state_key = meta.get("source_fingerprint") if check_source_fingerprint else stored_mtime
            entry = groups.setdefault(state_key, [0, 0, False])
            entry[0] += 1
            if chunk_total is None:
                # No completion marker (legacy rows, sentinels): trusted.
                entry[2] = True
            else:
                entry[1] = max(entry[1], chunk_total)
        if not ids:
            break
        offset += len(ids)
    if unprovable:
        return False
    if prefix_digest is not None:
        prefix_digest.verify(head, digest.value)
    if _head_decides(head):
        return _head_proves_mined(
            head,
            extract_mode,
            in_scope,
            registry_rows=registry_rows,
            fingerprint=current_fingerprint,
            mtime=current_mtime,
            digest=digest.value,
        )
    complete = [
        (state_key, largest, untracked)
        for state_key, (seen, largest, untracked) in groups.items()
        if untracked or seen >= largest
    ]
    # A record without a digest stays as it is: a backfill never replaces one.
    if complete and source_state is not None and check_mtime and head is None:
        state_key, largest, untracked = complete[0]
        source_state.backfill(
            [
                (
                    stream,
                    _backfill_fields(
                        state_key,
                        largest,
                        untracked,
                        fingerprints=check_source_fingerprint,
                        extract_mode=extract_mode,
                    ),
                )
            ]
        )
    return bool(complete)


# Above this many candidate files, one filtered get costs more round trips
# than a full paginated scan, so the scoped path below stops paying off.
_PREFETCH_SCOPE_THRESHOLD = 50


def _prefetched_mined(
    groups: dict,
    unprovable: set,
    in_scope: dict,
    source_state,
    *,
    extract_mode,
    wing,
    source_files,
    source_fingerprints: bool,
    marked: Optional[dict] = None,
    digests: Optional[dict] = None,
) -> dict:
    """Decide :func:`prefetch_mined_set`'s answer from its scanned rows.

    ``marked`` maps a source to the state its convo registry row names; see
    :func:`prefetch_mined_set`. ``digests`` maps a source to the
    :class:`~mempalace.palace.source_state.DrawerDigest` of its drawers.
    """
    marked = marked or {}
    digests = digests or {}
    heads: dict = {}
    if source_state is not None:
        try:
            heads = source_state.get_many(
                extract_mode=extract_mode, wing=wing, source_files=source_files
            )
        except (OSError, sqlite3.Error) as exc:
            raise MinedSetUnavailable(
                f"could not read the palace's source records; stopping rather than "
                f"mining against an incomplete registry ({exc!r}); {_SOURCE_STATE_HINT}"
            ) from exc
    mined: dict[str, Optional[Union[float, str]]] = {}
    for src, head in heads.items():
        if not _head_decides(head):
            continue
        digest = digests[src].value if src in digests else _new_digest().value
        if src not in unprovable and _head_proves_mined(
            head,
            extract_mode,
            in_scope.get(src, 0),
            registry_rows=int(src in marked),
            digest=digest,
        ):
            mined[src] = head.source_fingerprint if source_fingerprints else head.source_mtime
    backfill = []
    for src, by_state in groups.items():
        if src in unprovable or _head_decides(heads.get(src)):
            continue
        if src in marked:
            # A registry row makes its own state complete: it carries no
            # chunk_total. Its group cannot say how many drawers the file
            # has, so no record is backfilled from it; the next re-file
            # writes one.
            mined[src] = marked[src]
            continue
        for state_key, (count, largest, untracked) in by_state.items():
            # Legacy / registry rows carry no completion marker: trusted.
            if untracked or count >= largest:
                mined[src] = state_key
                if state_key is not None and src not in heads:
                    fields = _backfill_fields(
                        state_key,
                        largest,
                        untracked,
                        fingerprints=source_fingerprints,
                        extract_mode=extract_mode,
                    )
                    backfill.append((_stream(src, None, extract_mode, wing), fields))
                break
    if backfill and source_state is not None:
        source_state.backfill(backfill)
    return mined


def prefetch_mined_set(
    collection,
    extract_mode: Optional[str] = None,
    source_files: Optional[list] = None,
    *,
    source_fingerprints: bool = False,
    wing: Optional[str] = None,
    source_state=None,
) -> dict[str, Optional[Union[float, str]]]:
    """Pre-fetch source_file -> stored source state for files already mined
    at the current NORMALIZE_VERSION, in one bulk pass instead of one
    ChromaDB query per file.

    The default values are stored mtimes. Callers compare each value with
    os.path.getmtime(src); membership alone does not establish freshness.
    None means no verified state was stored and must be treated as stale.

    With source_fingerprints=True, values and completion groups use exact
    source fingerprints instead. Missing fingerprints return None so callers
    re-mine legacy files rather than trusting a possibly stale mtime.

    When extract_mode is set, mirrors file_already_mined(..., extract_mode=...)
    so conversation mines skip per extraction mode rather than per source file.
    ``wing`` additionally limits freshness and completion to that wing, like
    the lock-held check, so preserved copies in other wings stay independent.

    Completeness mirrors :func:`file_already_mined`'s ``chunk_total`` rule:
    a source that only has a mid-file partial (surviving drawers
    share the current mtime but are short of ``chunk_total``) is **omitted**
    from the result so the bulk skip path re-mines instead of permanently
    stranding the missing exchanges. Drawers with no ``chunk_total``
    (legacy rows, registry sentinels) are trusted on their own, as before.

    The convo miner walks thousands of transcript files; per-file
    `collection.get(where={"source_file": X})` costs ~2s on a 150k-drawer
    palace, making a 2000-file sweep take >1h of pure skip-checking. This
    helper drops that to a single paginated scan plus O(1) lookups.

    When `source_files` is given and holds at most `_PREFETCH_SCOPE_THRESHOLD`
    paths, the caller already knows the only source_file values that could
    possibly match, so a paged `where={"source_file": {"$in": ...}}` get()
    replaces the full-collection scan. On a one-file mine of a 660k-drawer
    palace that mtime scan was about 42% of the mine; the content-hash scan
    was the rest, and it stays unscoped because a stored hash can be several
    comma-joined values. Above the threshold, or when source_files is
    omitted, the behaviour is unchanged: a bulk sweep still benefits more
    from one full scan than from many filtered queries.

    ``source_state`` is read the way :func:`file_already_mined` reads it: a
    source whose record decides is listed with the record's snapshot when the
    record proves it filed and omitted otherwise; other sources follow the
    per-row rules, and one with no record gets one backfilled when those
    prove it filed.
    ``None`` reads the palace's store, as in :func:`file_already_mined`.
    """
    owner = _stream("", None, extract_mode, wing).owner
    source_state = _palace_source_state(collection, source_state, owner)
    in_digest = _digest_filter(owner)
    # Per source_file: per source-state group -> [count, largest chunk_total,
    # whether some drawer has no chunk_total]. A source is only "mined" once
    # some group is complete, and never while any of its rows is unprovable.
    groups: dict[str, dict] = {}
    unprovable: set = set()
    in_scope: dict[str, int] = {}
    # Per source_file: the state its registry row names. A re-file that left
    # an appended transcript's settled drawers alone (see write_file_drawers)
    # can leave an older state complete too; the registry row, written last,
    # names the one the file was last filed at.
    marked: dict = {}
    # Per source_file: the DrawerDigest of its content drawers.
    digests: dict = {}

    def _reset():
        groups.clear()
        unprovable.clear()
        in_scope.clear()
        marked.clear()
        digests.clear()

    def _absorb(meta):
        meta = coerce_metadata_types(meta or {})
        if wing is not None and meta.get("wing") != wing:
            return
        src = meta.get("source_file")
        if not src:
            return
        if not _metadata_matches_extract_mode(meta, extract_mode):
            return
        if not _is_comparable(meta, extract_mode):
            unprovable.add(src)
            return
        if not _meta_is_current(meta, extract_mode):
            return
        if meta.get("ingest_mode") != "registry":
            in_scope[src] = in_scope.get(src, 0) + 1
        if in_digest(meta):
            digest = digests.get(src)
            if digest is None:
                digest = digests[src] = _new_digest()
            digest.add(meta)
        if source_fingerprints:
            state_key = meta.get("source_fingerprint")
        else:
            stored_mtime = meta.get("source_mtime")
            state_key = float(stored_mtime) if stored_mtime is not None else None
        entry = groups.setdefault(src, {}).setdefault(state_key, [0, 0, False])
        entry[0] += 1
        chunk_total = meta.get("chunk_total")
        if chunk_total is None:
            entry[2] = True
        else:
            entry[1] = max(entry[1], chunk_total)
        if meta.get("ingest_mode") == "registry":
            marked[src] = state_key

    def _scan_all():
        _scan_collection_metadata(collection, _MINED_SCAN_KEYS, _absorb, _reset)

    if source_files is not None and len(source_files) <= _PREFETCH_SCOPE_THRESHOLD:
        if source_files:
            try:
                offset = 0
                while True:
                    scoped = collection.get(
                        where={"source_file": {"$in": list(source_files)}},
                        include=["metadatas"],
                        limit=1000,
                        offset=offset,
                    )
                    ids = scoped.get("ids") or []
                    for meta in scoped.get("metadatas") or []:
                        _absorb(meta)
                    if len(ids) < 1000:
                        break
                    offset += len(ids)
            except Exception:
                logger.warning("prefetch_mined_set: scoped fetch failed; scanning")
                _reset()
                _scan_all()
    else:
        _scan_all()

    return _prefetched_mined(
        groups,
        unprovable,
        in_scope,
        source_state,
        extract_mode=extract_mode,
        wing=wing,
        source_files=source_files,
        source_fingerprints=source_fingerprints,
        marked=marked,
        digests=digests,
    )


# The keys file_already_mined() reads for the project miner, including the
# ones mempalace.retention needs to tell its drawers from another producer's.
_PROJECT_MINED_KEYS = (
    "source_file",
    "source_mtime",
    "chunk_total",
    "normalize_version",
    "ingest_mode",
    "source_session",
    "type",
    "adapter_name",
    "id_recipe",
    "text_sha256",
    # source_state.DIGEST_BOUND_KEYS: the drawer_digest binds each hash to them.
    "chunk_index",
    "line_start",
    "line_end",
    "content_date",
)


# Most files the project-miner prefetch scopes a Qdrant scan to. The scan
# runs one scroll per _MATCH_ANY_BATCH files (see backends/qdrant.py).
_QDRANT_SCOPE_MAX_FILES = 50000


def _is_qdrant_collection(inner) -> bool:
    """True for a Qdrant collection, without importing the Qdrant backend.

    A QdrantCollection can only exist once its module is loaded, so a
    palace on another backend never pays for loading it here.
    """
    module = sys.modules.get("mempalace.backends.qdrant")
    cls = getattr(module, "QdrantCollection", None) if module is not None else None
    return cls is not None and isinstance(inner, cls)


def prefetch_complete_mtimes(
    collection, source_files, *, source_state=None
) -> Optional[dict[str, tuple]]:
    """``source_file -> stored mtimes of its complete drawer groups``, in one
    sqlite pass, for the project miner's skip check.

    ``file_already_mined(collection, src, check_mtime=True)`` costs one
    ``get(where={"source_file": src})`` per file, ~0.1 s on a 1M-drawer
    palace, which made a no-op mine of a 1.4k-file project take minutes.
    A source is listed here only when its stored drawers prove that call
    would return True for a matching on-disk mtime: some ``source_mtime``
    group at the current ``normalize_version`` either has a drawer with no
    ``chunk_total`` or holds at least the largest ``chunk_total`` any of
    its drawers names. A source with a value that check could not compare
    (a non-numeric ``normalize_version``, ``source_mtime`` or
    ``chunk_total``) is left out, since there it returns False. A source
    missing from the result is not "not mined": the caller asks
    ``file_already_mined()`` as before.

    Only ``source_files`` are tracked. Returns ``None`` on backends without
    Chroma's sqlite stream, or when the stream fails, so the caller keeps
    the per-file check for every file.

    With ``source_state``, a source whose project record decides (see
    :func:`_head_decides`) is listed with the record's mtime only when the
    record proves it filed (see :func:`_head_proves_mined`); its per-row
    stamps are not read. ``None`` reads the palace's store, as in
    :func:`file_already_mined`.
    """
    source_state = _palace_source_state(collection, source_state, "project")
    wanted = set(source_files)
    from ..backends.sqlite_exact import SQLiteExactCollection

    inner = collection._inner if isinstance(collection, EmbeddingCollection) else collection
    if not wanted or not all(isinstance(x, str) for x in wanted):
        scope = None
    elif isinstance(inner, SQLiteExactCollection):
        scope = {"source_file": wanted} if len(wanted) <= 5000 else None
    elif _is_qdrant_collection(inner):
        # Pushed down as match.any on the indexed metadata.source_file field,
        # in bounded batches; without this every mine streams every drawer of
        # the palace. Past the cap the mine covers so much of the palace that
        # one full scan is cheaper than a scroll per batch.
        scope = {"source_file": wanted} if len(wanted) <= _QDRANT_SCOPE_MAX_FILES else None
    else:
        scope = None
    rows = _fast_collection_metadata(
        collection, _PROJECT_MINED_KEYS, require_key="source_file", equals=scope
    )
    if rows is None:
        return None
    # Per source_file: stored mtime -> [drawer count, largest chunk_total,
    # whether some drawer has no chunk_total].
    groups: dict[str, dict] = {}
    unprovable: set = set()
    in_scope: dict[str, int] = {}
    digests: dict = {}
    from ..backends.chroma_sqlite import MetadataRecoveryPending
    from ..retention import owns

    try:
        for meta in rows:
            meta = coerce_metadata_types(meta or {})
            src = meta.get("source_file")
            if src not in wanted or src in unprovable:
                continue
            if not owns("project", meta):
                # file_already_mined(owner="project") does not count it either.
                continue
            if not _is_comparable(meta) or not _is_plain_number(meta.get("normalize_version", 1)):
                unprovable.add(src)
                groups.pop(src, None)
                continue
            version = meta.get("normalize_version", 1)
            stored_mtime = meta.get("source_mtime")
            chunk_total = meta.get("chunk_total")
            if version < NORMALIZE_VERSION:
                # file_already_mined() skips this drawer without counting it.
                continue
            in_scope[src] = in_scope.get(src, 0) + 1
            # Owned by the project miner (checked above), which files no
            # registry rows: every such drawer is in the digest.
            digest = digests.get(src)
            if digest is None:
                digest = digests[src] = _new_digest()
            digest.add(meta)
            if stored_mtime is None:
                continue
            entry = groups.setdefault(src, {}).setdefault(stored_mtime, [0, 0, False])
            entry[0] += 1
            if chunk_total is None:
                entry[2] = True
            else:
                entry[1] = max(entry[1], chunk_total)
    except MetadataRecoveryPending:
        logger.debug("metadata recovery pending; checking each file on its own")
        return None
    except Exception:
        logger.warning("sqlite metadata scan failed; checking each file on its own", exc_info=True)
        return None
    finally:
        close = getattr(rows, "close", None)
        if close is not None:
            close()
    heads: dict = {}
    if source_state is not None:
        try:
            heads = source_state.get_many(owner="project", source_files=wanted)
        except (OSError, sqlite3.Error) as exc:
            # The per-file check reads the same store and stops the mine.
            logger.warning(
                "could not read the palace's source records (%r); %s", exc, _SOURCE_STATE_HINT
            )
            return None
    complete: dict[str, tuple] = {}
    for src, head in heads.items():
        if not _head_decides(head):
            continue
        digest = digests[src].value if src in digests else _new_digest().value
        if (
            src not in unprovable
            and _is_plain_number(head.source_mtime)
            and _head_proves_mined(head, None, in_scope.get(src, 0), digest=digest)
        ):
            complete[src] = (float(head.source_mtime),)
    for src, by_mtime in groups.items():
        if _head_decides(heads.get(src)):
            continue
        mtimes = tuple(
            float(mtime)
            for mtime, (count, largest, untracked) in by_mtime.items()
            if untracked or count >= largest
        )
        if mtimes:
            complete[src] = mtimes
    return complete
