# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def cmd_palace_set_embedder(args):
    """Record (or force-override) a palace's embedder identity (RFC 001).

    Resolves the ``unknown`` state for a legacy palace, or records a specific
    model with ``--model``. It records identity on the palace only; it does not
    change the configured model — when the two differ it prints how to align
    ``MEMPALACE_EMBEDDING_MODEL``. ``--force`` overwrites an existing,
    differently-named identity.
    """
    from ..backends.base import EmbedderIdentityMismatchError, EmbedderIdentityRecordError
    from ..embedding import UnknownEmbeddingModelError
    from ..palace import set_palace_embedder_identity

    config = MempalaceConfig()
    palace_path = os.path.abspath(
        os.path.expanduser(args.palace) if args.palace else config.palace_path
    )
    model = getattr(args, "model", None)
    try:
        old, new = set_palace_embedder_identity(
            palace_path,
            model=model,
            force=getattr(args, "force", False),
            backend=_backend_arg(args),
        )
    except (
        EmbedderIdentityMismatchError,
        EmbedderIdentityRecordError,
        UnknownEmbeddingModelError,
    ) as exc:
        # A misspelled --model (or configured model) is refused before the
        # palace is opened, so nothing was created.
        print(f"  ✗ {exc}")
        raise SystemExit(2) from exc
    if old is None:
        print(f"  ✓ recorded embedder identity: {new.model_name} (dim={new.dimension})")
    elif old.model_name == new.model_name:
        print(f"  ✓ embedder identity unchanged: {new.model_name} (dim={new.dimension})")
    else:
        print(
            f"  ✓ embedder identity changed: {old.model_name} → {new.model_name} "
            f"(dim={new.dimension})"
        )
    # set-embedder records the palace's identity; it does not change the
    # configured model. If they differ, the next normal open would mismatch —
    # tell the user how to align them.
    configured = config.embedding_model
    if new.model_name and configured and new.model_name != configured:
        print(
            f"  ⚠ configured model is {configured!r}; set MEMPALACE_EMBEDDING_MODEL="
            f"{new.model_name} (or embedding_model in config.json) so normal opens of this palace match."
        )


def cmd_repair_status(args):
    """HNSW capacity health check; ``--deep`` also searches each index.

    Without ``--deep`` this only reads, and exits 0 whatever it reports. With
    it, the exit status is 1 unless every index the palace has answered.
    """
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    if not _maintenance_requires_chroma(palace_path, "repair-status"):
        raise SystemExit(2)
    from ..repair import status as repair_status

    deep = getattr(args, "deep", False)
    result = repair_status(palace_path=palace_path, deep=deep)
    if not deep or result.get("status") == "empty":
        return
    if "drawers" not in result:
        raise SystemExit(1)
    drawers, closets = result["drawers"]["load"], result["closets"]["load"]
    # Closets are optional: a palace may never have built any.
    if drawers["status"] != "ok" or closets["status"] not in ("ok", "absent"):
        raise SystemExit(1)


def cmd_integrity_check(args):
    """Full ``PRAGMA quick_check`` of the palace, in a child process.

    The maintenance half of the post-mine check: a batch runner can set
    ``MEMPALACE_INTEGRITY_FULL_CHECK_INTERVAL_HOURS=0`` for its mines and run
    this once at the end. Reuses a clean result while the palace is
    unchanged unless ``--force``. Reports only; ``mempalace repair`` heals.
    """
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    if not _maintenance_requires_chroma(palace_path, "integrity-check"):
        raise SystemExit(2)
    import time as _time

    from ..integrity_check import all_unverified, run_full_check

    outcome = run_full_check(palace_path, force=getattr(args, "force", False))
    if outcome.cached:
        when = (
            _time.strftime("%Y-%m-%d %H:%M", _time.localtime(outcome.checked_at))
            if outcome.checked_at
            else "the last check"
        )
        print(f"  ✓ clean: palace unchanged since the full check at {when} (--force to re-run)")
        return
    if not outcome.errors:
        print("  ✓ clean: PRAGMA quick_check found no issues")
        return
    print(f"  ✗ integrity check failed: {len(outcome.errors)} issue(s)")
    for message in outcome.errors[:5]:
        print(f"    - {message}")
    if len(outcome.errors) > 5:
        print(f"    ... and {len(outcome.errors) - 5} more")
    if all_unverified(outcome.errors):
        print("  Palace not verified. Re-run the integrity check.")
        raise SystemExit(1)
    print("  Stop all MemPalace writers, back up the palace, then run `mempalace repair`.")
    raise SystemExit(1)


