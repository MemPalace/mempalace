# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def _normalize_sync_include_ignored(args) -> list[str]:
    values: list[str] = []
    for raw in getattr(args, "include_ignored", None) or []:
        values.extend(part.strip() for part in str(raw).split(",") if part.strip())
    return values


def _parse_sync_manifest_arg(args):
    """Validate and load ``--manifest`` (and ``--include-ignored``) on ``mempalace sync``."""
    manifest_path = getattr(args, "manifest", None)
    include_ignored = _normalize_sync_include_ignored(args)
    if manifest_path is None:
        if include_ignored:
            print("mempalace: sync --include-ignored requires --manifest", file=sys.stderr)
            sys.exit(2)
        return None
    if not str(manifest_path).strip():
        print("mempalace: invalid changed-set manifest: path must be non-empty", file=sys.stderr)
        sys.exit(2)
    if not args.dir:
        print("mempalace: sync --manifest requires a project root argument", file=sys.stderr)
        sys.exit(2)
    if args.root:
        print(
            "mempalace: sync --manifest accepts a single project root (do not combine with --root)",
            file=sys.stderr,
        )
        sys.exit(2)
    from ..changed_set import load_changed_set_manifest

    try:
        return load_changed_set_manifest(manifest_path)
    except (OSError, ValueError) as exc:
        print(f"mempalace: invalid changed-set manifest: {exc}", file=sys.stderr)
        sys.exit(2)


def _build_daemon_sync_payload(args, changed_set) -> dict:
    # Resolved here, as sync_palace resolves them on the direct route: the
    # daemon keeps the cwd it was started in.
    payload = {
        "dir": os.path.realpath(os.path.expanduser(args.dir)) if args.dir else None,
        "root": [os.path.realpath(os.path.expanduser(root)) for root in args.root or []],
        "wing": args.wing,
        "dry_run": args.dry_run,
    }
    if changed_set is not None:
        payload["changed_set"] = changed_set
        payload["agent"] = getattr(args, "agent", "mempalace")
        include_ignored = _normalize_sync_include_ignored(args)
        if include_ignored:
            payload["include_ignored"] = include_ignored
    return payload


