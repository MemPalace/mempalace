# Loaded into mempalace.searcher via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.searcher":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.searcher")


# Floor for the rerank pool, independent of the requested limit.
#
# A pool that scales only with ``n_results`` starves at small limits: on a
# corpus with many near-duplicate machine-text chunks, those chunks fill a
# 15-candidate pool (``n_results=5``) before a more distinctive drawer is
# retrieved, so the re-ranker never sees the best match and the result set
# becomes a function of the caller's limit. Normal candidate sources (vector,
# date-window, wide filter fallback, union lexical) use this floor. A last-resort
# narrow recovery attempt is explicitly degraded and may fetch fewer rows.
_MIN_RERANK_POOL = 50


def _candidate_pool_size(n_results: int, date_window_active: bool) -> int:
    """Rerank-pool size for the drawer vector query.

    Without a date window this is the historical ``n_results * 3``
    over-fetch, floored at ``_MIN_RERANK_POOL`` so that a small ``n_results``
    cannot shrink the pool below the depth the re-ranker needs to reach past
    near-duplicate chunks. With a date window, the window filters the pool AFTER retrieval
    (ChromaDB rejects string operands for ``$gte``/``$lt``, so ``filed_at``
    can't be range-filtered server-side), and a narrow window over a large
    palace would starve a 3x pool even though matching drawers exist —
    recall is the design requirement. Widen to ``n_results * 15``, capped
    at 500 (the ceiling the filter-fallback path already uses) — except
    the pool never drops below ``n_results`` itself, or an oversized
    request could return fewer rows than an unfiltered query would, and
    never below ``_MIN_RERANK_POOL``, or a small windowed request would
    fetch fewer candidates than the same request without a window.
    ``date_filter_pool_truncated`` in the response flags a full pool so a
    capped result is never silent.
    """
    if not date_window_active:
        return max(n_results * 3, _MIN_RERANK_POOL)
    return max(min(n_results * 15, 500), n_results, _MIN_RERANK_POOL)


_CLOSET_RESULT_POOL_MULTIPLIER = 4
_MAX_HYDRATION_CHARS = 10000


def _candidate_pool_limits(
    candidate_strategy: str,
    n_results: int,
    date_window_active: bool = False,
) -> tuple[int, int]:
    """Return the vector-query size and how many of those rows reach the rerank.

    Date-window searches retain the wider pool because the timestamp
    constraint is applied after retrieval. The normal vector path is also
    at least four times ``n_results`` wide. Both strategies rerank every
    row they fetched: union mode adds its lexical candidates to the whole
    floored vector pool, so a small ``n_results`` cannot cut a vector
    candidate before the re-ranker has scored it.
    """
    base_query_limit = _candidate_pool_size(
        n_results,
        date_window_active,
    )

    if candidate_strategy == "union":
        return base_query_limit, base_query_limit

    widened = max(
        base_query_limit,
        n_results * _CLOSET_RESULT_POOL_MULTIPLIER,
    )
    return widened, widened


def _source_chunk_index(metadata, fallback: int) -> int:
    if isinstance(metadata, dict):
        chunk_index = metadata.get("chunk_index", fallback)
    else:
        chunk_index = fallback
    return chunk_index if isinstance(chunk_index, int) else fallback


def _ordered_source_chunks(source_drawers, *, wings=(), room=None) -> list:
    docs = list(getattr(source_drawers, "documents", None) or [])
    metadatas = list(getattr(source_drawers, "metadatas", None) or [])
    indexed = []
    for index, (document, metadata) in enumerate(zip(docs, metadatas)):
        meta = metadata if isinstance(metadata, dict) else {}
        if (wings and meta.get("wing") not in wings) or (room and meta.get("room") != room):
            continue
        indexed.append((_source_chunk_index(metadata, index), document or ""))
    indexed.sort(key=lambda pair: pair[0])
    return indexed


