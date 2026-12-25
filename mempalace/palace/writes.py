# Loaded into mempalace.palace via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.palace":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.palace")


# Drawers per upsert: most of the embedding batch speedup without one huge
# Chroma/SQLite request for a large file.
DRAWER_UPSERT_BATCH_SIZE = 1000


class StaleDrawerPurgeFailed(RuntimeError):
    """A file's new drawers are written but its stale ones could not be removed.

    The new drawers still carry their unfinished marker, so the file reads as
    not mined and the next mine finishes the job.
    """


class PriorTextArchiveFailed(StaleDrawerPurgeFailed):
    """Conversation or diary text could not be journaled, so it was not replaced.

    ``write_file_drawers`` records the text a preserving re-file is about to
    overwrite or remove before it writes; when that append fails, nothing it
    would have destroyed is touched. Callers count it like a failed purge: the
    file stays unfinished and the next mine retries.
    """


def _source_file_delete_ids(
    collection, source_file: str, extract_mode: Optional[str], *, wing: Optional[str] = None
) -> list:
    """Collect drawer IDs for one source file in one extraction mode's scope.

    ``extract_mode=None`` is every drawer for the path. Legacy conversation
    drawers did not carry extract_mode; treat those as exchange-mode rows so
    schema rebuilds can still clean them up without deleting newer
    general-mode drawers for the same transcript. When ``wing`` is supplied,
    keep every row outside that destination wing active.
    """
    ids: list = []
    offset = 0
    while True:
        batch = collection.get(
            where={"source_file": source_file},
            limit=1000,
            offset=offset,
            include=["metadatas"],
        )
        batch_ids = batch.get("ids") or []
        metadatas = batch.get("metadatas") or []
        for drawer_id, meta in zip(batch_ids, metadatas):
            if wing is not None and (meta or {}).get("wing") != wing:
                continue
            if _metadata_matches_extract_mode(meta or {}, extract_mode):
                ids.append(drawer_id)
        if not batch_ids:
            break
        offset += len(batch_ids)
    return ids


class SourceStateUnavailable(StaleDrawerPurgeFailed):
    """The source's record in ``source_state.sqlite3`` could not be written.

    Raised before any drawer write when the pending mark fails, so nothing
    changed; raised after the drawers when the complete mark fails, which
    leaves the record pending and the next mine redoes the file (writing
    nothing that is already there).
    """


class FiledDrawers(int):
    """How many drawers :func:`write_file_drawers` actually wrote.

    With a source record (``source_state``) that counts only the drawers
    added, rewritten or given changed metadata, so a re-file that changed
    nothing is 0 and the skips gated on "nothing written" (hallways,
    the post-mine quick_check) fire. Without one it is every drawer filed.

    ``unchanged`` is true for a pruning re-file that stored every drawer
    under its old id with its old text and removed nothing, so the file's
    closets and AAAK summaries still describe it. ``pruned`` is how many
    stale drawers it removed (record mode only; 0 otherwise). ``recovered``
    is true when it finished a filing a crash left pending (record mode only).
    """

    unchanged = False
    pruned = 0
    recovered = False


# Per-source stamps every drawer of a filing carries. They change on every
# re-mine of a grown file (a convo's ``authored_at`` is the file's newest
# timestamp) but describe the source, not the drawer, so a difference in them
# alone never makes a drawer worth rewriting: the source record holds them.
# A drawer written for another reason gets their new values too, which is
# what older binaries read. ``added_by``, ``transforms`` and
# ``source_encoding`` are file-wide too, and the one-pass re-file without a
# record (``_REFILE_STATE_KEYS``) ignores them for the same reason: a
# transformation a later turn first needs did not touch text that came out
# unchanged, so the drawers holding it keep the stamps they were filed with.
_SOURCE_STAMP_KEYS = frozenset(
    {
        "filed_at",
        "authored_at",
        "added_by",
        "source_mtime",
        "source_fingerprint",
        "chunk_total",
        "transforms",
        "source_encoding",
    }
)

# Drawer metadata that what ``before_complete`` derives quotes: a project
# closet pointer carries the first drawer's ``content_date`` and line range
# (``topic|entities|YYYY-MM-DD:Lstart-Lend|→ids``; see
# ``closets._build_date_line_segment``). When the first drawer's text is
# unchanged but one of these changed, that must be rebuilt; the same change
# on a later drawer, or a change in any other key (a ``normalize_version``
# bump, say), leaves it as it is, since the rebuild also drops the file's
# LLM-generated closets.
_CLOSET_QUOTED_KEYS = frozenset({"content_date", "line_start", "line_end"})


def _changes_derived(old_meta: dict, meta: dict) -> bool:
    """True when re-filing ``old_meta`` as ``meta`` changes a :data:`_CLOSET_QUOTED_KEYS` value."""
    changed, removed = _metadata_changes(old_meta, meta)
    return bool((set(changed) | removed) & _CLOSET_QUOTED_KEYS)


# Keys a backend writes on its own; a re-filed drawer never names them.
_BACKEND_DERIVED_KEYS = frozenset({"last_modified", "_repaired_empty_meta"})


def _metadata_changes(old_meta: dict, meta: dict) -> tuple:
    """``(changed, removed)``: what a re-filed drawer's metadata changes.

    ``changed`` maps every key whose value differs (stamps included, so a
    drawer that is written carries fresh ones) and is empty when only stamps
    differ. ``removed`` is the keys the stored drawer has and the new one
    drops, other than stamps and backend-derived keys.
    """
    old = coerce_metadata_types(dict(old_meta or {}))
    new = coerce_metadata_types(dict(meta))
    changed = {key: value for key, value in new.items() if old.get(key) != value}
    removed = set(old) - set(new) - _SOURCE_STAMP_KEYS - _BACKEND_DERIVED_KEYS
    if not removed and all(key in _SOURCE_STAMP_KEYS for key in changed):
        return {}, set()
    return {key: meta[key] for key in changed}, removed


