# Loaded into mempalace.mcp_server via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.mcp_server":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.mcp_server")


# ==================== KNOWLEDGE GRAPH ====================

# Max facts returned by a single kg_query response. A broad query (e.g. a hub
# entity with thousands of relationships) can otherwise return hundreds of
# thousands of characters and overflow the caller's context window. Override
# via MEMPALACE_KG_RESULT_CAP.
KG_RESULT_CAP = max(1, env_int("MEMPALACE_KG_RESULT_CAP", 100))


def _cap_facts(results: list, *, narrow_hint: str) -> tuple[list, Optional[str]]:
    """Cap a fact list to ``KG_RESULT_CAP``; return (kept, truncation_notice).

    Returns the full list unchanged (and ``None`` notice) when within the cap.
    Over the cap, returns the first ``KG_RESULT_CAP`` facts plus a notice the
    caller surfaces in the response so truncation is never silent.
    """
    if not isinstance(results, list) or len(results) <= KG_RESULT_CAP:
        return results, None
    omitted = len(results) - KG_RESULT_CAP
    notice = (
        f"{omitted} more fact(s) omitted (showing first {KG_RESULT_CAP} of "
        f"{len(results)}); {narrow_hint}"
    )
    return results[:KG_RESULT_CAP], notice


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
    total = len(results) if isinstance(results, list) else None
    narrow_hint = "narrow with as_of= or direction= to see the rest"
    # Cap before bucketing: the active / historical / future split and the flat
    # facts list are all views of the same rows, so capping only one of them
    # would leave the response as large as it was. One capped set feeds all four.
    facts, notice = _cap_facts(results, narrow_hint=narrow_hint)

    def build(rows: list, notice: Optional[str]) -> dict:
        if as_of is None:
            now_key = utc_now_z()
            active = []
            historical = []
            future = []
            for row in rows:
                bucket = _fact_interval_bucket(row, now_key)
                if bucket == "future":
                    future.append(row)
                elif bucket == "historical":
                    historical.append(row)
                else:
                    active.append(row)
        else:
            active = rows
            historical = []
            future = []
        payload = {
            "entity": entity,
            "as_of": as_of,
            "active_facts": active,
            "historical_facts": historical,
            "future_facts": future,
            "facts": rows,
            "count": len(rows),
        }
        if notice is not None:
            payload["total"] = total
            payload["truncated"] = True
            payload["truncation_notice"] = notice
        if results:
            # Resolve from every matched row, not just the rows that ship, so
            # trimming the response cannot change which entity it names.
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

    def fits(payload: dict) -> bool:
        return len(json.dumps(payload, indent=2, ensure_ascii=False)) <= MAX_RESPONSE_CHARS

    payload = build(facts, notice)
    if isinstance(facts, list) and facts and not fits(payload):
        # Each fact appears twice (in ``facts`` and in one bucket), so the
        # response-size backstop, which trims only the largest list, would
        # leave the lists and ``count`` disagreeing. Lower the fact count here
        # instead, before bucketing, so every list comes from the same rows.
        def size_notice(kept: int) -> str:
            return (
                f"{total - kept} more fact(s) omitted (showing first {kept} of {total}); "
                f"more would exceed the {MAX_RESPONSE_CHARS}-char response cap. {narrow_hint}"
            )

        best = build([], size_notice(0))
        lo, hi = 1, len(facts) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            trial = build(facts[:mid], size_notice(mid))
            if fits(trial):
                best = trial
                lo = mid + 1
            else:
                hi = mid - 1
        payload = best
    return payload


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
