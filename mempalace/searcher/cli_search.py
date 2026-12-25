# Loaded into mempalace.searcher via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.searcher":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.searcher")


def _print_search_results_bm25_only(
    query: str,
    palace_path: str,
    wing: str,
    room: str,
    n_results: int,
    stop_words: frozenset = frozenset(),
    since_dt=None,
    before_dt=None,
    max_distance=None,
) -> None:
    """CLI fallback printer for when HNSW divergence fences off vector search.

    Mirrors the vector-path output shape so users get lexical matches in
    the format they expect, plus a clear notice pointing at
    ``mempalace repair``. Replaces the silent SIGBUS users otherwise hit
    when the CLI called ``col.query()`` against a diverged segment.

    ``stop_words`` reaches the BM25 scorer here for the same reason
    :func:`_vector_disabled_search` forwards it on the MCP side: this path
    still ranks by BM25, so dropping the filter would rank a diverged
    palace by different rules than a healthy one.

    An active ``[since_dt, before_dt)`` window is forwarded to the BM25
    reader, which post-filters on it. A diverged index degrades the
    ranking; it must never widen the result set past the window the
    caller asked for.

    BM25-only hits carry no vector distance, so a ``max_distance`` cutoff
    cannot apply; a notice says so instead of dropping it silently.
    """
    result = _bm25_only_via_sqlite(
        query=query,
        palace_path=palace_path,
        wing=wing,
        room=room,
        n_results=n_results,
        stop_words=stop_words,
        since_dt=since_dt,
        before_dt=before_dt,
    )
    hits = result.get("results", [])

    print(
        "\n  NOTICE: vector search disabled — HNSW index has diverged from SQLite.\n"
        "          Showing BM25-only results. Run `mempalace repair` to restore "
        "vector search.\n"
    )
    if _has_distance_cutoff(max_distance):
        print("  NOTICE: --max-distance is ignored: BM25-only results have no vector distance.\n")
    print(f"{'=' * 60}")
    print(f'  Results for: "{query}"')
    if wing:
        print(f"  Wing: {wing}")
    if room:
        print(f"  Room: {room}")
    print(f"{'=' * 60}\n")

    if not hits:
        print(f'  No results found for: "{query}"')
        return

    for i, hit in enumerate(hits, 1):
        bm25 = hit.get("bm25_score", 0.0)
        wing_name = hit.get("wing", "?")
        room_name = hit.get("room", "?")
        source = Path(hit.get("source_file", "?")).name

        print(f"  [{i}] {wing_name} / {room_name}")
        print(f"      Source: {source}")
        _print_also_in(hit)
        print(f"      Match:  bm25={bm25}  (vector disabled)")
        print()
        for line in (hit.get("text", "") or "").strip().split("\n"):
            print(f"      {line}")
        print()
        print(f"  {'-' * 56}")

    print()


def _cli_hit_source(hit: dict):
    return (hit.get("metadata") or {}).get("source_file")


def _cli_hit_ref(hit: dict) -> dict:
    meta = hit.get("metadata") or {}
    source = meta.get("source_file")
    return {
        "source_file": Path(source).name if source else "?",
        "source_path": source,
        "wing": meta.get("wing"),
        "room": meta.get("room"),
        "chunk_index": meta.get("chunk_index"),
    }


def _print_also_in(hit: dict) -> None:
    """Name the other files holding this exact passage (folded copies)."""
    copies = hit.get("also_in") or []
    if not copies:
        return
    names = ", ".join(c.get("source_file") or "?" for c in copies[:5])
    more = f" and {len(copies) - 5} more" if len(copies) > 5 else ""
    print(f"      Also in: {names}{more}")