def _kept_drawer_changes(old_meta: dict, meta: dict, extract_mode) -> tuple:
    """``(changed, removed, restamp)`` for a drawer the record path keeps.

    Like :func:`_metadata_changes`, plus two rules of the record path:

    - A stored drawer with a stamp the mined-set checks cannot compare (a
      non-numeric ``source_mtime`` or ``chunk_total``; see ``_is_comparable``)
      makes its whole source unprovable, so it gets fresh stamps even when
      nothing else changed. Left alone, its source would read as not mined,
      and be re-filed, on every mine.
    - A drawer that lacks only its text hash (filed before the hash, see
      :data:`~mempalace.palace.source_state.TEXT_HASH_KEY`) gets a
      metadata-only update of that one key: its text and stamps are as
      filed, so it needs no ``chunk_total`` marker and no second write
      (``restamp`` is False).
    """
    from .source_state import TEXT_HASH_KEY

    old = coerce_metadata_types(dict(old_meta or {}))
    new = coerce_metadata_types(dict(meta))
    differ = {key for key, value in new.items() if old.get(key) != value}
    removed = set(old) - set(new) - _SOURCE_STAMP_KEYS - _BACKEND_DERIVED_KEYS
    substantive = differ - _SOURCE_STAMP_KEYS
    if removed or substantive - {TEXT_HASH_KEY} or not _is_comparable(old, extract_mode):
        return {key: meta[key] for key in differ}, removed, True
    if substantive:
        return {TEXT_HASH_KEY: meta[TEXT_HASH_KEY]}, set(), False
    return {}, set(), False


def _with_text_hashes(drawers: list) -> list:
    """``drawers`` with :data:`~mempalace.palace.source_state.TEXT_HASH_KEY` stamped."""
    from .source_state import TEXT_HASH_KEY, text_sha256

    out = []
    for drawer_id, doc, meta in drawers:
        text_hash = text_sha256(doc)
        out.append(
            (drawer_id, doc, meta if text_hash is None else {**meta, TEXT_HASH_KEY: text_hash})
        )
    return out


def _drawer_digest(drawers: list, owner: str, prefix_digest=None) -> Optional[str]:
    """The ``drawer_digest`` a complete record of ``drawers`` stores.

    Folded from the metadata as the backend stores it (declared types
    applied), which is what the readers fold.
    """
    from .source_state import DrawerDigest

    digest = prefix_digest if prefix_digest is not None else DrawerDigest()
    in_digest = _digest_filter(owner)
    for _, _, meta in drawers:
        if in_digest(meta):
            digest.add(coerce_metadata_types(meta))
    return digest.value


def _reusable_vector(vector, dimension: int) -> bool:
    return vector is not None and dimension > 0 and len(vector) == dimension


def _split_unchanged(collection, batch: list, prior: Optional[dict] = None) -> tuple:
    """Split ``batch`` into rows to embed and rows whose stored vector still fits.

    A drawer stored under the same id with the same text and the same
    embedding title keeps its vector, so re-filing text that did not change
    embeds nothing. The vector must also have the current embedder's
    dimension: Milvus returns an empty one for a row without a vector, and
    ``set-embedder --force`` can leave vectors of another size behind.
    Returns ``(to_embed, reuse, reuse_vectors)``.

    Chroma keeps the metadata keys an upsert omits, so there a key the
    re-filed drawer no longer has is sent as ``None``, which removes it;
    without that a drawer re-mined over its old id would keep, say, entities
    its new text dropped. Backends that replace the metadata need nothing.

    Vectors are read only for drawers whose text is unchanged, so a first
    mine never reads one. Chroma persists HNSW in the background, and a
    vector read that lands mid-persist on a young segment fails with
    "Nothing found on disk"; reuse is only a saving, so such a failure
    re-embeds those drawers instead of failing the mine.

    ``prior``, when given, receives ``{drawer_id: (document, metadata)}`` for
    every drawer of the batch already stored, as read before any write.
    """
    from ..backends.embedding_wrapper import _metadata_title

    existing = collection.get(
        ids=[drawer_id for drawer_id, _, _ in batch],
        include=["documents", "metadatas"],
    )
    ids = existing.get("ids") or []
    documents = existing.get("documents") or [None] * len(ids)
    metadatas = existing.get("metadatas") or [None] * len(ids)
    stored = {
        drawer_id: (doc, meta or {}) for drawer_id, doc, meta in zip(ids, documents, metadatas)
    }
    if prior is not None:
        prior.update(stored)
    merges = getattr(collection, "upsert_merges_metadata", False) is True
    rows, unchanged = [], []
    for drawer_id, doc, meta in batch:
        old_doc, old_meta = stored.get(drawer_id, (None, {}))
        if merges:
            meta = {**dict.fromkeys(set(old_meta) - set(meta)), **meta}
        same = old_doc == doc and _metadata_title(old_meta) == _metadata_title(meta)
        rows.append((drawer_id, doc, meta, same))
        if same:
            unchanged.append(drawer_id)
    vectors = _stored_vectors(collection, unchanged)
    dimension = 0
    if vectors:
        from ..embedding import probe_dimension

        dimension = probe_dimension()
    to_embed, reuse, reuse_vectors = [], [], []
    for drawer_id, doc, meta, same in rows:
        vector = vectors.get(drawer_id)
        if same and _reusable_vector(vector, dimension):
            reuse.append((drawer_id, doc, meta))
            reuse_vectors.append(vector)
        else:
            to_embed.append((drawer_id, doc, meta))
    return to_embed, reuse, reuse_vectors


