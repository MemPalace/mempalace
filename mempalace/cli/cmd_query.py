# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def cmd_search(args):
    from ..query_sanitizer import sanitize_query, sanitizer_report

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    report = sanitizer_report(sanitize_query(args.query))
    if report:
        args.query = report["clean_query"]
        print(
            f"Query sanitized ({report['method']}): {report['original_length']} -> "
            f"{report['clean_length']} chars; searching for: {args.query}",
            file=sys.stderr,
        )
    if _search_args_forwardable(args) and _forward_search_to_hub(args, palace_path):
        return

    from ..searcher import SearchError, search

    experimental = {}
    if getattr(args, "include_media", False):
        experimental["include_media"] = True
    if getattr(args, "query_task", "search") != "search":
        experimental["query_task"] = args.query_task
    if getattr(args, "max_distance", None) is not None:
        experimental["max_distance"] = args.max_distance
    try:
        search(
            query=args.query,
            palace_path=palace_path,
            wing=args.wing,
            room=args.room,
            n_results=args.results,
            since=args.since,
            before=args.before,
            **experimental,
        )
    except SearchError:
        sys.exit(1)


def cmd_wakeup(args):
    """Show L0 (identity) + L1 (essential story) — the wake-up context."""
    from ..layers import MemoryStack

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    stack = MemoryStack(palace_path=palace_path)

    text = stack.wake_up(wing=args.wing)
    tokens = len(text) // 4
    print(f"Wake-up text (~{tokens} tokens):")
    print("=" * 50)
    print(text)


def cmd_split(args):
    """Split concatenated transcript mega-files into per-session files."""
    import sys

    from ..split_mega_files import main as split_main

    # Rebuild argv for split_mega_files argparse
    # Expand ~ and resolve to absolute path so split_mega_files sees a real path
    argv = ["--source", str(Path(args.dir).expanduser().resolve())]
    if args.output_dir:
        argv += ["--output-dir", args.output_dir]
    if args.dry_run:
        argv.append("--dry-run")
    if args.min_sessions != 2:
        argv += ["--min-sessions", str(args.min_sessions)]

    old_argv = sys.argv
    sys.argv = ["mempalace split"] + argv
    try:
        split_main()
    finally:
        sys.argv = old_argv


def cmd_migrate(args):
    """Migrate palace from a different ChromaDB version."""
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    if not _maintenance_requires_chroma(palace_path, "migrate"):
        raise SystemExit(2)
    from ..migrate import migrate

    ok = migrate(
        palace_path=palace_path,
        dry_run=args.dry_run,
        confirm=getattr(args, "yes", False),
    )
    if not ok:
        sys.exit(1)


def cmd_migrate_wings(args):
    """Normalize legacy wing names (strip leading/trailing separators)."""
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    from ..migrate import migrate_wing_names

    migrate_wing_names(
        palace_path=palace_path,
        dry_run=args.dry_run,
        confirm=getattr(args, "yes", False),
    )


def cmd_hallways(args):
    """List within-wing entity hallways (the auto-built associative graph)."""
    from ..hallways import list_hallways

    palace_path = (
        os.path.expanduser(args.palace)
        if getattr(args, "palace", None)
        else MempalaceConfig().palace_path
    )
    config = MempalaceConfig(palace_path=palace_path)
    if getattr(args, "dirty", False):
        _cmd_hallways_dirty(args, palace_path, config)
        return
    if getattr(args, "rebuild", False):
        from ..hallways import compute_hallways_for_wing
        from ..palace import get_collection
        from ..palace_graph import sqlite_grouped_counts_reader

        col = get_collection(palace_path, create=False, read_only=True)
        wing_filter = getattr(args, "wing", None)
        if wing_filter:
            wings = [wing_filter]
        else:
            reader = sqlite_grouped_counts_reader(config)
            rows = reader(palace_path, config.collection_name) if reader else None
            if rows is None:
                print("  --rebuild without --wing needs a sqlite-readable palace.")
                sys.exit(1)
            wings = sorted({str(r[1]) for r in rows if r[1]})
        # Scan and replace under the palace writer lock, like the other repair
        # commands: the hallway-file lock alone lets a mine add drawers and
        # save a newer snapshot between this scan and its save, which would
        # then be overwritten with stale results.
        total = 0
        with _repair_lock(palace_path):
            for w in wings:
                created = compute_hallways_for_wing(w, col=col, config=config)
                total += len(created)
                print(f"  {w:<36} {len(created):>7} hallways")
        print(f"  Rebuilt {total} hallways across {len(wings)} wing(s).")
        return
    if getattr(args, "prune_spellings", False):
        from ..hallways import prune_spelling_hallways

        apply = getattr(args, "yes", False)
        report = prune_spelling_hallways(config=config, apply=apply)
        doomed = report["self_links"] + report["duplicates"]
        print(
            f"  {doomed} of {report['total']} hallways are spelling artifacts: "
            f"{report['self_links']} self-links, {report['duplicates']} duplicate spellings."
        )
        for wing, n in list(report["by_wing"].items())[:8]:
            print(f"    {wing}: {n}")
        for label in report["sample"][:5]:
            print(f"    e.g. {label}")
        if not doomed:
            return
        if apply:
            print(f"  Removed {report['removed']}.")
        else:
            print("  Dry run. Re-run with --yes to remove them.")
        return

    rows = list_hallways(getattr(args, "wing", None), config=config)
    if not rows:
        print("No hallways yet -- they are built from drawer entities when you mine.")
        return
    rows.sort(key=lambda h: h.get("co_occurrence_count", 0), reverse=True)
    print(f"  {len(rows)} hallway(s):")
    for h in rows[: max(0, args.limit)]:
        label = h.get("label") or f"{h.get('entity_a', '?')} <-> {h.get('entity_b', '?')}"
        print(f"    {label}")


def _cmd_hallways_dirty(args, palace_path, config):
    """List the wings awaiting a deferred hallway recompute, or run it (--rebuild)."""
    import time

    from ..hallway_refresh import run_refresh
    from ..hallways import dirty_wings

    marks = dirty_wings(config)
    wing_filter = getattr(args, "wing", None)
    if wing_filter:
        marks = [m for m in marks if m["wing"] == wing_filter]
    if not marks:
        print("  No wing is waiting for a hallway recompute.")
        return
    if not getattr(args, "rebuild", False):
        now = time.time()
        print(f"  {len(marks)} wing(s) waiting for a hallway recompute:")
        for m in marks:
            age = max(0, int(now - m["first_marked_at"])) // 60
            print(f"    {m['wing']:<36} marked {age} min ago")
        print("  Run `mempalace hallways --rebuild --dirty` to recompute them now.")
        return
    failed = 0
    for m in marks:
        result = run_refresh({"palace_path": palace_path, "wing": m["wing"]})
        if result.get("success"):
            print(f"  {m['wing']:<36} {result.get('hallways', 0):>7} hallways")
        else:
            failed += 1
            print(f"  {m['wing']:<36} failed: {result.get('error')}", file=sys.stderr)
    if failed:
        sys.exit(1)


def cmd_export(args):
    from ..exporter import export_palace

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    export_palace(palace_path, os.path.expanduser(args.output_dir))


def cmd_status(args):
    from ..knowledge_graph import knowledge_graph_notice
    from ..miner import status

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    status(palace_path=palace_path)
    notice = knowledge_graph_notice(palace_path, explicit=bool(args.palace))
    if notice:
        print(f"\n  Note: {notice}")
