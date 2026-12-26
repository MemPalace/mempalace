#!/usr/bin/env python3
"""Migrate drawers from a ChromaDB palace to a sqlite_vec palace.

Reads every collection from an existing ChromaDB palace, then writes them
through the SQLiteVecBackend API. The script never touches the sqlite_vec
schema directly (its one index statement goes through the backend's own
repair helper) — the backend owns table layout, vec0 indexes, FTS rowid
aliases and embedder identity — so a migrated palace is byte-for-byte what
the backend itself would have written.

Two safety contracts (review round 3, 2026-12-25):

* The destination is BUILT UNDER A STAGING PATH and swapped only after every
  copied collection has verified. An existing destination is never deleted;
  it is preserved beside the new one as ``sqlite_vec.sqlite3.bak-<UTC>``.
  A rerun therefore converges: the source is always the truth and the
  previous state stays recoverable (item 2).
* Embedder identity is copied PER COLLECTION from the source palace's own
  sidecar. A source without a recorded identity records NOTHING — a migrated
  palace must report "unknown", never a fake model name that the dimension
  check would then bless (item 1).
* Every collection in the source is migrated unless --collection restricts
  the run, and a restricted run reports exactly which collections were NOT
  copied instead of claiming completion (item 3).

Usage:
    python scripts/migrate-chroma-to-sqlite-vec.py
    python scripts/migrate-chroma-to-sqlite-vec.py \
        --chroma-path ~/.mempalace/palace \
        --vec-path ~/.mempalace/palace_vec \
        --collection mempalace_drawers

Requires the sqlite_vec extra: pip install mempalace[sqlite_vec]
"""

import argparse
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import chromadb

_DB_FILENAME = "sqlite_vec.sqlite3"


def _collection_names(client) -> list[str]:
    """All collection names of a chroma client, version-robust.

    chromadb >=1.0 ``list_collections()`` returns Collection objects; older
    builds returned plain strings. Accept both shapes.
    """
    names = []
    for item in client.list_collections():
        name = item if isinstance(item, str) else getattr(item, "name", None)
        if name:
            names.append(str(name))
    return sorted(names)


def read_chroma(col, collection_name: str):
    """Page all documents + embeddings of one collection out of ChromaDB."""
    total = col.count()
    print(f"   {collection_name}: {total} drawers")

    all_ids, all_docs, all_metas, all_embs = [], [], [], []
    page, page_size = 0, 500
    while page * page_size < total:
        offset = page * page_size
        result = col.get(
            limit=page_size,
            offset=offset,
            include=["documents", "metadatas", "embeddings"],
        )
        all_ids.extend(result["ids"])
        all_docs.extend(result.get("documents", [""] * len(result["ids"])))
        all_metas.extend(result.get("metadatas", [{}] * len(result["ids"])))
        embs = result.get("embeddings", [])
        all_embs.extend(list(e) if hasattr(e, "tolist") else e for e in embs)
        page += 1
    return all_ids, all_docs, all_metas, all_embs


def _source_identity(chroma_path: str, collection_name: str):
    """The source collection's real embedder identity, or None.

    Reads the same sidecar the chroma backend itself records and verifies
    (see ChromaBackend.get_stored_embedder_identity). The old script stamped
    every migrated palace with the invented name ``chromadb-migration``,
    which _normalize_stored_model_name() reads back as the MiniLM family —
    and because EmbeddingGemma is 384-wide like MiniLM, the dimension check
    stayed silent while the model identity lied (review item 1).
    """
    from mempalace.backends._sidecar import EMBEDDER_SIDECAR_FILENAME, read_embedder_sidecar

    return read_embedder_sidecar(
        os.path.join(chroma_path, EMBEDDER_SIDECAR_FILENAME), collection_name
    )