def _stored_vectors(collection, ids: list) -> dict:
    if not ids:
        return {}
    try:
        got = collection.get(ids=ids, include=["embeddings"])
    except Exception:
        logger.warning(
            "Could not read stored vectors; re-embedding %d drawers", len(ids), exc_info=True
        )
        return {}
    vectors = got.get("embeddings")
    if vectors is None:
        return {}
    return dict(zip(got.get("ids") or [], vectors))


def _upsert(collection, rows: list, embeddings=None) -> None:
    if not rows:
        return
    kwargs = {} if embeddings is None else {"embeddings": embeddings}
    collection.upsert(
        ids=[drawer_id for drawer_id, _, _ in rows],
        documents=[doc for _, doc, _ in rows],
        metadatas=[meta for _, _, meta in rows],
        **kwargs,
    )


def _journal_rows(rows: list) -> list:
    """The ``(drawer_id, document, metadata)`` rows that hold text worth journaling."""
    from ..metadata_types import is_bookkeeping

    return [
        (drawer_id, doc, meta)
        for drawer_id, doc, meta in rows
        if isinstance(doc, str) and not is_bookkeeping(meta, drawer_id)
    ]


def _archive_prior_text(palace_path, source_file: str, rows: list, reason: str) -> None:
    """Journal the text a preserving re-file is about to overwrite or remove.

    Raises :class:`PriorTextArchiveFailed` when the journal cannot take it, so
    the caller writes nothing that would destroy that text.
    """
    rows = _journal_rows(rows)
    if not rows:
        return
    from ..revisions import append_drawer_revisions

    try:
        append_drawer_revisions(
            palace_path,
            [
                (drawer_id, doc, {**meta, "revision_reason": reason})
                for drawer_id, doc, meta in rows
            ],
        )
    except OSError as exc:
        raise PriorTextArchiveFailed(
            f"could not journal the prior text of {len(rows)} drawers of {source_file!r} "
            f"({exc!r}); nothing was replaced and the next mine retries"
        ) from exc


def _owned_rows(collection, ids: list, owner: str) -> tuple:
    """Split ``ids`` into the rows ``owner`` may remove and a count of the rest.

    Returns ``(owned, kept)``: ``owned`` is ``(drawer_id, document, metadata)``
    for each row :func:`mempalace.retention.owns` gives ``owner``; ``kept``
    counts the rows another producer filed under the same path.
    """
    from ..retention import owns

    owned, kept = [], 0
    for start in range(0, len(ids), DRAWER_UPSERT_BATCH_SIZE):
        got = collection.get(
            ids=ids[start : start + DRAWER_UPSERT_BATCH_SIZE],
            include=["documents", "metadatas"],
        )
        got_ids = got.get("ids") or []
        documents = got.get("documents") or [None] * len(got_ids)
        metadatas = got.get("metadatas") or [None] * len(got_ids)
        for drawer_id, doc, meta in zip(got_ids, documents, metadatas):
            if owns(owner, meta or {}):
                owned.append((drawer_id, doc, meta or {}))
            else:
                kept += 1
    return owned, kept


# Metadata a re-file stamps on every drawer of a file whatever happened to the
# drawer itself: when and by whom this pass filed it, the source state it read,
# the completion count, and what the parse did anywhere in the file. A drawer
# whose text and other metadata are as stored is settled whatever these say,
# so an appended transcript does not rewrite the drawers it already had.
#
# A settled drawer keeps the stamps it was filed with, and they still hold for
# its text: the same bytes decoded the same way, and a transformation a later
# turn first needed (a new ``transforms`` entry, a stray byte that changes the
# file's ``source_encoding``) did not touch text that came out unchanged. The
# registry row carries the file's current values.
_REFILE_STATE_KEYS = frozenset(
    {
        "filed_at",
        "last_modified",
        "authored_at",
        "added_by",
        "source_mtime",
        "source_fingerprint",
        "chunk_total",
        "transforms",
        "source_encoding",
    }
)


def _filed_fields(meta: Optional[dict]) -> dict:
    return coerce_metadata_types(
        {
            key: value
            for key, value in (meta or {}).items()
            if key not in _REFILE_STATE_KEYS and value is not None
        }
    )


def _settled(stored: Optional[tuple], doc, meta: dict, total: int) -> bool:
    """True when the stored ``(document, metadata)`` already holds this drawer.

    ``total`` is how many drawers the file has now. A stored drawer that
    names more is not settled: an interrupted re-file wrote it with the
    unfinished marker (one over its count), or the file has since shrunk,
    and left as it is it would keep its file's drawer group from ever
    reading complete.
    """
    if stored is None:
        return False
    old_doc, old_meta = stored
    old_meta = coerce_metadata_types(old_meta or {})
    if not _is_comparable(old_meta, meta.get("extract_mode")):
        # A malformed stamp makes the whole source unprovable to both mined
        # checks. Repair it once instead of keeping it on every re-mine.
        return False
    if meta.get("source_fingerprint") and not old_meta.get("source_fingerprint"):
        # Filed before source fingerprints: upgraded once, like the file.
        return False
    old_total = old_meta.get("chunk_total")
    if isinstance(old_total, (int, float)) and old_total > total:
        return False
    return old_doc == doc and _filed_fields(old_meta) == _filed_fields(meta)


def _purge_stale(collection, source_file, stale, owned, preserving, palace_path) -> None:
    """Delete a re-file's ``stale`` drawers, journaling ``owned`` first when ``preserving``.

    Runs before the re-file marks the file complete, so a failure leaves it
    unfinished and the next mine retries.
    """
    if not stale:
        return
    try:
        if preserving:
            _archive_prior_text(palace_path, source_file, owned, "remine_prune")
        collection.delete(ids=stale)
    except MINE_ABORTS:
        raise
    except PriorTextArchiveFailed:
        raise
    except Exception as exc:
        raise StaleDrawerPurgeFailed(
            f"stale-drawer purge failed for {source_file!r} ({exc!r}); the new drawers "
            "stay marked unfinished and the next mine retries"
        ) from exc


