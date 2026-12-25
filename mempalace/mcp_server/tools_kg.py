# Loaded into mempalace.mcp_server via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.mcp_server":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.mcp_server")


# ==================== KNOWLEDGE GRAPH ====================


def _temporal_bound_key(value, *, end: bool = False) -> Optional[str]:
    if not value:
        return None
    text = str(value)
    if "T" in text:
        return text
    return f"{text}T23:59:59Z" if end else f"{text}T00:00:00Z"


def _fact_interval_bucket(row: dict, now_key: str) -> str:
    start_key = _temporal_bound_key(row.get("valid_from"), end=False)
    end_key = _temporal_bound_key(row.get("valid_to"), end=True)
    if start_key and start_key > now_key:
        return "future"
    if end_key and end_key < now_key:
        return "historical"
    return "active"


def tool_kg_query(entity: str, as_of: str = None, direction: str = "both"):
    """Query the knowledge graph for an entity's relationships."""
    try:
        entity = sanitize_kg_lookup(entity, "entity")
        as_of = sanitize_iso_temporal(as_of, "as_of")
    except ValueError as e:
        return {"error": str(e)}

    if direction not in ("outgoing", "incoming", "both"):
        return {"error": "direction must be 'outgoing', 'incoming', or 'both'"}

    results = _call_kg(
        lambda kg: kg.query_entity(entity, as_of=as_of, direction=direction), read=True
    )
    if as_of is None:
        now_key = utc_now_z()
        active = []
        historical = []
        future = []
        for row in results:
            bucket = _fact_interval_bucket(row, now_key)
            if bucket == "future":
                future.append(row)
            elif bucket == "historical":
                historical.append(row)
            else:
                active.append(row)
    else:
        active = results
        historical = []
        future = []
    payload = {
        "entity": entity,
        "as_of": as_of,
        "active_facts": active,
        "historical_facts": historical,
        "future_facts": future,
        "facts": results,
        "count": len(results),
    }
    if results:
        resolved_names = {
            r.get("subject") if r.get("direction") == "outgoing" else r.get("object")
            for r in results
        }
        resolved_names.discard(None)
        if len(resolved_names) == 1:
            resolved = next(iter(resolved_names))
            if resolved != entity:
                payload["resolved_from"] = entity
                payload["entity"] = resolved
    else:
        candidates = _call_kg(lambda kg: kg.find_entity_candidates(entity), read=True)
        if candidates:
            payload["candidates"] = candidates
    return _with_kg_notice(payload)


def tool_kg_add(
    subject: str,
    predicate: str,
    object: str,
    valid_from: str = None,
    valid_to: str = None,
    source_closet: str = None,
    source_file: str = None,
    source_drawer_id: str = None,
):
    """Add a relationship to the knowledge graph.

    All temporal and provenance fields are optional. ``valid_to`` lets callers
    backfill historical facts with a known end date/time in a single call
    instead of a separate ``kg_invalidate`` call.

    Temporal values accept either ``YYYY-MM-DD`` or canonical UTC datetimes in
    the form ``YYYY-MM-DDTHH:MM:SSZ``.
    """
    try:
        subject = sanitize_kg_value(subject, "subject")
        predicate = sanitize_name(predicate, "predicate")
        object = sanitize_kg_value(object, "object")
        valid_from = sanitize_iso_temporal(valid_from, "valid_from")
        valid_to = sanitize_iso_temporal(valid_to, "valid_to")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    _wal_log(
        "kg_add",
        {
            "subject": subject,
            "predicate": predicate,
            "object": object,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "source_closet": source_closet,
            "source_file": source_file,
            "source_drawer_id": source_drawer_id,
        },
    )

    try:
        triple_id = _call_kg(
            lambda kg: kg.add_triple(
                subject,
                predicate,
                object,
                valid_from=valid_from,
                valid_to=valid_to,
                source_closet=source_closet,
                source_file=source_file,
                source_drawer_id=source_drawer_id,
            )
        )
    except Exception as e:
        # Preserve the dispatcher-visible exception contract (tool_kg_add lets
        # KG write errors bubble through _call_kg, which the MCP dispatcher
        # turns into a -32000 response with context). Record the intent's
        # outcome in the WAL before re-raising so the audit trail shows the
        # error instead of a bare ``result: null``.
        _wal_result("kg_add", {"success": False, "error": str(e)})
        raise
    outcome = {
        "success": True,
        "triple_id": triple_id,
        "fact": f"{subject} → {predicate} → {object}",
    }
    _wal_result("kg_add", outcome)
    return _with_kg_notice(outcome)


