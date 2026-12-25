"""Shared exact-source deletion for the CLI and MCP.

The caller owns the palace writer lease. Never broaden an exact source or wing
filter in a deletion, and never delete a second candidate path on a single call.
"""

from .backends import CollectionNotInitializedError, PalaceNotFoundError
from .config import strip_lone_surrogates
from .palace import drawers_removed, get_closets_collection, open_aaak_collection
from .retention import retention_class
from .revisions import is_remine_revision, load_drawer_revisions
from .search_util import build_where_filter

_BATCH = 500


def _rows(col, where):
    """Paginate exact matches without relying on a backend's default limit."""
    if col is None:
        return []
    rows = []
    offset = 0
    while True:
        batch = col.get(where=where, include=["metadatas"], limit=_BATCH, offset=offset)
        ids = batch.get("ids") or []
        metas = batch.get("metadatas") or []
        if not ids:
            break
        if len(ids) != len(metas):
            raise RuntimeError("incomplete source metadata; refusing deletion")
        rows.extend(zip(ids, (meta or {} for meta in metas)))
        offset += len(ids)
    return rows


def _optional_closets(palace_path):
    try:
        return get_closets_collection(palace_path, create=False)
    except (CollectionNotInitializedError, PalaceNotFoundError):
        return None


def _parent_ids(col, rows):
    """Include a logical revision handle only if every stored sibling is selected."""
    ids = {drawer_id for drawer_id, _ in rows}
    parents = {
        meta[key]
        for _, meta in rows
        for key in ("parent_drawer_id", "parent_entry_id")
        if isinstance(meta.get(key), str) and meta[key]
    }
    for parent in parents:
        siblings = set()
        for key in ("parent_drawer_id", "parent_entry_id"):
            siblings.update(row_id for row_id, _ in _rows(col, {key: parent}))
        direct = col.get(ids=[parent], include=[]).get("ids") or []
        if siblings and siblings <= ids and all(row_id in ids for row_id in direct):
            ids.add(parent)
    return ids