def _copy_collection(
    backend, chroma_path: str, staging_path: str, name: str, col, *, allow_invalid: bool = False
) -> dict:
    """Migrate one collection into the staging palace through the backend API."""
    from mempalace.backends.base import EmbedderIdentity

    all_ids, all_docs, all_metas, all_embs = read_chroma(col, name)
    # Two independent measurements: the count taken at read time (what the
    # pages were expected to yield) and the rows actually paged out. A source
    # that loses rows during offset paging used to verify as complete because
    # source_total was len(all_ids) itself; a mismatch is now INCOMPLETE.
    source_total = int(col.count())
    dst = backend.create_collection(staging_path, name)

    identity = _source_identity(chroma_path, name)
    if identity is not None and identity.model_name:
        # A failed probe records dimension 0 (…_sidecar.py), and the first row
        # may carry no embedding at all - len(None) then raised TypeError at
        # the foot of a long migration (IRIS n4838 B2). Take the length of the
        # first REAL embedding instead.
        dim = int(identity.dimension or 0) or next((len(e) for e in all_embs if e), 0)
        dst.set_embedder_identity(EmbedderIdentity(model_name=identity.model_name, dimension=dim))
        print(f"   embedder identity copied: {identity.model_name} (dim {dim})")
    else:
        print(
            f"   NOTE: source has no recorded embedder identity for {name!r}; "
            "recording nothing (reads report 'unknown', not a wrong model)"
        )

    page_size = 500
    imported = skipped_empty = failed = 0
    skipped_invalid: list[str] = []
    for start in range(0, source_total, page_size):
        batch_ids = [str(i) for i in all_ids[start : start + page_size]]
        batch_docs = [str(d or "") for d in all_docs[start : start + page_size]]
        batch_metas = [m or {} for m in all_metas[start : start + page_size]]
        batch_embs = list(all_embs[start : start + page_size])
        kept = [
            (
                doc_id,
                doc,
                meta,
                emb,
            )
            for doc_id, doc, meta, emb in zip(batch_ids, batch_docs, batch_metas, batch_embs)
            if emb is not None and len(emb) > 0
        ]
        skipped_empty += len(batch_ids) - len(kept)
        if not kept:
            continue
        try:
            dst.add(
                documents=[k[1] for k in kept],
                ids=[k[0] for k in kept],
                metadatas=[k[2] for k in kept],
                embeddings=[k[3] for k in kept],
            )
        except ValueError:
            # One invalid-direction embedding (zero/NaN/inf) must not sink the
            # whole 500-row batch (Claude follow-up F4): retry row by row and
            # NAME every row the backend refuses.
            for k in kept:
                try:
                    dst.add(
                        documents=[k[1]],
                        ids=[k[0]],
                        metadatas=[k[2]],
                        embeddings=[k[3]],
                    )
                except ValueError as row_exc:
                    skipped_invalid.append(k[0])
                    print(f"   SKIP invalid embedding id={k[0]!r}: {row_exc}")
                except Exception as row_exc:
                    failed += 1
                    print(f"   ERROR row id={k[0]!r}: {row_exc}")
                else:
                    imported += 1
            continue
        except Exception as exc:
            failed += len(kept)
            print(f"   ERROR batch at offset {start}: {exc}")
            continue
        imported += len(kept)
        print(f"   {name}: {imported}/{source_total}...")

    count = dst.count()
    # Every source row must land in exactly one of the four counters and the
    # backend must agree: the old count!=imported check passed silently on
    # failed batches because BOTH sides excluded them.
    complete = (
        not failed
        and not skipped_empty
        and count == imported
        and len(all_ids) == source_total
        and imported + failed + skipped_empty + len(skipped_invalid) == source_total
    )
    # Invalid-direction source rows (zero/NaN/inf) are never copied: the
    # backend refuses them. Without --allow-invalid the run stops as
    # INCOMPLETE and the destination stays untouched; with it the skipped
    # rows are named in the report and the swap proceeds (Claude follow-up 1).
    verified = complete and (allow_invalid or not skipped_invalid)
    return {
        "name": name,
        "source": source_total,
        "imported": imported,
        "skipped_no_embedding": skipped_empty,
        "skipped_invalid": skipped_invalid,
        "failed": failed,
        "backend_count": count,
        "verified": verified,
    }