def _plan_settling_refile(
    collection, source_file, drawers, extract_mode, prune_wing, owner, completion
):
    """The stale drawers a one-pass re-file must remove, or None when it may not run.

    Stale drawers are the ones of the file's scope that this miner owns and
    ``drawers`` no longer has (the completion row itself is not one). A
    growing transcript usually has a few: its last exchange grows into its
    next turn, and when that moves it to another room its drawer id changes
    with it. The one pass removes them before it writes ``completion``, as
    the two-pass rewrite does before it settles ``chunk_total``.

    Returns ``(stale_ids, owned_rows, kept)``: the ids to delete, their stored
    ``(id, document, metadata)`` rows when ``owner`` is given (journaled first
    by a preserving owner), and how many rows of the scope another producer
    filed and the re-file keeps. A file whose completion row is stored in
    another wing takes the two-pass rewrite instead (None): the row id
    carries no wing, and taking it over would leave that wing's drawers
    unmarked.

    A failed read only means the cheaper path is not proven safe, so it
    answers None and the two-pass rewrite runs as before; an error in
    :data:`MINE_ABORTS` propagates.
    """
    completion_id, _, completion_meta = completion
    fresh = {drawer_id for drawer_id, _, _ in drawers}
    fresh.add(completion_id)
    owned: list = []
    kept = 0
    try:
        stored = collection.get(ids=[completion_id], include=["metadatas"])
        for meta in stored.get("metadatas") or []:
            if (meta or {}).get("wing") != completion_meta.get("wing"):
                return None
        stale = [
            drawer_id
            for drawer_id in _source_file_delete_ids(
                collection, source_file, extract_mode, wing=prune_wing
            )
            if drawer_id not in fresh
        ]
        if stale and owner is not None:
            owned, kept = _owned_rows(collection, stale, owner)
            stale = [drawer_id for drawer_id, _, _ in owned]
    except MINE_ABORTS:
        raise
    except Exception:
        logger.warning(
            "could not list the drawers of %r; re-filing all of them", source_file, exc_info=True
        )
        return None
    return stale, owned, kept


def _settling_refile(
    collection,
    source_file,
    drawers,
    completion,
    stale_plan,
    owner,
    preserving,
    palace_path,
    aaak_col,
) -> int:
    """The one-pass re-file :func:`write_file_drawers` describes for ``completion``."""
    stale, owned, kept = stale_plan
    total = len(drawers)
    # With stale drawers to remove, the drawers this pass writes must not
    # prove the new state complete before they are gone: they go in one short
    # of their count, as the two-pass rewrite files every drawer, and are
    # settled once the stale ones are removed.
    marker = total + 1 if stale else total
    drawers = [(i, doc, {**meta, "chunk_total": marker}) for i, doc, meta in drawers]
    written = []
    rewritten = []
    for start in range(0, len(drawers), DRAWER_UPSERT_BATCH_SIZE):
        batch = drawers[start : start + DRAWER_UPSERT_BATCH_SIZE]
        assert_no_collisions([(drawer_id, meta) for drawer_id, _, meta in batch], collection)
        prior: dict = {}
        to_embed, reuse, reuse_vectors = _split_unchanged(collection, batch, prior)
        # A settled drawer has its vector too: _split_unchanged only offers
        # one for reuse when its dimension fits, so a row a re-mine should
        # heal (no vector, another embedder's) is never skipped.
        moved = [
            (row, vector)
            for row, vector in zip(reuse, reuse_vectors)
            if not _settled(prior.get(row[0]), row[1], row[2], total)
        ]
        reuse = [row for row, _ in moved]
        reuse_vectors = [vector for _, vector in moved]
        if preserving:
            _archive_prior_text(
                palace_path,
                source_file,
                [
                    (drawer_id, *prior[drawer_id])
                    for drawer_id, doc, _ in to_embed
                    if drawer_id in prior and prior[drawer_id][0] != doc
                ],
                "remine_overwrite",
            )
        _upsert(collection, reuse, embeddings=reuse_vectors)
        _upsert(collection, to_embed)
        written += reuse + to_embed
        rewritten += [drawer_id for drawer_id, _, _ in to_embed]
    _purge_stale(collection, source_file, stale, owned, preserving, palace_path)
    if marker != total:
        for start in range(0, len(written), DRAWER_UPSERT_BATCH_SIZE):
            batch = written[start : start + DRAWER_UPSERT_BATCH_SIZE]
            collection.update(
                ids=[drawer_id for drawer_id, _, _ in batch],
                metadatas=[{**meta, "chunk_total": total} for _, _, meta in batch],
            )
    if kept:
        logger.info(
            "kept %d drawers another producer filed under %r while re-filing it as %s",
            kept,
            source_file,
            owner,
        )
    if rewritten or stale:
        drawers_removed(None, aaak_ids=rewritten + stale, aaak_col=aaak_col, reraise=MINE_ABORTS)
    # Last: until this row names the new source state, that state has fewer
    # drawers than their chunk_total and the file reads as unfinished.
    assert_no_collisions([(completion[0], completion[2])], collection)
    to_embed, reuse, reuse_vectors = _split_unchanged(collection, [completion])
    _upsert(collection, reuse, embeddings=reuse_vectors)
    _upsert(collection, to_embed)
    filed = FiledDrawers(len(written))
    filed.unchanged = bool(drawers) and not rewritten and not stale
    return filed