def _cli_ranked_hits(
    col, query, *, fetch, n_results, where, wing, room, window, metric, stop_words
):
    """``(hits, fetched, skipped)``: the top ``fetch`` drawers, re-ranked and
    folded, and how many bookkeeping rows the fetch held.

    ``hits`` is not cut to ``n_results``; the caller widens ``fetch`` when
    folded copies or skipped rows leave it short.
    """
    try:
        kwargs = {
            "query_texts": [query],
            # The window is a post-filter (ChromaDB can't range-compare
            # string metadata), and copies folded below free their slots,
            # so fetch a pool and trim back after both.
            "n_results": fetch,
            "include": ["documents", "metadatas", "distances"],
        }
        if where:
            kwargs["where"] = where
        results = _query_drawers_with_filter_fallback(col, kwargs, query, n_results, wing, room)
    except Exception as e:
        if _model_error_class(e) is not None:
            # The configured embedding function could not be built (C): the
            # message names the fix, so print it plainly.
            import sys

            print(f"mempalace: {e}", file=sys.stderr)
            raise SearchError(str(e)) from e
        print(f"\n  Search error: {e}")
        raise SearchError(f"Search error: {e}") from e

    docs = _first_or_empty(results, "documents")
    metas = _first_or_empty(results, "metadatas")
    dists = _first_or_empty(results, "distances")
    fetched = len(docs)
    if window is not None:
        # Keep the whole in-window pool: the hybrid re-rank must see every
        # survivor before the display cut, or a BM25-strong drawer deep in the
        # pool could never surface.
        kept = [
            (doc, meta, dist)
            for doc, meta, dist in zip(docs, metas, dists)
            if filed_at_in_window((meta or {}).get("filed_at"), *window)
        ]
        docs = [k[0] for k in kept]
        metas = [k[1] for k in kept]
        dists = [k[2] for k in kept]

    # Pure-cosine retrieval on the CLI path was missing lexical matches: a
    # drawer whose text contains every query term can still score distance
    # >= 1.0 when it is a mechanical artifact (directory listing, diff, log
    # fragment). Hybridize with BM25 as `mempalace_search` does.
    hits = [
        {"text": doc or "", "distance": float(dist), "metadata": meta or {}}
        for doc, meta, dist in zip(docs, metas, dists)
        if not is_bookkeeping(meta)
    ]
    # Bookkeeping rows held slots in the fetch, so the caller widens for them too.
    skipped = len(docs) - len(hits)
    try:
        vector_weight, bm25_weight, fusion = _resolve_hybrid_rank_settings()
    except InvalidHybridRankFusionError as e:
        import sys

        print(f"mempalace: {e}", file=sys.stderr)
        raise SearchError(str(e)) from e
    hits = _hybrid_rank(
        hits,
        query,
        vector_weight=vector_weight,
        bm25_weight=bm25_weight,
        fusion=fusion,
        metric=metric,
        stop_words=stop_words,
    )
    return _fold_copies_across_sources(hits, _cli_hit_source, _cli_hit_ref), fetched, skipped


def _cli_distance_cutoff(hits, max_distance, metric):
    """``(kept, dropped)``: ``hits`` without those past ``max_distance``."""
    if not _has_distance_cutoff(max_distance):
        return hits, 0
    kept = [h for h in hits if not _beyond_max_distance(h["distance"], max_distance, metric)]
    return kept, len(hits) - len(kept)


def _print_no_cli_results(query, max_distance, dropped) -> None:
    if dropped:
        print(
            f'\n  No results within --max-distance {max_distance} for: "{query}" '
            f"({dropped} weaker match(es) dropped)"
        )
    else:
        print(f'\n  No results found for: "{query}"')


def _raise_cli_search_error(result: dict) -> None:
    """Print a ``search_memories`` error the way the CLI does, then raise."""
    if result.get("error_class"):
        # A model error: the details carry the explanation and the fix.
        import sys

        print(f"mempalace: {result['details']}", file=sys.stderr)
    else:
        print(result["error"])
        if result.get("hint"):
            print(f"  {result['hint']}")
    raise SearchError(result["error"])


