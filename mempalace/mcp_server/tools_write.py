# Loaded into mempalace.mcp_server via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.mcp_server":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.mcp_server")


# ==================== WRITE TOOLS ====================


def _chroma_field(result, name, default=None):
    if result is None:
        return default
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


def _chunk_index(meta):
    try:
        return int((meta or {}).get("chunk_index", 0))
    except (TypeError, ValueError):
        return 0


def _response_safe_meta(meta):
    safe_meta = dict(_safe_meta(meta))
    if not safe_meta.get("last_modified") and safe_meta.get("filed_at"):
        safe_meta["last_modified"] = safe_meta["filed_at"]
    if safe_meta.get("source_file"):
        safe_meta["source_file"] = Path(safe_meta["source_file"]).name
    # ``source_dir_ino`` is bookkeeping for ``sync``, which reads the metadata
    # directly. It says nothing a caller can use and it describes the host's
    # filesystem, which is the same reason the path above is cut to its name.
    # It comes off the copy made above, never the record: ``_safe_meta`` hands
    # back the caller's own dict, and popping the field from a record a writer
    # still holds would drop it from whatever that writer filed next. No caller
    # passes a record it goes on to write through here today.
    safe_meta.pop("source_dir_ino", None)
    return safe_meta


def _content_preview(content):
    return content[:200] + "..." if len(content) > 200 else content


def _single_drawer_record(col, drawer_id: str):
    result = col.get(ids=[drawer_id], include=["documents", "metadatas"])
    ids = _chroma_field(result, "ids", []) or []
    if not ids:
        return None

    docs = _chroma_field(result, "documents", []) or []
    metas = _chroma_field(result, "metadatas", []) or []
    doc = docs[0] if docs else ""
    meta = _safe_meta(metas[0] if metas else {})

    return {
        "drawer_id": ids[0],
        "ids": [ids[0]],
        "documents": [doc or ""],
        "metadatas": [meta],
        "content": doc or "",
        "metadata": meta,
        "chunked": False,
    }


# Two write paths stamp the logical-group id under different keys:
# ``tool_add_drawer`` chunks carry ``parent_drawer_id`` while
# ``tool_diary_write`` chunks carry ``parent_entry_id``. Both mean the same
# thing -- "physical chunk of this logical drawer" -- so every read path must
# resolve either one, or the id a write path hands back is unusable with
# get/update/delete. New diary writes stamp both keys; the read paths below
# still accept the ``parent_entry_id``-only shape that older palaces hold.
_PARENT_ID_KEYS = ("parent_drawer_id", "parent_entry_id")


def _logical_parent_id(meta):
    """Return the logical-group id from chunk metadata, whichever key holds it.

    Returns ``None`` for rows that are not chunks of a larger drawer.
    """
    for key in _PARENT_ID_KEYS:
        value = (meta or {}).get(key)
        if value:
            return value
    return None


def _logical_parent_where(drawer_id: str) -> dict:
    """Chroma ``where`` matching every chunk of ``drawer_id`` under either key.

    A chunk carrying both keys (current diary writes) matches both
    branches of the ``$or`` but is still returned once -- Chroma dedupes by
    physical id -- so the joined content never repeats a chunk.
    """
    return {"$or": [{key: drawer_id} for key in _PARENT_ID_KEYS]}


def _logical_chunk_group(col, drawer_id: str):
    try:
        result = col.get(
            where=_logical_parent_where(drawer_id),
            include=["documents", "metadatas"],
        )
    except Exception:
        logger.debug("chunk group lookup failed for %s", drawer_id, exc_info=True)
        return None

    return _chunk_group_record(drawer_id, _rows_from_get(result))


def _rows_from_get(result):
    """Normalize a collection ``get`` into ``(index, id, doc, meta)`` rows."""
    ids = _chroma_field(result, "ids", []) or []
    docs = _chroma_field(result, "documents", []) or []
    metas = _chroma_field(result, "metadatas", []) or []
    rows = []
    for idx, chunk_id in enumerate(ids):
        doc = docs[idx] if idx < len(docs) else ""
        meta = _safe_meta(metas[idx] if idx < len(metas) else {})
        rows.append((_chunk_index(meta), chunk_id, doc or "", meta))
    return rows


def _chunk_group_record(drawer_id, rows):
    """Build one logical-group record from ``(index, id, doc, meta)`` rows."""
    if not rows:
        return None
    rows.sort(key=lambda row: (row[0], row[1]))
    chunk_ids = [row[1] for row in rows]
    chunk_docs = [row[2] for row in rows]
    chunk_metas = [row[3] for row in rows]
    first_meta = chunk_metas[0] if chunk_metas else {}
    return {
        "drawer_id": drawer_id,
        "ids": chunk_ids,
        "documents": chunk_docs,
        "metadatas": chunk_metas,
        "content": "".join(chunk_docs),
        "metadata": first_meta,
        "chunked": True,
    }


def _single_record(drawer_id, doc, meta):
    """Build the one-row record ``_single_drawer_record`` returns."""
    doc = doc or ""
    meta = _safe_meta(meta)
    return {
        "drawer_id": drawer_id,
        "ids": [drawer_id],
        "documents": [doc],
        "metadatas": [meta],
        "content": doc,
        "metadata": meta,
        "chunked": False,
    }


def _sqlite_logical_drawer_record(drawer_id: str):
    """Resolve a configured Chroma drawer without opening its collection.

    Missing rows and unsupported SQLite state retain the collection fallback.
    Both readers use the same record builders for physical and logical IDs.
    """
    if not isinstance(drawer_id, str) or not drawer_id or not _is_chroma_backend():
        return None
    try:
        from ..backends.chroma_sqlite import sqlite_drawer_rows

        result = sqlite_drawer_rows(
            _config.palace_path, _config.collection_name, drawer_id=drawer_id
        )
        if result is None:
            return None
        is_direct, rows = result
        if not rows:
            return None
        if is_direct:
            physical_id, doc, meta = rows[0]
            return _single_record(physical_id, doc, meta)
        return _chunk_group_record(
            drawer_id,
            [
                (_chunk_index(_safe_meta(meta)), physical_id, doc or "", _safe_meta(meta))
                for physical_id, doc, meta in rows
            ],
        )
    except Exception:
        logger.debug("sqlite drawer lookup failed; falling back", exc_info=True)
        return None


def _collection_logical_drawer_record(col, drawer_id: str):
    """Resolve a drawer through the original collection lookup path."""
    direct = _single_drawer_record(col, drawer_id)
    if direct is not None:
        return direct
    return _logical_chunk_group(col, drawer_id)


def _logical_drawer_record(col, drawer_id: str):
    record = _sqlite_logical_drawer_record(drawer_id)
    if record is not None:
        return record
    return _collection_logical_drawer_record(col, drawer_id)


def _bulk_drawer_records(col, drawer_ids):
    """Resolve many ids with one direct read and, if needed, one group read.

    A row returned by the direct read wins, so a physical chunk id stays
    that one row. Ids with no row are matched together on either parent
    key and assembled the same way as ``_logical_chunk_group``. An id that
    matches neither read is absent. The caller keeps input order.
    """
    unique = list(
        dict.fromkeys(drawer_id for drawer_id in drawer_ids if isinstance(drawer_id, str))
    )
    if not unique:
        return {}

    found = {}
    for _index, chunk_id, doc, meta in _rows_from_get(
        col.get(ids=unique, include=["documents", "metadatas"])
    ):
        found[chunk_id] = _single_record(chunk_id, doc, meta)

    missing = [drawer_id for drawer_id in unique if drawer_id not in found]
    if not missing:
        return found

    requested = set(missing)
    grouped = {drawer_id: [] for drawer_id in missing}
    seen = {drawer_id: set() for drawer_id in missing}
    try:
        group_rows = _rows_from_get(
            col.get(
                where={"$or": [{key: {"$in": missing}} for key in _PARENT_ID_KEYS]},
                include=["documents", "metadatas"],
            )
        )
    except Exception:
        logger.debug("bulk chunk group lookup failed", exc_info=True)
        return found

    for row in group_rows:
        meta = row[3]
        parents = []
        for key in _PARENT_ID_KEYS:
            value = meta.get(key)
            if value in requested and value not in parents:
                parents.append(value)
        for parent in parents:
            if row[1] in seen[parent]:
                continue
            seen[parent].add(row[1])
            grouped[parent].append(row)

    for drawer_id, rows in grouped.items():
        record = _chunk_group_record(drawer_id, rows)
        if record is not None:
            found[drawer_id] = record
    return found


