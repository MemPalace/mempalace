# Fragment of mempalace.cli — executed into the package namespace.
# `mempalace wal replay`: finish writes a crash interrupted (mempalace/wal_replay.py).


def cmd_wal(args):
    import json

    from ..wal_replay import FAILED, LOST, REDO, REVIEW, UNVERIFIED, replay

    if getattr(args, "wal_action", None) != "replay":
        print("usage: mempalace wal replay [--apply] [--json]")
        sys.exit(2)
    palace = getattr(args, "palace", None)
    palace_path = os.path.expanduser(palace) if palace else MempalaceConfig().palace_path
    if not os.path.isdir(palace_path):
        print(f"mempalace: no palace found at {palace_path}", file=sys.stderr)
        sys.exit(1)
    kg_path = paths.knowledge_graph_path(palace_path, explicit=bool(palace))
    # Every writer of this palace holds this lock, so an intent still without
    # an outcome while we hold it belongs to a write that died.
    lock = _repair_lock(palace_path) if args.apply else contextlib.nullcontext()
    with lock:
        report = replay(palace_path, kg_path, apply=args.apply)

    writes = report["writes"]
    failed = any(w["state"] == FAILED for w in writes)
    if args.json:
        print(json.dumps(report, indent=2))
        if failed:
            sys.exit(1)
        return

    print(f"  {len(writes)} interrupted write(s) for {palace_path}")
    for w in writes:
        print(f"    {w['timestamp']}  {w['operation']:<16} {w['state']:<10} {w['subject']}")
        if w["detail"]:
            print(f"      {w['detail']}")
    if report["unreadable"]:
        print(f"\n  {report['unreadable']} unreadable log line(s) were skipped.")
    if report["other_target"]:
        print(f"  {report['other_target']} interrupted write(s) belong to another palace.")
    if report["legacy"]:
        print(
            f"  {report['legacy']} unfinished write(s) were logged before entries had IDs. "
            "They cannot be matched to a palace and are never replayed."
        )
    states = {w["state"] for w in writes}
    if states & {LOST, REVIEW, UNVERIFIED}:
        print("\n  Writes marked lost, review or unverified need you; replay leaves them alone.")
    if args.apply:
        print(f"\n  Redid {sum(w['state'] == REDO for w in writes)} write(s).")
    elif writes:
        print("\n  Nothing written. A write still in progress is listed too.")
        print("  Re-run with --apply to redo the ones marked redo.")
    if failed:
        sys.exit(1)