def _load_source_chunks(
    cache: dict, drawers_col, full_source: str, parent_drawer_id, *, wings=(), room=None
):
    cache_key = (full_source, parent_drawer_id, wings, room)
    if cache_key in cache:
        return cache[cache_key]
    try:
        clauses = [_scoped_source_filter(full_source, parent_drawer_id)]
        if wings:
            clauses.append({"wing": {"$in": list(wings)}})
        if room:
            clauses.append({"room": room})
        source_drawers = drawers_col.get(
            where=clauses[0] if len(clauses) == 1 else {"$and": clauses},
            include=["documents", "metadatas"],
        )
    except Exception:
        logger.debug("Neighbor fetch failed for %s", full_source, exc_info=True)
        cache[cache_key] = None
        return None
    cache[cache_key] = _ordered_source_chunks(source_drawers, wings=wings, room=room)
    return cache[cache_key]


def _matched_chunk_offset(hit: dict, indexed: list):
    """Position of this hit's own chunk, never a query-term guess."""
    chunk_index = hit.get("_chunk_index")
    if isinstance(chunk_index, int):
        for offset, (stored_index, _document) in enumerate(indexed):
            if stored_index == chunk_index:
                return offset
    text = hit.get("text") or ""
    for offset, (_stored_index, document) in enumerate(indexed):
        if document == text:
            return offset
    return None


def _neighbor_context(indexed: list, matched: int) -> str:
    start = max(0, matched - 1)
    end = min(len(indexed), matched + 2)
    neighbors = [
        document
        for offset, (_stored_index, document) in enumerate(indexed[start:end], start)
        if offset != matched and document
    ]
    context = "\n\n".join(neighbors)
    if len(context) > _MAX_HYDRATION_CHARS:
        context = context[:_MAX_HYDRATION_CHARS] + (
            f"\n\n[...truncated. {len(indexed)} total drawers. "
            "Use mempalace_get_drawer for full content.]"
        )
    return context


def _enrich_closet_hits(hits: list, drawers_col, *, wing=None, room=None) -> list:
    """Keep each closet hit's own drawer text and attach neighbor context.

    ``text`` is the matched drawer, verbatim. Chunks beside that drawer's
    own chunk index go in ``context``. Closets boost ranking; they do not
    replace the drawer they pointed at. Only closet-boosted hits are
    enriched; plain drawer hits and union-mode lexical hits are left alone.
    """
    source_cache: dict = {}
    wings = tuple(palace_wing_aliases(wing, drawers_col)) if wing else ()

    for hit in hits:
        if hit.get("matched_via") != "drawer+closet":
            continue
        full_source = hit.get("_source_file_full") or ""
        if not full_source:
            continue
        indexed = _load_source_chunks(
            source_cache,
            drawers_col,
            full_source,
            hit.get("_parent_drawer_id") or None,
            wings=wings,
            room=room,
        )
        if not indexed or len(indexed) <= 1:
            continue
        matched = _matched_chunk_offset(hit, indexed)
        if matched is None:
            continue
        context = _neighbor_context(indexed, matched)
        if context:
            hit["context"] = context
        hit["drawer_index"] = indexed[matched][0]
        hit["total_drawers"] = len(indexed)
    return hits


def _dedupe_rendered_hits(hits: list) -> list:
    """Drop a later hit only when it is the same stored chunk again.

    The key is the drawer id, chunk index and text. Chunks of one logical
    drawer share its id, so the id alone would drop distinct chunk hits.
    A hit with no drawer_id is kept.
    """
    unique = []
    seen = set()
    for hit in hits:
        drawer_id = hit.get("drawer_id")
        if drawer_id:
            key = (drawer_id, hit.get("_chunk_index"), hit.get("text"))
            if key in seen:
                continue
            seen.add(key)
        unique.append(hit)
    return unique


# Shorter identical passages are too likely to be coincidence ("Yes.", "ok,
# ship it") to present as one passage stored in several files.
_FOLD_MIN_CHARS = 100