def _finish_legacy_repair(backend, palace_path, collection_name, col, total, args):
    """Extract, back up, and rebuild. Caller holds the mine lease."""
    import shutil

    from ..backups import copy_palace_dir
    from ..migrate import contains_palace_database
    from ..repair import (
        RebuildCollectionError,
        TruncationDetected,
        _close_chroma_handles,
        _extract_drawers,
        _post_rebuild_cleanup,
        _promote_temp_collection,
        _rebuild_collection_via_temp,
        _unusable_rebuilt_indexes,
        check_extraction_safety,
        index_read_recovery_guidance,
    )

    # Extract all drawers in batches
    print("\n  Extracting drawers...")
    batch_size = 5000
    all_ids, all_docs, all_metas = _extract_drawers(col, total, batch_size)
    print(f"  Extracted {len(all_ids)} drawers")

    # ── 10,000-drawer guard ──────────────────────────────────────────────────
    # Cross-check against the SQLite ground truth before doing anything
    # destructive. Catches the user-reported case where chromadb's
    # collection-layer get() silently caps at 10,000 rows even on much
    # larger palaces (e.g. after manual HNSW quarantine). Override with
    # --confirm-truncation-ok only after independently verifying the
    # extraction count is real.
    try:
        check_extraction_safety(
            palace_path,
            len(all_ids),
            confirm_truncation_ok=getattr(args, "confirm_truncation_ok", False),
            collection_name=collection_name,
        )
    except TruncationDetected as e:
        print(e.message)
        return None

    palace_path = os.path.normpath(palace_path)
    backup_path = palace_path + ".backup"
    if os.path.exists(backup_path):
        if not contains_palace_database(backup_path):
            print(
                "  Backup validation failed: backup path exists but does not contain chroma.sqlite3. "
                f"Please remove or rename: {backup_path}"
            )
            return None
        shutil.rmtree(backup_path)
    print(f"  Backing up to {backup_path}...")
    copy_palace_dir(palace_path, backup_path, log=print)

    try:
        filed = _rebuild_collection_via_temp(
            backend,
            palace_path,
            all_ids,
            all_docs,
            all_metas,
            batch_size,
            collection_name=collection_name,
            progress=print,
        )
    except RebuildCollectionError as e:
        print(f"  Repair failed: {e}")
        if getattr(e, "live_replaced", False):
            temp_name = f"{collection_name}__repair_tmp"
            print(f"  Attempting recovery: promoting verified copy from '{temp_name}'...")
            try:
                _close_chroma_handles(palace_path, backend=backend)
                _promote_temp_collection(
                    backend,
                    palace_path,
                    temp_name,
                    collection_name,
                    len(all_ids),
                    batch_size,
                    progress=print,
                )
                print("  Recovery succeeded: live collection restored from the verified temp copy.")
            except Exception as promote_error:
                print(f"  Automatic recovery failed: {promote_error}")
                print(
                    f"  The verified pre-swap copy still survives under '{temp_name}' -- do NOT "
                    f"delete it. Recover manually by promoting it, or restore the full-directory "
                    f"backup at: {backup_path}"
                )
        sys.exit(1)

    # The bulk delete + re-upsert cycle above leaves the FTS5 inverted index
    # inconsistent, which fails the next repair's integrity preflight.
    _post_rebuild_cleanup(palace_path, backend=backend, progress=print)
    unusable = _unusable_rebuilt_indexes(palace_path, [collection_name])
    if unusable:
        print(f"\n  Repair failed: the rebuilt index cannot be searched: {'; '.join(unusable)}")
        print(index_read_recovery_guidance())
        print(f"  Backup saved at {backup_path}")
        sys.exit(1)
    return filed, backup_path