def _drawer_payload(record):
    safe_meta = _response_safe_meta(record["metadata"])

    payload = {
        "drawer_id": record["drawer_id"],
        "content": record["content"],
        "wing": safe_meta.get("wing", ""),
        "room": safe_meta.get("room", ""),
        "metadata": safe_meta,
    }

    if record.get("chunked"):
        payload["chunks"] = len(record["ids"])
        payload["chunk_ids"] = record["ids"]
        payload["metadata"]["chunks"] = len(record["ids"])
        payload["metadata"]["chunk_ids"] = record["ids"]

    return payload


def _fetch_drawer_rows(col, where=None, page_size: int = 1000, include=None):
    include = include or ["documents", "metadatas"]
    ids = []
    documents = []
    metadatas = []
    offset = 0
    want_docs = "documents" in include
    want_meta = "metadatas" in include

    # Let the backend walk its own cursor once: the offset loop below
    # is O(n^2) on backends whose get(limit=, offset=) re-scans from the start,
    # the same trap _fetch_all_metadata() avoids through get_all_metadata().
    from ..backends.base import BaseCollection

    if isinstance(col, BaseCollection):
        result = col.get_all_rows(where=where, include=include)
        ids = list(_chroma_field(result, "ids", []) or [])
        all_docs = _chroma_field(result, "documents", []) or []
        all_metas = _chroma_field(result, "metadatas", []) or []
        for idx in range(len(ids)):
            documents.append(all_docs[idx] if want_docs and idx < len(all_docs) else "")
            metadatas.append(all_metas[idx] if want_meta and idx < len(all_metas) else {})
        return ids, documents, metadatas

    while True:
        kwargs = {
            "include": include,
            "limit": page_size,
            "offset": offset,
        }
        if where:
            kwargs["where"] = where

        result = col.get(**kwargs)
        batch_ids = _chroma_field(result, "ids", []) or []
        if not batch_ids:
            break

        batch_docs = _chroma_field(result, "documents", []) or []
        batch_metas = _chroma_field(result, "metadatas", []) or []

        ids.extend(batch_ids)

        for idx in range(len(batch_ids)):
            documents.append(batch_docs[idx] if want_docs and idx < len(batch_docs) else "")
            metadatas.append(batch_metas[idx] if want_meta and idx < len(batch_metas) else {})

        offset += len(batch_ids)
        if len(batch_ids) < page_size:
            break

    return ids, documents, metadatas


def _page_physical_ids(page: list) -> list:
    """The physical row ids backing one page of logical drawers."""
    physical_ids = []
    for drawer in page:
        chunk_ids = drawer.get("chunk_ids") or (drawer.get("metadata") or {}).get("chunk_ids")
        if chunk_ids:
            physical_ids.extend(chunk_ids)
        else:
            physical_ids.append(drawer["drawer_id"])
    return physical_ids


def _apply_drawer_previews(page: list, docs_by_id: dict, *, include_content: bool = False) -> None:
    """Set ``content_preview`` (and optionally full ``content``) from ``{id: document}``."""
    for drawer in page:
        chunk_ids = drawer.get("chunk_ids") or (drawer.get("metadata") or {}).get("chunk_ids")
        if chunk_ids:
            content = "".join(docs_by_id.get(cid, "") for cid in chunk_ids)
        else:
            content = docs_by_id.get(drawer["drawer_id"], "")
        drawer["content_preview"] = _content_preview(content)
        if include_content:
            drawer["content"] = content
            drawer["total_chars"] = len(content)


def _fill_drawer_previews(col, page: list, *, include_content: bool = False) -> None:
    """Hydrate ``content_preview`` for a page of logical drawers only."""
    physical_ids = _page_physical_ids(page)
    if not physical_ids:
        return
    result = col.get(ids=physical_ids, include=["documents"])
    ids = _chroma_field(result, "ids", []) or []
    docs = _chroma_field(result, "documents", []) or []
    docs_by_id = {doc_id: (docs[i] if i < len(docs) else "") or "" for i, doc_id in enumerate(ids)}
    _apply_drawer_previews(page, docs_by_id, include_content=include_content)


def _fill_drawer_previews_from_sqlite(
    page: list, *, connection=None, include_content: bool = False
) -> bool:
    """Same, reading the page's documents straight from ``chroma.sqlite3``.

    The list itself is answered from metadata only — joining documents into
    that scan would pull the palace's entire verbatim text into memory to
    render one page. This fetches just the rows on screen.
    """
    physical_ids = _page_physical_ids(page)
    if not physical_ids:
        return True
    from ..backends.chroma_sqlite import sqlite_documents_for_ids

    docs_by_id = sqlite_documents_for_ids(
        _config.palace_path, _config.collection_name, physical_ids, _connection=connection
    )
    if docs_by_id is None:
        return False
    _apply_drawer_previews(page, docs_by_id, include_content=include_content)
    return True


def _collapse_drawer_rows(ids, documents, metadatas):
    groups = {}
    singles = []

    for idx, drawer_id in enumerate(ids):
        doc = documents[idx] if idx < len(documents) else ""
        meta = _safe_meta(metadatas[idx] if idx < len(metadatas) else {})
        parent_id = _logical_parent_id(meta)

        if parent_id:
            groups.setdefault(parent_id, []).append(
                (_chunk_index(meta), drawer_id, doc or "", meta)
            )
        else:
            singles.append((drawer_id, doc or "", meta))

    grouped_ids = set(groups)
    drawers = []

    for drawer_id, doc, meta in singles:
        # If both a legacy logical row and chunks exist, display one logical row.
        if drawer_id in grouped_ids:
            continue

        safe_meta = _response_safe_meta(meta)
        drawers.append(
            {
                "drawer_id": drawer_id,
                "wing": safe_meta.get("wing", ""),
                "room": safe_meta.get("room", ""),
                "content_preview": _content_preview(doc),
                "metadata": safe_meta,
            }
        )

    for parent_id, parts in groups.items():
        parts.sort(key=lambda row: (row[0], row[1]))
        chunk_ids = [row[1] for row in parts]
        content = "".join(row[2] for row in parts)

        safe_meta = _response_safe_meta(parts[0][3] if parts else {})
        safe_meta["chunks"] = len(chunk_ids)
        safe_meta["chunk_ids"] = chunk_ids

        drawers.append(
            {
                "drawer_id": parent_id,
                "wing": safe_meta.get("wing", ""),
                "room": safe_meta.get("room", ""),
                "content_preview": _content_preview(content),
                "metadata": safe_meta,
                "chunks": len(chunk_ids),
                "chunk_ids": chunk_ids,
            }
        )

    drawers.sort(key=lambda item: item["drawer_id"])
    return drawers


def _build_chunk_rows(drawer_id: str, content: str, meta: dict, chunk_size: int):
    chunk_size = max(1, int(chunk_size or 1))

    base_meta = _safe_meta(meta)
    base_meta.pop("chunk_index", None)
    base_meta["parent_drawer_id"] = drawer_id

    spans = (
        [(0, "")]
        if content == ""
        else [
            (start, content[start : start + chunk_size])
            for start in range(0, len(content), chunk_size)
        ]
    )

    chunk_ids = []
    chunk_docs = []
    chunk_metas = []

    for start, chunk_doc in spans:
        chunk_index = start // chunk_size
        chunk_ids.append(f"{drawer_id}_chunk_{chunk_index:06d}")
        chunk_docs.append(chunk_doc)

        chunk_meta = dict(base_meta)
        chunk_meta["chunk_index"] = chunk_index
        chunk_metas.append(chunk_meta)

    return chunk_ids, chunk_docs, chunk_metas


def _normalize_supersedes(supersedes):
    """Normalize the ``supersedes`` argument to a list of target drawer ids.

    Accepts a single id string (comma-separated for several) or a list of
    strings. Returns ``(ids, error)`` — ``error`` is None when usable.
    """
    if supersedes is None:
        return [], None
    if isinstance(supersedes, str):
        supersedes = supersedes.split(",")
    if not isinstance(supersedes, list) or any(
        not isinstance(s, str) or not s.strip() for s in supersedes
    ):
        return [], "supersedes must be a drawer id string or a list of them"
    return [strip_lone_surrogates(s.strip()) for s in supersedes if s.strip()], None


