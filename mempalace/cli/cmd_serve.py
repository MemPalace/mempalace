# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def cmd_hook(args):
    """Run hook logic: reads JSON from stdin, outputs JSON to stdout."""
    from ..hooks_cli import run_hook

    run_hook(hook_name=args.hook, harness=args.harness)


def cmd_instructions(args):
    """Output skill instructions to stdout."""
    from ..instructions_cli import run_instructions

    run_instructions(name=args.name)


def cmd_rules(args):
    """Output the shared-brain agent rules block for a given agent identity."""
    from ..instructions_cli import run_rules

    run_rules(
        host=args.host,
        harness=args.harness,
        project=args.project,
        mcp=args.mcp,
        coordination=args.coordination,
    )


def cmd_mcp(args):
    """Show how to wire MemPalace into MCP-capable hosts."""
    base_server_cmd = "mempalace-mcp"
    cmd_parts = [base_server_cmd]

    if args.palace:
        resolved_palace = str(Path(args.palace).expanduser())
        cmd_parts.extend(["--palace", shlex.quote(resolved_palace)])
    backend = _backend_arg(args)
    if backend:
        cmd_parts.extend(["--backend", shlex.quote(str(backend).strip().lower())])
    server_cmd = " ".join(cmd_parts)

    light_parts = ["mempalace-light-mcp"]
    if args.palace:
        light_parts.extend(["--palace", shlex.quote(resolved_palace)])
    if backend:
        light_parts.extend(["--backend", shlex.quote(str(backend).strip().lower())])
    light_cmd = " ".join(light_parts)

    print("MemPalace MCP quick setup:")
    print(f"  claude mcp add mempalace -- {server_cmd}")
    print(f"  codex mcp add mempalace -- {server_cmd}")
    print("\nLightweight MCP setup (3 consolidated tools, ~92% fewer schema tokens):")
    print(f"  claude mcp add mempalace-light -- {light_cmd}")
    print(f"  codex mcp add mempalace-light -- {light_cmd}")
    print("\nRun the server directly:")
    print(f"  {server_cmd}")

    if not args.palace:
        print("\nOptional custom palace:")
        print(f"  claude mcp add mempalace -- {base_server_cmd} --palace /path/to/palace")
        print(f"  codex mcp add mempalace -- {base_server_cmd} --palace /path/to/palace")
        print("  claude mcp add mempalace-light -- mempalace-light-mcp --palace /path/to/palace")
        print(f"  {base_server_cmd} --palace /path/to/palace")


_SERVER_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_SERVER_BIND_ALL_HOSTS = {"0.0.0.0", "::", "[::]"}


def _server_is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in _SERVER_LOOPBACK_HOSTS