def write_file_drawers(
    collection,
    source_file: str,
    drawers: list,
    *,
    extract_mode: Optional[str] = None,
    prune: bool = True,
    aaak_col=None,
    owner: Optional[str] = None,
    palace_path: Optional[str] = None,
    prune_wing: Optional[str] = None,
    source_state=None,
    cursor: Optional[str] = None,
    chunk_total: Optional[int] = None,
    stale_ids: Optional[list] = None,
    prefix_digest=None,
    before_complete=None,
    completion: Optional[tuple] = None,
) -> int:
    """File one source file's drawers: write the new ones, then drop the stale.

    ``drawers`` is a list of ``(drawer_id, document, metadata)``. The caller
    holds ``mine_lock(source_file)`` and has already decided the file needs
    filing.

    With ``prune``, every new drawer is written with ``chunk_total`` one
    higher than the count, so ``file_already_mined`` reads the set as
    unfinished. The file's other drawers in the ``extract_mode`` scope (see
    :func:`_source_file_delete_ids`) are then deleted, and only after that is
    ``chunk_total`` set to the real count, as a metadata-only update. A crash
    anywhere leaves the old drawers or the new ones readable and the file
    marked unfinished, so the next mine redoes it.

    ``prune_wing`` limits stale-drawer pruning to that destination wing.
    Conversation mining supplies it so a legacy re-mine into another wing
    preserves the original wing's active drawers as well as their text.

    Without ``prune`` the drawers are written as given and nothing is removed:
    a skip marker that must not take the last good text with it.

    ``completion`` is a ``(drawer_id, document, metadata)`` bookkeeping row
    (the convo miner's registry row) stamped with the source state being
    filed and no ``chunk_total``. It is used only without a ``source_state``
    store, whose record does the same job (the record path then prunes a
    registry row left from an earlier filing like any stale drawer). When it
    is given and no ``before_complete`` waits, the re-file takes one pass: drawers already stored as given (see
    :func:`_settled`) are left as they are, the others are written with their
    real ``chunk_total``, and ``completion`` is written last. Until it is, the
    file reads as unfinished. When the file also has stale drawers, the
    drawers written go in with ``chunk_total`` one over their count, the stale
    ones are removed, and only then are the written ones set to it: a crash
    before that, with a stale drawer still stored, leaves the file unfinished
    for the next mine, as with the two-pass rewrite. Re-mining a transcript
    that only grew then writes its new exchanges, and its last one when that
    grew too, not every exchange it ever had, twice.

    ``owner`` names the miner filing (``project``, ``format``, ``convo`` or
    ``diary``; see :mod:`mempalace.retention`). A path is not an ownership
    scope: the prune removes only the rows that miner filed, and keeps a
    conversation, diary, manual or other producer's drawer stored under the
    same ``source_file``. A ``convo`` or ``diary`` re-file preserves memory:
    before it overwrites a drawer's text or removes a drawer, the prior text
    and metadata are journaled to the palace's ``drawer_revisions.jsonl``
    (``palace_path``), and if that append fails nothing is overwritten or
    removed. Without ``owner`` the prune takes every row in the scope and
    nothing is journaled.

    ``aaak_col`` is the palace's AAAK collection, if ``compress`` made one.
    A pruning re-file deletes the summaries of drawers it rewrote or removed,
    since they quote text the file no longer has; drawers whose text did not
    change keep theirs.

    ``source_state`` is the palace's
    :class:`~mempalace.palace.source_state.SourceStateStore`. With it, a
    pruning re-file writes only what changed and keeps the file's
    bookkeeping in one per-source record instead of on every drawer (see
    :func:`_refile_changed`); the same store must be passed to the mined-set
    checks that read this source. A non-pruning filing (a skip marker) with a
    store records the source complete with no ``chunk_total``. Without a
    store every drawer is rewritten and restamped, as before.

    With a store, a pruning re-file also takes ``cursor``, stored by the
    complete mark, and for a re-file of only a source's last drawers (the
    convo cursor's resumed pass) ``chunk_total``, the source's whole drawer
    count, ``prefix_digest``, the verified digest of the skipped drawers,
    and ``stale_ids``, the ids to prune instead of scanning the
    source's drawers.

    ``before_complete(count)``, given with ``prune``, builds what is derived
    from the file's drawers (the project miner's closets). Both paths call
    it before any completion stamp, when the filing rewrote or pruned a
    drawer, changed the first drawer's ``content_date`` or line range (which
    a closet pointer quotes), left the file with none, or finishes a filing a
    crash left unfinished; ``count`` is the file's drawer count. A re-file
    that changed nothing keeps what it derived before.

    Returns a :class:`FiledDrawers` count of the drawers written. Raises
    :class:`StaleDrawerPurgeFailed` when the stale drawers could not be
    removed and :class:`PriorTextArchiveFailed` when prior text could not be
    journaled; an error in :data:`MINE_ABORTS` (a dead backend) propagates
    as is.
    """
    from ..retention import OWNERS, PRESERVING_OWNERS

    if owner is not None and owner not in OWNERS:
        raise ValueError(f"unknown drawer owner {owner!r}")
    preserving = owner in PRESERVING_OWNERS
    if source_state is not None:
        stream = _source_stream_of(source_file, owner, extract_mode, prune_wing)
    if source_state is not None and prune:
        return _refile_changed(
            collection,
            source_file,
            drawers,
            stream=stream,
            source_state=source_state,
            extract_mode=extract_mode,
            aaak_col=aaak_col,
            owner=owner,
            preserving=preserving,
            palace_path=palace_path,
            prune_wing=prune_wing,
            cursor=cursor,
            total=len(drawers) if chunk_total is None else chunk_total,
            stale_ids=stale_ids,
            prefix_digest=prefix_digest,
            before_complete=before_complete,
        )
    if prune and completion is not None and before_complete is None:
        stale_plan = _plan_settling_refile(
            collection, source_file, drawers, extract_mode, prune_wing, owner, completion
        )
        if stale_plan is not None:
            return _settling_refile(
                collection,
                source_file,
                drawers,
                completion,
                stale_plan,
                owner,
                preserving,
                palace_path,
                aaak_col,
            )
    if prune:
        total = len(drawers)
        drawers = [(i, doc, {**meta, "chunk_total": total + 1}) for i, doc, meta in drawers]
    unfinished = False
    written = []
    rewritten = []
    # The first drawer kept with its text unchanged but with metadata changed
    # that ``before_complete`` derives from it (see _CLOSET_QUOTED_KEYS).
    restated = False
    first_id = drawers[0][0] if drawers else None
    for start in range(0, len(drawers), DRAWER_UPSERT_BATCH_SIZE):
        batch = drawers[start : start + DRAWER_UPSERT_BATCH_SIZE]
        assert_no_collisions([(drawer_id, meta) for drawer_id, _, meta in batch], collection)
        prior: dict = {}
        to_embed, reuse, reuse_vectors = _split_unchanged(collection, batch, prior)
        if prune and before_complete:
            unfinished = unfinished or any(
                meta.get("chunk_total") == total + 1 for _, meta in prior.values()
            )
            reused = {drawer_id for drawer_id, _, _ in reuse}
            restated = restated or any(
                _changes_derived(prior[drawer_id][1], meta)
                for drawer_id, _, meta in batch
                if drawer_id == first_id and drawer_id in reused
            )
        if preserving:
            _archive_prior_text(
                palace_path,
                source_file,
                [
                    (drawer_id, *prior[drawer_id])
                    for drawer_id, doc, _ in to_embed
                    if drawer_id in prior and prior[drawer_id][0] != doc
                ],
                "remine_overwrite",
            )
        _upsert(collection, reuse, embeddings=reuse_vectors)
        _upsert(collection, to_embed)
        written += reuse + to_embed
        rewritten += [drawer_id for drawer_id, _, _ in to_embed]
    if not prune:
        if source_state is not None:
            _mark_source(source_state.mark_complete, stream, drawers, extract_mode, None)
        return FiledDrawers(len(written))

    fresh = {drawer_id for drawer_id, _, _ in drawers}
    kept = 0
    owned: list = []
    try:
        stale = [
            drawer_id
            for drawer_id in _source_file_delete_ids(
                collection, source_file, extract_mode, wing=prune_wing
            )
            if drawer_id not in fresh
        ]
        if stale and owner is not None:
            owned, kept = _owned_rows(collection, stale, owner)
            stale = [drawer_id for drawer_id, _, _ in owned]
    except MINE_ABORTS:
        raise
    except Exception as exc:
        raise StaleDrawerPurgeFailed(
            f"stale-drawer purge failed for {source_file!r} ({exc!r}); the new drawers "
            "stay marked unfinished and the next mine retries"
        ) from exc
    _purge_stale(collection, source_file, stale, owned, preserving, palace_path)
    if kept:
        logger.info(
            "kept %d drawers another producer filed under %r while re-filing it as %s",
            kept,
            source_file,
            owner,
        )
    if rewritten or stale:
        drawers_removed(None, aaak_ids=rewritten + stale, aaak_col=aaak_col, reraise=MINE_ABORTS)
    # Publish completeness only after the pointers to these drawers exist.
    # The next mine must finish the index even if it reuses every vector.
    if before_complete and (unfinished or rewritten or restated or stale or not written):
        before_complete(len(written))
    for start in range(0, len(written), DRAWER_UPSERT_BATCH_SIZE):
        batch = written[start : start + DRAWER_UPSERT_BATCH_SIZE]
        collection.update(
            ids=[drawer_id for drawer_id, _, _ in batch],
            metadatas=[{**meta, "chunk_total": total} for _, _, meta in batch],
        )
    filed = FiledDrawers(len(written))
    filed.unchanged = bool(written) and not rewritten and not stale
    return filed