def tool_kg_invalidate(subject: str, predicate: str, object: str, ended: str = None):
    """Mark a fact as no longer true.

    Returns the actual ``ended`` date/time that was stored. When the caller
    omits ``ended``, the underlying graph stamps ``date.today()`` and the
    response reflects that resolved value.

    ``matched`` is the number of active facts that were ended. If no active
    fact matches, the call fails with ``success: False`` and ``matched: 0``
    instead of reporting a fact as ended when nothing changed.

    Temporal values accept either ``YYYY-MM-DD`` or canonical UTC datetimes in
    the form ``YYYY-MM-DDTHH:MM:SSZ``.
    """
    try:
        subject = sanitize_kg_lookup(subject, "subject")
        predicate = sanitize_name(predicate, "predicate")
        object = sanitize_kg_lookup(object, "object")
        ended = sanitize_iso_temporal(ended, "ended")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    resolved_ended = ended or date.today().isoformat()

    _wal_log(
        "kg_invalidate",
        {
            "subject": subject,
            "predicate": predicate,
            "object": object,
            "ended": resolved_ended,
        },
    )

    # The intent entry above is written before the graph knows whether any
    # active fact matches. The outcome entry below is what tells a WAL reader
    # that an invalidate matched nothing (or raised) and changed no row.
    try:
        matched = _call_kg(
            lambda kg: kg.invalidate(subject, predicate, object, ended=resolved_ended)
        )
    except Exception as e:
        _wal_result("kg_invalidate", {"success": False, "error": str(e)})
        raise
    matched = int(matched or 0)
    if matched == 0:
        outcome = {
            "success": False,
            "error": (
                f"no active fact matched {subject!r} -> {predicate!r} -> {object!r}; "
                "nothing was invalidated"
            ),
            "matched": 0,
        }
        _wal_result("kg_invalidate", outcome)
        return outcome
    outcome = {
        "success": True,
        "fact": f"{subject} → {predicate} → {object}",
        "ended": resolved_ended,
        "matched": matched,
    }
    _wal_result("kg_invalidate", outcome)
    return _with_kg_notice(outcome)


def tool_kg_supersede(
    subject: str,
    predicate: str,
    old_object: str,
    new_object: str,
    at: str = None,
):
    """Atomically replace one fact with another at a single shared boundary.

    Closes ``(subject, predicate, old_object)`` and opens
    ``(subject, predicate, new_object)`` at one shared instant, so a
    point-in-time query at the boundary returns only the new value. Use this
    instead of a separate ``kg_invalidate`` + ``kg_add`` when a single-valued
    fact changes (e.g. a model, employer, or address changes).

    ``at`` accepts ``YYYY-MM-DD`` or a canonical UTC datetime
    (``YYYY-MM-DDTHH:MM:SSZ``) and defaults to the current UTC instant.
    """
    try:
        subject = sanitize_kg_lookup(subject, "subject")
        predicate = sanitize_name(predicate, "predicate")
        old_object = sanitize_kg_lookup(old_object, "old_object")
        new_object = sanitize_kg_value(new_object, "new_object")
        at = sanitize_iso_temporal(at, "at")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    _wal_log(
        "kg_supersede",
        {
            "subject": subject,
            "predicate": predicate,
            "old_object": old_object,
            "new_object": new_object,
            "at": at,
        },
    )

    # Domain ValueErrors from kg.supersede (e.g. inverted boundary) are left to
    # bubble to the dispatcher, matching tool_kg_add / tool_kg_invalidate: the
    # -32000 response carries error_class + message in error.data. Only input
    # sanitization above returns the {success: False} envelope.
    triple_id = _call_kg(lambda kg: kg.supersede(subject, predicate, old_object, new_object, at=at))
    return _with_kg_notice(
        {
            "success": True,
            "triple_id": triple_id,
            "fact": f"{subject} → {predicate} → {new_object}",
            "superseded": old_object,
        }
    )