def cmd_serve(args):
    """Run a secure remote HTTP MCP server for a team to share one palace.

    A turnkey wrapper over ``mempalace-mcp --transport http``: it resolves a
    bearer token (reusing or auto-generating the palace's stored one, on
    loopback too unless ``--no-token`` opts out), prints a
    ready-to-paste client config, then execs the real server in the foreground so
    Docker/systemd own the process lifecycle. The token reaches the server in
    the environment or by file path, never on its argv, where ``ps`` would show
    it, and is never printed: a token in a terminal or a service log is a leaked
    token.
    """
    from .._env import env_str
    from ..server_registry import load_or_create_server_token, server_token_path

    host = args.host
    port = int(args.port)
    loopback = _server_is_loopback(host)
    palace_path = (
        os.path.abspath(os.path.expanduser(args.palace))
        if args.palace
        else MempalaceConfig().palace_path
    )
    backend = _backend_arg(args)

    tls_cert = os.path.expanduser(args.tls_cert) if args.tls_cert else None
    tls_key = os.path.expanduser(args.tls_key) if args.tls_key else None
    if bool(tls_cert) != bool(tls_key):
        print("mempalace: --tls-cert and --tls-key must be given together", file=sys.stderr)
        sys.exit(2)
    for label, path in (("--tls-cert", tls_cert), ("--tls-key", tls_key)):
        if path and not os.path.isfile(path):
            print(f"mempalace: {label} file not found: {path}", file=sys.stderr)
            sys.exit(2)
    scheme = "https" if tls_cert else "http"

    # Every bind requires a token by default, loopback included: any process
    # or OS user on this machine can reach a loopback port. --no-token opts a
    # loopback bind no proxy publishes (no MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS)
    # out; a reachable hub goes tokenless only through --allow-insecure.
    local_only = loopback and not env_str("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS")
    no_token = bool(getattr(args, "no_token", False))
    if no_token and not local_only:
        print(
            "mempalace: --no-token is only allowed on a loopback bind no proxy publishes; "
            "a reachable server needs a token (or --allow-insecure behind a trusted proxy)",
            file=sys.stderr,
        )
        sys.exit(2)

    # Token resolution. Explicit flag > existing env (the value, or the file
    # MEMPALACE_MCP_HTTP_TOKEN_FILE names) > the palace's stored token.
    from ..secret_env import SecretEnvError, read_secret_env, secret_file_env

    token_env = "MEMPALACE_MCP_HTTP_TOKEN"
    token_file_env = secret_file_env(token_env)
    token = (args.token or "").strip()
    # A file holding the token: handed to the server by path, so the value
    # stays out of the server's environment (/proc/<pid>/environ) as well.
    token_file = None
    if not token:
        try:
            token = (read_secret_env(token_env) or "").strip()
        except SecretEnvError as exc:
            print(f"mempalace: {exc}", file=sys.stderr)
            sys.exit(2)
        raw_token_file = os.environ.get(token_file_env, "")
        if token and raw_token_file.strip():
            # The exact path read_secret_env opened, untrimmed, so the server
            # reads the same file.
            token_file = raw_token_file
    token_created = False
    tokenless = no_token or args.allow_insecure
    if not token and not tokenless:
        token, token_created = load_or_create_server_token(palace_path)
        token_file = str(server_token_path(palace_path))
    token_path = server_token_path(palace_path)

    # Build the child environment. The token goes in the env or by file path,
    # never argv, where ``ps`` would show it. Exactly one form is passed: the
    # server refuses to start when both are set.
    from .._blas_threads import cap_server_blas_threads
    from .._proc import safe_child_env, safe_module_argv

    env = safe_child_env()
    # The hub is long-lived and mostly idle: one BLAS/OpenMP thread each.
    # The child also caps itself when started as a module; this keeps the
    # cap explicit for the Windows subprocess path.
    cap_server_blas_threads(env)
    env["MEMPALACE_PALACE_PATH"] = palace_path
    if backend:
        env["MEMPALACE_BACKEND"] = str(backend).strip().lower()
    env.pop(token_env, None)
    env.pop(token_file_env, None)
    if token_file:
        env[token_file_env] = token_file
    elif token:
        env[token_env] = token
    if not token and tokenless:
        # The server mints the stored token on every bind unless told not to.
        env["MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN"] = "1"

    # `serve` is run from wherever the operator stands, which may be an
    # untrusted checkout: the child runs the installed package, never a
    # ``mempalace/`` planted in the working directory.
    child = safe_module_argv(
        "mempalace.mcp_server", "--transport", "http", "--host", host, "--port", str(port)
    )
    if backend:
        child += ["--backend", str(backend).strip().lower()]
    child += ["--palace", palace_path]
    if tls_cert:
        child += ["--tls-cert", tls_cert, "--tls-key", tls_key]
    if args.read_only:
        child.append("--read-only")

    # Client-facing address: 0.0.0.0/:: means "all interfaces" — clients dial a
    # real reachable host, so show a placeholder rather than the bind wildcard.
    client_host = "YOUR_SERVER_HOST" if host.strip().lower() in _SERVER_BIND_ALL_HOSTS else host
    url = f"{scheme}://{client_host}:{port}/mcp"

    print("Starting MemPalace remote MCP server")
    print(f"  palace   : {palace_path}")
    print(f"  backend  : {(backend or 'default').strip().lower() if backend else 'default'}")
    print(f"  bind     : {host}:{port}  ({'loopback' if loopback else 'network-exposed'})")
    print(f"  tls      : {'on' if tls_cert else 'off (plaintext -- terminate TLS at a proxy)'}")
    print(f"  read-only: {'yes' if args.read_only else 'no'}")
    if token and not args.token and os.environ.get(token_file_env, "").strip():
        print(f"  token    : {token_file}  (from {token_file_env})")
    elif token and not args.token and not os.environ.get(token_env):
        state = "new, " if token_created else ""
        print(f"  token    : {token_path}  ({state}0600; local mempalace clients read it)")
    elif not token:
        reason = "--no-token" if no_token else "--allow-insecure"
        print(f"  token    : none ({reason})")
    print("\nConnect a client:")
    if token:
        print(
            f"  claude mcp add --transport http mempalace {url} "
            '--header "Authorization: Bearer <token>"'
        )
    else:
        print(f"  claude mcp add --transport http mempalace {url}")
    print(f"  curl {scheme}://{client_host}:{port}/healthz   # liveness (no auth)\n")
    sys.stdout.flush()

    # Foreground: hand the process to the real server so signals (SIGTERM from
    # Docker/systemd) reach it directly. exec on POSIX; subprocess on Windows
    # (no exec semantics) propagating the exit code.
    if os.name == "posix":
        os.execve(sys.executable, child, env)
    else:
        import subprocess

        completed = subprocess.run(child, env=env)
        sys.exit(completed.returncode)