def _stamp_superseded_by(col, target_ids, superseded_by):
    """Stamp ``superseded_by`` onto every physical row of each target drawer.

    A target id that is itself a physical row stamps that row; a chunked
    logical group resolves via its chunks' ``parent_drawer_id``. Returns the
    targets that could not be resolved or stamped (unknown ids, index
    errors) — stamping is best-effort and never fails the filing.
    """
    missing = []
    for target in target_ids:
        try:
            row_ids = list(_get_result_ids(col.get(ids=[target], include=[])))
            if not row_ids:
                row_ids = list(
                    _get_result_ids(col.get(where={"parent_drawer_id": target}, include=[]))
                )
            if not row_ids:
                missing.append(target)
                continue
            # Merge into the CURRENT metadata and pass the full dict: the
            # chroma backend's update merges keys, but the sqlite_exact
            # backend may replace — tool_update_drawer uses the same
            # read-merge-write shape, so the stamp is backend-safe.
            got = col.get(ids=row_ids, include=["metadatas"])
            metas = list(got.get("metadatas") or [])
            while len(metas) < len(row_ids):
                metas.append({})
            col.update(
                ids=row_ids,
                metadatas=[{**(m or {}), "superseded_by": superseded_by} for m in metas],
            )
        except Exception as e:
            logger.warning("supersedes stamp failed for %s: %s", target, e)
            missing.append(target)
    return missing


def tool_add_drawer(
    wing: str,
    room: str,
    content: str,
    source_file: str = None,
    added_by: str = "mcp",
    supersedes=None,
):
    """File verbatim content into a wing/room. Checks for duplicates first.

    Content above ``chunk_size`` is split into bounded per-chunk drawers
    via a single batched upsert. Each chunk carries ``parent_drawer_id``
    linkage and ``chunk_index`` metadata so search can rejoin them. The
    returned ``drawer_id`` is the LOGICAL group handle on the chunked
    path; physical drawer ids are in ``chunk_ids``.
    ``tool_get_drawer(drawer_id)`` automatically hydrates and reassembles all
    chunks, and ``tool_delete_drawer(drawer_id)`` removes both the logical group
    and all constituent physical chunks.
    ``supersedes`` names drawer id(s) this drawer replaces: the new drawer
    carries ``supersedes`` metadata and every physical row of each target is
    stamped ``superseded_by`` — handoff records stay linked to their closure
    instead of silently going stale. Unresolvable targets are reported in
    ``supersedes_unresolved`` and never fail the filing.
    """
    global _metadata_cache
    try:
        wing = canonical_wing(wing, "wing")
        room = sanitize_name(room, "room")
        content = sanitize_content(content)
        if source_file:
            source_file = strip_lone_surrogates(source_file)
        added_by = strip_lone_surrogates(added_by)
        supersedes_ids, sup_err = _normalize_supersedes(supersedes)
        if sup_err:
            return {"success": False, "error": sup_err}
    except ValueError as e:
        return {"success": False, "error": str(e)}

    col = _get_collection(create=True)
    if not col:
        return _collection_error_or_no_palace()

    drawer_id = make_drawer_id_from_content(wing, room, content)

    _wal_log(
        "add_drawer",
        {
            "drawer_id": drawer_id,
            "wing": wing,
            "room": room,
            "added_by": added_by,
            "content_length": len(content),
            "content_preview": content[:200],
        },
    )

    chunk_size = _config.chunk_size
    base_meta = {
        "wing": wing,
        "room": room,
        "source_file": source_file or "",
        "added_by": added_by,
        "filed_at": utc_now_iso(),
        "id_recipe": ID_RECIPE,
    }
    if source_file:
        # A drawer filed here names a source file the same way a mined one
        # does, and ``sync`` decides both by the same rule, so it records the
        # same directory identity. Without it this tool would file the
        # one kind of drawer in a palace that sync cannot protect.
        base_meta.update(identity_metadata(source_file))

    base_meta["last_modified"] = base_meta["filed_at"]
    if supersedes_ids:
        base_meta["supersedes"] = ",".join(supersedes_ids)
    # Idempotency. Three cases to detect a prior committed write:
    # (a) Single-doc path: drawer_id row exists (the only id used).
    # (b) Chunked path: probe the LAST chunk id — its presence implies
    #     every earlier chunk also landed, since the batched upsert
    #     is all-or-nothing.
    # (c) Legacy unchunked single-row write of oversized content under
    #     drawer_id: probe drawer_id alongside the last chunk id so a
    #     re-call with identical oversized content does not duplicate
    #     the legacy row by adding fresh chunks under different ids.
    if len(content) <= chunk_size:
        idempotency_probe_ids = [drawer_id]
    else:
        last_chunk_idx = (len(content) - 1) // chunk_size
        idempotency_probe_ids = [drawer_id, f"{drawer_id}_chunk_{last_chunk_idx:06d}"]
    try:
        existing = col.get(ids=idempotency_probe_ids, include=[])
        if _get_result_ids(existing):
            outcome = {"success": True, "reason": "already_exists", "drawer_id": drawer_id}
            if supersedes_ids:
                # A re-filed identical closure (retry after a timeout, a
                # replayed batch) must still stamp its targets — the first
                # filing may have predated the supersedes argument or its
                # stamp may have missed an then-unresolvable target.
                # Re-stamping is idempotent (same superseded_by value).
                outcome["supersedes"] = supersedes_ids
                missing = _stamp_superseded_by(col, supersedes_ids, drawer_id)
                if missing:
                    outcome["supersedes_unresolved"] = missing
            _wal_result("add_drawer", outcome)
            return outcome
    except Exception as e:
        logger.warning("Idempotency pre-check failed for %s", idempotency_probe_ids, exc_info=True)
        outcome = {"success": False, "error": f"Idempotency check failed before write: {e}"}
        _wal_result("add_drawer", outcome)
        return outcome

    try:
        if len(content) <= chunk_size:
            col.upsert(
                ids=[drawer_id],
                documents=[content],
                metadatas=[{**base_meta, "chunk_index": 0}],
            )
            inserted = col.get(ids=[drawer_id], include=[])
            if not _get_result_ids(inserted):
                raise RuntimeError(
                    "Drawer write was acknowledged but the new ID is not readable. "
                    "The palace index may be stale; run reconnect or repair."
                )
            _invalidate_overview_caches()
            logger.info(f"Filed drawer: {drawer_id} -> {wing}/{room}")
            outcome = {
                "success": True,
                "drawer_id": drawer_id,
                "wing": wing,
                "room": room,
                "chunks": 1,
            }
            if supersedes_ids:
                outcome["supersedes"] = supersedes_ids
                missing = _stamp_superseded_by(col, supersedes_ids, drawer_id)
                if missing:
                    outcome["supersedes_unresolved"] = missing
            _wal_result("add_drawer", outcome)
            return outcome

        # Oversized content: split into bounded per-chunk drawers so the
        # embedding model never sees a document above ``chunk_size``.
        # Single batched ``upsert`` so the embedding pass either commits
        # every chunk or none — no half-written palace if the embedding
        # model fails mid-loop.
        chunk_ids: list[str] = []
        chunk_docs: list[str] = []
        chunk_metas: list[dict] = []
        for i in range(0, len(content), chunk_size):
            chunk_idx = i // chunk_size
            chunk_ids.append(f"{drawer_id}_chunk_{chunk_idx:06d}")
            chunk_docs.append(content[i : i + chunk_size])
            chunk_metas.append(
                {**base_meta, "chunk_index": chunk_idx, "parent_drawer_id": drawer_id}
            )
        assert_no_collisions(list(zip(chunk_ids, chunk_metas)), col)
        col.upsert(ids=chunk_ids, documents=chunk_docs, metadatas=chunk_metas)
        # Probe the LAST chunk id, not the first — its presence confirms
        # the whole batch landed, not just the leading row.
        inserted = col.get(ids=[chunk_ids[-1]], include=[])
        if not _get_result_ids(inserted):
            raise RuntimeError(
                "Drawer write was acknowledged but the new ID is not readable. "
                "The palace index may be stale; run reconnect or repair."
            )
        _invalidate_overview_caches()
        logger.info(f"Filed drawer: {drawer_id} -> {wing}/{room} ({len(chunk_ids)} chunks)")
        outcome = {
            "success": True,
            "drawer_id": drawer_id,
            "wing": wing,
            "room": room,
            "chunks": len(chunk_ids),
            "chunk_ids": chunk_ids,
        }
        if supersedes_ids:
            outcome["supersedes"] = supersedes_ids
            missing = _stamp_superseded_by(col, supersedes_ids, drawer_id)
            if missing:
                outcome["supersedes_unresolved"] = missing
        _wal_result("add_drawer", outcome)
        return outcome
    except Exception as e:
        outcome = _embed_failure(e, success=False)
        _wal_result("add_drawer", outcome)
        return outcome