def _exact_source(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("source_file must be a non-empty string")
    return strip_lone_surrogates(value)


def _summarize(rows, closet_rows):
    """Collect retention counts, sample locations and affected wings."""
    by_class = {"preserve": 0, "index_current": 0, "unknown": 0}
    sample = []
    seen = set()
    affected_wings = set()
    for _, meta in rows:
        by_class[retention_class(meta) or "unknown"] += 1
        stored_wing = meta.get("wing", "")
        room = meta.get("room", "")
        if stored_wing:
            affected_wings.add(stored_wing)
        key = (stored_wing, room)
        if key not in seen and len(sample) < 5:
            seen.add(key)
            sample.append({"wing": stored_wing, "room": room})
    for _, meta in closet_rows:
        if meta.get("wing"):
            affected_wings.add(meta["wing"])

    return by_class, sample, affected_wings


def delete_source(
    palace_path,
    col,
    source_file,
    *,
    wing=None,
    dry_run=True,
    fallback_source_file=None,
    wal_log=None,
    wal_result=None,
    wal_operation="delete_by_source",
):
    """Preview or remove an exact source; optional fallback is another exact value.

    Keep remine revisions in wing-scoped operations: only a full-source delete
    decides the fate of positional history. A wing-scoped delete cleans derived
    summaries and non-remine revisions by removed IDs, never by whole source.
    """
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean")
    if wing is not None and (not isinstance(wing, str) or not wing.strip()):
        raise ValueError("wing must be a non-empty string")
    source_file = _exact_source(source_file)
    candidates = [source_file]
    if fallback_source_file is not None:
        fallback = _exact_source(fallback_source_file)
        if fallback != source_file:
            candidates.append(fallback)

    closets = _optional_closets(palace_path)
    aaak = open_aaak_collection(palace_path)
    revisions = load_drawer_revisions(palace_path)
    for source in candidates:
        where = build_where_filter(wing=wing, source_file=source, col=col)
        rows = _rows(col, where)
        closet_rows = _rows(closets, where)
        ids = {drawer_id for drawer_id, _ in rows}
        revision_ids = _parent_ids(col, rows) if wing else ids
        if wing:
            revision_count = sum(
                row.get("drawer_id") in revision_ids and not is_remine_revision(row)
                for row in revisions
            )
        else:
            revision_count = sum(
                isinstance(row.get("metadata"), dict)
                and row["metadata"].get("source_file") == source
                for row in revisions
            )
        # AAAK summaries use the physical drawer ID. Only full-source cleanup
        # may select orphaned summaries by source rather than the removed IDs.
        if wing:
            aaak_count = 0
            if aaak is not None:
                ordered = sorted(ids)
                for start in range(0, len(ordered), _BATCH):
                    aaak_count += len(
                        aaak.get(ids=ordered[start : start + _BATCH], include=[]).get("ids") or []
                    )
        else:
            aaak_rows = _rows(aaak, where)
            aaak_count = len(aaak_rows)
        if rows or closet_rows or revision_count or aaak_count:
            break
    else:
        # Nothing matched any candidate; report the exact value requested.
        source = source_file

    by_class, sample, affected_wings = _summarize(rows, closet_rows)

    report = {
        "success": True,
        "source_file": source,
        "wing": wing,
        "dry_run": dry_run,
        "match_count": len(rows),
        "closet_match_count": len(closet_rows),
        "aaak_match_count": aaak_count,
        "revision_match_count": revision_count,
        "by_class": by_class,
        "sample": sample,
        "affected_wings": sorted(affected_wings),
        "deleted": 0,
        "closets_deleted": 0,
    }
    if dry_run:
        hint = (
            "No drawers were deleted. Re-run with dry_run=false to remove "
            f"these {len(rows)} drawer(s) and {len(closet_rows)} index entr(y/ies)."
            if rows
            else "No drawers match this source_file."
        )
        if by_class["preserve"]:
            hint += (
                f" {by_class['preserve']} of them are conversation, diary or manual "
                "memory, not an index of the file; a re-mine will not bring them back."
            )
        if revision_count:
            hint += (
                f" The delete also erases {revision_count} earlier text "
                "revision(s) recorded for this source."
            )
        if wing:
            hint += " Wing-scoped removal keeps re-mine history."
        report["hint"] = hint
        return report

    if not (rows or closet_rows or aaak_count or revision_count):
        report["revisions_deleted"] = 0
        return report

    if wal_log is not None:
        wal_log(
            wal_operation,
            {"source_file": source, "wing": wing, "match_count": len(rows), "sample": sample},
        )

    # The last candidate's filter is only used when that candidate matched.
    # An absent source must not delete from a fallback or a different wing.
    try:
        if rows:
            col.delete(where=where)
            report["deleted"] = len(rows)
        if closet_rows:
            closets.delete(where=where)
            report["closets_deleted"] = len(closet_rows)
        if wing:
            report.update(
                drawers_removed(
                    palace_path,
                    aaak_ids=ids,
                    revision_ids=revision_ids,
                    aaak_col=aaak,
                    reraise=(Exception,),
                )
            )
        else:
            report.update(
                drawers_removed(
                    palace_path,
                    aaak_ids=[row_id for row_id, _ in aaak_rows],
                    aaak_source=source,
                    revision_source=source,
                    aaak_col=aaak,
                    reraise=(Exception,),
                )
            )
        if report.get("revisions_error"):
            report.update(success=False, error=report["revisions_error"])
    except Exception as exc:
        # The drawer deletion may already have committed. Do not claim a
        # complete removal, and do not attempt a broader fallback.
        report.update(success=False, error=f"source removal did not complete: {exc}")
    if wal_result is not None:
        wal_result(wal_operation, report)
    return report


def print_unmine_report(report):
    """Render one shared CLI/daemon report without displaying memory contents."""
    print(f"  Source: {report['source_file']}")
    print(f"  Wing: {report.get('wing') or 'all wings'}")
    print(f"  Mode: {'DRY RUN (no deletions)' if report['dry_run'] else 'APPLY'}")
    print(f"  Matched drawers: {report['match_count']}")
    print(f"  Matched closets: {report['closet_match_count']}")
    print(f"  Matched AAAK summaries: {report['aaak_match_count']}")
    print(f"  Matched revisions: {report['revision_match_count']}")
    print(
        f"  Preserved memory: {report['by_class']['preserve']} "
        "(a re-mine will not restore conversation, diary or manual memory)"
    )
    if report["by_class"]["unknown"]:
        print(
            f"  Unknown retention class: {report['by_class']['unknown']} (may not be recoverable)"
        )
    print(f"  Affected wings: {', '.join(report['affected_wings']) or 'none'}")
    if report.get("wing"):
        print("  Wing-scoped removal keeps re-mine history.")
    if report["dry_run"]:
        if any(
            report[key]
            for key in (
                "match_count",
                "closet_match_count",
                "aaak_match_count",
                "revision_match_count",
            )
        ):
            print("  Re-run with --apply to remove the matched source.")
        else:
            print("  Nothing filed from that source path.")
    else:
        print(f"  Removed {report['deleted']} drawers, {report['closets_deleted']} closets.")
        print("  If the file remains in a mined folder, the next mine can file it again.")
