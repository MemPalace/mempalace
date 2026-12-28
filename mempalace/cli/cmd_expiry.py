# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def cmd_purge_expired(args):
    """Delete drawers past their expiry, or preview that."""
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path

    from ..expiry_purge import purge_expired
    from ..palace import MineAlreadyRunning, _open_collection_or_explain
    from ..wal import _wal_log

    if _open_collection_or_explain(palace_path, read_only=True) is None:
        sys.exit(1)
    try:
        report = purge_expired(palace_path, wing=args.wing, dry_run=args.dry_run, wal_log=_wal_log)
    except MineAlreadyRunning as exc:
        print(f"mempalace: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - user-facing CLI guard
        print(f"mempalace: purge-expired failed: {exc}", file=sys.stderr)
        sys.exit(1)

    due = report["expired"] - report["held"]
    print(f"\n  Scanned:  {report['scanned']} drawers")
    print(f"  Expired:  {report['expired']}")
    if report["held"]:
        print(f"  Held:     {report['held']}  (their file still has drawers that are not expired)")
    for wing, count in sorted(report["by_wing"].items(), key=lambda item: (-item[1], item[0])):
        print(f"    {wing}: {count}")
    if not args.dry_run:
        print(
            f"\n  Deleted {report['removed_drawers']} drawers, "
            f"{report['removed_closets']} closets.\n"
        )
    elif due:
        print(f"\n  Dry run: {due} drawers would be deleted. Re-run with --apply to delete them.\n")
    else:
        print("\n  Nothing to delete.\n")