def _fold_copies_across_sources(hits: list, source_of, ref_of) -> list:
    """Fold hits whose text is identical but comes from different source files.

    Backups, autosaves, recovered copies, and re-exports put the same passage
    in several files, and each copy took a result slot of its own. Identical
    wording is only folded at ``_FOLD_MIN_CHARS`` or more, where coincidence is
    implausible; it is grouping by identical text, not a verified shared
    origin, so the kept hit lists every other occurrence under ``also_in``
    (``ref_of(hit)``, with its chunk position) and none is hidden.

    Occurrence k of a passage in any one file folds into the k-th shown hit
    for that passage, so a passage a file repeats stays that many hits
    whatever order the ranking produced. Slots freed here go to the next
    distinct passages in ``hits``; the caller cuts to ``n_results`` after this
    and still has only the passages its pool fetched.
    """
    kept = []
    shown_by_text: dict = {}
    seen_by_text: dict = {}
    for hit in hits:
        text = hit.get("text")
        source = source_of(hit)
        if not isinstance(text, str) or len(text.strip()) < _FOLD_MIN_CHARS or not source:
            kept.append(hit)
            continue
        shown = shown_by_text.setdefault(text, [])
        seen = seen_by_text.setdefault(text, {})
        occurrence = seen[source] = seen.get(source, 0) + 1
        if occurrence > len(shown):
            shown.append(hit)
            kept.append(hit)
        else:
            shown[occurrence - 1].setdefault("also_in", []).append(ref_of(hit))
    return kept


def _search_hit_source(hit: dict):
    return hit.get("_source_file_full") or hit.get("source_path")


def _search_hit_ref(hit: dict) -> dict:
    """What ``also_in`` records for a folded copy of a search hit."""
    return {
        "drawer_id": hit.get("drawer_id"),
        "source_file": hit.get("source_file"),
        "source_path": _search_hit_source(hit),
        "wing": hit.get("wing"),
        "room": hit.get("room"),
        "chunk_index": hit.get("_chunk_index"),
    }


# Strategy dispatch — keeps search_memories' branch count under the
# project's complexity ceiling (C901 max-complexity=25). New strategies
# register here.
_CANDIDATE_MERGERS = {
    "vector": None,  # default no-op
    "union": _merge_bm25_union_candidates,
    "lexical": None,  # FTS5/BM25 lexical-only path; handled before vector query
}


def _validate_candidate_strategy(strategy: str) -> None:
    """Raise ``ValueError`` for unknown strategies.

    Called eagerly at the top of ``search_memories`` so invalid values
    fail consistently regardless of whether the call routes through the
    vector path, the BM25-only fallback, or returns an early error dict.
    """
    if strategy not in _CANDIDATE_MERGERS:
        raise ValueError(
            f"candidate_strategy must be one of {tuple(_CANDIDATE_MERGERS)}, got {strategy!r}"
        )


def _apply_candidate_strategy(
    strategy: str,
    hits: list,
    drawers_col,
    query: str,
    wing: str,
    room: str,
    n_results: int,
    max_distance: float = 0.0,
    source_file: str = None,
    since_dt=None,
    before_dt=None,
    stats: dict = None,
    known_distances: dict = None,
) -> None:
    """Dispatch to the registered merger for ``strategy``.

    Strategy validity is assumed (``_validate_candidate_strategy`` runs
    earlier); ``"vector"`` is a no-op. ``stats`` collects what the merger
    dropped or could not do, for the response envelope. ``known_distances``
    maps stored ids the vector path already measured to their distance.
    """
    merger = _CANDIDATE_MERGERS[strategy]
    if merger is not None:
        merger(
            hits,
            drawers_col,
            query,
            wing,
            room,
            n_results,
            max_distance=max_distance,
            source_file=source_file,
            since_dt=since_dt,
            before_dt=before_dt,
            stats=stats,
            known_distances=known_distances,
        )


