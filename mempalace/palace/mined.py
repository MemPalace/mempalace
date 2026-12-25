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
)


class MinedSetUnavailable(RuntimeError):
    """The palace could not be read to learn which sources are already filed.

    Raised instead of returning a partial registry: an incomplete one reads as
    "not mined yet" and "no duplicate", which cannot be told apart from a
    complete answer, so a mine would re-file sources or write duplicates blind.
    """


# A file that fails is recorded and the mine moves on; these mean the palace
# or the run is unusable, so every miner aborts on them instead. A
# CollisionError is not one: it refuses one file's drawers before they
# overwrite another source's, and says nothing about the next file.
MINE_ABORTS = (BackendError, MineAlreadyRunning, MinedSetUnavailable)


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


def _source_rows(collection, source_file: str) -> list:
    """``(id, metadata)`` of every drawer stored for ``source_file``."""
    rows: list = []
    offset = 0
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
        if not ids:
            return rows
        for row_id, meta in zip(ids, results.get("metadatas") or []):
            rows.append((row_id, coerce_metadata_types(meta or {})))
        offset += len(ids)


def _same_wing(name, wing) -> bool:
    """True for two spellings of one wing, such as ``acme-app`` and ``acme_app``."""
    from ..config import normalize_wing_name

    if name == wing:
        return True
    slug = normalize_wing_name(str(name or ""))
    return bool(slug) and slug == normalize_wing_name(str(wing or ""))


def _project_copies(rows: list, wing: str, owner: str = "project") -> dict:
    """Split a source's project drawers by the wing each was mined into.

    ``owner="format"`` does the same for the drawers of an extract mine.

    Every wing a file is mined into holds its own copy of it. A drawer someone
    moved to another wing still belongs to the copy of the wing its id names,
    when that is ``wing`` or a wing that holds drawers of the source. An id
    that names any other wing is left from a rename, and says nothing.
    """
    from ..retention import owns

    rows = [(row_id, meta) for row_id, meta in rows if owns(owner, meta)]
    wings = {wing, *(meta.get("wing") for _, meta in rows)}
    copies: dict = {}
    for row_id, meta in rows:
        home = _home_wing(meta.get("parent_drawer_id") or row_id, meta, wings)
        name = home if home in wings else meta.get("wing") or wing
        copies.setdefault(name, []).append((row_id, meta))
    return copies


class ProjectCopy(NamedTuple):
    """Where a project or extract mine files one source; see :func:`project_copy`."""

    wing: str
    room: Optional[str]  # None: the room the miner detects
    replaces: frozenset  # the names under which that wing holds the source
    others: tuple  # wings that hold a copy of their own, which stays


def project_copy(
    collection, source_file: str, wing: str, keep_filed: bool, owner: str = "project"
) -> ProjectCopy:
    """The copy of ``source_file`` that a mine by ``owner`` into ``wing`` writes.

    With ``keep_filed`` nobody named ``wing``: it is the default of the folder.
    A source that only other wings hold then stays where it is, in the copy
    filed last and the room of most of its drawers, instead of getting another.
    """
    from ..metadata_types import is_bookkeeping

    def filed_last(name):
        stamps = [meta.get("source_mtime") for _, meta in copies[name]]
        return max(filter(_is_plain_number, stamps), default=0), len(stamps)

    copies = _project_copies(_source_rows(collection, source_file), wing, owner)
    names = {name for name in copies if _same_wing(name, wing)}
    room = None
    if keep_filed and copies and not names:
        wing = max(sorted(copies), key=filed_last)
        names = {wing}
        rooms = [
            str(meta.get("room") or "general")
            for row_id, meta in copies[wing]
            if not is_bookkeeping(meta, row_id)
        ]
        room = max(sorted(set(rooms)), key=rooms.count, default=None)
    others = tuple(sorted(name for name in copies if name not in names))
    # None: a drawer without a wing counts to the copy being written.
    return ProjectCopy(wing, room, frozenset({wing, *names, None}), others)