def _legacy_repair_after_prompt(palace_path, collection_name, args):
    """Confirm, then open a fresh client and extract under a fresh lease.

    The caller closed its client before releasing the lease (holding a live
    client outside the lease is the race that lock exists to close), so this
    path must build a new backend *after* the unbounded prompt and close it
    before releasing the lease. Returns None if declined.
    """
    from ..backends.chroma import ChromaBackend
    from ..migrate import confirm_destructive_action
    from ..palace import MineAlreadyRunning, mine_palace_lock
    from ..repair import index_read_recovery_guidance, preflight_legacy_index_open

    if not confirm_destructive_action("Repair", palace_path, assume_yes=False):
        return None
    try:
        with mine_palace_lock(palace_path):
            preflight_legacy_index_open(palace_path, collection_name)
            backend = ChromaBackend()
            try:
                try:
                    col = backend.get_collection(palace_path, collection_name)
                    total = col.count()
                    print(f"  Drawers found: {total}")
                except Exception as e:
                    print(f"  Error reading palace: {e}")
                    print(index_read_recovery_guidance())
                    return None
                if total == 0:
                    print("  Nothing to repair.")
                    return None
                return _finish_legacy_repair(
                    backend, palace_path, collection_name, col, total, args
                )
            finally:
                backend.close()
    except MineAlreadyRunning as exc:
        print(f"  Another writer already holds this palace: {exc}")
        print("  Repair stopped before extracting or copying anything; nothing changed.")
        raise SystemExit(2) from exc


def _exit_if_writer_active(result) -> None:
    """Exit 2, like the other repair modes, when another writer held the palace."""
    if result.get("reason") == "writer-active":
        raise SystemExit(2)


def _repair_max_seq_id(palace_path, args) -> None:
    """``repair --mode max-seq-id``."""
    from ..repair import repair_max_seq_id

    result = repair_max_seq_id(
        palace_path,
        segment=getattr(args, "segment", None),
        from_sidecar=getattr(args, "from_sidecar", None),
        backup=getattr(args, "backup", True),
        dry_run=getattr(args, "dry_run", False),
        assume_yes=getattr(args, "yes", False),
    )
    _exit_if_writer_active(result)


def _repair_fts_rebuild(palace_path, args) -> None:
    """``repair --mode fts-rebuild``: exit 2 on a held lease, 1 on any non-success."""
    from ..repair import rebuild_fts5_index

    result = rebuild_fts5_index(palace_path, dry_run=getattr(args, "dry_run", False))
    _exit_if_writer_active(result)
    if result["status"] not in ("rebuilt", "dry-run", "no-fts5"):
        sys.exit(1)


def _cmd_sqlite_salvage(args):
    """Create an offline salvage artifact without entering normal repair paths."""
    from ..sqlite_salvage import SQLiteSalvageError, salvage_sqlite

    if getattr(args, "repair_action", None) or getattr(args, "archive_existing", False):
        print("  Salvage cannot be combined with rebuild-index or --archive-existing.")
        raise SystemExit(2)
    try:
        salvage_sqlite(
            getattr(args, "source", None),
            getattr(args, "palace", None),
            dry_run=getattr(args, "dry_run", False),
            timeout=getattr(args, "salvage_timeout", 300),
        )
    except SQLiteSalvageError as exc:
        print(f"  SQLite salvage stopped: {exc}")
        raise SystemExit(2) from exc


def cmd_repair(args):
    """Dispatch ordinary repair or explicitly requested offline SQLite salvage."""
    if getattr(args, "mode", "legacy") == "salvage-sqlite":
        _cmd_sqlite_salvage(args)
    else:
        _cmd_regular_repair(args)