def _finalize_candidate_hits(
    *,
    candidate_strategy: str,
    hits: list,
    drawers_col,
    query: str,
    wing: str,
    room: str,
    n_results: int,
    max_distance: float,
    source_file: str = None,
    stop_words: frozenset = frozenset(),
    since_dt=None,
    before_dt=None,
    stats: dict = None,
    known_distances: dict = None,
) -> tuple:
    try:
        _apply_candidate_strategy(
            candidate_strategy,
            hits,
            drawers_col,
            query,
            wing,
            room,
            n_results,
            max_distance=max_distance,
            source_file=source_file,
            since_dt=since_dt,
            before_dt=before_dt,
            stats=stats,
            known_distances=known_distances,
        )
    except UnsupportedCapabilityError:
        return [], _search_error_result(
            "candidate_strategy='union' requires a backend with lexical_search support",
            unsupported_capability="supports_lexical_search",
            hint=(
                "Use candidate_strategy='vector' or select a backend that supports lexical search."
            ),
        )

    try:
        vector_weight, bm25_weight, fusion = _resolve_hybrid_rank_settings()
    except InvalidHybridRankFusionError as exc:
        return [], _invalid_fusion_result(exc)
    ranked = _hybrid_rank(
        hits,
        query,
        vector_weight=vector_weight,
        bm25_weight=bm25_weight,
        fusion=fusion,
        metric=_metric_for_collection(drawers_col),
        stop_words=stop_words,
    )
    hits = _fold_copies_across_sources(
        _dedupe_rendered_hits(ranked), _search_hit_source, _search_hit_ref
    )[:n_results]

    # Ranking, dedup and folding never read the neighbor context, so it is
    # fetched only for the hits that are returned, not for the whole pool.
    hits = _enrich_closet_hits(hits, drawers_col, wing=wing, room=room)

    for hit in hits:
        hit.pop("_sort_key", None)
        hit.pop("_source_file_full", None)
        hit.pop("_chunk_index", None)
        hit.pop("_parent_drawer_id", None)

    return hits, None


def _search_error_result(error: str, **extra) -> dict:
    """Error envelope for programmatic search callers.

    Always includes ``results: []`` so callers can safely index
    ``result["results"]`` without a KeyError when the palace failed to
    open or the query raised mid-flight (Windows CI flake surface).
    """
    out = {"error": error, "results": []}
    out.update(extra)
    return out


def _invalid_fusion_result(error: InvalidHybridRankFusionError) -> dict:
    return _search_error_result(
        str(error),
        hint=(
            "Set MEMPALACE_HYBRID_FUSION or hybrid_rank_fusion in config.json "
            "to weighted_linear (the default) or rrf, or remove it."
        ),
    )


def _backend_mismatch_result(error: BackendMismatchError) -> dict:
    return _search_error_result(
        "Backend mismatch",
        details=str(error),
        hint="Select the matching backend or use a fresh palace directory.",
    )


def _unknown_backend_result(error: KeyError) -> dict:
    return _search_error_result(
        "Unknown backend",
        details=str(error),
        hint="Check MEMPALACE_BACKEND or the configured backend name.",
    )


def _search_result_envelope(
    *,
    query: str,
    wing,
    room,
    source_file,
    since,
    before,
    hits: list,
    candidates_fetched: int,
    pool_size: int,
    date_window_active: bool,
    stats: dict = None,
    distance_metric: str = None,
) -> dict:
    """Assemble the ``search_memories`` response dict.

    When a date window is active and the widened candidate pool came back
    full, drawers beyond the pool never got a chance to match the window —
    ``date_filter_pool_truncated`` flags it so a thin result under a date
    filter is never mistaken for "that's all there was". ``stats`` adds what
    a filter dropped (``filtered_by_max_distance``) or a candidate source
    that failed (``candidate_strategy_fallback``). ``distance_metric`` names
    the scale each hit's raw ``distance`` is on.
    """
    result = {
        "query": query,
        "filters": {
            "wing": wing,
            "room": room,
            "source_file": source_file,
            "since": since,
            "before": before,
        },
        "total_before_filter": candidates_fetched,
        "results": hits,
    }
    if distance_metric:
        result["distance_metric"] = distance_metric
    if date_window_active and candidates_fetched >= pool_size:
        result["date_filter_pool_truncated"] = True
    if stats:
        result.update(stats)
    return result