def _source_stream_of(source_file, owner, extract_mode, wing):
    from .source_state import source_stream

    return source_stream(source_file, owner=owner, extract_mode=extract_mode, wing=wing)


def _source_fields(
    drawers: list, extract_mode: Optional[str], chunk_total, digest: Optional[str] = None
) -> dict:
    """The record fields of one filing, read off the drawers it files."""
    meta = drawers[0][2] if drawers else {}
    fields = {
        "chunk_total": chunk_total,
        "drawer_digest": digest,
        "source_fingerprint": meta.get("source_fingerprint"),
        "source_mtime": meta.get("source_mtime"),
        "normalize_version": meta.get("normalize_version"),
    }
    if extract_mode in CHUNKER_VERSIONS:
        fields["chunker_version"] = meta.get(CHUNKER_VERSIONS[extract_mode][0])
    return fields


def _mark_source(
    mark, stream, drawers, extract_mode, chunk_total, digest=None, cursor=None
) -> None:
    fields = _source_fields(drawers, extract_mode, chunk_total, digest)
    if cursor is not None:
        fields["cursor"] = cursor
    try:
        mark(stream, **fields)
    except (OSError, sqlite3.Error) as exc:
        raise SourceStateUnavailable(
            f"could not record the mining state of {stream.source_file!r} ({exc!r}); "
            "the next mine retries"
        ) from exc


def _read_stored(collection, ids: list) -> dict:
    existing = collection.get(ids=ids, include=["documents", "metadatas"])
    got = existing.get("ids") or []
    documents = existing.get("documents") or [None] * len(got)
    metadatas = existing.get("metadatas") or [None] * len(got)
    return {drawer_id: (doc, meta or {}) for drawer_id, doc, meta in zip(got, documents, metadatas)}


