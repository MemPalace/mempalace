"""Changed-set project ingest without a full filesystem walk.

The producer may be Git, an IDE, or a file watcher. Core accepts only
project-relative paths, applies the same file/directory filters and chunking
settings as ``mempalace mine``, and preserves manual, conversation, and diary
memory on purge.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, Optional, TypedDict

from .backends import CollectionNotInitializedError, PalaceNotFoundError
from .collision_scan import CollisionError
from .config import MempalaceConfig
from .metadata_types import is_bookkeeping
from .miner import (
    GitignoreMatcher,
    _project_wing,
    _resolve_max_chunks_per_file,
    classify_project_file,
    load_config,
    load_repo_exclude_matcher,
    process_file,
)
from .palace import (
    StaleDrawerPurgeFailed,
    drawers_removed,
    get_closets_collection,
    get_collection,
    mine_lock,
    mine_palace_lock,
    open_aaak_collection,
    purge_file_closets,
    raise_if_files_failed,
    write_file_drawers,
)
from .retention import is_preserved, owns
from .sync import _BATCH, _delete_in_batches, _is_registry_row

# Gitignored files match ``sync_palace``: purge unpreserved drawers.
_PURGE_UNPRESERVED_SKIP_REASONS = frozenset({"gitignored"})
# Project-miner-only exclusions: purge only project-owned drawers so format or
# source-adapter drawers at the same path remain untouched.
_PURGE_PROJECT_ONLY_SKIP_REASONS = frozenset({"excluded", "skip_dir", "symlink"})


class ChangedSetReport(TypedDict):
    changed: int
    deleted: int
    ignored: int
    reindexed: int
    drawers_added: int
    removed_drawers: int
    removed_closets: int
    preserved: int
    chunk_cap_skipped: int
    dry_run: bool


def validate_changed_set_payload(raw: object) -> dict[str, list[str]]:
    """Validate an in-memory changed-set mapping from a manifest file or daemon payload."""
    if not isinstance(raw, dict):
        raise ValueError("manifest must be a JSON object")
    changed = raw.get("changed")
    deleted = raw.get("deleted")
    if changed is None:
        changed = []
    if deleted is None:
        deleted = []
    if not isinstance(changed, list) or not all(isinstance(v, str) for v in changed):
        raise ValueError("manifest 'changed' must be an array of strings")
    if not isinstance(deleted, list) or not all(isinstance(v, str) for v in deleted):
        raise ValueError("manifest 'deleted' must be an array of strings")
    return {"changed": changed, "deleted": deleted}


def load_changed_set_manifest(manifest_path: str | Path) -> dict[str, list[str]]:
    """Read and structurally validate a JSON changed-set manifest file."""
    with open(os.path.expanduser(str(manifest_path)), encoding="utf-8") as handle:
        raw = json.load(handle)
    return validate_changed_set_payload(raw)


def _resolve_source(root: Path, value: str) -> Path:
    """Resolve one project-relative path under ``root`` without dereferencing in-root symlinks."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("changed-set paths must be non-empty strings")
    if Path(value).is_absolute():
        raise ValueError(f"changed-set path must be project-relative: {value}")
    lexical = Path(os.path.normpath(root / value))
    try:
        lexical.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"changed-set path escapes project root: {value}") from exc
    if lexical == root:
        raise ValueError(f"changed-set path must reference a file, not project root: {value}")
    try:
        lexical.resolve(strict=False).relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"changed-set path escapes project root: {value}") from exc
    return lexical


def normalize_changed_set(
    project_root: str | Path, changed: list[str], deleted: list[str]
) -> tuple[list[Path], list[Path]]:
    """Validate, resolve, sort, and deduplicate an external changed manifest."""
    if not isinstance(changed, list) or not all(isinstance(value, str) for value in changed):
        raise ValueError("changed must be an array of strings")
    if not isinstance(deleted, list) or not all(isinstance(value, str) for value in deleted):
        raise ValueError("deleted must be an array of strings")
    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"project root does not exist: {root}")
    changed_paths = sorted({_resolve_source(root, value) for value in changed}, key=str)
    deleted_paths = sorted({_resolve_source(root, value) for value in deleted}, key=str)
    overlap = set(changed_paths) & set(deleted_paths)
    if overlap:
        raise ValueError(f"paths cannot be both changed and deleted: {sorted(map(str, overlap))}")
    missing_changed = [
        str(path)
        for path in changed_paths
        if not path.is_symlink() and (path.is_dir() or not path.exists())
    ]
    if missing_changed:
        raise ValueError(f"changed paths must exist as files: {missing_changed}")
    return changed_paths, deleted_paths