def _delete_record(col, drawer_id: str, record, *, bulk: bool = False):
    """Write-ahead, delete, and closet-purge one already resolved record.

    Closets are keyed by ``source_file``, not by drawer id, so a drawer-only
    delete would leave an index entry quoting text that is now gone. Returns
    the singular success dict. A backend failure propagates so the caller can
    fail one call or one item of a batch. ``bulk`` marks the write-ahead
    record when this delete is one item of a multi-id call.
    """
    details = {
        "drawer_id": drawer_id,
        "deleted_ids": record["ids"],
        "deleted_meta": record["metadata"],
        "content_preview": record["content"][:200],
    }
    if bulk:
        details["bulk"] = True
    _wal_log("delete_drawer", details)

    col.delete(ids=record["ids"])
    _invalidate_overview_caches()

    from ..palace import drawers_removed

    source_file = record["metadata"].get("source_file")
    removed_ids = [drawer_id, *record["ids"]]
    purged = drawers_removed(
        _config.palace_path,
        aaak_ids=removed_ids,
        closet_sources=[source_file] if source_file else (),
        # A batch purges revisions once for every id it deleted (tool_delete_drawers).
        revision_ids=None if bulk else removed_ids,
    )
    closets_deleted = purged.pop("closets_deleted", 0)

    logger.info(
        "Deleted drawer: %s (%s rows, %s closet(s) purged)%s",
        drawer_id,
        len(record["ids"]),
        closets_deleted,
        " [bulk]" if bulk else "",
    )

    outcome = {
        "success": True,
        "drawer_id": drawer_id,
        "deleted_ids": record["ids"],
        "chunks_deleted": len(record["ids"]),
        "closets_deleted": closets_deleted,
    }
    outcome.update(purged)
    return outcome


def _delete_resolved_drawer(col, drawer_id: str, *, bulk: bool = False):
    """Resolve one id and delete it.

    A logical handle removes the whole group, including every chunk row.
    A physical chunk id removes that one row, because resolution hits the
    row directly. Returns the singular success or not-found dict.
    """
    record = (
        _collection_logical_drawer_record(col, drawer_id)
        if bulk
        else _logical_drawer_record(col, drawer_id)
    )
    if record is None:
        return {"success": False, "error": f"Drawer not found: {drawer_id}"}
    return _delete_record(col, drawer_id, record, bulk=bulk)


def tool_delete_drawer(drawer_id: str):
    """Delete one drawer by ID.

    A logical handle removes the whole group, including every chunk row.
    A physical chunk id removes that one row.
    """
    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    try:
        return _delete_resolved_drawer(col, drawer_id)
    except Exception as e:
        return {"success": False, "error": str(e)}


class _ProtocolStdoutRestoreFailure(BaseException):
    """Fatal loss of the MCP protocol stream after fd-level redirection."""


def _capture_fd_stdout(fn):
    """Run ``fn()`` with its stdout captured at both the Python and fd level.

    The mining engines (``miner.mine`` / ``convo_miner.mine_convos`` /
    ``format_miner.mine_formats``) print progress and a summary to stdout. In
    the MCP server stdout is the JSON-RPC channel (``_restore_stdout`` runs once
    in ``main`` before the protocol loop), so that output would corrupt the
    protocol. Two layers are needed:

    * ``contextlib.redirect_stdout`` captures Python-level ``print`` into a
      buffer — this is what becomes the returned summary, and it works even when
      ``sys.stdout`` has been swapped (e.g. under pytest capture).
    * an ``os.dup2`` of fd 1 to a temp file contains C-level banners emitted by
      onnxruntime / chromadb during embedding, which bypass ``sys.stdout``
      entirely (the same reason the module redirects fd 1 at import), and
      keeps any direct fd-1 write off the live JSON-RPC channel.

    Returns ``(result, captured_text)``. ``captured_text`` is handed back to the
    caller verbatim as an opaque summary; it is never parsed into fields. Falls
    back to Python-level capture alone on platforms without fd-level stdio
    (embedded interpreters), matching the import-time fallback.
    """
    import contextlib
    import io
    import tempfile

    buf = io.StringIO()

    def _capture_python_stdout():
        with contextlib.redirect_stdout(buf):
            result = fn()
        return result, buf.getvalue()

    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except (OSError, AttributeError, ValueError):
        return _capture_python_stdout()

    try:
        saved_fd = os.dup(1)
    except (OSError, AttributeError, ValueError):
        return _capture_python_stdout()

    redirected = False
    try:
        try:
            tmp_file = tempfile.TemporaryFile()
        except (OSError, AttributeError, ValueError):
            return _capture_python_stdout()

        with tmp_file as tmp:
            try:
                os.dup2(tmp.fileno(), 1)
            except (OSError, AttributeError, ValueError):
                # No callback has run and fd 1 was not replaced. Use the
                # documented Python-level fallback.
                return _capture_python_stdout()
            redirected = True
            try:
                with contextlib.redirect_stdout(buf):
                    result = fn()
            finally:
                flush_error = None
                try:
                    sys.stdout.flush()
                except (OSError, AttributeError, ValueError) as exc:
                    flush_error = exc
                try:
                    os.dup2(saved_fd, 1)
                except (OSError, AttributeError, ValueError) as exc:
                    # Ordinary tool and protocol handlers catch Exception. A
                    # failed restore is process-fatal instead: continuing could
                    # emit JSON-RPC into the temporary file and hang the client.
                    # Keep saved_fd open for diagnostics/emergency recovery;
                    # process exit will release it.
                    raise _ProtocolStdoutRestoreFailure(
                        "failed to restore MCP protocol stdout"
                    ) from exc
                redirected = False
                if flush_error is not None:
                    raise flush_error
            tmp.seek(0)
            fd_text = tmp.read().decode("utf-8", "replace")
        return result, buf.getvalue() + fd_text
    finally:
        if not redirected:
            os.close(saved_fd)


