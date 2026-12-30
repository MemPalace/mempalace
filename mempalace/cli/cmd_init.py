# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def cmd_init(args):
    from pathlib import Path

    from ..entity_detector import confirm_entities
    from ..project_scanner import discover_entities
    from ..room_detector_local import detect_rooms_local

    empty = bool(getattr(args, "empty", False))
    if empty:
        # Refuse before anything is written: --empty never touches the
        # project, so a mistyped path would otherwise "succeed" silently.
        # Same message and exit code as room detection uses without --empty.
        if getattr(args, "auto_mine", False):
            print("mempalace: --empty and --auto-mine cannot be combined", file=sys.stderr)
            sys.exit(2)
        # is_dir() on the path as given: a file, a dangling ``missing/..``
        # or a symlink loop is refused here, not normalized away.
        if not Path(args.dir).expanduser().is_dir():
            print(f"ERROR: Directory not found: {args.dir}")
            sys.exit(1)

    # --palace goes through the environment, like mcp_server.py, so every
    # downstream read of ``cfg.palace_path`` (Pass 0, cfg.init(), the
    # post-init mine) uses it.
    explicit_palace = None
    if getattr(args, "palace", None):
        explicit_palace = os.path.abspath(os.path.expanduser(args.palace))
        os.environ["MEMPALACE_PALACE_PATH"] = explicit_palace

    cfg = MempalaceConfig()
    if empty:
        _init_empty(args, cfg, explicit_palace)
        return

    # Before any setter below writes the file, so a new config.json records
    # --palace too. Only explicit choices are written: a MEMPALACE_PALACE_PATH
    # set in the shell keeps applying from the environment, not frozen here.
    cfg.init(palace_path=explicit_palace)

    # Resolve entity-detection languages: --lang overrides config.
    lang_arg = getattr(args, "lang", None)
    if lang_arg:
        languages = [s.strip() for s in lang_arg.split(",") if s.strip()] or ["en"]
        cfg.set_entity_languages(languages)
    else:
        languages = cfg.entity_languages
    languages_tuple = tuple(languages)

    embedding_model = getattr(args, "embedding_model", None)
    if embedding_model:
        cfg.set_embedding_model(embedding_model)

    # --llm is ON by default. --no-llm is the explicit opt-out. Provider
    # precedence is unchanged (Ollama localhost first, then openai-compat,
    # then anthropic). Never block init on a missing LLM: when no provider
    # responds, print a one-line message pointing at --no-llm and fall
    # through to heuristics-only.
    llm_provider = None
    if not getattr(args, "no_llm", False):
        provider_name = getattr(args, "llm_provider", "ollama") or "ollama"
        provider_model = getattr(args, "llm_model", "gemma4:e4b") or "gemma4:e4b"
        try:
            candidate = get_provider(
                name=provider_name,
                model=provider_model,
                endpoint=getattr(args, "llm_endpoint", None),
                api_key=getattr(args, "llm_api_key", None),
            )
            if (
                provider_name == "openai-compat"
                and getattr(candidate, "api_key_source", None) == "env"
                and candidate.is_external_service
            ):
                ok = False
                msg = "external openai-compat init requires explicit --llm-api-key"
                print(f"  LLM skipped: {msg}")
            else:
                ok, msg = candidate.check_available()
            if ok:
                llm_provider = candidate
                print(f"  LLM enabled: {provider_name}/{provider_model}")
                # Privacy warning: if the configured endpoint
                # sends data off the user's machine/network, surface that
                # before init proceeds. URL-based — Ollama on localhost,
                # LM Studio on LAN, etc. won't trigger; Anthropic /
                # cloud OpenAI-compat / any non-local endpoint will.
                if candidate.is_external_service:
                    print(
                        f"  ⚠ {provider_name} is an EXTERNAL API. Your folder "
                        f"content will be sent to the provider during init. "
                        f"MemPalace does not control how the provider logs, "
                        f"retains, or uses your data. Pass --no-llm to keep "
                        f"init fully local."
                    )
                    # Consent gate: block init when the api_key
                    # was acquired via env-fallback (stray credential in
                    # shell env). Explicit --llm-api-key (api_key_source ==
                    # "flag") means the user already opted in.
                    # --accept-external-llm bypasses for CI / non-interactive.
                    from ..llm_client import require_external_consent

                    api_key_source = getattr(candidate, "api_key_source", None)
                    accept_flag = getattr(args, "accept_external_llm", False)
                    if api_key_source == "env" and not accept_flag:
                        allowed = require_external_consent(
                            candidate,
                            interactive=True,
                            prompt=(
                                "  Your API key was loaded from the environment "
                                "(not passed via --llm-api-key). Continue with "
                                "external LLM? [y/N] "
                            ),
                        )
                        if not allowed:
                            print(
                                "  Declined — falling back to heuristics-only. "
                                "Pass --llm-api-key explicitly or "
                                "--accept-external-llm to skip this prompt."
                            )
                            llm_provider = None
                    else:
                        require_external_consent(candidate, accept=True)
            else:
                print(
                    f"  No LLM provider reachable ({msg}). "
                    f"Running heuristics-only — pass --no-llm to silence this."
                )
        except LLMError as e:
            print(
                f"  LLM init failed ({e}). Running heuristics-only — pass --no-llm to silence this."
            )

    # Pass 0: detect whether the corpus is AI-dialogue. Writes
    # <palace>/.mempalace/origin.json and supplies corpus context to the
    # entity classifier so it can correctly handle agent persona names
    # (e.g. "Echo", "Sparrow") without misclassifying them as people.
    corpus_origin = _run_pass_zero(
        project_dir=args.dir,
        palace_dir=cfg.palace_path,
        llm_provider=llm_provider,
    )

    # Pass 1: discover entities — manifests + git authors first, prose detection
    # as supplement for names mentioned only in docs/notes. Optional phase-2
    # LLM refinement runs inside discover_entities when llm_provider is given.
    print(f"\n  Scanning for entities in: {args.dir}")
    if languages_tuple != ("en",):
        print(f"  Languages: {', '.join(languages_tuple)}")
    detected = discover_entities(
        args.dir,
        languages=languages_tuple,
        llm_provider=llm_provider,
        corpus_origin=corpus_origin,
    )
    total = (
        len(detected["people"])
        + len(detected["projects"])
        + len(detected.get("topics", []))
        + len(detected["uncertain"])
    )
    if total > 0:
        confirmed = confirm_entities(detected, yes=getattr(args, "yes", False))
        # Save confirmed entities to <project>/entities.json (per-project
        # audit trail — user can inspect or hand-edit) AND merge into the
        # global registry the miner reads at mine time. Topics are kept
        # separately so the miner can later compute cross-wing tunnels
        # from shared topics (see palace_graph.compute_topic_tunnels).
        if confirmed["people"] or confirmed["projects"] or confirmed.get("topics"):
            from ..project_config import ENTITIES_FILENAME

            project_path = Path(args.dir).expanduser().resolve()
            _save_project_entities(project_path / ENTITIES_FILENAME, confirmed)

            from ..config import normalize_wing_name
            from ..miner import add_to_known_entities

            # Match the slug ``room_detector_local`` writes into
            # ``mempalace.yaml`` so the miner's tunnel lookup hits the
            # same key in ``topics_by_wing`` at mine time; without this,
            # hyphenated dirnames silently lose tunnels.
            wing = normalize_wing_name(project_path.name)
            registry_path = add_to_known_entities(confirmed, wing=wing)
            if registry_path:
                print(f"  Registry updated: {registry_path}")
            # ``None`` means the registry was left alone and said why on
            # stderr, so reporting an update here would contradict it.
    else:
        print("  No entities detected -- proceeding with directory-based rooms.")

    # Pass 2: detect rooms from folder structure
    try:
        detect_rooms_local(project_dir=args.dir, yes=getattr(args, "yes", False))
    except OSError as exc:
        # Writing mempalace.yaml is the point of init; a target it cannot
        # write (a pre-existing pipe, a full disk) is a hard failure, and a
        # message beats the traceback this used to produce.
        print(f"\n  ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    _record_init_backend(args, cfg)

    # Pass 3: protect git repos from accidentally committing per-project files
    _ensure_mempalace_files_gitignored(args.dir)

    # Pass 4: offer to run mine immediately. The directory just had its
    # rooms + entities set up, so 99% of users will mine next anyway —
    # asking here removes the "remember to type the next command" friction.
    # `--auto-mine` skips the prompt and mines automatically; `--yes` is
    # SCOPED to entity auto-accept and does NOT imply mining.
    _maybe_run_mine_after_init(args, cfg)


def _record_init_backend(args, cfg) -> None:
    """Persist the backend chosen with ``--backend`` or ``MEMPALACE_BACKEND``."""
    backend = _backend_arg(args)
    if backend:
        cfg.set_backend(backend)
    elif not cfg.recorded_backend:
        _record_env_backend(cfg)


def _init_empty(args, cfg, explicit_palace) -> None:
    """``init --empty``: an empty palace for agent-driven writes (MCP drawers,
    diary, KG). No entity or room detection, no mempalace.yaml, entities.json
    or .gitignore edit in the project, no mine prompt.

    The palace is opened before any setting is saved, so a palace that refuses
    the requested backend or model, or another writer's lease, leaves
    config.json as it was. A config directory that obviously cannot be used
    is refused before the palace is touched.
    """
    problem = _config_dir_problem(cfg.config_dir)
    if problem:
        print(f"mempalace: cannot save settings in {cfg.config_dir}: {problem}", file=sys.stderr)
        sys.exit(1)
    # The model goes through the environment, as --palace and --backend do.
    embedding_model = getattr(args, "embedding_model", None)
    if embedding_model:
        os.environ["MEMPALACE_EMBEDDING_MODEL"] = embedding_model
    _bootstrap_empty_palace(cfg.palace_path)

    lang_arg = getattr(args, "lang", None)
    try:
        cfg.init(palace_path=explicit_palace)
        if lang_arg:
            cfg.set_entity_languages(lang_arg.split(","))
        if embedding_model:
            cfg.set_embedding_model(embedding_model)
        _record_init_backend(args, cfg)
    except OSError as exc:
        print(
            f"mempalace: the palace at {cfg.palace_path} is ready, but settings could "
            f"not be saved in {cfg.config_dir}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    _print_empty_palace_ready(cfg, args.dir)


def _config_dir_problem(config_dir) -> "str | None":
    """Why ``config_dir`` obviously cannot hold config.json, or None.

    Creates nothing: checks the directory, or the nearest ancestor that
    exists when it has yet to be made.
    """
    path = os.path.abspath(config_dir)
    while not os.path.lexists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    if not os.path.isdir(path):
        return f"{path} is not a directory"
    if not os.access(path, os.W_OK | os.X_OK):
        return f"{path} is not writable"
    return None


def _bootstrap_empty_palace(palace_path) -> None:
    """Create the palace's drawers collection for ``init --empty``.

    Holds the writer lease (:func:`mempalace.palace.mine_palace_lock`, as
    ``mempalace mine`` does) from before the palace is opened, so a palace
    another writer holds is refused before any storage is created. Goes
    through :func:`mempalace.palace.get_collection` with ``create=True``,
    the same open the miner uses for its first write, so the selected backend
    builds its storage and a brand-new collection records the configured
    embedding model's identity. An existing palace keeps its drawers: none
    are added or removed, though opening it is a write like any other open
    (the backend may update its storage files, and may tighten the palace
    directory's permissions to 0700). Afterwards ``mempalace status`` and the
    MCP ``mempalace_status`` / ``mempalace_search`` tools answer with an empty
    palace instead of "No palace found" (search still loads the embedding
    model, so it needs the model downloaded).
    """
    from ..backends import BackendMismatchError, PalaceRef
    from ..backends.base import (
        DimensionMismatchError,
        EmbedderIdentityMismatchError,
        EmbedderIdentityRecordError,
        EmbeddingFunctionMismatchError,
    )
    from ..embedding import EmbeddingFunctionUnavailableError, UnknownEmbeddingModelError
    from ..palace import (
        MineAlreadyRunning,
        get_backend_for_palace,
        get_collection,
        mine_palace_lock,
    )

    try:
        with mine_palace_lock(palace_path):
            get_collection(palace_path, create=True)
            try:
                backend = get_backend_for_palace(palace_path)
                backend.close_palace(PalaceRef(id=palace_path, local_path=palace_path))
            except Exception:  # noqa: BLE001 - releasing handles is best-effort
                pass
    except (
        UnknownEmbeddingModelError,
        EmbeddingFunctionUnavailableError,
        EmbedderIdentityRecordError,
        EmbedderIdentityMismatchError,
        DimensionMismatchError,
        EmbeddingFunctionMismatchError,
    ) as exc:
        print(f"mempalace: {exc}", file=sys.stderr)
        sys.exit(1)
    except (BackendMismatchError, MineAlreadyRunning, OSError) as exc:
        print(f"mempalace: could not create the palace at {palace_path}: {exc}", file=sys.stderr)
        sys.exit(1)


def _print_empty_palace_ready(cfg, project_dir) -> None:
    print(f"\n  Palace ready: {cfg.palace_path}")
    print("  Nothing was mined, and no mempalace.yaml, entities.json or .gitignore")
    print(f"  entry was written to {project_dir}.")
    print("  Add memories through the MCP tools, or run")
    print(f"  `mempalace mine {shlex.quote(project_dir)}` later to mine it.")


def _record_env_backend(cfg) -> None:
    """Record a backend chosen with ``MEMPALACE_BACKEND`` for init.

    The backend is read from config.json before the environment, and the palace
    init points at has nothing on disk yet to detect it from, so without this
    the first mine run without the variable would use the default backend.
    """
    from .._env import env_str

    backend = (env_str("MEMPALACE_BACKEND") or "").lower()
    if not backend:
        return
    from ..backends.registry import BackendUnavailableError

    try:
        cfg.set_backend(backend)
    except BackendUnavailableError as exc:
        print(f"  WARNING: MEMPALACE_BACKEND not recorded: {exc}", file=sys.stderr)


def _is_dialect_entity_config(path) -> bool:
    """True when ``path`` is an AAAK config (``{"entities": {...}}``), not
    the people/projects record ``mempalace init`` writes."""
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "entities" in data and "people" not in data


def _save_project_entities(entities_path, confirmed: dict) -> None:
    """Write the confirmed entities to ``<project>/entities.json``, or say why not.

    The per-project copy is an audit trail the user can inspect or hand-edit;
    the global registry merge that follows is unaffected either way. Opening
    a pre-existing FIFO for writing blocks in the kernel until a reader
    appears, and opening a symbolic link writes through it: the project may
    be a checkout the user did not author, where ``entities.json`` linked at
    a file in their home would be replaced by this write. Only a regular file
    (or nothing) is written, decided by ``lstat`` so a link is seen as a link,
    and the publish never follows a link either.
    """
    import sys

    from ..fsio import atomic_write_json, is_regular_or_absent

    if not is_regular_or_absent(entities_path):
        print(
            f"  ! Not writing entities: {entities_path} is not a regular file",
            file=sys.stderr,
        )
    elif _is_dialect_entity_config(entities_path):
        # Same name as the AAAK entity codes ``mempalace compress``
        # reads; those are the user's own, so they are not replaced.
        print(
            f"  ! Not writing entities: {entities_path} holds AAAK entity "
            "codes for `mempalace compress`",
            file=sys.stderr,
        )
    else:
        atomic_write_json(entities_path, confirmed, private=False, follow_symlinks=False)
        print(f"  Entities saved: {entities_path}")


def _format_size_mb(num_bytes: int) -> str:
    """Render a byte count as a human-readable size for the mine estimate.

    < 1 MB rounds up to ``<1 MB`` so users never see a misleading ``0 MB``
    on small projects. Otherwise reports an integer megabyte count.
    """
    if num_bytes <= 0:
        return "<1 MB"
    mb = num_bytes / (1024 * 1024)
    if mb < 1:
        return "<1 MB"
    return f"{mb:.0f} MB"


def _maybe_run_mine_after_init(args, cfg) -> None:
    """Prompt the user to mine the directory just initialised, or auto-mine
    when ``--auto-mine`` was passed. Extracted so the prompt path is
    unit-testable.

    Behaviour matrix:

    - default (no flags) — prompt, default Yes, mine in-process if accepted
    - ``--yes`` — entity auto-accept only; STILL prompts for the mine step
    - ``--auto-mine`` — skip the mine prompt and mine directly
    - ``--yes --auto-mine`` — fully non-interactive

    Mine errors are surfaced (not swallowed): a failing mine exits with a
    non-zero status via :func:`sys.exit` so downstream scripts can see it.
    The pre-scan that produces the file-count estimate is reused as the
    mine input so we never walk the corpus twice.
    """
    from ..miner import mine, scan_project

    project_dir = args.dir
    auto_mine = bool(getattr(args, "auto_mine", False))

    # Single corpus walk: this scan feeds BOTH the "what would be mined"
    # estimate the user sees in the prompt AND the file list mine() will
    # process. We pass the result into mine() via the `files` kwarg so it
    # doesn't re-walk the tree.
    try:
        scanned_files = scan_project(project_dir)
        file_count = len(scanned_files)
        total_bytes = 0
        for fp in scanned_files:
            try:
                total_bytes += fp.stat().st_size
            except OSError:
                # Skip files that vanished between scan and stat — mine()
                # will skip them too.
                continue
        size_str = _format_size_mb(total_bytes)
    except Exception:
        scanned_files = None
        file_count = None
        size_str = None

    # Show the scope estimate BEFORE the prompt so the user knows what
    # they are agreeing to. On a real corpus mine takes minutes; hitting
    # Enter on a default-Y prompt with no size cue is a footgun.
    if isinstance(file_count, int):
        if size_str:
            print(f"  ~{file_count} files (~{size_str}) would be mined into this palace.\n")
        else:
            print(f"  ~{file_count} files would be mined into this palace.\n")

    if not auto_mine:
        try:
            answer = input("  Mine this directory now? [Y/n] ").strip().lower()
        except EOFError:
            # Non-interactive stdin (e.g. piped) — treat like decline so
            # we don't block. User can re-run with --auto-mine to opt in.
            answer = "n"
        if answer not in ("", "y", "yes"):
            print(f"\n  Skipped. Run `mempalace mine {shlex.quote(project_dir)}` when ready.")
            return

    palace_path = cfg.palace_path
    routing = _resolve_cli_write_routing_or_exit(
        args,
        "init auto-mine",
    )
    if routing.use_daemon:
        payload = {
            "source": os.path.abspath(os.path.expanduser(project_dir)),
            "mode": "projects",
            "wing": None,
            "agent": "mempalace",
            "limit": 0,
            "dry_run": False,
            "extract": "exchange",
            "no_gitignore": False,
            "include_ignored": [],
            "max_chunks_per_file": None,
            "redetect_origin": False,
            "files": (
                [str(file_path) for file_path in scanned_files]
                if scanned_files is not None
                else None
            ),
        }
        _submit_daemon_cli_job(
            "mine",
            payload,
            args,
            background=False,
            auto_start=routing.decision.auto_start_daemon,
        )
        return
    try:
        mine(
            project_dir=project_dir,
            palace_path=palace_path,
            files=scanned_files,
        )
    except KeyboardInterrupt:
        # mine() handles its own SIGINT summary + sys.exit(130); re-raise
        # any KeyboardInterrupt that escapes (shouldn't happen) so the
        # shell still sees a clean interrupt rather than a swallowed one.
        raise
    except Exception as e:
        print(f"\n  ERROR: mine failed: {e}", file=sys.stderr)
        sys.exit(1)