def _collect_purgeable_ids(
    collection, source_file: str, wing: str, *, project_only: bool = False
) -> tuple[list[str], int, bool]:
    """Return ``(removable_ids, preserved_count, has_survivors)`` in one scan.

    Follows :mod:`mempalace.sync`'s retention rule: conversation, sweep, diary,
    manual, and registry drawers are never deleted. When ``project_only=True``,
    only project-owned drawers (:func:`mempalace.retention.owns`) are removed,
    keeping format-miner and source-adapter rows intact. ``has_survivors`` is
    True whenever any non-bookkeeping drawer in ``wing`` will remain after
    ``removable_ids`` are deleted.
    """
    removable: list[str] = []
    preserved = 0
    has_survivors = False
    offset = 0
    while True:
        batch = collection.get(
            where={"source_file": source_file},
            limit=_BATCH,
            offset=offset,
            include=["metadatas"],
        )
        batch_ids = batch.get("ids") or []
        metadatas = batch.get("metadatas") or []
        for drawer_id, meta in zip(batch_ids, metadatas):
            meta = meta or {}
            if meta.get("wing") != wing:
                continue
            if _is_registry_row(meta, drawer_id):
                continue
            if is_preserved(meta):
                preserved += 1
                has_survivors = True
                continue
            if project_only and not owns("project", meta):
                if not is_bookkeeping(meta, drawer_id):
                    has_survivors = True
                continue
            removable.append(drawer_id)
        if len(batch_ids) < _BATCH:
            break
        offset += len(batch_ids)
    return removable, preserved, has_survivors


def _purge_shrunk_project_file(
    *,
    drawers,
    closets,
    aaak_col,
    source_file: str,
    wing: str,
    palace_path: str,
) -> tuple[int, int]:
    """Purge stale project drawers and wing closets for a file shrunk below ``min_chunk_size``."""
    closets_removed = 0

    def purge_closets(_drawers_added, _drawers):
        nonlocal closets_removed
        if closets is not None:
            closets_removed = purge_file_closets(closets, source_file, wing=wing) or 0

    with mine_lock(source_file):
        filed = write_file_drawers(
            drawers,
            source_file,
            [],
            aaak_col=aaak_col,
            owner="project",
            palace_path=palace_path,
            prune_wing=wing,
            before_complete=purge_closets,
        )
    return int(filed.removed), closets_removed


def _open_closets_for_changed_set(palace_path: str, *, create: bool):
    try:
        return get_closets_collection(palace_path, create=create)
    except (CollectionNotInitializedError, PalaceNotFoundError):
        return None