def tool_mine(
    source: str,
    mode: str = "projects",
    wing: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    extract: str = "exchange",
    include_ignored: Optional[list[str]] = None,
    include_subagents: bool = False,
    keep_wing: bool = False,
):
    """Mine a directory into the palace — the MCP equivalent of ``mempalace mine``.

    Lets MCP clients that cannot shell out (Claude Desktop, LM Studio, Aionui,
    Desktop Commander) trigger indexing in-conversation. Wraps the same
    in-process miners the CLI's ``cmd_mine`` calls; it adds no new ingestion
    logic of its own.

    mode:
        ``"projects"`` (default) — code/docs via ``miner.mine``.
        ``"convos"``             — chat transcripts via ``convo_miner.mine_convos``.
        ``"extract"``            — office documents (PDF/DOCX/RTF/…) via
                                   ``format_miner.mine_formats``; requires the
                                   optional ``mempalace[extract]`` dependency.
    wing:    target wing (default: derived from the source directory name; a
             conversation file already filed in another wing stays there).
    agent:   recorded on every drawer (default ``"mempalace"``).
    limit:   max files to process (0 = all).
    dry_run: walk + chunk and report, but file nothing.
    extract: convos extraction strategy — ``"exchange"`` (default) or
             ``"general"``; ignored by the other modes.
    include_ignored: project-relative paths to scan even if ignored, matching
                     the CLI's ``--include-ignored``; projects mode only.
    include_subagents: also mine Claude Code ``subagents/`` transcript dirs,
                       matching the CLI's ``--include-subagents``; convos mode
                       only, ignored by the other modes.
    keep_wing: ``wing`` only places conversation files not filed yet, matching
               the CLI's ``--keep-wing``; convos mode only.

    Runs synchronously and mirrors the :func:`tool_sync` contract: success
    returns ``{success: True, mode, dry_run, output[, output_truncated]}`` where ``output`` is
    the miner's human-readable summary (captured so it cannot corrupt the
    JSON-RPC stream); failure returns ``{success: False, error[, error_class]}``.
    A mine that ran but could not file some files returns ``success: False``
    with ``error_class: "MineFileErrors"``, ``files_failed``, up to 20
    ``failed_files`` and the same ``output``.
    The palace write lock is held by the miners themselves, so a concurrent mine
    surfaces as a structured already-running error. Orphan cleanup is not part of
    mining — use ``mempalace_sync`` for that.
    """
    global _metadata_cache
    from ..daemon import LOCK_REFUSAL_ERROR_CLASS
    from ..palace import MineAlreadyRunning, MineFileErrors, MineValidationError

    if not _config.palace_path:
        np = _no_palace()
        return {"success": False, "error": np.get("error", "no palace"), "hint": np.get("hint")}

    valid_modes = ("projects", "convos", "extract")
    if mode not in valid_modes:
        return {
            "success": False,
            "error": f"invalid mode '{mode}'; expected one of: {', '.join(valid_modes)}",
        }

    if include_ignored is not None and (
        not isinstance(include_ignored, list)
        or any(not isinstance(path, str) or not path.strip() for path in include_ignored)
    ):
        return {
            "success": False,
            "error": "include_ignored must be an array of non-empty project-relative path strings",
            "error_class": "ValueError",
        }
    if include_ignored and mode != "projects":
        return {
            "success": False,
            "error": "include_ignored is supported only in projects mode",
            "error_class": "ValueError",
        }
    src = os.path.expanduser(source) if source else ""
    # The source decides which host files a caller can read back through
    # search, so MemPalace's own data is never a source and a hub other
    # machines can reach mines only under its operator's allowed roots.
    from ..mine_scope import include_ignored_refusal, mine_source_refusal

    tls_files = (getattr(_args, "tls_key", None), getattr(_args, "tls_cert", None))
    refusal = include_ignored_refusal(include_ignored) or (
        mine_source_refusal(src, _config, [p for p in tls_files if p]) if src else None
    )
    if refusal:
        return {"success": False, "error": refusal, "error_class": "PermissionError"}
    # convos accepts one conversation file as well as a directory — the CLI has
    # always documented it that way ("Directory to mine, or one conversation
    # file with --mode convos"), and the hooks rely on it: _ingest_transcript
    # submits a single .jsonl. Because cmd_mine forwards to the hub whenever one
    # is live, a directory-only precondition here made that documented form
    # unreachable in the configuration most users run, so every hook transcript
    # ingest failed against a running hub. The other modes still walk a
    # tree, so they keep the directory requirement.
    if not src or not (os.path.isdir(src) or (mode == "convos" and os.path.isfile(src))):
        if src and os.path.isfile(src):
            # The path exists — saying "source not found" would send the caller
            # debugging paths and the hub instead of the mode.
            return {
                "success": False,
                "error": (
                    f"{mode} mode mines directories; {source!r} is a file — "
                    "pass its directory, or use mode='convos' for a single "
                    "conversation file"
                ),
            }
        return {"success": False, "error": f"source not found: {source!r}"}

    def _run():
        # Files that failed are reported with the summary the mine printed,
        # which an exception escaping the stdout capture would discard.
        try:
            return _run_miner()
        except MineFileErrors as exc:
            return exc

    def _run_miner():
        if mode == "convos":
            from ..convo_miner import mine_convos

            return mine_convos(
                convo_dir=src,
                palace_path=_config.palace_path,
                wing=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                extract_mode=extract,
                include_subagents=include_subagents,
                keep_wing=keep_wing,
            )
        if mode == "extract":
            from ..format_miner import mine_formats

            return mine_formats(
                format_dir=src,
                palace_path=_config.palace_path,
                wing=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
            )
        from ..miner import mine

        return mine(
            project_dir=src,
            palace_path=_config.palace_path,
            wing_override=wing,
            agent=agent,
            limit=limit,
            dry_run=dry_run,
            **({"include_ignored": include_ignored} if include_ignored else {}),
        )

    try:
        try:
            _result, output = _capture_fd_stdout(_run)
        # Order matters: typed handlers precede the bare Exception (mirroring
        # tool_sync) so MineAlreadyRunning / MineValidationError / ValueError
        # don't fall into the generic "mine failed" branch.
        except MineAlreadyRunning as exc:
            return {
                "success": False,
                "error": f"another mine is in progress: {exc}",
                "error_class": LOCK_REFUSAL_ERROR_CLASS,
            }
        except MineValidationError as exc:
            return {
                "success": False,
                "error": f"palace integrity check failed after mine: {exc}",
                "error_class": "MineValidationError",
            }
        except ImportError as exc:
            # 'extract' mode pulls in the optional mempalace[extract] stack;
            # name it so the caller knows to install the extra. Other modes have
            # no optional imports, so an ImportError there is a real bug, not a
            # missing extra — log the traceback and surface its type.
            if mode == "extract":
                return {
                    "success": False,
                    "error": f"mode 'extract' needs the mempalace[extract] extra: {exc}",
                    "error_class": "MissingDependency",
                }
            logger.exception("tool_mine: unexpected ImportError (mode=%s)", mode)
            return {"success": False, "error": f"mine failed: {exc}", "error_class": "ImportError"}
        except ValueError as exc:
            return {"success": False, "error": str(exc), "error_class": "ValueError"}
        except SystemExit as exc:
            # A library mine() must never terminate the MCP server. miner.mine
            # converts Ctrl-C into sys.exit(130) (CLI semantics); in-process
            # that SystemExit is a BaseException that would slip past the
            # protocol loop's `except Exception` and kill the server with no
            # response. Convert it to a structured error instead.
            return {
                "success": False,
                "error": f"mine exited early (code {exc.code})",
                "error_class": "Interrupted",
            }
        except Exception as exc:
            logger.exception("tool_mine: mine failed (mode=%s)", mode)
            return {
                "success": False,
                "error": f"mine failed: {exc}",
                "error_class": type(exc).__name__,
            }
        # Cap the echoed summary so a very large mine cannot return a multi-MB
        # payload to the MCP client. The useful summary is at the tail, so keep
        # the end and flag the truncation (never silently).
        payload = {"success": True, "mode": mode, "dry_run": dry_run, "output": output}
        if isinstance(_result, MineFileErrors):
            payload["success"] = False
            payload["error"] = str(_result)
            payload["error_class"] = "MineFileErrors"
            payload["files_failed"] = len(_result.failed_files)
            payload["failed_files"] = list(_result.failed_files[:20])
        cap = 4000
        if len(output) > cap:
            payload["output"] = output[-cap:]
            payload["output_truncated"] = True
        return payload
    finally:
        if not dry_run:
            _invalidate_overview_caches()
            _return_freed_heap_to_os()


def _return_freed_heap_to_os() -> None:
    """Ask glibc to hand freed heap pages back to the OS.

    A mine frees a large amount of memory when it ends: its scans, its write
    buffers, the client it closes. glibc keeps most of that in its arenas, so
    a long-lived server's resident size stays near the mine's peak instead of
    returning to where it started. No-op where there is no ``malloc_trim``
    (musl, macOS, Windows).
    """
    try:
        import ctypes

        ctypes.CDLL(None).malloc_trim(0)
    except Exception:
        pass