def cmd_sync(args):
    """Prune drawers whose source files are gitignored, deleted, or moved."""
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    changed_set = _parse_sync_manifest_arg(args)

    routing = _resolve_cli_write_routing_or_exit(
        args,
        "sync",
    )
    if routing.use_daemon:
        _submit_daemon_cli_job(
            "sync",
            _build_daemon_sync_payload(args, changed_set),
            args,
            background=bool(getattr(args, "background", False)),
            auto_start=routing.decision.auto_start_daemon,
        )
        return

    # A live HTTP hub for this palace holds the MCP writer lease, so a
    # direct sync here would be refused. Hand the job to the hub instead,
    # the way mine and search already do. Reached only on the
    # direct route: an explicit --daemon request keeps the daemon.
    if _sync_args_forwardable(args) and _forward_sync_to_hub(args, palace_path):
        return

    from ..backends import detect_backend_for_path
    from ..palace import (
        MineAlreadyRunning,
        MineFileErrors,
        _backend_artifact_label,
        resolve_backend_name,
    )
    from ..sync import sync_palace
    from ..wal import _wal_log

    if not os.path.isdir(palace_path):
        print(f"\n  No palace found at {palace_path}")
        return
    try:
        backend_name = resolve_backend_name(palace_path)
    except Exception as exc:  # noqa: BLE001 - user-facing CLI guard
        print(f"\n  Could not resolve palace backend: {exc}", file=sys.stderr)
        return
    if detect_backend_for_path(palace_path) is None:
        print(
            f"\n  Palace dir at {palace_path} exists but has no "
            f"{_backend_artifact_label(backend_name)} yet."
        )
        print("  Run: mempalace mine <dir>")
        return

    project_dirs = []
    if args.dir:
        project_dirs.append(os.path.expanduser(args.dir))
    project_dirs.extend(os.path.expanduser(r) for r in args.root)
    project_dirs = project_dirs or None

    print(f"\n{'=' * 55}")
    print("  MemPalace Sync -- Gitignore-aware drawer prune")
    print(f"{'=' * 55}")
    print(f"  Palace:   {palace_path}")
    if args.wing:
        print(f"  Wing:     {args.wing}")
    if project_dirs:
        for p in project_dirs:
            print(f"  Project:  {p}")
    if args.dry_run:
        print("  Mode:     DRY RUN (no deletions)")
    else:
        print("  Mode:     APPLY (deleting drawers)")
    print(f"{'-' * 55}\n")

    try:
        if changed_set is not None:
            from ..changed_set import format_changed_set_summary, sync_changed_sources

            report = sync_changed_sources(
                palace_path=palace_path,
                project_root=project_dirs[0],
                changed=changed_set["changed"],
                deleted=changed_set["deleted"],
                wing=args.wing,
                agent=getattr(args, "agent", "mempalace"),
                dry_run=args.dry_run,
                include_ignored=_normalize_sync_include_ignored(args) or None,
                wal_log=_wal_log,
            )
            print(format_changed_set_summary(report))
            print(f"\n{'=' * 55}\n")
            return
        report = sync_palace(
            palace_path=palace_path,
            project_dirs=project_dirs,
            wing=args.wing,
            dry_run=args.dry_run,
            wal_log=_wal_log,
        )
    except MineAlreadyRunning as exc:
        print(f"mempalace: {exc}", file=sys.stderr)
        sys.exit(1)
    except MineFileErrors as exc:
        print(f"mempalace: {exc}", file=sys.stderr)
        sys.exit(1)
    except ValueError as exc:
        print(f"mempalace: {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print(f"mempalace: sync failed: {exc}", file=sys.stderr)
        sys.exit(1)

    removed_suffix = "(would remove)" if args.dry_run else "(removed)"
    print(f"  Scanned:        {report['scanned']}")
    print(f"  Kept:           {report['kept']}")
    print(f"  Gitignored:     {report['gitignored']}  {removed_suffix}")
    print(f"  Missing:        {report['missing']}  {removed_suffix}")
    print(f"  Unresolved:     {report['unresolved']}  (kept)")
    print(f"  No source:      {report['no_source']}  (kept)")
    print(f"  Out of scope:   {report['out_of_scope']}  (kept)")
    if report.get("preserved"):
        print(
            f"  Preserved:      {report['preserved']}  (kept: conversation, diary or manual memory)"
        )

    by_source = report.get("by_source") or {}
    if by_source:
        top = sorted(by_source.items(), key=lambda kv: -kv[1])[:5]
        label = "Top sources to remove" if args.dry_run else "Top sources removed"
        print(f"\n  {label}:")
        for src, n in top:
            print(f"    {src}  ({n})")

    if report["unresolved"]:
        print("\n  Unresolved drawers are kept: nothing here could show their source file is gone.")
        unresolved_sources = report.get("unresolved_by_source") or {}
        if unresolved_sources:
            top = sorted(unresolved_sources.items(), key=lambda kv: -kv[1])[:5]
            for src, n in top:
                print(f"    {src}  ({n})")
            rest = len(unresolved_sources) - len(top)
            if rest:
                print(f"    and {rest} more source file(s)")

    if args.dry_run:
        if report["gitignored"] + report["missing"] > 0:
            print("\n  Re-run with --apply to commit these deletions.")
    else:
        print(
            f"\n  Removed {report['removed_drawers']} drawers, {report['removed_closets']} closets."
        )

    print(f"\n{'=' * 55}\n")


def _daemon_job_exit_code(job: dict) -> int:
    """Replay a result without losing a separate terminal-job failure."""
    from ..service import print_job_result

    result = job.get("result")
    exit_code = print_job_result(result)
    if job.get("state") != "succeeded":
        reported = isinstance(result, dict) and (
            result.get("stderr") or (result.get("success") is not True and result.get("error"))
        )
        if not reported:
            error = job.get("error") or {}
            message = (
                error.get("message", "unknown error") if isinstance(error, dict) else str(error)
            )
            print(f"mempalace: daemon job failed: {message}", file=sys.stderr)
        return exit_code or 1
    return exit_code


def _submit_daemon_cli_job(
    kind: str,
    payload: dict,
    args,
    *,
    background: bool,
    auto_start: bool = True,
    timeout: float | None = None,
    dedupe_key: str | None = None,
) -> None:
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    backend = _backend_arg(args)
    from ..daemon import DaemonError, DaemonWaitTimeout, submit_job

    try:
        job = submit_job(
            kind,
            payload,
            palace_path=palace_path,
            backend=backend,
            wait=not background,
            auto_start=auto_start,
            **({"timeout": timeout} if timeout is not None else {}),
            **({"dedupe_key": dedupe_key} if dedupe_key is not None else {}),
            # A job refused the palace lock is deferred, not failed, so
            # it never becomes terminal while the holder lives. Waiting it out
            # would strand this terminal behind a peer that can outlive the
            # default hour; report the parked job instead. A job that is really
            # running (a long mine) is still waited out.
            stop_on_lock_deferral=not background,
        )
    except DaemonWaitTimeout as exc:
        # Accepted, and the daemon still runs it: not a failed submission.
        palace_flag = f"--palace {shlex.quote(args.palace)} " if args.palace else ""
        print(
            f"mempalace: stopped waiting; daemon job {exc.job_id} is still {exc.state} "
            f"(check it with: mempalace {palace_flag}daemon jobs)",
            file=sys.stderr,
        )
        sys.exit(1)
    except DaemonError as exc:
        print(f"mempalace: daemon submission failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if background:
        print(f"Submitted daemon job {job['id']} ({kind})")
        return

    from ..daemon import job_deferred_by_lock

    if job_deferred_by_lock(job):
        reason = (job.get("error") or {}).get("message") or "the palace write lock is held"
        # --palace is global, so it has to be echoed back ahead of the
        # subcommand: without it the suggestion silently lists the DEFAULT
        # palace's queue (or nothing at all) instead of the one this job is
        # parked in -- a wrong answer that looks authoritative.
        # `daemon jobs` and not `daemon wait`: we just declined to wait out the
        # holder, so pointing the operator at a command that blocks on the very
        # state we could not wait for would undo the point of this branch.
        palace_flag = f"--palace {shlex.quote(args.palace)} " if args.palace else ""
        print(f"mempalace: {reason}", file=sys.stderr)
        print(
            f"mempalace: job {job['id']} is queued and runs when the holder exits "
            f"(check it with: mempalace {palace_flag}daemon jobs)",
            file=sys.stderr,
        )
        sys.exit(1)

    exit_code = _daemon_job_exit_code(job)
    if exit_code:
        sys.exit(exit_code)


def cmd_daemon(args):
    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    backend = _backend_arg(args)
    from ..daemon import (
        TERMINAL_STATES,
        DaemonError,
        QueueStore,
        get_client_if_running,
        job_to_dict,
        queue_path,
        start_daemon,
        stop_daemon,
        unreachable_daemon_message,
    )

    action = getattr(args, "daemon_action", None)
    try:
        if action == "start":
            if args.foreground:
                start_daemon(palace_path, backend=backend, foreground=True)
                return
            client = start_daemon(palace_path, backend=backend, foreground=False)
            health = client.health()
            print(f"MemPalace daemon running on 127.0.0.1:{client.port}")
            print(f"  Palace: {health.get('palace_path')}")
            print(f"  PID:    {health.get('pid')}")
            return

        if action == "stop":
            if stop_daemon(palace_path):
                print("MemPalace daemon stopping")
            else:
                print("MemPalace daemon is not running")
            return

        if action == "status":
            client = get_client_if_running(palace_path)
            if client is None:
                reason = unreachable_daemon_message(palace_path)
                if reason:
                    raise DaemonError(reason)
                print("MemPalace daemon is not running")
                sys.exit(1)
            health = client.health()
            print("MemPalace daemon is running")
            print(f"  Palace: {health.get('palace_path')}")
            print(f"  PID:    {health.get('pid')}")
            print(f"  Active: {health.get('active_job_id') or '-'}")
            print(f"  Jobs:   {health.get('counts') or {}}")
            return

        if action == "jobs":
            client = get_client_if_running(palace_path)
            if client is not None:
                jobs = client.list_jobs(limit=args.limit)
            else:
                qpath = queue_path(palace_path)
                if not qpath.exists():
                    jobs = []
                else:
                    jobs = [
                        job_to_dict(job, include_payload=False)
                        for job in QueueStore(qpath).list(args.limit)
                    ]
            for job in jobs:
                print(f"{job['id']}  {job['state']:<9}  {job['kind']:<10}  {job['created_at']}")
            return

        if action == "wait":
            client = get_client_if_running(palace_path)
            if client is not None:
                job = client.wait(args.job_id)
            else:
                qpath = queue_path(palace_path)
                if not qpath.exists():
                    raise DaemonError("daemon is not running")
                job = job_to_dict(QueueStore(qpath).get(args.job_id))
                if job.get("state") not in TERMINAL_STATES:
                    reason = unreachable_daemon_message(palace_path) or "daemon is not running"
                    raise DaemonError(f"{reason}; job {args.job_id} is {job['state']}")
            exit_code = _daemon_job_exit_code(job)
            if exit_code:
                sys.exit(exit_code)
            return
    except DaemonError as exc:
        print(f"mempalace: daemon error: {exc}", file=sys.stderr)
        sys.exit(1)
