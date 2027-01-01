# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def _resolve_hermes_home(args) -> Path:
    """Pick the Hermes home dir from --hermes-home, $HERMES_HOME, then default."""
    if args.hermes_home:
        # Refuse "." / "" / other clearly-not-a-Hermes-home values silently
        # mkdir'ing the plugin into CWD. Users hitting this almost certainly
        # meant ~/.hermes; force them to confirm.
        candidate = Path(args.hermes_home).expanduser().resolve()
        if str(candidate) in (str(Path.cwd().resolve()), str(Path("/").resolve())):
            print(
                f"Refusing --hermes-home={args.hermes_home!r}: resolves to "
                f"{candidate}, which is unlikely to be your real Hermes home. "
                "Pass a directory like ~/.hermes."
            )
            sys.exit(2)
        return candidate
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"]).expanduser()
    return Path("~/.hermes").expanduser()


def _mempalace_requirement() -> str:
    """The requirement the plugin declares: at least the release running now.

    The plugin files are copied from this package, so an older mempalace in
    Hermes' environment could lack names they import.
    """
    return f"mempalace>={__version__}"


def _hermes_root(hermes_home: Path) -> Path:
    """The Hermes root that holds ``hermes_home``'s dependency state.

    A profile (``--profile``) is a home under ``<root>/profiles/<name>``, but
    Hermes keeps ``installs/`` and the ``hermes-agent`` checkout at the root:
    ``~/.hermes`` for any home under it, otherwise the root a
    ``profiles/<name>`` suffix sits in. Mirrors Hermes' ``_hermes_root_of``.
    """
    native = Path("~/.hermes").expanduser()
    try:
        hermes_home.resolve().relative_to(native.resolve())
        return native
    except ValueError:
        pass
    if hermes_home.parent.name == "profiles":
        return hermes_home.parent.parent
    return hermes_home