def tool_delete_by_source(source_file: str, dry_run: bool = True):
    """Delete every drawer whose ``source_file`` metadata matches exactly.

    Bulk cleanup for benchmark/eval files (ShareGPT dumps,
    ``results_mempal_*.jsonl``, language config JSON) mined into the same
    wing as real user data, where they drown out semantic search.

    Matching is exact on the stored ``source_file`` value and pushed down to
    the backend via ``delete(where=...)`` — the same idiom used by the miner
    and diary ingest paths — so there is no client-side id list and the
    SQLite "too many variables" limit cannot be hit, regardless of how many
    drawers share the source.

    Also purges the matching closets (the AAAK index layer) so deleting the
    drawers doesn't strand stale index pointers at the dead source.

    Defaults to a dry run: it reports the drawer match count, how many of
    those are preserved memory rather than an index of the file
    (``by_class``, see :mod:`mempalace.retention`), the closet match count,
    and a small sample so the caller can confirm the blast radius before
    anything is removed. Pass ``dry_run=False`` to commit the deletion
    (irreversible).
    """
    global _metadata_cache
    if not isinstance(source_file, str) or not source_file.strip():
        return {"success": False, "error": "source_file must be a non-empty string"}
    # Mirror the ingestion-side normalization (tool_add_drawer strips lone
    # surrogates from source_file before storing) so exact matching still hits
    # rows mined from non-ASCII paths that arrived via a cp1252 stdin.
    source_file = strip_lone_surrogates(source_file)

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    where = {"source_file": source_file}
    try:
        # Paginated to survive palaces larger than the 10k get() truncation.
        metas = _fetch_all_metadata(col, where=where)
    except Exception as e:
        return {"success": False, "error": str(e)}

    match_count = len(metas)
    # One path can hold a project file's index and conversation, diary or
    # manual memory filed under the same path; say how much of each the
    # delete would take.
    from ..retention import retention_class

    by_class = {"preserve": 0, "index_current": 0, "unknown": 0}
    for meta in metas:
        by_class[retention_class(_safe_meta(meta)) or "unknown"] += 1
    # Distinct (wing, room) pairs so the caller sees where the hits live.
    sample = []
    seen = set()
    for meta in metas:
        meta = _safe_meta(meta)
        # Default missing wing/room to "" for consistency with the rest of the
        # file (drawers are always stored with both, but be defensive).
        wing = meta.get("wing", "")
        room = meta.get("room", "")
        key = (wing, room)
        if key in seen:
            continue
        seen.add(key)
        sample.append({"wing": wing, "room": room})
        if len(sample) >= 5:
            break

    from ..palace import drawers_removed, purge_source_closets

    if dry_run:
        closet_match_count = purge_source_closets(_config.palace_path, source_file, commit=False)
        hint = (
            "No drawers were deleted. Re-run with dry_run=false to remove "
            f"these {match_count} drawer(s) and {closet_match_count} index "
            "entr(y/ies)."
            if match_count
            else "No drawers match this source_file."
        )
        if by_class["preserve"]:
            hint += (
                f" {by_class['preserve']} of them are conversation, diary or manual "
                "memory, not an index of the file; a re-mine will not bring them back."
            )
        from ..revisions import count_source_revisions

        try:
            revision_match_count = count_source_revisions(_config.palace_path, source_file)
        except OSError:
            revision_match_count = None
        if revision_match_count:
            hint += (
                f" The delete also erases {revision_match_count} earlier text "
                "revision(s) recorded for this source."
            )
        return {
            "success": True,
            "dry_run": True,
            "source_file": source_file,
            "match_count": match_count,
            "by_class": by_class,
            "revision_match_count": revision_match_count,
            "closet_match_count": closet_match_count,
            "sample": sample,
            "hint": hint,
        }

    if match_count == 0:
        # Idempotent: deleting an absent source is a no-op, not an error. Its
        # journaled earlier text can outlive its drawers (deleting one drawer
        # keeps the re-mine history of its slot), so it still goes here.
        purged = drawers_removed(_config.palace_path, revision_source=source_file)
        return {
            "success": True,
            "dry_run": False,
            "source_file": source_file,
            "deleted": 0,
            **purged,
        }

    _wal_log(
        "delete_by_source",
        {"source_file": source_file, "match_count": match_count, "sample": sample},
    )
    try:
        col.delete(where=where)
        _invalidate_overview_caches()
        purged = drawers_removed(
            _config.palace_path,
            aaak_source=source_file,
            closet_sources=[source_file],
            revision_source=source_file,
        )
        closets_deleted = purged.pop("closets_deleted")
        logger.info(
            "Deleted %d drawer(s) and %d closet(s) from source: %s",
            match_count,
            closets_deleted,
            source_file,
        )
        return {
            "success": True,
            "dry_run": False,
            "source_file": source_file,
            "deleted": match_count,
            "by_class": by_class,
            "closets_deleted": closets_deleted,
            **purged,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def tool_sync(project_dir: str = None, wing: str = None, apply: bool = False):
    """Prune drawers whose source files are gitignored, missing, or moved."""
    global _metadata_cache
    from ..daemon import LOCK_REFUSAL_ERROR_CLASS
    from ..palace import MineAlreadyRunning
    from ..sync import sync_palace

    if not _config.palace_path:
        np = _no_palace()
        return {"success": False, "error": np.get("error", "no palace"), "hint": np.get("hint")}
    project_dirs = [project_dir] if project_dir else None
    try:
        try:
            report = sync_palace(
                palace_path=_config.palace_path,
                project_dirs=project_dirs,
                wing=wing,
                dry_run=not apply,
                wal_log=_wal_log,
            )
            return {"success": True, **report}
        # Order matters: typed handlers must precede the bare Exception
        # below, otherwise MineAlreadyRunning and ValueError fall into the
        # generic "sync failed" branch and break the structured-error tests.
        except MineAlreadyRunning as exc:
            return {
                "success": False,
                "error": f"another mine is in progress: {exc}",
                "error_class": LOCK_REFUSAL_ERROR_CLASS,
            }
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            return {"success": False, "error": f"sync failed: {exc}"}
    finally:
        if apply:
            _invalidate_overview_caches()


def _with_source_bytes(payload: dict) -> dict:
    """Add the drawer's exact source bytes, base64, when it names an encoding.

    A client shows a stray source byte as U+FFFD; these bytes are what the
    source held for this drawer's text (newlines as read, in text mode).
    """
    import base64

    from ..fsio import encode_source

    encoding = payload.get("metadata", {}).get("source_encoding")
    if not encoding:
        return payload
    try:
        raw = encode_source(payload["content"], encoding)
    except (UnicodeEncodeError, ValueError):
        # The text no longer fits the stamp (a drawer edited before stamps
        # were dropped on update); the drawer still comes back.
        payload["source_bytes_note"] = f"content is not representable as {encoding}"
        return payload
    payload["source_bytes_base64"] = base64.b64encode(raw).decode("ascii")
    return payload


def tool_get_drawer(drawer_id: str, include_source_bytes: bool = False):
    """Fetch a single logical drawer by ID."""
    finish = _with_source_bytes if include_source_bytes else (lambda payload: payload)
    try:
        record = _sqlite_logical_drawer_record(drawer_id)
        if record is not None:
            return finish(_drawer_payload(record))
    except Exception as e:
        return {"error": str(e)}

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    try:
        record = _collection_logical_drawer_record(col, drawer_id)
        if record is None:
            return {"error": f"Drawer not found: {drawer_id}"}
        return finish(_drawer_payload(record))
    except Exception as e:
        return {"error": str(e)}


# Separate bulk tools sit beside the singular get and delete tools. Their
# schemas stay array-only, so the singular tools' schemas and responses are
# unchanged. An accepted call (1 to _BULK_DRAWER_MAX_IDS ids) always returns
# {"results": [...]} in input order, including a one-id call, and a missing
# id is an error slot rather than a failed batch. A non-list, an empty list,
# or a list past the cap is rejected with {"error": ...} before any read or
# write, so that rejection is a different shape from a batch that ran.
_BULK_DRAWER_MAX_IDS = 500


def _bulk_ids_error(drawer_ids, *, action: str):
    """Return an error dict when ``drawer_ids`` cannot be processed.

    ``action`` is the noun in the oversized-list message ("fetch" or
    "delete"). Returns None when the list holds 1 to ``_BULK_DRAWER_MAX_IDS``
    ids.
    """
    if not isinstance(drawer_ids, list):
        return {"error": "drawer_ids must be a list of drawer IDs"}
    if not drawer_ids:
        return {"error": "drawer_ids must not be empty"}
    if len(drawer_ids) > _BULK_DRAWER_MAX_IDS:
        return {
            "error": (
                f"drawer_ids holds {len(drawer_ids)} ids, but the bulk {action} "
                f"accepts at most {_BULK_DRAWER_MAX_IDS} per call"
            )
        }
    return None


def tool_get_drawers(drawer_ids: list):
    """Fetch many drawers by ID in one call.

    Each id resolves the same way as ``tool_get_drawer``: a logical handle
    reassembles the chunk group, and a physical chunk id returns that row.
    The payload for a hit is the singular tool's payload. An id that does
    not resolve is ``{"drawer_id", "error"}`` and is counted in ``errors``;
    later ids are still fetched.

    A list of 1 to 500 ids returns ``{"results", "count", "errors"}``.
    A non-list, an empty list, or more than 500 ids returns ``{"error"}``
    and does not read the palace.
    """
    rejected = _bulk_ids_error(drawer_ids, action="fetch")
    if rejected:
        return rejected

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    try:
        found = _bulk_drawer_records(col, drawer_ids)
    except Exception:
        logger.exception("tool_get_drawers batch resolve failed; resolving one id at a time")
        found = None

    results = []
    errors = 0
    for drawer_id in drawer_ids:
        try:
            if found is None:
                record = _collection_logical_drawer_record(col, drawer_id)
            else:
                record = found.get(drawer_id)
            error = None
        except Exception as e:
            record = None
            error = str(e)
        if record is None:
            errors += 1
            results.append(
                {"drawer_id": drawer_id, "error": error or f"Drawer not found: {drawer_id}"}
            )
            continue
        try:
            results.append(_drawer_payload(record))
        except Exception as e:
            errors += 1
            results.append({"drawer_id": drawer_id, "error": str(e)})

    return {
        "results": results,
        "count": len(results),
        "errors": errors,
    }


_LARGE_LIST_LOCUS_THRESHOLD = 1500


def _recent_collection_page(col, *, where, limit: int, offset: int):
    """Slice one newest-first ordering on indexed backends, hydrating only the page."""
    from ..backends.base import GetResult

    capabilities = getattr(getattr(col, "_backend", None), "capabilities", ())
    exact_recency = "supports_recency_order" in (capabilities or ())
    if exact_recency and offset == 0:
        return col.get_recent(limit=limit, where=where)

    scan_limit = offset + limit if exact_recency else col.count()
    ordered = col.get_recent(limit=scan_limit, where=where, include=[])
    page_ids = ordered.ids[offset : offset + limit]
    if not page_ids:
        return GetResult.empty()

    page = col.get(ids=page_ids, where=where, include=["documents", "metadatas"])
    positions = {doc_id: i for i, doc_id in enumerate(page.ids)}
    order = [positions[doc_id] for doc_id in page_ids if doc_id in positions]
    return GetResult(
        ids=[page.ids[i] for i in order],
        documents=[page.documents[i] for i in order],
        metadatas=[page.metadatas[i] for i in order],
    )


def _estimate_locus_total(wing: str = None, room: str = None) -> int | None:
    fast = _sqlite_taxonomy()
    if fast is None:
        return None
    total_all, tax_map = fast
    if wing and room:
        return sum(int((tax_map.get(w) or {}).get(room) or 0) for w in wing_aliases(wing, tax_map))
    if wing:
        return sum(
            sum(int(n or 0) for n in (tax_map.get(w) or {}).values())
            for w in wing_aliases(wing, tax_map)
        )
    if room:
        return sum(int((rooms or {}).get(room) or 0) for rooms in tax_map.values())
    return int(total_all or 0)


def tool_list_drawers(
    wing: str = None,
    room: str = None,
    since: str = None,
    before: str = None,
    limit: int = 20,
    offset: int = 0,
    sort: str = "storage",
    include_content: bool = False,
):
    """List logical drawers with pagination.

    Optional ``since`` / ``before`` filter by drawer ``filed_at`` (ISO date or
    timestamp): ``since`` is inclusive, ``before`` is exclusive. A
    drawer whose ``filed_at`` is missing or unparseable is excluded while a
    date bound is active. The filter is applied in Python after the rows are
    fetched — ChromaDB rejects string operands for ``$gte``/``$lt`` (1.5.7),
    and ``filed_at`` is stored as an ISO string, so a server-side ``where``
    comparison is not available.
    """
    limit = max(1, min(limit, _MAX_RESULTS))
    offset = max(0, offset)
    sort_order = str(sort or "storage").strip().lower()
    if sort_order not in ("storage", "recent"):
        return {"error": f"sort must be 'storage' or 'recent', got {sort!r}"}
    include_content = bool(include_content)

    try:
        wing = _sanitize_optional_name(wing, "wing")
        room = _sanitize_optional_name(room, "room")
        since_dt = parse_date_bound(since, "since")
        before_dt = parse_date_bound(before, "before")
        if since_dt is not None and before_dt is not None and since_dt >= before_dt:
            raise ValueError(f"since ({since!r}) must be earlier than before ({before!r})")
    except ValueError as e:
        return {"error": str(e)}

    try:
        known = _palace_known_wings() if wing else frozenset()
        where = build_where_filter(wing, room, known=known) or None

        def make_page(ids, metadatas):
            kept = [(i, m) for i, m in zip(ids, metadatas) if not is_bookkeeping(m, i)]
            drawers = _collapse_drawer_rows([i for i, _ in kept], [], [m for _, m in kept])
            if since_dt is not None or before_dt is not None:
                drawers = [
                    d
                    for d in drawers
                    if filed_at_in_window(
                        d.get("metadata", {}).get("filed_at"), since_dt, before_dt
                    )
                ]
            if sort_order == "recent":
                from ..timeutil import recency_key

                drawers.sort(
                    key=lambda d: recency_key((d.get("metadata") or {}).get("filed_at") or ""),
                    reverse=True,
                )
            page = drawers[offset : offset + limit]
            return {
                "drawers": page,
                "total": len(drawers),
                "count": len(page),
                "offset": offset,
                "limit": limit,
            }

        if _is_chroma_backend() and _config.palace_path:
            from ..backends.chroma_sqlite import (
                sqlite_list_drawer_page,
                sqlite_list_id_metadata,
                sqlite_metadata_snapshot,
            )

            # Metadata selection, logical grouping and page-only text hydration
            # share a recovered SQLite snapshot. Close it before any SDK fallback.
            with sqlite_metadata_snapshot(_config.palace_path, _config.collection_name) as conn:
                if conn is not None:
                    result = None
                    if sort_order == "storage" and since_dt is None and before_dt is None:
                        paged = sqlite_list_drawer_page(
                            _config.palace_path,
                            _config.collection_name,
                            where=where,
                            limit=limit,
                            offset=offset,
                            _connection=conn,
                        )
                        if paged is not None:
                            total, ids, metadatas = paged
                            drawers = _collapse_drawer_rows(ids, [], metadatas)
                            result = {
                                "drawers": drawers,
                                "total": total,
                                "count": len(drawers),
                                "offset": offset,
                                "limit": limit,
                            }
                    else:
                        listed = sqlite_list_id_metadata(
                            _config.palace_path,
                            _config.collection_name,
                            where=where,
                            _connection=conn,
                        )
                        if listed is not None:
                            result = make_page(*listed)
                    if result is not None:
                        if _fill_drawer_previews_from_sqlite(
                            result["drawers"],
                            connection=conn,
                            include_content=include_content,
                        ):
                            return result

        col = _get_collection()
        if not col:
            return _collection_error_or_no_palace()

        # On large loci (>1,500 rows) without date bounds, use indexed reads when
        # sort='recent' (or include_content=True) so 400k+ palaces never scan all
        # metadata rows in Python under the hub lock.
        if since_dt is None and before_dt is None and (sort_order == "recent" or include_content):
            est_total = _estimate_locus_total(wing=wing, room=room)
            if est_total is not None and est_total > _LARGE_LIST_LOCUS_THRESHOLD:
                try:
                    if sort_order == "recent" and hasattr(col, "get_recent"):
                        raw = _recent_collection_page(col, where=where, limit=limit, offset=offset)
                    else:
                        raw = col.get(
                            where=where,
                            limit=limit,
                            offset=offset,
                            include=["documents", "metadatas"],
                        )
                    r_ids = _chroma_field(raw, "ids", []) or []
                    r_docs = _chroma_field(raw, "documents", []) or []
                    r_metas = _chroma_field(raw, "metadatas", []) or []
                    page_items = []
                    for i, doc_id in enumerate(r_ids):
                        meta = _safe_meta(r_metas[i] if i < len(r_metas) else None)
                        if is_bookkeeping(meta, doc_id):
                            continue
                        doc = (r_docs[i] if i < len(r_docs) else "") or ""
                        pub_meta = _public_drawer_metadata(meta)
                        chunk_count = int(meta.get("chunk_count") or meta.get("total_chunks") or 1)
                        item = {
                            "drawer_id": doc_id,
                            "wing": meta.get("wing", "unknown"),
                            "room": meta.get("room", "general"),
                            "chunks": chunk_count,
                            "content_preview": _content_preview(doc),
                            "metadata": pub_meta,
                        }
                        if include_content:
                            item["content"] = doc
                            item["total_chars"] = len(doc)
                        page_items.append(item)
                    return {
                        "drawers": page_items,
                        "total": est_total,
                        "count": len(page_items),
                        "offset": offset,
                        "limit": limit,
                        "fast_path": True,
                    }
                except Exception:
                    logger.debug(
                        "Indexed drawer page read failed; falling back to full scan", exc_info=True
                    )

        ids, _documents, metadatas = _fetch_drawer_rows(col, where=where, include=["metadatas"])
        result = make_page(ids, metadatas)
        _fill_drawer_previews(col, result["drawers"], include_content=include_content)
        return result
    except Exception as e:
        logger.exception("tool_list_drawers failed")
        return {"error": str(e)}


# Stamps that say how the source file was read. Text a caller writes into a
# drawer did not come from that file, so they no longer describe it.
_SOURCE_READ_KEYS = ("source_encoding", "transforms")


def _drop_source_read_stamps(col, meta: dict) -> None:
    for key in _SOURCE_READ_KEYS:
        if key not in meta:
            continue
        if getattr(col, "upsert_merges_metadata", False) is True:
            # Chroma keeps a key the write leaves out; None removes it.
            meta[key] = None
        else:
            del meta[key]


def tool_update_drawer(drawer_id: str, content: str = None, wing: str = None, room: str = None):
    """Update an existing logical drawer's content and/or metadata."""
    global _metadata_cache

    if content is None and wing is None and room is None:
        return {"success": True, "drawer_id": drawer_id, "noop": True}

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    try:
        record = _logical_drawer_record(col, drawer_id)
        if record is None:
            return {"success": False, "error": f"Drawer not found: {drawer_id}"}

        old_meta = _safe_meta(record["metadata"])
        old_doc = record["content"]

        new_doc = old_doc
        if content is not None:
            try:
                new_doc = sanitize_content(content)
            except ValueError as e:
                return {"success": False, "error": str(e)}

        new_meta = dict(old_meta)
        if content is not None:
            _drop_source_read_stamps(col, new_meta)

        if wing is not None:
            try:
                wing = canonical_wing(wing, "wing")
            except ValueError as e:
                return {"success": False, "error": str(e)}
            # Case-sensitive comparison: a case-only rename IS a rename.
            # ``list_drawers`` is case-sensitive, so case-duplicate wings are
            # distinct destinations, and the caller's exact casing is
            # authoritative.
            if wing != str(old_meta.get("wing") or ""):
                new_meta["wing"] = wing

        if room is not None:
            try:
                room = sanitize_name(room, "room")
            except ValueError as e:
                return {"success": False, "error": str(e)}
            if room != str(old_meta.get("room") or ""):
                new_meta["room"] = room

        new_meta["last_modified"] = utc_now_iso()
        if new_doc != old_doc and is_mined(old_meta):
            new_meta[REWRITTEN_KEY] = new_meta["last_modified"]

        chunk_size = max(1, int(getattr(_config, "chunk_size", 800) or 800))
        should_chunk = bool(record.get("chunked")) or len(new_doc) > chunk_size
        # The chunked path rewrites stored documents even for a metadata-only
        # change. Keep the prior verbatim text before either overwrite. The WAL
        # redacts content, so it is not this copy.
        revision_id = None
        if content is not None or should_chunk:
            from ..revisions import append_drawer_revision

            try:
                revision_id = append_drawer_revision(
                    _config.palace_path,
                    drawer_id,
                    old_doc if isinstance(old_doc, str) else "",
                    old_meta,
                )
            except OSError as exc:
                return {
                    "success": False,
                    "error": f"could not record prior drawer text: {exc}",
                }

        _wal_log(
            "update_drawer",
            {
                "drawer_id": drawer_id,
                "old_wing": old_meta.get("wing", ""),
                "old_room": old_meta.get("room", ""),
                "new_wing": new_meta.get("wing", ""),
                "new_room": new_meta.get("room", ""),
                "content_changed": content is not None,
                "content_preview": new_doc[:200] if content is not None else None,
                "revision_id": revision_id,
            },
        )

        outcome = {
            "success": True,
            "drawer_id": drawer_id,
            "wing": new_meta.get("wing", ""),
            "room": new_meta.get("room", ""),
        }
        if should_chunk:
            chunk_ids, chunk_docs, chunk_metas = _build_chunk_rows(
                drawer_id,
                new_doc,
                new_meta,
                chunk_size,
            )

            col.upsert(ids=chunk_ids, documents=chunk_docs, metadatas=chunk_metas)

            keep_ids = set(chunk_ids)
            stale_ids = [old_id for old_id in record["ids"] if old_id not in keep_ids]
            if stale_ids:
                col.delete(ids=stale_ids)

            outcome["chunks"] = len(chunk_ids)
            outcome["chunk_ids"] = chunk_ids
            logger.info("Updated drawer: %s (%s rows)", drawer_id, len(chunk_ids))
        else:
            update_kwargs = {"ids": [record["ids"][0]]}
            if content is not None:
                update_kwargs["documents"] = [new_doc]
            update_kwargs["metadatas"] = [new_meta]

            col.update(**update_kwargs)
            logger.info("Updated drawer: %s", drawer_id)

        # A closet quotes the source file, not the stored drawer, so it only
        # goes stale on a content change; wing/room alone leaves it correct.
        # Purged only after the drawer write commits, so a failed write keeps them.
        outcome["closets_deleted"] = 0
        if content is not None:
            from ..palace import drawers_removed

            source_file = old_meta.get("source_file")
            outcome["closets_deleted"] = drawers_removed(
                _config.palace_path,
                aaak_ids=[drawer_id, *record["ids"]],
                closet_sources=[source_file] if source_file else (),
            ).get("closets_deleted", 0)
        _invalidate_overview_caches()
        if revision_id:
            outcome["revision_id"] = revision_id
        _wal_result("update_drawer", outcome)
        return outcome
    except Exception as e:
        outcome = _embed_failure(e, success=False)
        _wal_result("update_drawer", outcome)
        return outcome


def tool_delete_drawers(drawer_ids: list):
    """Delete many drawers by ID in one call. Irreversible.

    Ids are resolved together, then each one is removed by ``_delete_record``,
    the same mutation the singular tool runs. A logical handle removes the
    whole group. A physical chunk id removes that one row. Per-item results
    come back in input order. A missing id is an ``error`` slot counted in
    ``errors``; later ids are still deleted.

    A list of 1 to 500 ids returns
    ``{"results", "count", "deleted", "errors", "revisions_deleted"}`` (plus
    ``revisions_error`` when the revision purge failed).
    A non-list, an empty list, or more than 500 ids returns ``{"error"}``
    and deletes nothing.
    """
    rejected = _bulk_ids_error(drawer_ids, action="delete")
    if rejected:
        return rejected

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()

    try:
        found = _bulk_drawer_records(col, drawer_ids)
    except Exception:
        logger.exception("tool_delete_drawers batch resolve failed; deleting one id at a time")
        found = None

    results = []
    deleted = 0
    errors = 0
    deleted_ids: list[str] = []
    for drawer_id in drawer_ids:
        try:
            if found is None:
                outcome = _delete_resolved_drawer(col, drawer_id, bulk=True)
            else:
                record = found.get(drawer_id)
                if record is None:
                    outcome = {"success": False, "error": f"Drawer not found: {drawer_id}"}
                else:
                    outcome = _delete_record(col, drawer_id, record, bulk=True)
        except Exception as e:
            errors += 1
            results.append({"drawer_id": drawer_id, "error": str(e)})
            logger.exception("tool_delete_drawers: delete failed for %s", drawer_id)
            continue
        if not outcome.get("success"):
            errors += 1
            results.append({"drawer_id": drawer_id, "error": outcome["error"]})
            continue
        deleted += 1
        deleted_ids += [drawer_id, *outcome["deleted_ids"]]
        results.append(
            {
                "drawer_id": drawer_id,
                "deleted_ids": outcome["deleted_ids"],
                "chunks_deleted": outcome["chunks_deleted"],
                "closets_deleted": outcome["closets_deleted"],
            }
        )

    from ..palace import drawers_removed

    return {
        "results": results,
        "count": len(results),
        "deleted": deleted,
        "errors": errors,
        **drawers_removed(_config.palace_path, revision_ids=deleted_ids),
    }