def sync_changed_sources(
    *,
    palace_path: str,
    project_root: str | Path,
    changed: list[str],
    deleted: list[str],
    wing: Optional[str] = None,
    agent: str = "mempalace",
    dry_run: bool = True,
    include_ignored: Optional[list[str]] = None,
    max_chunks_per_file: Optional[int] = None,
    wal_log: Optional[Callable] = None,
) -> ChangedSetReport:
    """Apply a validated ``{changed, deleted}`` manifest under the palace lock.

    Applies :func:`mempalace.miner.scan_project`'s per-file/directory filters
    and :class:`mempalace.config.MempalaceConfig`'s chunking settings. Preserved
    drawers (manual, conversation, diary) are never removed when a source is
    deleted, ignored, shrunk, or re-mined. Raises
    :class:`mempalace.palace.MineFileErrors` after finishing the batch if any
    indexable file fails to read or purge.
    """
    root = Path(project_root).expanduser().resolve()
    changed_paths, deleted_paths = normalize_changed_set(root, changed, deleted)
    project_config = load_config(str(root))
    exclude_patterns = project_config.get("exclude_patterns", [])
    matcher_cache: dict = {}
    exclude_matcher = GitignoreMatcher.from_patterns(root, exclude_patterns or [])
    repo_exclude_matcher = load_repo_exclude_matcher(root, matcher_cache)

    purge_unpreserved_paths: list[Path] = []
    purge_project_only_paths: list[Path] = []
    skipped_unchanged_count = 0
    indexable_paths: list[Path] = []
    for path in changed_paths:
        skip_reason = classify_project_file(
            path,
            root,
            respect_gitignore=True,
            include_ignored=include_ignored,
            exclude_patterns=exclude_patterns,
            matcher_cache=matcher_cache,
            exclude_matcher=exclude_matcher,
            repo_exclude_matcher=repo_exclude_matcher,
        )
        if skip_reason is None:
            indexable_paths.append(path)
        elif skip_reason in _PURGE_UNPRESERVED_SKIP_REASONS:
            purge_unpreserved_paths.append(path)
        elif skip_reason in _PURGE_PROJECT_ONLY_SKIP_REASONS:
            purge_project_only_paths.append(path)
        else:
            skipped_unchanged_count += 1

    report: ChangedSetReport = {
        "changed": len(changed_paths),
        "deleted": len(deleted_paths),
        "ignored": (
            len(purge_unpreserved_paths) + len(purge_project_only_paths) + skipped_unchanged_count
        ),
        "reindexed": 0,
        "drawers_added": 0,
        "removed_drawers": 0,
        "removed_closets": 0,
        "preserved": 0,
        "chunk_cap_skipped": 0,
        "dry_run": dry_run,
    }
    if dry_run:
        return report

    palace_config = MempalaceConfig()
    cfg_chunk_size = palace_config.chunk_size
    cfg_chunk_overlap = palace_config.chunk_overlap
    cfg_min_chunk_size = palace_config.min_chunk_size
    effective_chunk_cap = _resolve_max_chunks_per_file(max_chunks_per_file)

    resolved_wing = wing or _project_wing(project_config.get("wing"), root)
    rooms = project_config.get("rooms", [{"name": "general", "description": "All project files"}])
    affected = [
        *((path, False) for path in purge_unpreserved_paths),
        *((path, True) for path in purge_project_only_paths),
        *((path, False) for path in deleted_paths),
    ]
    files_failed: list[str] = []

    with mine_palace_lock(palace_path):
        drawers = get_collection(palace_path, create=False)
        closets = _open_closets_for_changed_set(palace_path, create=bool(indexable_paths))
        aaak_col = open_aaak_collection(palace_path)

        removable_ids: list[str] = []
        closet_purge_sources: list[str] = []
        for path, project_only in affected:
            source = str(path)
            ids_for_source, preserved_count, has_survivors = _collect_purgeable_ids(
                drawers, source, resolved_wing, project_only=project_only
            )
            report["preserved"] += preserved_count
            if ids_for_source:
                removable_ids.extend(ids_for_source)
            if not has_survivors:
                closet_purge_sources.append(source)

        if removable_ids:
            report["removed_drawers"] = _delete_in_batches(drawers, removable_ids, _BATCH, wal_log)
            drawers_removed(palace_path, aaak_ids=removable_ids, aaak_col=aaak_col)

        if closets is not None:
            for source in closet_purge_sources:
                report["removed_closets"] += (
                    purge_file_closets(closets, source, wing=resolved_wing) or 0
                )

        for path in indexable_paths:
            source = str(path)
            added, _room, skip_reason = process_file(
                filepath=path,
                project_path=root,
                collection=drawers,
                wing=resolved_wing,
                rooms=rooms,
                agent=agent,
                dry_run=False,
                closets_col=closets,
                chunk_size=cfg_chunk_size,
                chunk_overlap=cfg_chunk_overlap,
                min_chunk_size=cfg_min_chunk_size,
                max_chunks_per_file=effective_chunk_cap,
                aaak_col=aaak_col,
                palace_path=palace_path,
                force_reindex=True,
                prune_wing=resolved_wing,
            )
            if skip_reason in ("purge_failed", "read_failed"):
                files_failed.append(source)
            elif skip_reason == "chunk_cap":
                report["chunk_cap_skipped"] += 1
            elif skip_reason == "too_short":
                try:
                    removed_d, removed_c = _purge_shrunk_project_file(
                        drawers=drawers,
                        closets=closets,
                        aaak_col=aaak_col,
                        source_file=source,
                        wing=resolved_wing,
                        palace_path=palace_path,
                    )
                except (StaleDrawerPurgeFailed, CollisionError) as exc:
                    print(f"  ! [error] {path.name[:50]:50} {exc}", file=sys.stderr)
                    files_failed.append(source)
                else:
                    report["removed_drawers"] += removed_d
                    report["removed_closets"] += removed_c
            elif skip_reason is None and added > 0:
                report["reindexed"] += 1
            report["drawers_added"] += int(added)

    raise_if_files_failed(files_failed, len(indexable_paths))
    return report


def format_changed_set_summary(report: ChangedSetReport) -> str:
    """Render a compact operator summary for CLI and daemon changed-set sync."""
    lines = [
        f"  Changed:        {report['changed']}",
        f"  Deleted:        {report['deleted']}",
        f"  Ignored:        {report['ignored']}",
    ]
    if report["dry_run"]:
        lines.append("\n  Re-run with --apply to commit this changed set.")
    else:
        lines.extend(
            [
                f"  Reindexed:      {report['reindexed']}",
                f"  Drawers added:  {report['drawers_added']}",
                f"  Removed:        {report['removed_drawers']} drawers, {report['removed_closets']} closets",
            ]
        )
        if report["chunk_cap_skipped"]:
            lines.append(
                f"  Chunk cap:      {report['chunk_cap_skipped']}  (skipped; exceeded per-file chunk cap)"
            )
        if report["preserved"]:
            lines.append(
                f"  Preserved:      {report['preserved']}  (kept: conversation, diary or manual memory)"
            )
    return "\n".join(lines)


__all__ = [
    "ChangedSetReport",
    "format_changed_set_summary",
    "load_changed_set_manifest",
    "normalize_changed_set",
    "sync_changed_sources",
    "validate_changed_set_payload",
]