def _with_reused_vectors(collection, rows: list, dimension_cache: dict) -> tuple:
    """Split ``rows`` into ``(reusable, vectors, to_embed)`` by stored vector."""
    vectors = _stored_vectors(collection, [drawer_id for drawer_id, _, _ in rows])
    dimension = _probed_dimension(dimension_cache) if vectors else 0
    reuse, reuse_vectors, to_embed = [], [], []
    for row in rows:
        vector = vectors.get(row[0])
        if _reusable_vector(vector, dimension):
            reuse.append(row)
            reuse_vectors.append(vector)
        else:
            to_embed.append(row)
    return reuse, reuse_vectors, to_embed


def _probed_dimension(dimension_cache: dict) -> int:
    """The embedder's dimension, probed at most once per ``dimension_cache``."""
    if "dimension" not in dimension_cache:
        from ..embedding import probe_dimension

        dimension_cache["dimension"] = probe_dimension()
    return dimension_cache["dimension"]


def _unusable_vectors(collection, ids: list, dimension_cache: dict) -> set:
    """Ids among ``ids`` whose stored vector cannot serve the current embedder.

    A re-file repairs those even though their text did not change: Milvus
    stores an empty vector for a row without one, and ``set-embedder
    --force`` can leave vectors of another size. Repair is best effort: a
    failed read, or an embedder whose dimension cannot be probed, repairs
    nothing rather than rewriting drawers that may be fine.

    ``dimension_cache`` holds the probed dimension for the rest of one
    filing: a failed probe is not cached process-wide and costs an embedder
    call, which per batch made an unchanged re-mine of a large file slow.

    Reading the stored vectors of unchanged drawers on every re-file is
    deliberate: it costs one read per batch and is how a re-mine repairs them.
    """
    if not ids:
        return set()
    try:
        got = collection.get(ids=ids, include=["embeddings"])
    except MINE_ABORTS:
        raise
    except Exception:
        logger.debug("could not read stored vectors to check them", exc_info=True)
        return set()
    vectors = got.get("embeddings")
    if vectors is None:
        return set()
    stored = dict(zip(got.get("ids") or [], vectors))
    dimension = _probed_dimension(dimension_cache)
    if dimension <= 0:
        return {i for i in ids if i in stored and (stored[i] is None or len(stored[i]) == 0)}
    return {i for i in ids if i in stored and not _reusable_vector(stored[i], dimension)}


def _stale_drawers(collection, source_file, extract_mode, prune_wing, stale_ids, fresh):
    if stale_ids is None:
        stale_ids = _source_file_delete_ids(collection, source_file, extract_mode, wing=prune_wing)
    return [drawer_id for drawer_id in stale_ids if drawer_id not in fresh]