def _cli_strategy_hits(strategy, query, palace_path, *, max_distance, **scope):
    """``(hits, dropped)`` for a ``union`` or ``lexical`` CLI search.

    Both run through ``search_memories``, so the CLI returns what the MCP tool
    returns for the same strategy; only the hit shape changes for printing.
    """
    result = search_memories(
        query,
        palace_path,
        max_distance=max_distance,
        candidate_strategy=strategy,
        **scope,
    )
    if result.get("error"):
        _raise_cli_search_error(result)
    if result.get("candidate_strategy_fallback"):
        print("\n  NOTICE: the keyword lookup failed; these are vector results only.")
    if strategy == "lexical" and _has_distance_cutoff(max_distance):
        print("\n  NOTICE: --max-distance is ignored: keyword results have no vector distance.")
    short = len(result["results"]) < scope["n_results"]
    if short and result.get("date_filter_pool_truncated"):
        print(
            "\n  NOTICE: only the best matches were checked against the dates, so more drawers"
            "\n  in this period may match. A higher --results may find them."
        )
    hits = [
        {
            "text": hit["text"],
            "distance": hit.get("distance"),
            "bm25_score": hit.get("bm25_score", 0.0),
            "metadata": {
                "source_file": hit.get("source_path") or "?",
                "wing": hit["wing"],
                "room": hit["room"],
            },
            "also_in": hit.get("also_in"),
        }
        for hit in result["results"]
    ]
    return hits, result.get("filtered_by_max_distance", 0)


def search(
    query: str,
    palace_path: str,
    wing: str = None,
    room: str = None,
    n_results: int = 5,
    since: str = None,
    before: str = None,
    collection=None,
    include_media: bool = False,
    query_task: str = "search",
    max_distance: float = None,
    candidate_strategy: str = None,
):
    """
    Search the palace. Returns verbatim drawer content.
    Optionally filter by wing (project) or room (aspect), and/or narrow to
    drawers whose ``filed_at`` falls in the ``[since, before)`` window —
    same semantics as ``search_memories``/``list_drawers``.

    ``max_distance`` drops hits further than it on the cosine scale, the
    same cutoff ``search_memories`` applies; ``None``, ``0`` or a negative
    value applies none. The BM25-only fallback has no vector distance, so
    it ignores the cutoff and says so.

    ``candidate_strategy`` is ``"vector"``, ``"union"`` or ``"lexical"``, as in
    ``search_memories``; when omitted, the configured
    ``search_candidate_strategy`` decides.
    """
    _validate_candidate_strategy(candidate_strategy)
    if include_media or query_task != "search":
        if candidate_strategy not in (None, "vector"):
            message = "--strategy cannot be combined with --include-media or --query-task"
            print(message)
            raise SearchError(message)
        result = search_memories(
            query,
            palace_path,
            wing=wing,
            room=room,
            n_results=n_results,
            since=since,
            before=before,
            include_media=include_media,
            query_task=query_task,
            max_distance=max_distance,
        )
        if result.get("error"):
            _raise_cli_search_error(result)
        for index, hit in enumerate(result["results"], 1):
            kind = hit.get("media_type") or "text/code"
            print(f"{index}. [{kind}] {hit['source_file']}  similarity={hit['similarity']:.3f}")
            print(f"   {hit['source_path']}")
            if hit.get("result_type") == "asset":
                if not hit.get("available"):
                    print("   File is missing; the indexed reference is retained.")
                if hit.get("drawer_id"):
                    print(f"   Related drawer: {hit['drawer_id']}")
            else:
                print(hit["text"])
        if not result["results"]:
            print("No results found.")
        return None
    candidate_strategy, setting_error = _resolve_candidate_strategy(candidate_strategy)
    if setting_error:
        import sys

        print(f"mempalace: {setting_error['error']}", file=sys.stderr)
        raise SearchError(setting_error["error"])
    # Resolved before the fence below: both exits from this function rank by
    # BM25, so the filter has to be in hand on either branch.
    stop_words = _resolve_stop_words(None)

    # Parse the window before probing the palace: an inverted or malformed
    # bound is a caller error and must raise identically whether or not the
    # index turns out to be diverged.
    try:
        since_dt, before_dt = parse_window(since, before)
    except ValueError as e:
        print(f"\n  {e}")
        raise SearchError(str(e)) from e
    date_window_active = since_dt is not None or before_dt is not None

    # Probe a Chroma palace before get_collection(). Opening the client can
    # load native index state, and embedder-identity enforcement may call
    # collection.count(); both happen before the old query-only guard and can
    # hit the same native crash. Non-Chroma backends never use Chroma's HNSW
    # files or sqlite-specific fallback and proceed normally.
    col = collection
    if col is None:
        try:
            backend_name = resolve_backend_name(palace_path)
        except (BackendMismatchError, KeyError):
            # Preserve _open_collection_or_explain's state-specific diagnostics
            # for mixed artifacts and unknown backend selections. This probe is
            # only an early Chroma safety fence; it must not become a second,
            # less-helpful backend validation path.
            backend_name = None

        if backend_name == "chroma" and _hnsw_capacity_diverged(palace_path):
            return _print_search_results_bm25_only(
                query,
                palace_path,
                wing,
                room,
                n_results,
                stop_words=stop_words,
                since_dt=since_dt,
                before_dt=before_dt,
                max_distance=max_distance,
            )

        opener = get_collection
        if candidate_strategy == "lexical":
            # Keyword search uses no vectors, so the embedder does not matter.
            opener = functools.partial(get_collection, _skip_identity_check=True)
        col = _open_collection_or_explain(palace_path, opener=opener, read_only=True)
        if col is None:
            if not os.path.isdir(palace_path):
                raise SearchError(f"No palace found at {palace_path}")
            raise SearchError(f"No palace database at {palace_path}")

    # Alert the user if this palace predates hnsw:space=cosine being set on
    # creation — their similarity scores will be junk until they run repair.
    if candidate_strategy != "lexical":
        _warn_if_legacy_metric(col)

    header = {
        "wing": wing,
        "room": room,
        "since": since,
        "before": before,
        "max_distance": max_distance,
    }
    if candidate_strategy != "vector":
        hits, dropped = _cli_strategy_hits(
            candidate_strategy, query, palace_path, n_results=n_results, **header
        )
        return _print_cli_results(
            query, hits, dropped=dropped, metric=_metric_for_collection(col), **header
        )

    where = build_where_filter(wing, room, col=col)

    metric = _metric_for_collection(col)
    fetch = _candidate_pool_size(n_results, date_window_active)
    while True:
        hits, fetched, skipped = _cli_ranked_hits(
            col,
            query,
            fetch=fetch,
            n_results=n_results,
            where=where,
            wing=wing,
            room=room,
            window=(since_dt, before_dt) if date_window_active else None,
            metric=metric,
            stop_words=stop_words,
        )
        # Folded copies or skipped bookkeeping rows can leave the page short
        # while the fetch came back full, so more candidates exist: widen, as
        # search_memories does.
        if (
            len(hits) >= n_results
            or fetched < fetch
            or fetch >= _MAX_FOLD_POOL
            or not (skipped or any(hit.get("also_in") for hit in hits))
        ):
            break
        fetch = min(fetch * 4, _MAX_FOLD_POOL)
    # Cut before the display limit so a weak match never takes a slot. The
    # pool is nearest-first, so widening it could only add hits past the cutoff.
    hits, dropped = _cli_distance_cutoff(hits, max_distance, metric)
    return _print_cli_results(query, hits[:n_results], dropped=dropped, metric=metric, **header)