def cmd_compress(args):
    """Compress drawers in a wing using AAAK Dialect."""
    from ..dialect import Dialect
    from ..metadata_types import is_bookkeeping
    from ..palace import AAAK_COLLECTION_NAME, get_aaak_collection, move_aaak_out_of_closets

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path

    # Load dialect (with optional entity config)
    config_path = args.config
    if not config_path:
        # ``isfile`` rather than ``exists``: the latter is true for a FIFO,
        # and ``Dialect.from_config`` opens whatever it is handed, which
        # blocks in the kernel on a pipe named entities.json in the cwd.
        for candidate in ["entities.json", os.path.join(palace_path, "entities.json")]:
            if os.path.isfile(candidate):
                config_path = candidate
                break

    if config_path and os.path.isfile(config_path):
        dialect = Dialect.from_config(config_path)
        print(f"  Loaded entity config: {config_path}")
    else:
        dialect = Dialect()

    # State-aware open: distinguish "no palace" from "initialized but empty"
    # from "corrupt" via the shared helper. MCP and library callers
    # catch the backend exceptions directly; CLI gets the friendly print.
    from ..palace import _open_collection_or_explain

    col = _open_collection_or_explain(palace_path, collection_name="mempalace_drawers")
    if col is None:
        sys.exit(1)

    from ..search_util import build_where_filter

    # A wing reads every spelling its project was filed under.
    where = build_where_filter(args.wing, col=col) or None
    # Query drawers in batches to avoid SQLite variable limit (~999)
    _BATCH = 500
    # List the ids first, then read, compress and store one batch at a time, so
    # no more than a batch of text is in memory. Paging by offset is over before
    # the slow work starts, so rows deleted meanwhile cannot shift it.
    ids = []
    offset = 0
    while True:
        try:
            kwargs = {"include": ["metadatas"], "limit": _BATCH, "offset": offset}
            if where:
                kwargs["where"] = where
            batch = col.get(**kwargs)
        except Exception as e:
            print(f"\n  Error reading drawers: {e}")
            sys.exit(1)
        batch_ids = batch.get("ids", [])
        if not batch_ids:
            break
        ids.extend(
            doc_id
            for meta, doc_id in zip(batch.get("metadatas", []), batch_ids)
            if not is_bookkeeping(meta, doc_id)
        )
        offset += len(batch_ids)
        if len(batch_ids) < _BATCH:
            break

    if not ids:
        wing_label = f" in wing '{args.wing}'" if args.wing else ""
        print(f"\n  No drawers found{wing_label}.")
        return

    print(
        f"\n  Compressing {len(ids)} drawers"
        + (f" in wing '{args.wing}'" if args.wing else "")
        + "..."
    )
    print()

    total_original = 0
    total_compressed = 0
    stored = 0
    comp_col = None

    def exit_with(message):
        print(message)
        if stored:
            print(f"  {stored} compressed drawers were stored before the error.")
        sys.exit(1)

    for start in range(0, len(ids), _BATCH):
        batch_ids = ids[start : start + _BATCH]
        try:
            batch = col.get(ids=batch_ids, include=["documents", "metadatas"])
        except Exception as e:
            exit_with(f"\n  Error reading drawers: {e}")
        rows = dict(
            zip(
                batch.get("ids", []),
                zip(batch.get("documents", []), batch.get("metadatas", [])),
            )
        )
        compressed_entries = []
        for doc_id in batch_ids:
            if doc_id not in rows:  # deleted since the ids were listed
                continue
            doc, meta = rows[doc_id]
            compressed = dialect.compress(doc, metadata=meta)
            stats = dialect.compression_stats(doc, compressed)

            total_original += stats["original_chars"]
            total_compressed += stats["summary_chars"]

            compressed_entries.append((doc_id, compressed, meta, stats))

            if args.dry_run:
                wing_name = meta.get("wing", "?")
                room_name = meta.get("room", "?")
                source = Path(meta.get("source_file", "?")).name
                print(f"  [{wing_name}/{room_name}] {source}")
                print(
                    f"    {stats['original_tokens_est']}t -> {stats['summary_tokens_est']}t ({stats['size_ratio']:.1f}x)"
                )
                print(f"    {compressed}")
                print()

        # Store compressed versions (unless dry-run)
        if args.dry_run or not compressed_entries:
            continue
        try:
            if comp_col is None:
                moved = move_aaak_out_of_closets(palace_path)
                if moved:
                    print(f"  Moved {moved} older AAAK rows out of the closets collection.")
                comp_col = get_aaak_collection(palace_path, create=True)
            comp_col.upsert(
                ids=[doc_id for doc_id, _, _, _ in compressed_entries],
                documents=[compressed for _, compressed, _, _ in compressed_entries],
                metadatas=[
                    {
                        **meta,
                        "kind": "aaak",
                        "compression_ratio": round(stats["size_ratio"], 1),
                        "original_tokens": stats["original_tokens_est"],
                    }
                    for _, _, meta, stats in compressed_entries
                ],
            )
        except Exception as e:
            exit_with(f"  Error storing compressed drawers: {e}")
        stored += len(compressed_entries)

    if not args.dry_run:
        print(f"  Stored {stored} compressed drawers in '{AAAK_COLLECTION_NAME}' collection.")

    # Summary
    ratio = total_original / max(total_compressed, 1)
    # Estimate tokens from char count (~3.8 chars/token for English text)
    orig_tokens = max(1, int(total_original / 3.8))
    comp_tokens = max(1, int(total_compressed / 3.8))
    print(f"  Total: {orig_tokens:,}t -> {comp_tokens:,}t ({ratio:.1f}x compression)")
    if args.dry_run:
        print("  (dry run -- nothing stored)")