def file_already_mined(
    collection,
    source_file: str,
    check_mtime: bool = False,
    extract_mode: Optional[str] = None,
    owner: Optional[str] = None,
    check_source_fingerprint: bool = False,
    *,
    wing: Optional[str] = None,
) -> bool:
    """Check if a file has already been filed in the palace.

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
    destination generation or prevent its legacy upgrade. With
    ``owner="project"`` or ``"format"`` that wing's drawers are its copy of the
    file, wherever someone moved them since (see :func:`_project_copies`).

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
    rows = _source_rows(collection, source_file)
    if wing is not None:
        if owner in ("project", "format"):
            copies = _project_copies(rows, wing, owner)
            rows = [row for name in copies if _same_wing(name, wing) for row in copies[name]]
        else:
            rows = [row for row in rows if row[1].get("wing") == wing]
    if owner is not None:
        from ..retention import owns
    for _, meta in rows:
        if extract_mode is not None and not _metadata_matches_extract_mode(meta, extract_mode):
            continue
        if owner is not None and not owns(owner, meta):
            continue
        if not _is_comparable(meta, extract_mode):
            unprovable = True
            continue
        if not _meta_is_current(meta, extract_mode):
            continue
        stored_mtime = meta.get("source_mtime")
        if check_source_fingerprint:
            if meta.get("source_fingerprint") != current_fingerprint:
                continue
        elif check_mtime and (stored_mtime is None or abs(stored_mtime - current_mtime) >= 0.001):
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
    if unprovable:
        return False
    return any(untracked or seen >= largest for seen, largest, untracked in groups.values())


class _FiledWings:
    """Works out which wing each conversation source is filed in, from its rows.

    A copy mined on purpose into a second wing never takes the registry row, so
    that row names the wing the source was first filed in. It decides while its
    wing still holds drawers; otherwise the wing holding most of them does.
    Sources filed before conversation files had a registry row have no such row.
    """

    def __init__(self):
        from ..retention import owns

        self._owns = owns
        self._drawers: dict[str, dict] = {}
        self._registered: dict[str, set] = {}

    def clear(self) -> None:
        self._drawers.clear()
        self._registered.clear()

    def absorb(self, src: str, meta: dict) -> None:
        wing = meta.get("wing")
        if not wing or not self._owns("convo", meta):
            return
        drawers = self._drawers.setdefault(src, {})
        drawers.setdefault(wing, 0)
        if meta.get("ingest_mode") == "registry":
            self._registered.setdefault(src, set()).add(wing)
        else:
            drawers[wing] += 1

    def wings(self) -> dict[str, str]:
        found = {}
        for src, drawers in self._drawers.items():
            holding = {wing for wing in drawers if drawers[wing]} or set(drawers)
            choices = holding & self._registered.get(src, set()) or holding
            found[src] = min(choices, key=lambda wing: (-drawers[wing], wing))
        return found


# Above this many candidate files, one filtered get costs more round trips
# than a full paginated scan, so the scoped path below stops paying off.
_PREFETCH_SCOPE_THRESHOLD = 50


def prefetch_mined_set(
    collection,
    extract_mode: Optional[str] = None,
    source_files: Optional[list] = None,
    *,
    source_fingerprints: bool = False,
    wing: Optional[str] = None,
    filed_wings: Optional[dict] = None,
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

    ``filed_wings``, given instead of ``wing``, is a dict this fills with the
    wing each conversation source is already filed in (see :class:`_FiledWings`).
    Freshness and completion of a source are then judged in that wing alone, so
    a bulk mine that names no wing finds what the hooks filed per project.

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
    """
    # Per source_file: per source-state group -> [count, largest chunk_total,
    # whether some drawer has no chunk_total]. A source is only "mined" once
    # some group is complete, and never while any of its rows is unprovable.
    # Keyed by (source_file, wing) with ``filed_wings``, where a source can have
    # copies in several wings, and by (source_file, None) otherwise.
    groups: dict[tuple, dict] = {}
    unprovable: set = set()
    tally = _FiledWings()
    # Per source: the state its registry row names. A re-file that left
    # an appended transcript's settled drawers alone (see write_file_drawers)
    # can leave an older state complete too; the registry row, written last,
    # names the one the file was last filed at.
    marked: dict = {}

    def _reset():
        groups.clear()
        unprovable.clear()
        marked.clear()
        tally.clear()

    def _absorb(meta):
        meta = coerce_metadata_types(meta or {})
        if wing is not None and meta.get("wing") != wing:
            return
        src = meta.get("source_file")
        if not src:
            return
        if not _metadata_matches_extract_mode(meta, extract_mode):
            return
        key = (src, None)
        if filed_wings is not None:
            key = (src, meta.get("wing"))
            tally.absorb(src, meta)
        if not _is_comparable(meta, extract_mode):
            unprovable.add(key)
            return
        if not _meta_is_current(meta, extract_mode):
            return
        if source_fingerprints:
            state_key = meta.get("source_fingerprint")
        else:
            stored_mtime = meta.get("source_mtime")
            state_key = float(stored_mtime) if stored_mtime is not None else None
        entry = groups.setdefault(key, {}).setdefault(state_key, [0, 0, False])
        entry[0] += 1
        chunk_total = meta.get("chunk_total")
        if chunk_total is None:
            entry[2] = True
        else:
            entry[1] = max(entry[1], chunk_total)
        if meta.get("ingest_mode") == "registry":
            marked[key] = state_key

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

    if filed_wings is not None:
        filed_wings.update(tally.wings())

    mined: dict[str, Optional[Union[float, str]]] = {}
    for key, by_state in groups.items():
        src, row_wing = key
        elsewhere = filed_wings is not None and filed_wings.get(src) != row_wing
        if elsewhere or key in unprovable:
            continue
        if key in marked:
            # A registry row makes its own state complete: it carries no chunk_total.
            mined[src] = marked[key]
            continue
        for state_key, (count, largest, untracked) in by_state.items():
            # Legacy / registry rows carry no completion marker: trusted.
            if untracked or count >= largest:
                mined[src] = state_key
                break
    return mined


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
    "wing",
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
    collection,
    source_files,
    *,
    wing: Optional[str] = None,
    kept_in: Optional[dict] = None,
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

    With ``wing`` only the drawers stored in that wing count. The rows carry
    no drawer id, so a copy that had a drawer moved out of the wing is not
    proven here. With ``kept_in`` as well, a source stored only in one other
    wing stays there (see :func:`project_copy`): that wing's drawers count, and
    ``kept_in`` maps the source to a tuple of its name.

    Only ``source_files`` are tracked. Returns ``None`` on backends without
    Chroma's sqlite stream, or when the stream fails, so the caller keeps
    the per-file check for every file.
    """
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
    # Per source_file and wing: stored mtime -> [drawer count, largest
    # chunk_total, whether some drawer has no chunk_total].
    groups: dict[str, dict] = {}
    unprovable: set = set()
    names: dict = {}  # wing name as stored -> the name that stands for its spellings

    def _wing_name(stored):
        if wing is None:
            return None
        if stored not in names:
            names[stored] = wing if _same_wing(stored, wing) else stored
        return names[stored]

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
            copy = groups.setdefault(src, {}).setdefault(_wing_name(meta.get("wing")), {})
            if version < NORMALIZE_VERSION or stored_mtime is None:
                # file_already_mined() skips this drawer without counting it.
                continue
            entry = copy.setdefault(stored_mtime, [0, 0, False])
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
    complete: dict[str, tuple] = {}
    for src, by_wing in groups.items():
        name = wing
        if wing is not None and wing not in by_wing:
            if kept_in is None or len(by_wing) != 1:
                continue
            (name,) = by_wing
        by_mtime = by_wing[name]
        mtimes = tuple(
            float(mtime)
            for mtime, (count, largest, untracked) in by_mtime.items()
            if untracked or count >= largest
        )
        if mtimes:
            complete[src] = mtimes
            if name != wing:
                kept_in[src] = (name,)
    return complete