def _print_cli_results(
    query, hits, *, dropped, metric, wing, room, since, before, max_distance
) -> None:
    if not hits:
        _print_no_cli_results(query, max_distance, dropped)
        return None

    print(f"\n{'=' * 60}")
    print(f'  Results for: "{query}"')
    if wing:
        print(f"  Wing: {wing}")
    if room:
        print(f"  Room: {room}")
    if since:
        print(f"  Since: {since}")
    if before:
        print(f"  Before: {before}")
    if dropped:
        print(f"  Max distance: {max_distance} ({dropped} weaker match(es) dropped)")
    print(f"{'=' * 60}\n")

    for i, hit in enumerate(hits, 1):
        match = f"bm25={hit.get('bm25_score', 0.0)}"
        if hit["distance"] is not None:
            vec_sim = round(_distance_to_similarity(hit["distance"], metric), 3)
            match = f"{metric}_sim={vec_sim}  {match}"
        meta = hit["metadata"]
        source = Path(meta.get("source_file", "?")).name
        wing_name = meta.get("wing", "?")
        room_name = meta.get("room", "?")

        print(f"  [{i}] {wing_name} / {room_name}")
        print(f"      Source: {source}")
        _print_also_in(hit)
        print(f"      Match:  {match}")
        print()
        # Print the verbatim text, indented
        for line in hit["text"].strip().split("\n"):
            print(f"      {line}")
        print()
        print(f"  {'-' * 56}")

    print()