def tool_kg_timeline(entity: str = None, limit: int = 100, offset: int = 0):
    """Get chronological timeline of facts, optionally for one entity.

    Paginated with ``limit``/``offset`` following the ``tool_list_drawers``
    convention; defaults match the historical behavior (first 100 facts).
    """
    limit = max(1, min(limit, _MAX_RESULTS))
    offset = max(0, offset)
    if entity is not None:
        try:
            entity = sanitize_kg_lookup(entity, "entity")
        except ValueError as e:
            return {"error": str(e)}

    def _query(kg):
        return {
            "timeline": kg.timeline(entity, limit=limit, offset=offset),
            "total": kg.timeline_total(entity),
        }

    result = _call_kg(_query, read=True)
    return _with_kg_notice(
        {
            "entity": entity or "all",
            "timeline": result["timeline"],
            "count": len(result["timeline"]),
            "total": result["total"],
            "offset": offset,
            "limit": limit,
        }
    )


def tool_kg_stats():
    """Knowledge graph overview: entities, triples, relationship types."""
    return _with_kg_notice(_call_kg(lambda kg: kg.stats(), read=True))


_KG_WING_LINKS_ID_BATCH = 250


def tool_kg_wing_links(limit: int = 40):
    """Area-to-area links derived from the knowledge graph: two wings are linked
    when they share (or are related through) the same ENTITY. A stronger signal
    than a shared room *name*: the connection is what the memories are about.

    Weighted by specificity: an entity that appears in many wings contributes
    little (it links everything, so it means little); one shared by just two
    wings counts full. Only facts with drawer provenance (source_drawer_id) can
    be placed in a wing, so pre-provenance facts don't participate.
    """
    import math

    limit = max(1, min(int(limit or 40), 200))
    triples = _call_kg(lambda kg: kg.current_triples_with_source(), read=True)
    if not triples:
        return _with_kg_notice({"links": [], "count": 0})

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    # drawer_id -> wing, fetched only for the drawers the graph cites rather
    # than paging the whole collection. A drawer above ``chunk_size`` has no row
    # under its logical id, only ``<id>_chunk_NNNNNN`` rows that all carry the
    # drawer's wing, so its first chunk is asked for as well.
    drawer_ids = sorted({did for _, _, did in triples})
    d2w = {}
    for i in range(0, len(drawer_ids), _KG_WING_LINKS_ID_BATCH):
        cited = drawer_ids[i : i + _KG_WING_LINKS_ID_BATCH]
        # A fact can cite a drawer and its first chunk, so drop repeated ids.
        lookup = list(dict.fromkeys(cited + [f"{did}_chunk_000000" for did in cited]))
        batch = col.get(ids=lookup, include=["metadatas"])
        ids = batch.get("ids") or []
        metas = batch.get("metadatas") or []
        for j, row_id in enumerate(ids):
            meta = _safe_meta(metas[j] if j < len(metas) else None)
            wing = meta.get("wing")
            if wing:
                d2w[row_id] = wing
                parent = _logical_parent_id(meta)
                if parent:
                    d2w[parent] = wing

    # entity -> set(wings it is mentioned in)
    ent_wings = {}
    for subj, obj, did in triples:
        wing = d2w.get(did)
        if not wing:
            continue
        for ent in (subj, obj):
            if ent:
                ent_wings.setdefault(ent, set()).add(wing)

    pair_w = {}
    pair_ent = {}
    for ent, wings in ent_wings.items():
        n = len(wings)
        if n < 2:
            continue
        contrib = 1.0 / math.log2(1 + n)  # specificity down-weight
        ws = sorted(wings)
        for i in range(len(ws)):
            for j in range(i + 1, len(ws)):
                key = (ws[i], ws[j])
                pair_w[key] = pair_w.get(key, 0.0) + contrib
                prev = pair_ent.get(key)
                if prev is None or n < prev[1] or (n == prev[1] and ent < prev[0]):
                    pair_ent[key] = (ent, n)  # most-specific shared entity = label

    links = [
        {"a": a, "b": b, "weight": round(w, 3), "entity": pair_ent[(a, b)][0]}
        for (a, b), w in pair_w.items()
    ]
    links.sort(key=lambda link: (-link["weight"], link["a"], link["b"]))
    return _with_kg_notice({"links": links[:limit], "count": len(links)})