def _preserve_and_swap(staging_db: str, final_db: str) -> list[str]:
    """Move the new database onto the destination WITHOUT ever leaving the
    destination path without an active database.

    COPY, not move: the old trio is duplicated to .bak-<stamp> names while the
    originals stay live, and only then does os.replace put the staged database
    in place. Moving the old trio aside first meant a final os.replace that
    raised (PermissionError on Windows while a reader still holds the
    destination, disk full, a crash between the two steps) left the destination
    path with NO active database - the house's data stranded across .bak +
    staging (IRIS n4838 A1). With copy, every failure leaves the original
    destination exactly where and how it was. Returns the preserved basenames.
    """
    # Microseconds: two runs in the same second cannot silently overwrite the
    # previous .bak set.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    preserved: list[str] = []
    copies: list[str] = []
    displaced: list[tuple[str, str]] = []
    try:
        for suffix in ("", "-wal", "-shm"):
            old = final_db + suffix
            if os.path.exists(old):
                # Keep the sqlite sidecar trio naming (…sqlite3.bak-<ts>, plus
                # the literal -wal/-shm suffixes) so the preserved database
                # sits with ITS OWN wal/shm files and is readable as a set with
                # no manual rename; "…sqlite3-wal.bak-<ts>" stranded
                # uncheckpointed committed transactions.
                target = final_db + ".bak-" + stamp + suffix
                shutil.copy2(old, target)
                copies.append(target)
                preserved.append(os.path.basename(target))
        # Clear the OLD sidecars BEFORE os.replace: a stranded -wal beside the
        # NEW database is a corruption hazard (SQLite can replay foreign
        # frames into it, and a failed os.remove after the swap used to be
        # silently ignored). They are moved aside, not deleted, so a failed
        # replace puts them back exactly where they were; on success the .bak
        # trio above already holds their bytes and the moved files are dropped.
        for suffix in ("-wal", "-shm"):
            old = final_db + suffix
            if os.path.exists(old):
                aside = final_db + ".displaced-" + stamp + suffix
                os.replace(old, aside)
                displaced.append((old, aside))
        os.replace(staging_db, final_db)
    except BaseException:
        # The destination was never moved aside: put back any sidecars moved
        # aside and retract our own partial .bak copies so a failed run leaves
        # a clean destination and an intact staging palace to retry from.
        for old, aside in reversed(displaced):
            try:
                os.replace(aside, old)
            except OSError:
                pass
        for made in copies:
            try:
                os.remove(made)
            except OSError:
                pass
        raise
    # The new database owns final_db now; the displaced database's -wal/-shm
    # are preserved in the .bak trio above and no longer touch the new file.
    for _, aside in displaced:
        try:
            os.remove(aside)
        except OSError:
            pass
    return preserved


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="ChromaDB -> sqlite_vec migration")
    parser.add_argument("--chroma-path", default=str(Path.home() / ".mempalace" / "palace"))
    parser.add_argument("--vec-path", default=str(Path.home() / ".mempalace" / "palace_vec"))
    parser.add_argument(
        "--collection",
        default=None,
        help="copy ONLY this collection (default: every collection in the source)",
    )
    parser.add_argument(
        "--allow-invalid",
        action="store_true",
        help=(
            "proceed even when source rows carry an invalid embedding (zero/NaN/inf); "
            "such rows are NOT copied and are named in the report"
        ),
    )
    args = parser.parse_args(argv)

    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    print("=" * 60)
    print("ChromaDB -> sqlite_vec Migration")
    print("=" * 60)

    if not os.path.isdir(args.chroma_path):
        print(f"ERROR: chroma palace not found: {args.chroma_path}")
        raise SystemExit(1)

    print(f"1. Reading source palace {args.chroma_path}...")
    client = chromadb.PersistentClient(path=args.chroma_path)
    names = _collection_names(client)
    if not names:
        print("   Source palace has no collections; nothing to migrate.")
        return
    print(f"   Collections: {', '.join(names)}")

    if args.collection:
        if args.collection not in names:
            print(
                f"ERROR: collection {args.collection!r} not in source; "
                f"available: {', '.join(names)}"
            )
            raise SystemExit(1)
        to_copy = [args.collection]
        not_copied = [n for n in names if n != args.collection]
    else:
        to_copy = list(names)
        not_copied = []

    if args.collection and os.path.exists(os.path.join(args.vec_path, _DB_FILENAME)):
        # --collection builds a fresh staging palace from ONE collection and
        # the swap replaces the whole destination database: on a destination
        # that already holds a palace this silently dropped every other
        # collection (only the .bak kept them).
        print(
            f"ERROR: destination {args.vec_path!r} already holds a palace; --collection "
            "would replace the whole database and drop the collections not named. "
            "Run without --collection, or use a fresh --vec-path."
        )
        raise SystemExit(1)

    # 2. Build in a staging palace beside the destination (same filesystem,
    # so the final swap is an atomic rename). Never delete the destination
    # first: a rerun keeps it, preserved with a timestamp, until the new
    # build has verified (review item 2).
    # Strip both separators so a trailing-slash argument ("D:/palace_vec/")
    # still puts staging BESIDE the destination, not inside it as .tmp; then
    # map to the backend's canonical palace identity, because the post-import
    # rebuild below looks the staging handle up in backend._clients - which
    # sqlite_vec keys by exactly that identity (qwen4-max delta round on
    # fc6958e8: a raw argv spelling missed the canonicalized key and SILENTLY
    # skipped the contracted rebuild).
    staging_path = SQLiteVecBackend._palace_identity(args.vec_path.rstrip("/\\") + ".tmp")
    print(f"2. Building staging palace at {staging_path}...")
    if os.path.exists(staging_path):
        shutil.rmtree(staging_path)  # our own scratch directory only
    os.makedirs(staging_path)
    try:
        os.chmod(staging_path, 0o700)
    except (OSError, NotImplementedError):
        pass

    backend = SQLiteVecBackend()
    rows = []
    for i, name in enumerate(to_copy, start=3):
        print(f"{i}. Migrating collection {name!r}...")
        try:
            col = client.get_collection(name)
            rows.append(
                _copy_collection(
                    backend,
                    args.chroma_path,
                    staging_path,
                    name,
                    col,
                    allow_invalid=args.allow_invalid,
                )
            )
        except Exception as exc:
            # A per-collection failure (unreadable source, or a name outside
            # the vec charset that create_collection rejects) marks THIS row
            # INCOMPLETE and names it; the other collections still get their
            # attempt, and the run exits 1 without claiming anything.
            print(f"   ERROR: collection {name!r} failed: {exc}")
            rows.append(
                {
                    "name": name,
                    "source": -1,
                    "imported": 0,
                    "skipped_no_embedding": 0,
                    "skipped_invalid": [],
                    "failed": 0,
                    "backend_count": 0,
                    "verified": False,
                }
            )

    # Rebuild the staged FTS index from documents after the bulk import rather
    # than trusting per-row writes (IRIS n4829 Q1(e)) — the backend's own
    # repair statement, under the staging palace's write lease, with the
    # transaction FINISHED inside the lease, so the swapped destination starts
    # provably consistent and a failed repair can never dangle or half-commit.
    try:
        handle = backend._clients.get(staging_path)
        if handle is not None:
            with handle.lock:
                fts_row = handle.conn.execute(
                    "SELECT value FROM meta WHERE key = 'fts5_available'"
                ).fetchone()
            if fts_row is not None and fts_row[0] == "1":
                from mempalace.palace import mine_palace_lock

                with handle.lock, mine_palace_lock(staging_path):
                    SQLiteVecBackend._rebuild_fts_rows(handle.conn)
                    handle.conn.commit()
    except Exception as exc:
        backend.close()
        print(
            f"ERROR: staged fts rebuild failed ({exc}); destination untouched, "
            f"staging kept at {staging_path}"
        )
        raise SystemExit(1) from exc
    else:
        backend.close()

    print("\nPer-collection report:")
    for row in rows:
        skipped_invalid = row.get("skipped_invalid", [])
        status = "INCOMPLETE" if not row["verified"] else ("PARTIAL" if skipped_invalid else "OK")
        print(
            f"   [{status}] {row['name']}: source={row['source']} imported={row['imported']} "
            f"skipped_no_embedding={row['skipped_no_embedding']} "
            f"skipped_invalid={len(skipped_invalid)} failed={row['failed']} "
            f"backend_count={row['backend_count']}"
        )
        if skipped_invalid:
            print(f"      invalid embeddings NOT copied: {', '.join(skipped_invalid)}")

    bad = [row for row in rows if not row["verified"]]
    staging_db = os.path.join(staging_path, _DB_FILENAME)
    if bad:
        print(
            "MIGRATION INCOMPLETE - data would be silently lost; the destination "
            f"was left untouched and the staging build is kept at {staging_path} "
            "for inspection. Fix the cause and rerun."
        )
        raise SystemExit(1)

    # 3. Verified: swap. Fold any surviving WAL into the main file first, then
    # move the OLD destination aside (never delete) and rename the staged
    # database in. Same-directory rename is atomic on POSIX and Windows.
    final_db = os.path.join(args.vec_path, _DB_FILENAME)
    wal = staging_db + "-wal"
    if os.path.exists(wal) and os.path.getsize(wal) > 0:
        conn = sqlite3.connect(staging_db)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    os.makedirs(args.vec_path, exist_ok=True)
    try:
        os.chmod(args.vec_path, 0o700)
    except (OSError, NotImplementedError):
        pass
    from mempalace.palace import mine_palace_lock

    # The swap writes the destination palace: hold the same palace lease every
    # other writer holds, so no live writer can be mid-write (or hold the old
    # sidecars) while .bak copies and the replace happen.
    with mine_palace_lock(SQLiteVecBackend._palace_identity(args.vec_path)):
        preserved = _preserve_and_swap(staging_db, final_db)
    if preserved:
        print(f"   Previous destination preserved: {', '.join(preserved)}")
    shutil.rmtree(staging_path, ignore_errors=True)

    size_mb = os.path.getsize(final_db) / 1024 / 1024
    total_rows = sum(row["imported"] for row in rows)
    print(f"\nMigrated {len(rows)} collection(s), {total_rows} drawers total.")
    print(f"   Palace: {args.vec_path} ({size_mb:.1f} MB)")
    if not_copied:
        print(
            f"   PARTIAL: collections NOT copied (still only in the source): "
            f"{', '.join(not_copied)}"
        )
    skipped_names = [doc_id for row in rows for doc_id in row.get("skipped_invalid", [])]
    if skipped_names:
        print(
            f"   PARTIAL: {len(skipped_names)} source drawer(s) NOT copied "
            f"(invalid embedding): {', '.join(skipped_names)}"
        )
    if skipped_names:
        print("Done! Migration finished; palace NOT fully migrated.")
    elif not_copied:
        print("Done! Migrated collections verified complete; palace NOT fully migrated.")
    else:
        print("Done! Migration verified complete.")


if __name__ == "__main__":
    main()