def _window_and_fallback_gate(
    since,
    before,
    vector_disabled: bool,
    *,
    query: str,
    palace_path: str,
    wing,
    room,
    n_results: int,
    collection_name,
    source_file,
    stop_words: frozenset = frozenset(),
):
    """Front gate for ``search_memories``: parse the window, route the fallback.

    Returns ``(since_dt, before_dt, active, short_circuit)``.
    ``short_circuit`` is a complete response to return verbatim — the
    ``{"error": ...}`` payload for an invalid/inverted window, or the
    BM25-only fallback result when ``vector_disabled`` is set — and ``None``
    when the vector path should proceed. Extracted so the window plumbing
    doesn't push ``search_memories`` over the C901 complexity ceiling.
    """
    try:
        since_dt, before_dt = parse_window(since, before)
    except ValueError as e:
        return None, None, False, {"error": str(e)}
    active = since_dt is not None or before_dt is not None
    if vector_disabled:
        return (
            since_dt,
            before_dt,
            active,
            _vector_disabled_with_window(
                query=query,
                palace_path=palace_path,
                wing=wing,
                room=room,
                n_results=n_results,
                collection_name=collection_name,
                source_file=source_file,
                since=since,
                before=before,
                since_dt=since_dt,
                before_dt=before_dt,
                stop_words=stop_words,
            ),
        )
    return since_dt, before_dt, active, None


def _has_distance_cutoff(max_distance) -> bool:
    """``None``, ``0`` or a negative ``max_distance`` means no cutoff."""
    return max_distance is not None and max_distance > 0.0


def _beyond_max_distance(dist, max_distance, metric) -> bool:
    """True when ``dist`` is past a ``max_distance`` cutoff given on the cosine scale.

    Compared on the raw value before rounding.
    """
    return _has_distance_cutoff(max_distance) and (
        _cosine_scale_distance(dist, metric) > max_distance
    )


def _candidate_out_of_scope(dist, meta, max_distance, since_dt, before_dt, metric="cosine"):
    """Which gate a drawer candidate fails: ``"distance"``, ``"window"``, or ``None``.

    The date window applies whenever a bound is set, with the shared
    ``[since, before)`` semantics.
    """
    if _beyond_max_distance(dist, max_distance, metric):
        return "distance"
    if (since_dt is not None or before_dt is not None) and not filed_at_in_window(
        meta.get("filed_at"), since_dt, before_dt
    ):
        return "window"
    return None


def _vector_disabled_with_window(
    *,
    query: str,
    palace_path: str,
    wing: str,
    room: str,
    n_results: int,
    collection_name: str,
    source_file: str,
    since: str,
    before: str,
    since_dt,
    before_dt,
    stop_words: frozenset = frozenset(),
) -> dict:
    """Run the BM25-only route and echo the raw window strings.

    The fallback helper takes parsed bounds; the caller's raw ``since``/
    ``before`` strings are stitched into the ``filters`` envelope here so
    both search paths report the same shape.
    """
    result = _vector_disabled_search(
        query=query,
        palace_path=palace_path,
        wing=wing,
        room=room,
        n_results=n_results,
        collection_name=collection_name,
        source_file=source_file,
        since_dt=since_dt,
        before_dt=before_dt,
        stop_words=stop_words,
    )
    if "filters" in result:
        result["filters"]["since"] = since
        result["filters"]["before"] = before
    return result


def _vector_disabled_search(
    *,
    query: str,
    palace_path: str,
    wing: str,
    room: str,
    n_results: int,
    collection_name: str,
    source_file: str = None,
    stop_words: frozenset = frozenset(),
    since_dt=None,
    before_dt=None,
) -> dict:
    try:
        backend_name = resolve_backend_name(palace_path)
    except BackendMismatchError as e:
        return _backend_mismatch_result(e)
    except KeyError as e:
        return _unknown_backend_result(e)
    if backend_name != "chroma":
        return _search_error_result(
            "vector_disabled fallback is Chroma-only",
            unsupported_capability="chroma_hnsw_fallback",
            backend=backend_name,
            hint="Disable vector_disabled for non-Chroma backends.",
        )
    return _bm25_only_via_sqlite(
        query,
        palace_path,
        wing=wing,
        room=room,
        source_file=source_file,
        n_results=n_results,
        collection_name=collection_name,
        stop_words=stop_words,
        since_dt=since_dt,
        before_dt=before_dt,
    )