def _cmd_regular_repair(args):
    """Rebuild palace vector index from SQLite metadata.

    On success the palace SQLite file is VACUUMed and the FTS5 index is
    rebuilt, so the next repair's integrity preflight reads a consistent
    database.
    """
    config = MempalaceConfig()
    collection_name = config.collection_name
    palace_path = os.path.abspath(
        os.path.expanduser(args.palace) if args.palace else config.palace_path
    )
    if not _maintenance_requires_chroma(palace_path, "repair"):
        raise SystemExit(2)

    from ..backends.chroma import ChromaBackend
    from ..migrate import confirm_destructive_action, contains_palace_database
    from ..palace import MineAlreadyRunning, mine_palace_lock
    from ..repair import (
        _preview_legacy_repair,
        index_read_recovery_guidance,
        maybe_repair_poisoned_max_seq_id_before_rebuild,
        preflight_legacy_index_open,
        print_sqlite_integrity_abort,
        resolve_repair_preflight_errors,
        sqlite_integrity_errors,
    )

    if getattr(args, "repair_action", None) == "rebuild-index":
        args.mode = "from-sqlite"
        args.archive_existing = True

    # Modes that never embed run before the embedding-model gate: a
    # misconfigured model must not stand between an operator and a repair
    # that does not use it.
    sqlite_only_mode = {
        "max-seq-id": _repair_max_seq_id,
        "fts-rebuild": _repair_fts_rebuild,
    }.get(getattr(args, "mode", "legacy"))
    if sqlite_only_mode is not None:
        sqlite_only_mode(palace_path, args)
        return

    if not getattr(args, "dry_run", False):
        _exit_on_misspelled_embedding_model()

    if getattr(args, "mode", "legacy") == "from-sqlite":
        from ..migrate import confirm_destructive_action
        from ..repair import (
            RebuildCleanupError,
            RebuildPartialError,
            move_aaak_after_rebuild,
            rebuild_from_sqlite,
        )

        source_path = getattr(args, "source", None)
        source_path = (
            os.path.abspath(os.path.expanduser(source_path)) if source_path else palace_path
        )
        archive_existing = getattr(args, "archive_existing", False)

        # Gate any path that touches the user's existing palace dir
        # behind confirm_destructive_action. The legacy mode already
        # gates; from-sqlite needs the same protection because:
        # (a) --archive-existing renames the existing palace,
        # (b) --source PATH writes into --palace dir which the user
        #     may not realize is also a palace.
        # No prompt when source != dest AND dest does not exist (pure
        # extract-into-fresh-dir case is non-destructive to existing
        # palaces).
        # A --dry-run only reads the source SQLite and prints a plan — it
        # never archives, creates, or writes — so it must not trip the
        # destructive-action confirmation.
        dry_run = getattr(args, "dry_run", False)
        is_destructive_to_dest = source_path == palace_path or os.path.exists(palace_path)
        if (
            not dry_run
            and is_destructive_to_dest
            and not confirm_destructive_action(
                "Rebuild from SQLite", palace_path, assume_yes=getattr(args, "yes", False)
            )
        ):
            return

        try:
            counts = rebuild_from_sqlite(
                source_palace=source_path,
                dest_palace=palace_path,
                archive_existing_dest=archive_existing,
                dry_run=dry_run,
            )
        except RebuildPartialError as exc:
            # The error itself was already printed by rebuild_from_sqlite
            # with recovery instructions; surface a non-zero exit so
            # scripts and CI gates see the failure.
            print(
                "\n  Rebuild partial — see message above. "
                f"Failed in collection: {exc.failed_collection}"
            )
            sys.exit(1)
        except RebuildCleanupError:
            # All rows may have landed, but rebuild_from_sqlite deliberately
            # withholds success until every index answers a search and the FTS5
            # rebuild, VACUUM, and quick_check are clean. Its exception already
            # includes the retained destination and archive/source recovery paths.
            print("\n  Rebuild cleanup failed -- see recovery details above.")
            sys.exit(1)
        # An empty counts dict is rebuild_from_sqlite's documented signal
        # for a validation refusal (missing source, existing dest,
        # in-place without --archive-existing). The library already
        # printed an actionable message; exit non-zero so unattended
        # scripts/CI distinguish "invalid inputs" from a successful
        # rebuild that legitimately found zero rows (which still returns
        # a populated dict with 0-valued counts).
        if not counts:
            sys.exit(1)
        move_aaak_after_rebuild(palace_path, dry_run=dry_run)
        return

    db_path = os.path.join(palace_path, "chroma.sqlite3")

    if not os.path.isdir(palace_path):
        print(f"\n  No palace found at {palace_path}")
        return
    if not contains_palace_database(palace_path):
        print(f"\n No palace database found at {db_path}")
        return

    # Run the SQLite integrity preflight before any chromadb client open.
    # ChromaDB's rust binding raises pyo3_runtime.PanicException on a
    # malformed page, which is not a regular Exception subclass and
    # propagates past the try/except below — the user gets a 30-line
    # stack trace instead of the friendly abort message. Run quick_check
    # here so we can surface the clear recovery instructions and exit
    # cleanly before chromadb's compactor touches the disk.
    dry_run = getattr(args, "dry_run", False)
    # The FTS5 autoheal inside this call is a write, so a --dry-run predicts
    # its outcome instead of performing it (an auto-healable FTS5 error must
    # not surface as an abort in a preview).
    sqlite_errors = resolve_repair_preflight_errors(
        palace_path, sqlite_integrity_errors(palace_path), dry_run=dry_run
    )
    if sqlite_errors:
        print_sqlite_integrity_abort(palace_path, sqlite_errors)
        sys.exit(1)

    preflight = maybe_repair_poisoned_max_seq_id_before_rebuild(
        palace_path,
        backup=getattr(args, "backup", True),
        dry_run=dry_run,
        assume_yes=getattr(args, "yes", False),
    )
    if preflight is not None:
        _exit_if_writer_active(preflight)
        return

    print(f"\n{'=' * 55}")
    print(" MemPalace Repair")
    print(f"{'=' * 55}\n")
    print(f"  Palace: {palace_path}")

    if dry_run:
        # Return before the backend is used at all: the chromadb client this
        # path opens is itself a write to chroma.sqlite3 (measured — the file
        # hash changes on get_collection alone, before count()), so a preview
        # that reached it could not be inert. Staying off the chromadb layer
        # also keeps a dry run clear of the layer repair is separately reported
        # to segfault in on a large palace. Exit non-zero on an
        # unreadable count for parity with the from-sqlite preview above, so
        # `--dry-run && repair --yes` cannot walk into the destructive run
        # after a failed preview.
        if not _preview_legacy_repair(
            palace_path=palace_path,
            collection_name=collection_name,
            confirm_truncation_ok=getattr(args, "confirm_truncation_ok", False),
        ):
            sys.exit(1)
        return

    # Hold this palace's mine lease across extraction, backup, and rebuild.
    # Those steps take minutes on a large palace and used to run unlocked, so
    # a hook miner starting in that window won the lock and the rebuild then
    # died with MineAlreadyRunning, discarding both the extraction and the
    # backup. rebuild_index and rebuild_from_sqlite already take the lease up
    # front; the per-batch acquires inside the rebuild re-enter on this thread.
    # The confirmation prompt is not part of that work: input() has no timeout,
    # so it runs with the lease released. --yes skips the prompt and keeps one
    # hold for the whole pass.
    assume_yes = bool(getattr(args, "yes", False))
    try:
        with mine_palace_lock(palace_path):
            preflight_legacy_index_open(palace_path, collection_name)
            backend = ChromaBackend()
            # Try to read existing drawers
            try:
                col = backend.get_collection(palace_path, collection_name)
                total = col.count()
                print(f"  Drawers found: {total}")
            except Exception as e:
                print(f"  Error reading palace: {e}")
                print(index_read_recovery_guidance())
                return

            if total == 0:
                print("  Nothing to repair.")
                return

            if assume_yes:
                if not confirm_destructive_action("Repair", palace_path, assume_yes=True):
                    return
            else:
                # Drop the client before the lease. A live client with the
                # lease released is the race this lock exists to close.
                backend.close()
                col = None

            if col is not None:
                finished = _finish_legacy_repair(
                    backend, palace_path, collection_name, col, total, args
                )
                if finished is None:
                    return
                filed, backup_path = finished
    except MineAlreadyRunning as exc:
        print(f"  Another writer already holds this palace: {exc}")
        print("  Repair stopped before reading or copying anything; nothing changed.")
        raise SystemExit(2) from None

    if not assume_yes:
        # The interactive branch closed the client before releasing the lease;
        # the helper opens a fresh one only after the confirmation prompt.
        finished = _legacy_repair_after_prompt(palace_path, collection_name, args)
        if finished is None:
            return
        filed, backup_path = finished

    print(f"\n  Repair complete. {filed} drawers rebuilt.")
    print(f"  Backup saved at {backup_path}")
    print(f"\n{'=' * 55}\n")
