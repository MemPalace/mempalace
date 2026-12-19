"""CLI handler for ``mempalace migrate-backend``."""


def cmd_migrate_backend(args):
    from ..migrate import confirm_destructive_action
    from ..migrate_backend import migrate_backend

    palace_path = _resolve_palace_path(args)
    target = args.to_backend
    source = getattr(args, "from_backend", None)
    dry_run = getattr(args, "dry_run", False)
    batch_size = getattr(args, "batch_size", 2048)

    if not dry_run and not confirm_destructive_action(
        f"Migrate palace backend to {target!r}",
        palace_path,
        assume_yes=getattr(args, "yes", False),
    ):
        print("Aborted.")
        sys.exit(1)

    try:
        result = migrate_backend(
            palace_path,
            target,
            source_backend=source,
            dry_run=dry_run,
            batch_size=batch_size,
        )
    except Exception as exc:
        print(f"Backend migration failed: {exc}", file=sys.stderr)
        sys.exit(1)

    total = sum(result.collections.values())
    if result.dry_run:
        print(
            f"[dry-run] Would migrate {total:,} rows in {result.palace_path} "
            f"from {result.source_backend!r} to {result.target_backend!r} without re-embedding:"
        )
        for name, cnt in result.collections.items():
            print(f"  - {name}: {cnt:,} rows")
        print("Re-run without --dry-run to execute.")
        return

    print(
        f"Migrated {total:,} rows from {result.source_backend!r} to {result.target_backend!r} "
        f"in {result.elapsed_seconds:.1f}s (no re-embedding)."
    )
    for name, cnt in result.collections.items():
        print(f"  - {name}: {cnt:,} rows")
    if result.archive_path:
        print(f"Previous backend artifacts archived at: {result.archive_path}")
    print(f"Updated config.json backend = {result.target_backend!r}.")
