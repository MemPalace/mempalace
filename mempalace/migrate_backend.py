"""Generic RFC 001 storage-backend migration without re-embedding.

Copies all collections (drawers, closets, assets) with their existing vectors,
verbatim documents, metadata, and stored ``EmbedderIdentity`` from one
MemPalace backend (e.g. ``chroma`` or ``sqlite_exact``) to another (e.g.
``wormdb``).

Migration writes into a staging sibling directory first, verifies exact
per-collection row counts, moves the source backend's on-disk artifacts to a
timestamped archive folder (preventing ``BackendMismatchError``), promotes the
staged target artifacts into ``palace_path``, and updates ``config.json``.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .backends import (
    CollectionNotInitializedError,
    PalaceNotFoundError,
    PalaceRef,
    detect_backends_for_path,
    get_backend,
    get_backend_class,
)
from .config import MempalaceConfig
from .palace import _same_backend_family

_DEFAULT_COLLECTIONS = ("mempalace_drawers", "mempalace_closets", "mempalace_assets")

# Top-level files/directories owned by each local backend inside ``palace_path``.
# Non-backend palace files (logstream.sqlite3, oplog.sqlite3, knowledge_graph.sqlite3,
# peers.json, replica.json, etc.) stay untouched in ``palace_path``.
_BACKEND_ARTIFACTS: dict[str, tuple[str, ...]] = {
    "sqlite_exact": (
        "sqlite_exact.sqlite3",
        "sqlite_exact.sqlite3-wal",
        "sqlite_exact.sqlite3-shm",
    ),
    "rust_exact": ("sqlite_exact.sqlite3", "sqlite_exact.sqlite3-wal", "sqlite_exact.sqlite3-shm"),
    "wormdb": ("wormdb-domain", "wormdb_domain.json"),
    "wormwire": ("wormdb-domain", "wormdb_domain.json"),
    "chroma": ("chroma.sqlite3", "chroma.sqlite3-wal", "chroma.sqlite3-shm"),
    "milvus": ("milvus.db",),
}


@dataclass
class BackendMigrationResult:
    source_backend: str
    target_backend: str
    palace_path: str
    dry_run: bool
    collections: dict[str, int] = field(default_factory=dict)
    archive_path: Optional[str] = None
    elapsed_seconds: float = 0.0


def _collection_names(config: MempalaceConfig) -> tuple[str, ...]:
    names = [config.collection_name]
    for name in _DEFAULT_COLLECTIONS:
        if name not in names:
            names.append(name)
    return tuple(names)


def _artifact_names_for_source(palace_dir: Path, source_backend: str) -> list[str]:
    known = list(_BACKEND_ARTIFACTS.get(source_backend, ()))
    found = [name for name in known if (palace_dir / name).exists()]
    if source_backend == "chroma":
        # Chroma stores HNSW segment directories as UUID-named folders alongside chroma.sqlite3.
        for child in palace_dir.iterdir():
            if child.is_dir() and len(child.name) == 36 and child.name.count("-") == 4:
                found.append(child.name)
    return found


def _open_existing_collection(backend, palace_ref: PalaceRef, name: str):
    try:
        return backend.get_collection(
            palace=palace_ref,
            collection_name=name,
            create=False,
            options={"read_only": True},
        )
    except (CollectionNotInitializedError, PalaceNotFoundError, ValueError):
        return None


def _iter_source_batches(src_col, batch_size: int):
    total = src_col.count()
    if total == 0:
        return
    offset = 0
    while offset < total:
        res = src_col.get(
            limit=batch_size,
            offset=offset,
            include=["documents", "metadatas", "embeddings"],
        )
        if not res.ids:
            break
        yield res
        offset += len(res.ids)


def _resolve_source_backend(palace_dir: Path, source_backend: Optional[str]) -> str:
    if source_backend:
        return str(source_backend).strip().lower()
    detected = detect_backends_for_path(str(palace_dir))
    if len(detected) == 1:
        return detected[0]
    if len(detected) > 1:
        raise ValueError(
            f"Multiple backends detected in {palace_dir} ({', '.join(detected)}); "
            "pass --from <backend> explicitly."
        )
    raise PalaceNotFoundError(
        f"Could not detect an existing storage backend in {palace_dir}; "
        "pass --from <backend> explicitly."
    )


def _copy_collections_to_stage(
    discovered: list[tuple[str, int, object]],
    *,
    source: str,
    dst_backend,
    dst_ref: PalaceRef,
    batch_size: int,
) -> None:
    for name, expected_count, src_col in discovered:
        dst_col = dst_backend.get_collection(
            palace=dst_ref,
            collection_name=name,
            create=True,
        )
        copied = 0
        for batch in _iter_source_batches(src_col, batch_size):
            if batch.embeddings is None:
                raise RuntimeError(
                    f"Source backend {source!r} did not return embeddings for collection {name!r}; "
                    "cannot migrate without re-embedding."
                )
            dst_col.upsert(
                ids=batch.ids,
                documents=batch.documents or [""] * len(batch.ids),
                metadatas=batch.metadatas,
                embeddings=batch.embeddings,
            )
            copied += len(batch.ids)
        if copied != expected_count or dst_col.count() != expected_count:
            raise RuntimeError(
                f"Verification failed for {name!r}: expected {expected_count}, "
                f"copied {copied}, target reports {dst_col.count()}"
            )
        identity = src_col.get_stored_embedder_identity()
        if identity is not None:
            dst_col.set_embedder_identity(identity)


def _swap_staged_artifacts(
    palace_dir: Path, stage_dir: Path, archive_dir: Path, source: str
) -> None:
    source_artifacts = _artifact_names_for_source(palace_dir, source)
    archive_dir.mkdir(parents=True, exist_ok=False)
    moved_back: list[tuple[Path, Path]] = []
    try:
        for artifact in source_artifacts:
            src_path = palace_dir / artifact
            dst_path = archive_dir / artifact
            shutil.move(str(src_path), str(dst_path))
            moved_back.append((dst_path, src_path))
        for item in stage_dir.iterdir():
            shutil.move(str(item), str(palace_dir / item.name))
    except Exception:
        for archived, orig in reversed(moved_back):
            if archived.exists() and not orig.exists():
                try:
                    shutil.move(str(archived), str(orig))
                except Exception:
                    pass
        raise
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def migrate_backend(
    palace_path: str,
    target_backend: str,
    *,
    source_backend: Optional[str] = None,
    dry_run: bool = False,
    batch_size: int = 2048,
    config_dir: Optional[str] = None,
    update_config: bool = True,
) -> BackendMigrationResult:
    """Migrate a local palace at ``palace_path`` to ``target_backend`` without re-embedding."""
    t0 = time.perf_counter()
    palace_dir = Path(palace_path).expanduser().resolve()
    if not palace_dir.is_dir():
        raise PalaceNotFoundError(f"Palace directory does not exist: {palace_dir}")

    target = str(target_backend or "").strip().lower()
    if not target:
        raise ValueError("target_backend must be a non-empty backend name")
    # Raises BackendUnavailableError (with install hint) if target is not installed.
    get_backend_class(target)

    source = _resolve_source_backend(palace_dir, source_backend)
    get_backend_class(source)
    if source == target or _same_backend_family(source, target):
        raise ValueError(
            f"Source backend {source!r} and target backend {target!r} share the same storage "
            "format; no data migration is needed (update backend in config.json directly)."
        )

    cfg = MempalaceConfig(config_dir=config_dir)
    col_names = _collection_names(cfg)
    src_backend = get_backend(source)
    src_ref = PalaceRef(id="migrate-src", local_path=str(palace_dir))

    discovered: list[tuple[str, int, object]] = []
    for name in col_names:
        col = _open_existing_collection(src_backend, src_ref, name)
        if col is not None:
            discovered.append((name, col.count(), col))

    if not discovered:
        raise PalaceNotFoundError(
            f"No collections ({', '.join(col_names)}) found in {palace_dir} under backend {source!r}"
        )

    counts = {name: cnt for name, cnt, _ in discovered}
    if dry_run:
        return BackendMigrationResult(
            source_backend=source,
            target_backend=target,
            palace_path=str(palace_dir),
            dry_run=True,
            collections=counts,
            elapsed_seconds=time.perf_counter() - t0,
        )

    ts = time.strftime("%Y%m%d-%H%M%S")
    stage_dir = palace_dir.parent / f"{palace_dir.name}.migrate-{target}-{ts}"
    archive_dir = palace_dir.parent / f"{palace_dir.name}.pre-migrate-{source}-{ts}"
    stage_dir.mkdir(parents=True, exist_ok=False)

    dst_backend = get_backend(target)
    dst_ref = PalaceRef(id="migrate-dst", local_path=str(stage_dir))
    try:
        _copy_collections_to_stage(
            discovered,
            source=source,
            dst_backend=dst_backend,
            dst_ref=dst_ref,
            batch_size=batch_size,
        )
    except Exception:
        try:
            dst_backend.close_palace(dst_ref)
        except Exception:
            pass
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    # Close handles before moving files on Windows.
    for backend_obj, ref in ((dst_backend, dst_ref), (src_backend, src_ref)):
        try:
            backend_obj.close_palace(ref)
        except Exception:
            pass

    _swap_staged_artifacts(palace_dir, stage_dir, archive_dir, source)

    if update_config:
        cfg.set_backend(target)

    return BackendMigrationResult(
        source_backend=source,
        target_backend=target,
        palace_path=str(palace_dir),
        dry_run=False,
        collections=counts,
        archive_path=str(archive_dir),
        elapsed_seconds=time.perf_counter() - t0,
    )