def _refile_changed(
    collection,
    source_file: str,
    drawers: list,
    *,
    stream,
    source_state,
    extract_mode,
    aaak_col,
    owner,
    preserving: bool,
    palace_path,
    prune_wing,
    cursor=None,
    total: int,
    stale_ids=None,
    prefix_digest=None,
    before_complete=None,
) -> "FiledDrawers":
    """Re-file one source writing only what changed, then complete its record.

    Each drawer is compared with what is stored under its id:

    - absent: written (upsert, embedded);
    - text or embedding title changed: the prior text is journaled for a
      preserving owner, then the drawer is rewritten and re-embedded;
    - metadata changed: a metadata-only ``update`` of the changed keys (no
      document, no vector), or, when a key was dropped, an upsert that
      reuses the stored vector, since an update cannot remove a key;
    - only the per-source stamps differ (``_SOURCE_STAMP_KEYS``): nothing,
      unless a stored stamp is one the mined-set checks cannot compare,
      which is replaced (see :func:`_kept_drawer_changes`).

    Every drawer written carries its text hash
    (:data:`~mempalace.palace.source_state.TEXT_HASH_KEY`); a kept drawer
    filed before the hash gets it as a one-key metadata update. The complete
    record stores the digest of those hashes, each bound to its drawer's
    place (:data:`~mempalace.palace.source_state.DIGEST_BOUND_KEYS`), which
    binds it to this generation of drawers.

    The record goes pending before the first write and complete, in one
    transaction, only after the drawers are written and the stale ones
    pruned, so a crash anywhere reads as "not mined" and the next mine
    finishes the job. Drawers written here carry ``chunk_total`` one higher
    than the count until the prune is done, so binaries that read only the
    per-row stamps see the same unfinished set they always did; unchanged
    drawers keep the stamps they were filed with, which those binaries read
    as an incomplete set and re-mine. Older binaries fail toward redundant
    work, never toward loss.

    ``total`` is the source's drawer count; it exceeds ``len(drawers)`` when
    only its last drawers are re-filed, and ``stale_ids`` then names the ids
    to prune. ``cursor`` is stored with the complete mark.

    ``before_complete`` runs, as on the per-row path, before any completion
    stamp, when this filing changed something or finishes one a crash left
    pending, so what it derives from the drawers exists before the record
    says the source is mined.
    """
    drawers = _with_text_hashes(drawers)
    digest = _drawer_digest(drawers, stream.owner, prefix_digest)
    try:
        prior_head = source_state.get(stream)
    except (OSError, sqlite3.Error) as exc:
        raise SourceStateUnavailable(
            f"could not read the mining state of {source_file!r} ({exc!r}); the next mine retries"
        ) from exc
    # A pass a crash left pending may have died before ``before_complete``.
    unfinished = prior_head is not None and not prior_head.complete
    _mark_source(source_state.mark_pending, stream, drawers, extract_mode, total)
    drawers = [(i, doc, {**meta, "chunk_total": total + 1}) for i, doc, meta in drawers]
    merges = getattr(collection, "upsert_merges_metadata", False) is True
    from ..backends.embedding_wrapper import _metadata_title

    written: list = []
    # Drawers written with the pending chunk_total marker, so set to the
    # real count once the prune is done.
    marked: list = []
    rewritten: list = []
    # The first drawer, kept, when its metadata changed what
    # ``before_complete`` derives from it (see _CLOSET_QUOTED_KEYS).
    restated: list = []
    first_id = drawers[0][0] if drawers else None
    # Unchanged drawers a crashed earlier pass left with its pending marker.
    restamp: list = []
    dimension_cache: dict = {}
    for start in range(0, len(drawers), DRAWER_UPSERT_BATCH_SIZE):
        batch = drawers[start : start + DRAWER_UPSERT_BATCH_SIZE]
        assert_no_collisions([(drawer_id, meta) for drawer_id, _, meta in batch], collection)
        stored = _read_stored(collection, [drawer_id for drawer_id, _, _ in batch])
        unfinished = unfinished or any(
            meta.get("chunk_total") == total + 1 for _, meta in stored.values()
        )
        to_embed, journal, updates, repaired, kept_rows = [], [], [], [], []
        # Kept drawers updated with their text hash alone, stamps untouched.
        hash_only = set()
        for drawer_id, doc, meta in batch:
            if drawer_id not in stored:
                to_embed.append((drawer_id, doc, meta))
                continue
            old_doc, old_meta = stored[drawer_id]
            if merges:
                full = {**dict.fromkeys(set(old_meta) - set(meta)), **meta}
            else:
                full = meta
            if old_doc != doc or _metadata_title(old_meta) != _metadata_title(meta):
                to_embed.append((drawer_id, doc, full))
                if old_doc != doc:
                    journal.append((drawer_id, old_doc, old_meta))
                continue
            changed, removed, stamps = _kept_drawer_changes(old_meta, meta, extract_mode)
            if drawer_id == first_id and (set(changed) | removed) & _CLOSET_QUOTED_KEYS:
                restated.append(drawer_id)
            if removed:
                repaired.append((drawer_id, doc, full))
                continue
            if changed:
                updates.append((drawer_id, changed))
                if not stamps:
                    hash_only.add(drawer_id)
            kept_rows.append((drawer_id, doc, full, old_meta))
        unusable = _unusable_vectors(collection, [row[0] for row in kept_rows], dimension_cache)
        if unusable:
            to_embed += [(i, doc, full) for i, doc, full, _ in kept_rows if i in unusable]
            updates = [update for update in updates if update[0] not in unusable]
        updated = {drawer_id for drawer_id, _ in updates if drawer_id not in hash_only}
        restamp += [
            i
            for i, _, _, old_meta in kept_rows
            if old_meta.get("chunk_total") == total + 1 and i not in unusable and i not in updated
        ]
        if preserving:
            _archive_prior_text(palace_path, source_file, journal, "remine_overwrite")
        reuse, reuse_vectors, re_embed = _with_reused_vectors(collection, repaired, dimension_cache)
        _upsert(collection, reuse, embeddings=reuse_vectors)
        _upsert(collection, to_embed + re_embed)
        if updates:
            collection.update(
                ids=[drawer_id for drawer_id, _ in updates],
                metadatas=[changed for _, changed in updates],
            )
        written += [row[0] for row in reuse + to_embed + re_embed] + [u[0] for u in updates]
        marked += [row[0] for row in reuse + to_embed + re_embed] + list(updated)
        # A vector repair keeps the drawer's text, so its summaries still fit.
        rewritten += [i for i, _, _ in to_embed if i not in unusable]

    fresh = {drawer_id for drawer_id, _, _ in drawers}
    kept = 0
    try:
        stale = _stale_drawers(collection, source_file, extract_mode, prune_wing, stale_ids, fresh)
        if stale and owner is not None:
            owned, kept = _owned_rows(collection, stale, owner)
            stale = [drawer_id for drawer_id, _, _ in owned]
            if preserving:
                _archive_prior_text(palace_path, source_file, owned, "remine_prune")
        if stale:
            collection.delete(ids=stale)
    except MINE_ABORTS:
        raise
    except PriorTextArchiveFailed:
        raise
    except Exception as exc:
        raise StaleDrawerPurgeFailed(
            f"stale-drawer purge failed for {source_file!r} ({exc!r}); the source "
            "stays marked unfinished and the next mine retries"
        ) from exc
    if kept:
        logger.info(
            "kept %d drawers another producer filed under %r while re-filing it as %s",
            kept,
            source_file,
            owner,
        )
    if rewritten or stale:
        drawers_removed(None, aaak_ids=rewritten + stale, aaak_col=aaak_col, reraise=MINE_ABORTS)
    # Publish completeness only after the pointers to these drawers exist:
    # both the per-row restamp and the record below are completion stamps.
    # A metadata-only change counts too when it is one closet pointers quote.
    if before_complete and (unfinished or rewritten or restated or stale or not total):
        before_complete(total)
    finished = marked + restamp
    # A second write, even for rows that only got a metadata update: they were
    # written with chunk_total one too high, so a reader of per-row stamps
    # (an older binary) never sees a complete set before the prune is done.
    for start in range(0, len(finished), DRAWER_UPSERT_BATCH_SIZE):
        batch = finished[start : start + DRAWER_UPSERT_BATCH_SIZE]
        collection.update(ids=batch, metadatas=[{"chunk_total": total}] * len(batch))
    _mark_source(source_state.mark_complete, stream, drawers, extract_mode, total, digest, cursor)
    filed = FiledDrawers(len(written))
    filed.unchanged = bool(drawers) and not rewritten and not stale
    filed.pruned = len(stale)
    # Finished a pass a crash left pending: what that pass wrote is new to
    # anything derived after the mine (hallways), even if this one wrote nothing.
    filed.recovered = unfinished
    return filed