def _hermes_dependency_layout(hermes_home: Path) -> tuple:
    """How this Hermes install keeps its Python dependencies.

    Returns ``("managed", None)`` when Hermes' package manager has recorded a
    dependency environment (``installs/<key>/facts.json``): a plugin then
    declares its dependencies and ``hermes pm repair`` installs them. Returns
    ``("legacy", python)`` when only the old ``hermes-agent/venv`` exists,
    which is still what such an install runs. Returns ``("none", None)``
    when neither is there. A leftover legacy venv next to a managed install
    is not used by Hermes, so ``managed`` wins.
    """
    import json

    root = _hermes_root(hermes_home)
    for facts in sorted((root / "installs").glob("*/facts.json")):
        try:
            data = json.loads(facts.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        venv = ((data or {}).get("packages") or {}).get("venv") or {}
        if isinstance(venv, dict) and venv.get("environment"):
            return "managed", None
    venv_base = root / "hermes-agent" / "venv"
    for candidate in (
        venv_base / "bin" / "python3",  # POSIX
        venv_base / "bin" / "python",
        venv_base / "Scripts" / "python.exe",  # Windows
    ):
        if candidate.exists():
            return "legacy", str(candidate)
    return "none", None


def _find_hermes():
    """The ``hermes`` command from an absolute ``PATH`` entry, or None.

    ``shutil.which`` on Windows can also look in the current directory, so a
    ``hermes`` dropped there by someone else could run. Each result must
    sit in the ``PATH`` entry that was searched, and relative entries
    (``.``, ``""``) are skipped.
    """
    import shutil

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        found = shutil.which("hermes", path=entry)
        if found and Path(found).parent.resolve() == Path(entry).resolve():
            return found
    return None


def _hermes_env(hermes_home: Path) -> dict:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(hermes_home)
    return env


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace ``path`` with ``content`` atomically.

    A new file is created 0600, since Hermes' config can hold API keys. An
    existing file keeps the mode its owner gave it.
    """
    from mempalace.fsio import atomic_publish

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_publish(path, lambda f: f.write(content), private=not path.exists())


def _backup_file(path: Path) -> Path:
    """Copy ``path`` beside itself as ``<name>.bak-<timestamp>``, keeping its mode."""
    import shutil
    from datetime import datetime

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-{stamp}-{n}")
        n += 1
    shutil.copy2(path, backup)
    return backup


def _update_hermes_config_yaml(config_yaml: Path, provider: str) -> tuple:
    """Set ``memory.provider`` in ``config_yaml`` to ``provider``.

    Returns ``(status, message)`` where ``status`` is one of:

    * ``"updated"`` — file was changed (new content written).
    * ``"noop"``    — file already had the desired provider, no write.
    * ``"error"``   — could not read, parse, or write the file.

    ``yaml.safe_dump`` rewrites the file in canonical form, so comments and
    unusual formatting are lost. An existing file is therefore copied to a
    ``.bak-<timestamp>`` file first, and the message names it.
    """
    try:
        import yaml
    except ImportError:
        return "error", "PyYAML not installed — cannot edit config.yaml safely."

    try:
        existing_raw = config_yaml.read_text(encoding="utf-8") if config_yaml.exists() else ""
        data = yaml.safe_load(existing_raw) if existing_raw.strip() else {}
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return "error", f"{config_yaml} is not a YAML mapping; refusing to edit."

        memory = data.get("memory")
        if not isinstance(memory, dict):
            memory = {}
            data["memory"] = memory

        if memory.get("provider") == provider:
            return "noop", f"{config_yaml} already has memory.provider: {provider}"

        memory["provider"] = provider
        new_text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
        backup = _backup_file(config_yaml) if config_yaml.exists() else None
        _atomic_write_text(config_yaml, new_text)
        message = f"Updated {config_yaml}: memory.provider = {provider}"
        if backup is not None:
            message += (
                f"\n  The rewrite drops comments and formatting. "
                f"Your previous file is saved as {backup}"
            )
        return "updated", message
    except yaml.YAMLError as exc:
        return "error", f"Could not parse {config_yaml}: {exc}"
    except Exception as exc:
        return "error", f"Could not update {config_yaml}: {exc}"


def _install_dependencies(
    hermes_home: Path, requirement: str, *, provider_set: bool = True
) -> tuple:
    """Get mempalace into the environment Hermes runs. Returns ``(ok, message)``.

    ``ok`` is None when there is nothing to install into yet (no Hermes).
    ``provider_set`` says whether ``memory.provider`` names mempalace: Hermes'
    package manager only prepares the active provider's dependencies.
    """
    import subprocess

    layout, python = _hermes_dependency_layout(hermes_home)
    if layout == "managed":
        # Hermes' provider guide: don't pip-inject into its environment. The
        # plugin declares its dependency and Hermes' package manager adds the
        # active memory provider's declarations to the environment it builds.
        if not provider_set:
            return False, (
                "Dependencies not prepared: Hermes only prepares the active memory "
                "provider's, and memory.provider could not be set in config.yaml. Fix "
                "config.yaml, then run `hermes pm repair`."
            )
        hermes = _find_hermes()
        if hermes is None:
            return False, (
                "Hermes manages its own dependencies here, but no `hermes` command is on "
                "PATH. Run `hermes pm repair`, then restart Hermes."
            )
        print("Preparing the plugin's dependencies with `hermes pm repair` ...")
        proc = subprocess.run([hermes, "pm", "repair"], env=_hermes_env(hermes_home), check=False)
        if proc.returncode != 0:
            return False, (
                f"`hermes pm repair` exited with {proc.returncode}; mempalace may be missing "
                "from Hermes' environment. Fix the error above and run it again."
            )
        return True, "Hermes' dependency environment now includes mempalace."
    if layout == "legacy":
        print(f"Installing {requirement} into Hermes' venv ({python}) ...")
        proc = subprocess.run(
            [python, "-m", "pip", "install", "--quiet", "--upgrade", requirement], check=False
        )
        if proc.returncode != 0:
            return False, f"pip install returned {proc.returncode} in {python}."
        return True, f"Installed {requirement} into {python}."
    return None, (
        "No Hermes environment found yet, so nothing was installed into it. After "
        "installing Hermes, run `hermes pm repair` (or install mempalace into an older "
        "Hermes' hermes-agent/venv), then restart Hermes."
    )


def _export_hermes_sessions(hermes_home: Path, out_dir: Path) -> tuple:
    """Run ``hermes sessions export``. Returns ``(path or None, problem)``.

    ``problem`` is empty when the export worked or there is no ``state.db``
    to export; otherwise it says why history in ``state.db`` was not read.
    """
    import subprocess

    if not (hermes_home / "state.db").exists():
        return None, ""
    hermes = _find_hermes()
    if hermes is None:
        return None, "no `hermes` command on PATH to run `hermes sessions export` with"
    out = out_dir / "hermes-sessions.jsonl"
    proc = subprocess.run(
        [hermes, "sessions", "export", str(out), "--format", "jsonl"],
        env=_hermes_env(hermes_home),
        check=False,
    )
    if proc.returncode != 0 or not out.exists():
        return None, f"`hermes sessions export` exited with {proc.returncode}"
    return out, ""


def _run_backfill(hermes_home: Path, target) -> tuple:
    """Backfill Hermes history into ``target``.

    Returns ``(result or None, notes, problem)``: ``problem`` is non-empty
    when history in ``state.db`` could not be read, which fails the install.
    """
    import tempfile

    from mempalace.fsio import make_new_temp_dir, remove_tree_with_retry
    from mempalace.integrations.hermes import backfill as hb

    notes = []
    sessions_dir = hermes_home / "sessions"
    # The export holds whole conversations: keep it in an owner-only temp dir
    # and delete it afterwards.
    tmp = make_new_temp_dir(tempfile.gettempdir(), "mempalace-hermes-")
    try:
        export, problem = _export_hermes_sessions(hermes_home, Path(tmp))

        def sessions():
            if export is not None:
                yield from hb.read_export(export)
            if sessions_dir.is_dir():
                yield from hb.read_sessions_dir(sessions_dir)

        if export is None and not sessions_dir.is_dir():
            if not problem:
                notes.append(
                    f"nothing to import: no {hermes_home / 'state.db'} and no older "
                    f"session files in {sessions_dir}"
                )
            return None, notes, problem
        collection = hb.open_target_collection(target)
        result = hb.backfill_sessions(sessions(), target, collection=collection)
    finally:
        remove_tree_with_retry(tmp)
    if result.sessions == 0 and not problem:
        notes.append("no sessions found in the export or in " + str(sessions_dir))
    return result, notes, problem


def cmd_hermes_install(args):
    """Install the MemPalace memory provider plugin into a Hermes agent.

    Targets ``$HERMES_HOME/plugins/mempalace/`` — the canonical user-installed
    plugin directory that Hermes' ``discover_memory_providers()`` scans. The
    bundled ``plugins/memory/<name>/`` tree inside the hermes-agent source is
    closed to new providers.
    """
    import importlib.util
    import shutil

    from mempalace.integrations.hermes import resolve_palace_target

    # 1. Resolve the Hermes home. Don't abort when it doesn't look like Hermes
    #    yet (first-time setup), but say so.
    hermes_home = _resolve_hermes_home(args)
    looks_like_hermes = hermes_home.exists() and any(
        (hermes_home / candidate).exists()
        for candidate in ("config.yaml", "state.db", "hermes-agent", "installs")
    )
    if not looks_like_hermes:
        print(
            f"Note: {hermes_home} doesn't look like a Hermes install yet "
            "(no config.yaml, state.db, hermes-agent/ or installs/ found). Proceeding under "
            "the assumption you'll set it up afterwards."
        )
    hermes_home.mkdir(parents=True, exist_ok=True)

    # 2. Locate the integration files shipped as mempalace.integrations.hermes.
    spec = importlib.util.find_spec("mempalace.integrations.hermes")
    if spec is None or not spec.submodule_search_locations:
        print(
            "Error: could not locate mempalace.integrations.hermes — is mempalace "
            "installed correctly?"
        )
        sys.exit(1)
    integration_dir = Path(next(iter(spec.submodule_search_locations)))

    # 3. Drop the plugin into the user-installed plugin directory, with a
    #    manifest that declares the mempalace it needs.
    plugin_dir = hermes_home / "plugins" / "mempalace"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    files_missing = []
    for fname in ("__init__.py", "backfill.py"):
        src = integration_dir / fname
        dst = plugin_dir / fname
        if src.exists():
            shutil.copy2(src, dst)
            print(f"  Copied {fname} -> {dst}")
        else:
            print(f"  Warning: source file not found: {src}")
            files_missing.append(fname)

    requirement = _mempalace_requirement()
    plugin_yaml = plugin_dir / "plugin.yaml"
    _atomic_write_text(
        plugin_yaml,
        "name: mempalace\n"
        f"version: {__version__}\n"
        'description: "MemPalace memory provider — verbatim, local, semantic recall across sessions."\n'
        "pip_dependencies:\n"
        f'  - "{requirement}"\n'
        "hooks:\n"
        "  - on_session_end\n"
        "  - on_session_switch\n"
        "  - on_pre_compress\n"
        "  - on_memory_write\n"
        "  - on_delegation\n",
    )
    print(f"  Wrote {plugin_yaml}")

    # 4. Point Hermes at the provider. Hermes' package manager only counts
    #    the active memory provider's dependencies, so this comes first.
    config_yaml = hermes_home / "config.yaml"
    config_status, config_message = _update_hermes_config_yaml(config_yaml, "mempalace")
    config_error = config_status == "error"
    print(f"  {config_message}")

    # 5. Get mempalace into the environment Hermes actually runs.
    deps_ok, deps_message = _install_dependencies(
        hermes_home, requirement, provider_set=not config_error
    )
    print(f"  {deps_message}")
    deps_failed = deps_ok is False

    # 6. The palace the provider will use, resolved the way it resolves it.
    target = resolve_palace_target(str(hermes_home))
    if not Path(target.palace_path).exists():
        print(
            f"\nPalace at {target.palace_path} not initialized. "
            "Run: mempalace init <your-project-dir>"
        )

    # 7. Optional backfill of existing Hermes history.
    backfill_result = None
    backfill_error = False
    backfill_problem = ""
    do_backfill = False
    if not args.skip_backfill:
        if args.yes:
            do_backfill = True
        else:
            try:
                answer = input(
                    f"\nMine existing Hermes conversations (state.db, via `hermes sessions "
                    f"export`, and older files in {hermes_home / 'sessions'}) into "
                    f"{target.palace_path}? [y/N] "
                )
            except (EOFError, KeyboardInterrupt):
                # No terminal to answer on (a pipe, CI): take the default.
                print()
                answer = ""
            do_backfill = answer.strip().lower() in ("y", "yes")
        if do_backfill:
            try:
                backfill_result, notes, backfill_problem = _run_backfill(hermes_home, target)
                for note in notes:
                    print(f"  Note: {note}")
                if backfill_problem or (backfill_result is not None and backfill_result.failed):
                    backfill_error = True
            except Exception as exc:
                print(f"Backfill error: {exc}")
                backfill_error = True

    # 8. Summary, and a non-zero exit when something material went wrong so
    #    scripted installs can tell.
    print("\n✓ MemPalace provider files installed in Hermes")
    print(f"  Plugin directory: {plugin_dir}")
    if config_status == "updated":
        print("✓ config.yaml updated: memory.provider = mempalace")
    if deps_ok:
        print("✓ mempalace available to Hermes")
    elif deps_failed:
        print("✗ mempalace is not yet installed where Hermes runs (see above)")
    if backfill_result is not None:
        print(
            f"✓ Backfill: {backfill_result.filed} exchanges filed from "
            f"{backfill_result.sessions} sessions "
            f"({backfill_result.already_filed} already in the palace)"
        )
        if backfill_result.failed:
            print(
                f"✗ {backfill_result.failed} exchanges could not be filed. Run "
                "`mempalace hermes install` again to retry; filed ones are skipped."
            )
    elif not do_backfill:
        print("  Backfill skipped")
    elif not backfill_problem:
        print("  Backfill: nothing to import")
    if backfill_problem:
        print(
            f"✗ History in {hermes_home / 'state.db'} was not imported: {backfill_problem}. "
            "Run `mempalace hermes install` again once that is fixed."
        )
    print()
    print("Next steps:")
    print("  1. mempalace init ~/your-project   (if you haven't already)")
    print("  2. Restart Hermes (hermes gateway start, or your usual entrypoint)")
    print("  3. Verify: hermes memory status   (should show mempalace active)")

    if deps_failed or files_missing or backfill_error or config_error:
        sys.exit(1)


def cmd_hermes(args, print_help) -> None:
    """Dispatch ``mempalace hermes <subcommand>``; bare ``hermes`` prints help."""
    if getattr(args, "hermes_command", None) == "install":
        cmd_hermes_install(args)
    else:
        print_help()
