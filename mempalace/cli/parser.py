# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")


def _reconfigure_stdio_utf8_on_windows():
    """Decode stdio as UTF-8 on Windows for the primary `mempalace` CLI.

    Thin wrapper around the shared helper in ``mempalace._stdio``. The CLI
    overrides stdout/stderr to ``replace`` because ``mempalace search``
    prints verbatim drawer text that may carry surrogate halves
    round-tripped from filenames -- ``strict`` would crash mid-print and
    lose the rest of the search result block. stdin keeps the default
    ``surrogateescape`` so a redirected non-UTF-8 file does not kill the
    read on the first bad byte.
    """
    from .._stdio import reconfigure_stdio_utf8_on_windows

    reconfigure_stdio_utf8_on_windows(stdout_errors="replace", stderr_errors="replace")


def main():
    """CLI entry point for the ``mempalace`` console script.

    Side effect: pops ``PYTHONPATH`` from ``os.environ`` so
    any subprocess this CLI spawns inherits a clean env. Host applications
    that call ``main()`` programmatically should be aware that the parent
    process loses ``PYTHONPATH`` as well. Library imports
    (``import mempalace.searcher`` from a host app) do NOT trigger this
    side effect; only the CLI/MCP entry points pop the env var.
    """
    # Drop leaked PYTHONPATH so any subprocess the CLI spawns (mine workers,
    # repair tooling) starts with a clean env. The sys.path filter in
    # mempalace/__init__.py already protects this process from the same
    # ABI mismatch; here we extend the protection to children.
    os.environ.pop("PYTHONPATH", None)

    _reconfigure_stdio_utf8_on_windows()

    version_label = f"MemPalace {__version__}"
    parser = argparse.ArgumentParser(
        description="MemPalace — Give your AI a memory. No API key required.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"{version_label}\n\n{__doc__}",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=version_label,
        help="Show version and exit",
    )
    parser.add_argument(
        "--palace",
        default=None,
        help="Where the palace lives (default: palace_path from config.json, resolved via XDG — see mempalace.config)",
    )
    parser.add_argument(
        "--backend",
        dest="global_backend",
        default=None,
        help="Storage backend to use for this command (default: config/env/detected/chroma)",
    )

    sub = parser.add_subparsers(dest="command")

    # init
    p_init = sub.add_parser("init", help="Detect rooms from your folder structure")
    p_init.add_argument("dir", help="Project directory to set up")
    p_init.add_argument(
        "--palace",
        default=argparse.SUPPRESS,
        help="Where the palace lives (default: from ~/.mempalace/config.json or ~/.mempalace/palace); "
        "may be passed before or after the subcommand",
    )
    p_init.add_argument(
        "--backend",
        default=None,
        help="Storage backend to persist for this palace (default: chroma)",
    )
    p_init.add_argument(
        "--yes",
        action="store_true",
        help="Auto-accept all detected entities (non-interactive)",
    )
    p_init.add_argument(
        "--auto-mine",
        action="store_true",
        help=(
            "Skip the post-init mine prompt and run mine automatically. "
            "Combine with --yes for a fully non-interactive setup."
        ),
    )
    p_init.add_argument(
        "--lang",
        default=None,
        help=(
            "Comma-separated language codes for entity detection "
            "(e.g. 'en' or 'en,pt-br'). Defaults to value from config "
            "(MEMPALACE_ENTITY_LANGUAGES env var or config.json), or 'en'. "
            "When given, the value is also persisted to config.json."
        ),
    )
    p_init.add_argument(
        "--embedding-model",
        default=None,
        choices=["embeddinggemma", "embeddinggemma2", "minilm", "openai-compat"],
        help=(
            "Embedding model to record in config.json for this palace. "
            "embeddinggemma is multilingual (~300 MB download); minilm is "
            "English-only (~30 MB). Left unset, the configured or default model applies."
        ),
    )
    p_init.add_argument(
        "--llm",
        action="store_true",
        help=(
            "DEPRECATED — LLM-assisted entity refinement is now ON by default. "
            "This flag is preserved for backward compatibility; pass --no-llm "
            "to opt out instead."
        ),
    )
    p_init.add_argument(
        "--no-llm",
        action="store_true",
        help=(
            "Disable LLM-assisted entity refinement. Run init in heuristics-only "
            "mode (no provider acquisition, no LLM calls). Use when running "
            "without a local LLM and you don't want the graceful-fallback message."
        ),
    )
    p_init.add_argument(
        "--llm-provider",
        default="ollama",
        choices=["ollama", "openai-compat", "anthropic"],
        help="LLM provider (default: ollama). Pass --no-llm to disable LLM-assisted refinement entirely.",
    )
    p_init.add_argument(
        "--llm-model",
        default="gemma4:e4b",
        help="Model name for the chosen provider (default: gemma4:e4b for Ollama).",
    )
    p_init.add_argument(
        "--llm-endpoint",
        default=None,
        help=(
            "Provider endpoint URL. Default for Ollama: http://localhost:11434. "
            "Required for openai-compat."
        ),
    )
    p_init.add_argument(
        "--llm-api-key",
        default=None,
        help=(
            "API key for the provider. For anthropic, defaults to $ANTHROPIC_API_KEY; "
            "for openai-compat, defaults to $OPENAI_API_KEY."
        ),
    )
    p_init.add_argument(
        "--accept-external-llm",
        action="store_true",
        help=(
            "Bypass the interactive consent prompt that fires when an external "
            "LLM is configured via an environment-variable API key. "
            "Use this in CI / non-interactive runs where you've already decided "
            "the external send is acceptable."
        ),
    )

    # mine
    add_cli_write_routing_flags(
        p_init,
        allow_background=False,
    )

    p_mine = sub.add_parser("mine", help="Mine files into the palace")
    p_mine.add_argument(
        "dir", help="Directory to mine, or one conversation file with --mode convos"
    )
    p_mine.add_argument(
        "--backend",
        default=None,
        help="Storage backend to use for this mine (default: config/env/detected/chroma)",
    )
    mine_source_group = p_mine.add_mutually_exclusive_group()
    mine_source_group.add_argument(
        "--mode",
        choices=["projects", "convos", "extract"],
        default=None,
        help=(
            "Ingest mode: 'projects' for code/docs (default), 'convos' for chat "
            "exports, 'extract' for office documents (PDF/DOCX/RTF/etc., requires "
            "mempalace[extract])"
        ),
    )
    mine_source_group.add_argument(
        "--source",
        default=None,
        metavar="ADAPTER",
        help=(
            "Use a registered source adapter. Cannot be combined with --mode; "
            "no --source preserves legacy projects-mode mining."
        ),
    )
    p_mine.add_argument(
        "--wing",
        default=None,
        help=(
            "Wing name (default: directory name; a conversation file already "
            "filed in another wing stays there)"
        ),
    )
    p_mine.add_argument(
        "--keep-wing",
        action="store_true",
        default=False,
        help=(
            "With --mode convos --wing: file only new conversation files into that "
            "wing, and update those already filed elsewhere where they are, instead "
            "of filing a second copy. The save hooks pass it."
        ),
    )
    p_mine.add_argument(
        "--related-drawer-id",
        default=None,
        help="Associate media assets with an existing drawer (--source media only)",
    )
    p_mine.add_argument(
        "--no-gitignore",
        action="store_true",
        help="Don't respect .gitignore files when scanning project files",
    )
    p_mine.add_argument(
        "--include-ignored",
        action="append",
        default=[],
        help="Always scan these project-relative paths even if ignored; repeat or pass comma-separated paths",
    )
    p_mine.add_argument(
        "--agent",
        default="mempalace",
        help="Your name — recorded on every drawer (default: mempalace)",
    )
    p_mine.add_argument("--limit", type=int, default=0, help="Max files to process (0 = all)")
    p_mine.add_argument(
        "--redetect-origin",
        action="store_true",
        help=(
            "Re-run corpus_origin detection on this directory and overwrite "
            "<palace>/.mempalace/origin.json. Useful when the corpus has grown "
            "since `mempalace init` and the stored origin may be stale. "
            "Heuristic-only (no LLM call) — re-run `mempalace init --llm` for "
            "Tier 2 refinement."
        ),
    )
    p_mine.add_argument(
        "--dry-run", action="store_true", help="Show what would be filed without filing"
    )
    add_cli_write_routing_flags(p_mine)
    p_mine.add_argument("--hook-routing", action="store_true", help=argparse.SUPPRESS)
    p_mine.add_argument(
        "--extract",
        choices=["exchange", "general"],
        default="exchange",
        help="Extraction strategy for convos mode: 'exchange' (default) or 'general' (5 memory types)",
    )

    p_mine.add_argument(
        "--max-chunks-per-file",
        type=int,
        default=None,
        metavar="N",
        help=(
            f"Per-file chunk cap; files producing more chunks are skipped with a "
            f"summary counter. Default {_CLI_MAX_CHUNKS_PER_FILE_DEFAULT} "
            f"(or MEMPALACE_MAX_CHUNKS_PER_FILE). Set 0 to disable. Lower this on "
            f"Windows if you hit ONNX bad_alloc."
        ),
    )
    p_mine.add_argument(
        "--include-subagents",
        action="store_true",
        default=False,
        help=(
            "Also mine Claude Code subagent transcripts (subagents/ dirs). "
            "Excluded by default: these are short ephemeral exchanges "
            "(Explore/Plan/Grep agents) already summarized in the parent "
            "session, and on typical workspaces they dominate file counts."
        ),
    )

    # sweep
    p_sweep = sub.add_parser(
        "sweep",
        help="Tandem miner: catch anything the primary miner missed "
        "(message-level, timestamp-coordinated, idempotent)",
    )
    p_sweep.add_argument(
        "target",
        help="A .jsonl transcript file, or a directory to scan recursively",
    )

    # sync
    add_cli_write_routing_flags(p_sweep)
    p_sync = sub.add_parser(
        "sync",
        help="Prune drawers whose source files are gitignored, deleted, or moved",
    )
    p_sync.add_argument(
        "dir",
        nargs="?",
        default=None,
        help="Project root to sync (optional; auto-detects from drawer metadata)",
    )
    p_sync.add_argument("--wing", default=None, help="Limit to one wing")
    p_sync.add_argument(
        "--root",
        action="append",
        default=[],
        help="Additional project root (repeatable)",
    )
    p_sync.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Preview only (default)",
    )
    p_sync.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="Actually delete drawers (overrides --dry-run; requires --wing or a project root)",
    )

    # search
    add_cli_write_routing_flags(p_sync)
    p_search = sub.add_parser("search", help="Find anything, exact words")
    p_search.add_argument("query", help="What to search for")
    p_search.add_argument(
        "--backend",
        default=None,
        help="Storage backend to use for this search (default: config/env/detected/chroma)",
    )
    p_search.add_argument("--wing", default=None, help="Limit to one project")
    p_search.add_argument("--room", default=None, help="Limit to one room")
    p_search.add_argument("--results", type=int, default=5, help="Number of results")
    p_search.add_argument(
        "--max-distance",
        type=float,
        default=None,
        help=(
            "Drop results further than this distance on the cosine scale "
            "(0=identical, 2=opposite); lower = stricter, may return no results. "
            "Default: no cutoff"
        ),
    )
    p_search.add_argument(
        "--include-media",
        action="store_true",
        help="Include local media assets using shared EmbeddingGemma 2 cosine ranking",
    )
    p_search.add_argument(
        "--query-task",
        choices=["search", "code"],
        default="search",
        help="Use the EmbeddingGemma 2 code retrieval prompt (default: search)",
    )
    p_search.add_argument(
        "--since",
        default=None,
        help=(
            "Only drawers filed on/after this ISO date/datetime (inclusive), "
            "e.g. 2026-04-01. Drawers without a filed_at are excluded while "
            "a date bound is set"
        ),
    )
    p_search.add_argument(
        "--before",
        default=None,
        help="Only drawers filed strictly before this ISO date/datetime (exclusive)",
    )

    # compress
    p_compress = sub.add_parser(
        "compress", help="Compress drawers using AAAK Dialect (~30x reduction)"
    )
    p_compress.add_argument("--wing", default=None, help="Wing to compress (default: all wings)")
    p_compress.add_argument(
        "--dry-run", action="store_true", help="Preview compression without storing"
    )
    p_compress.add_argument(
        "--config", default=None, help="Entity config JSON (e.g. entities.json)"
    )

    # wake-up
    p_wakeup = sub.add_parser("wake-up", help="Show L0 + L1 wake-up context (~600-900 tokens)")
    p_wakeup.add_argument("--wing", default=None, help="Wake-up for a specific project/wing")

    # split
    p_split = sub.add_parser(
        "split",
        help="Split concatenated transcript mega-files into per-session files (run before mine)",
    )
    p_split.add_argument("dir", help="Directory containing transcript files")
    p_split.add_argument(
        "--output-dir",
        default=None,
        help="Write split files here (default: same directory as source files)",
    )
    p_split.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be split without writing files",
    )
    p_split.add_argument(
        "--min-sessions",
        type=int,
        default=2,
        help="Only split files containing at least N sessions (default: 2)",
    )

    # hook
    p_hook = sub.add_parser(
        "hook",
        help="Run hook logic (reads JSON from stdin, outputs JSON to stdout)",
    )
    hook_sub = p_hook.add_subparsers(dest="hook_action")
    p_hook_run = hook_sub.add_parser("run", help="Execute a hook")
    p_hook_run.add_argument(
        "--hook",
        required=True,
        choices=["session-start", "stop", "session-end", "precompact"],
        help="Hook name to run",
    )
    p_hook_run.add_argument(
        "--harness",
        required=True,
        choices=["claude-code", "codex", "dsh"],
        help="Harness type (determines stdin JSON format)",
    )

    # instructions
    p_instructions = sub.add_parser(
        "instructions",
        help="Output skill instructions to stdout",
    )
    instructions_sub = p_instructions.add_subparsers(dest="instructions_name")
    for instr_name in ["init", "search", "mine", "help", "status", "audit"]:
        instructions_sub.add_parser(instr_name, help=f"Output {instr_name} instructions")

    # rules
    p_rules = sub.add_parser(
        "rules",
        help=(
            "Output the canonical shared-brain agent rules block for a system "
            "prompt (CLAUDE.md, GEMINI.md, AGENTS.md, ...)"
        ),
    )
    p_rules.add_argument(
        "--host",
        required=True,
        help="Stable machine label (lowercase), e.g. windows, mac, blade",
    )
    p_rules.add_argument(
        "--harness",
        required=True,
        help="Runtime family (lowercase), e.g. claude, codex, grok, antigravity",
    )
    p_rules.add_argument(
        "--project",
        required=True,
        help=(
            "Example workspace/repo name (lowercase). The rendered block tells "
            "the agent to compose host:harness:<project> from the current workspace"
        ),
    )
    p_rules.add_argument(
        "--mcp",
        choices=["full", "light"],
        default="full",
        help=(
            "Tool names in the block: 'full' (default, the 47-tool mempalace-mcp) or "
            "'light' (palace_query / palace_exec / palace_coordinate)"
        ),
    )
    p_rules.add_argument(
        "--coordination",
        choices=["inline", "skill"],
        default="inline",
        help=(
            "Where the logstream rules live: 'inline' (default, in the block) or "
            "'skill' (the block keeps the memory rules and points at the "
            "mempalace-logstream skill, loaded only when coordination starts)"
        ),
    )

    # repair
    p_repair = sub.add_parser(
        "repair",
        help=(
            "Rebuild palace vector index (legacy mode), un-poison max_seq_id rows "
            "(--mode max-seq-id), or rebuild only the full-text index (--mode fts-rebuild)"
        ),
    )
    p_repair.add_argument(
        "--yes", action="store_true", help="Skip confirmation for destructive changes"
    )
    p_repair.add_argument(
        "repair_action",
        nargs="?",
        choices=["rebuild-index"],
        help=(
            "Re-embed the palace from SQLite using the current embedding model "
            "(alias for --mode from-sqlite --archive-existing)."
        ),
    )
    p_repair.add_argument(
        "--confirm-truncation-ok",
        action="store_true",
        help=(
            "Override the 10,000-drawer safety guard. Required when chromadb's collection-layer "
            "extraction returns exactly 10,000 drawers and the SQLite ground-truth check "
            "either matches or can't be read. Use only after independently confirming "
            "the palace really contains that count."
        ),
    )
    p_repair.add_argument(
        "--palace",
        default=argparse.SUPPRESS,
        help="Palace path, or the required fresh destination for --mode salvage-sqlite",
    )
    p_repair.add_argument(
        "--mode",
        choices=["legacy", "max-seq-id", "from-sqlite", "fts-rebuild", "salvage-sqlite"],
        default="legacy",
        help=(
            "legacy: full-palace rebuild via the chromadb client (default). "
            "max-seq-id: un-poison max_seq_id rows corrupted by the legacy 0.6.x shim. "
            "from-sqlite: rebuild by reading rows directly from chroma.sqlite3, "
            "bypassing the chromadb client. Use when legacy mode bails because the "
            "chromadb client cannot open the collection. "
            "fts-rebuild: rebuild only the full-text (FTS5) index inside chroma.sqlite3 "
            "under the palace writer lease and verify it with FTS5's integrity-check; "
            "drawers, embeddings and HNSW files are not touched. Refuses when quick_check "
            "reports damage outside the index. "
            "salvage-sqlite: recover unreadable SQLite pages into a fresh offline "
            "directory using local sqlite3; requires explicit --source and --palace."
        ),
    )
    p_repair.add_argument(
        "--source",
        default=None,
        help=(
            "Source palace path for --mode from-sqlite (defaults to --palace), "
            "or the required archived source for --mode salvage-sqlite. "
            "Use when extracting from an archived corrupt palace into a new location."
        ),
    )
    p_repair.add_argument(
        "--salvage-timeout",
        type=float,
        default=300,
        help="Combined sqlite3 subprocess timeout in seconds for --mode salvage-sqlite (300)",
    )
    p_repair.add_argument(
        "--archive-existing",
        action="store_true",
        help=(
            "For --mode from-sqlite when --source equals --palace: rename the "
            "existing palace to <palace>.pre-rebuild-<timestamp> before "
            "rebuilding so the corrupt copy is preserved."
        ),
    )
    p_repair.add_argument(
        "--segment",
        default=None,
        help="Segment UUID filter for --mode max-seq-id (repairs only that segment).",
    )
    p_repair.add_argument(
        "--from-sidecar",
        default=None,
        help=(
            "Path to a pre-corruption chroma.sqlite3 sidecar (for --mode max-seq-id); "
            "clean values are copied from its max_seq_id table verbatim."
        ),
    )
    p_repair.add_argument(
        "--backup",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Back up SQLite before mutation (default: on)",
    )
    p_repair.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what the repair would do and exit without modifying the palace",
    )

    # repair-status — read-only HNSW capacity health check
    sub.add_parser(
        "repair-status",
        help="Compare sqlite vs HNSW element counts (read-only; never opens a chromadb client)",
    )

    p_integrity = sub.add_parser(
        "integrity-check",
        help=(
            "Full SQLite quick_check of the palace in a child process (read-only); "
            "reuses a clean result while the palace is unchanged"
        ),
    )
    p_integrity.add_argument(
        "--force", action="store_true", help="Re-run even if a clean result is cached"
    )

    # daemon
    p_daemon = sub.add_parser("daemon", help="Manage the opt-in long-lived daemon")
    daemon_sub = p_daemon.add_subparsers(dest="daemon_action")
    p_daemon_start = daemon_sub.add_parser("start", help="Start the daemon")
    p_daemon_start.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground for debugging or process supervisors",
    )
    p_daemon_start.add_argument(
        "--backend",
        default=None,
        help="Storage backend for this daemon (default: config/env/detected/chroma)",
    )
    daemon_sub.add_parser("stop", help="Stop the daemon")
    daemon_sub.add_parser("status", help="Show daemon status")
    p_daemon_jobs = daemon_sub.add_parser("jobs", help="List recent daemon jobs")
    p_daemon_jobs.add_argument("--limit", type=int, default=20, help="Max jobs to show")
    p_daemon_wait = daemon_sub.add_parser("wait", help="Wait for a daemon job")
    p_daemon_wait.add_argument("job_id", help="Job id returned by --background")

    # mcp
    p_mcp = sub.add_parser(
        "mcp",
        help="Show MCP setup command for connecting MemPalace to your AI client",
    )
    p_mcp.add_argument(
        "--backend",
        default=None,
        help="Storage backend to include in the MCP startup command",
    )

    # serve — turnkey remote HTTP MCP server
    p_serve = sub.add_parser(
        "serve",
        help="Run a secure remote HTTP MCP server for a team to share one palace",
    )
    p_serve.add_argument(
        "--host", default="127.0.0.1", help="Bind address (use 0.0.0.0 for remote clients)"
    )
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_serve.add_argument(
        "--backend", default=None, help="Storage backend (default: config/env/detected)"
    )
    p_serve.add_argument(
        "--palace",
        default=argparse.SUPPRESS,
        help="Palace path (overrides config/env); may be passed before or after the subcommand",
    )
    p_serve.add_argument(
        "--token",
        default=None,
        help="Bearer token clients must present. Without it every bind, loopback included, "
        "reuses/auto-generates one (stored 0600 under ~/.mempalace/server/; local clients "
        "read it from there).",
    )
    p_serve.add_argument(
        "--no-token",
        action="store_true",
        help="Serve a loopback bind without a token. Any process or user on this machine "
        "can then call every tool; refused on a network or proxied bind",
    )
    p_serve.add_argument("--tls-cert", default=None, help="PEM certificate to enable TLS")
    p_serve.add_argument("--tls-key", default=None, help="PEM private key matching --tls-cert")
    p_serve.add_argument(
        "--read-only",
        action="store_true",
        help="Expose recall only: tools that change state are hidden and refused",
    )
    p_serve.add_argument(
        "--allow-insecure",
        action="store_true",
        help="Permit a non-loopback bind with no token (only behind a trusted proxy)",
    )

    # status
    # migrate
    p_migrate = sub.add_parser(
        "migrate",
        help="Migrate palace from a different ChromaDB version (fixes 3.0.0 → 3.1.0 upgrade)",
    )
    p_migrate.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be migrated without changing anything",
    )
    p_migrate.add_argument(
        "--yes", action="store_true", help="Skip confirmation for destructive changes"
    )

    # migrate-wings
    p_migrate_wings = sub.add_parser(
        "migrate-wings",
        help="Normalize legacy wing names (strip leading/trailing separators) so palaces filed under older wing names stay discoverable",
    )

    # migrate-backend
    p_migrate_backend = sub.add_parser(
        "migrate-backend",
        help="Migrate a palace between RFC 001 storage backends (e.g. chroma/sqlite_exact -> wormdb) without re-embedding",
    )
    p_migrate_backend.add_argument(
        "--to",
        dest="to_backend",
        required=True,
        help="Target storage backend (e.g. wormdb, sqlite_exact, chroma)",
    )
    p_migrate_backend.add_argument(
        "--from",
        dest="from_backend",
        default=None,
        help="Source storage backend (default: auto-detected from palace directory)",
    )
    p_migrate_backend.add_argument(
        "--batch-size",
        type=int,
        default=2048,
        help="Rows per transfer batch (default: 2048)",
    )
    p_migrate_backend.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be migrated without modifying the palace",
    )
    p_migrate_backend.add_argument(
        "--yes",
        action="store_true",
        help="Skip confirmation prompt",
    )
    p_migrate_wings.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without modifying the palace",
    )
    p_migrate_wings.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")

    p_hallways = sub.add_parser("hallways", help="List entity hallways (associative graph)")
    p_hallways.add_argument("--wing", default=None, help="Filter to one wing")
    p_hallways.add_argument("--limit", type=int, default=50, help="Max hallways to show")
    p_hallways.add_argument(
        "--prune-spellings",
        action="store_true",
        help="Remove hallways older mines wrote per entity spelling: self-links "
        "(main.zig / src/main.zig) and duplicate spellings of one association; "
        "dry run unless --yes",
    )
    p_hallways.add_argument("--yes", action="store_true", help="Apply --prune-spellings")
    p_hallways.add_argument(
        "--rebuild",
        action="store_true",
        help="Recompute hallways from drawer entities for --wing (or every wing); use after "
        "`wings split`, which drops the split wing's records",
    )
    p_audit = sub.add_parser(
        "audit",
        help="Score how well organized the palace is (rooms, naming, tunnels, hallways, KG)",
    )
    p_audit.add_argument("--json", action="store_true", help="Emit the full report as JSON")
    p_audit.add_argument(
        "--quiet", action="store_true", help="Suppress the per-step progress lines on stderr"
    )
    p_audit.add_argument(
        "--fail-under",
        type=int,
        default=None,
        metavar="SCORE",
        help="Exit 2 when the overall score is below SCORE (for CI or cron checks)",
    )
    p_rooms = sub.add_parser(
        "rooms", help="Propose a closed room set for a wing with an LLM, then assign drawers to it"
    )
    rooms_sub = p_rooms.add_subparsers(dest="rooms_action")
    p_rooms_propose = rooms_sub.add_parser(
        "propose", help="Sample a wing and ask the LLM for a closed room set (saved for review)"
    )
    p_rooms_propose.add_argument("--wing", required=True, help="Wing to design rooms for")
    p_rooms_propose.add_argument(
        "--sample", type=int, default=60, help="Drawers to sample (default 60)"
    )
    p_rooms_propose.add_argument("--seed", type=int, default=0, help="Sampling seed (default 0)")
    p_rooms_propose.add_argument(
        "--max-rooms", type=int, default=12, help="Upper bound on proposed rooms (default 12)"
    )
    p_rooms_propose.add_argument(
        "--llm-provider", default="ollama", choices=["ollama", "openai-compat", "anthropic"]
    )
    p_rooms_propose.add_argument("--llm-model", default="gemma4:e4b")
    p_rooms_propose.add_argument("--llm-endpoint", default=None)
    p_rooms_propose.add_argument("--llm-api-key", default=None)
    p_rooms_propose.add_argument(
        "--llm-timeout",
        type=int,
        default=600,
        help="Seconds to wait for the LLM; a local model labelling 60 excerpts can take minutes "
        "(default 600)",
    )
    p_rooms_propose.add_argument(
        "--accept-external-llm",
        action="store_true",
        help="Allow the sampled excerpts to be sent to a non-local LLM endpoint",
    )
    p_rooms_apply = rooms_sub.add_parser(
        "apply", help="Assign every drawer in the wing to its nearest room (dry run unless --yes)"
    )
    p_rooms_apply.add_argument("--wing", required=True, help="Wing whose room set to apply")
    p_rooms_apply.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Minimum cosine similarity to move a drawer; below it the drawer keeps its room "
        "(default 0.30)",
    )
    p_rooms_apply.add_argument(
        "--from",
        dest="from_rooms",
        default=None,
        metavar="ROOMS",
        help="Comma-separated rooms whose drawers may move (default: the miner's generic rooms "
        "general,technical,architecture,planning,problems); 'all' reclassifies every drawer",
    )
    p_rooms_apply.add_argument(
        "--show",
        type=int,
        default=0,
        metavar="N",
        help="On a dry run, print N example drawers per destination room",
    )
    p_rooms_apply.add_argument("--yes", action="store_true", help="Write the room changes")
    p_wings = sub.add_parser(
        "wings", help="Wing maintenance: split a transcript wing by source project"
    )
    wings_sub = p_wings.add_subparsers(dest="wings_action")
    p_wings_split = wings_sub.add_parser(
        "split",
        help="Re-key a machine-level transcript wing into one wing per source project "
        "(plan file first; --yes applies)",
    )
    p_wings_split.add_argument("--wing", required=True, help="Wing to split")
    p_wings_split.add_argument(
        "--yes", action="store_true", help="Apply the saved plan (<palace>/wings/split-<wing>.json)"
    )
    p_kg = sub.add_parser("kg", help="Knowledge graph maintenance")
    kg_sub = p_kg.add_subparsers(dest="kg_action")
    p_kg_norm = kg_sub.add_parser(
        "normalize",
        help="Map one-off predicates onto a closed vocabulary with the LLM (plan first; "
        "--yes applies, keeping history)",
    )
    p_kg_norm.add_argument(
        "--vocabulary",
        default=None,
        help="Comma-separated allowed predicates (default: works_on,owns,depends_on,uses,"
        "decided,status,located_in,measured)",
    )
    p_kg_norm.add_argument("--yes", action="store_true", help="Apply <palace>/kg/normalize.json")
    p_kg_norm.add_argument(
        "--llm-provider", default="ollama", choices=["ollama", "openai-compat", "anthropic"]
    )
    p_kg_norm.add_argument("--llm-model", default="gemma4:e4b")
    p_kg_norm.add_argument("--llm-endpoint", default=None)
    p_kg_norm.add_argument("--llm-api-key", default=None)
    p_kg_norm.add_argument("--llm-timeout", type=int, default=600)
    p_kg_norm.add_argument("--accept-external-llm", action="store_true")
    p_kg_import = kg_sub.add_parser(
        "import-legacy",
        help="Copy facts from another knowledge graph file into this palace's graph "
        "(dry run first; --yes applies; rows already here are kept)",
    )
    p_kg_import.add_argument(
        "--from",
        dest="source",
        default=None,
        help="Graph file to copy from (default: ~/.mempalace/knowledge_graph.sqlite3)",
    )
    p_kg_import.add_argument("--yes", action="store_true", help="Write the copied rows")
    p_tunnels = sub.add_parser("tunnels", help="Propose or prune cross-wing tunnels")
    tunnels_sub = p_tunnels.add_subparsers(dest="tunnels_action")
    p_tunnels_propose = tunnels_sub.add_parser(
        "propose",
        help="Rank shared entities across wings into a reviewable tunnel plan (--yes creates them)",
    )
    p_tunnels_propose.add_argument("--max", type=int, default=60, help="Cap on proposed tunnels")
    p_tunnels_propose.add_argument("--yes", action="store_true", help="Create the saved plan")
    p_tunnels_prune = tunnels_sub.add_parser(
        "prune",
        help="Remove tunnels on generic tokens, missing wings or duplicate spellings (dry run "
        "unless --yes)",
    )
    p_tunnels_prune.add_argument("--yes", action="store_true", help="Apply the prune")
    p_status = sub.add_parser("status", help="Show what's been filed")
    p_status.add_argument(
        "--backend",
        default=None,
        help="Storage backend to use for status (default: config/env/detected/chroma)",
    )
    p_export = sub.add_parser("export", help="Export the palace as a folder of markdown files")
    p_export.add_argument("output_dir", help="Directory to write the markdown tree into")
    p_update = sub.add_parser("update", help="Opt-in release checks and upgrade planning")
    update_sub = p_update.add_subparsers(dest="update_action")
    p_update_configure = update_sub.add_parser("configure", help="Configure periodic checks")
    update_consent = p_update_configure.add_mutually_exclusive_group(required=True)
    update_consent.add_argument("--enable", dest="enabled", action="store_true")
    update_consent.add_argument("--disable", dest="enabled", action="store_false")
    p_update_configure.add_argument("--interval-days", type=int, default=7)
    p_update_configure.add_argument("--installer", choices=("uv-tool", "pipx", "pip"))
    update_sub.add_parser("check", help="Explicitly check the latest stable release")
    p_update_plan = update_sub.add_parser(
        "plan", help="Show the exact upgrade plan without applying it"
    )
    p_update_plan.add_argument("--installer", choices=("uv-tool", "pipx", "pip"))

    # logstream (RFC 003 agent coordination)
    p_logstream = sub.add_parser(
        "logstream",
        help="Agent coordination events — delegate work, wait for replies (RFC 003)",
    )
    logstream_sub = p_logstream.add_subparsers(dest="logstream_action")

    def _add_logstream_filters(p):
        p.add_argument("--stream", default=None, help="Stream, e.g. project/mempalace")
        p.add_argument("--room", default=None, help="Room, e.g. delegation, patches")
        p.add_argument("--topic", default=None, help="Topic, e.g. auth-v2")
        p.add_argument("--type", default=None, help="Event type, e.g. task.request")
        p.add_argument("--to-agent", default=None, help="Target agent (also matches '*')")
        p.add_argument("--from-agent", default=None, help="Writer agent")
        p.add_argument("--correlation-id", default=None, help="Task/conversation id")
        p.add_argument(
            "--status",
            default=None,
            help="open|claimed|ready|applied|blocked|failed|superseded",
        )
        p.add_argument("--since-event-id", default=None, help="Only events strictly after this id")
        p.add_argument(
            "--since-created-at",
            default=None,
            help="Only events at/after this time (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ)",
        )

    p_ls_append = logstream_sub.add_parser("append", help="Append a coordination event")
    p_ls_append.add_argument("--type", required=True, help="Event type, e.g. task.request")
    p_ls_append.add_argument("--stream", required=True, help="Stream, e.g. project/mempalace")
    p_ls_append.add_argument("--room", required=True, help="Room, e.g. delegation")
    p_ls_append.add_argument("--topic", default=None, help="Topic name, e.g. auth-v2")
    p_ls_append.add_argument("--from-agent", required=True, help="Writer agent identity")
    p_ls_append.add_argument("--to-agent", default=None, help="Target agent or '*'")
    p_ls_append.add_argument("--correlation-id", default=None, help="Task/conversation id")
    p_ls_append.add_argument("--branch", default=None, help="Git branch")
    p_ls_append.add_argument("--base-commit", default=None, help="Git commit work started from")
    p_ls_append.add_argument(
        "--status",
        default=None,
        help="open|claimed|ready|applied|blocked|failed|superseded",
    )
    p_ls_append.add_argument("--body", default=None, help="Verbatim body text")
    p_ls_append.add_argument(
        "--body-file", default=None, help="Read body from file ('-' for stdin)"
    )
    p_ls_append.add_argument("--metadata", default=None, help="Extra fields as a JSON object")
    p_ls_append.add_argument(
        "--artifact-id",
        action="append",
        default=None,
        help="Reference an already-stored artifact (repeatable)",
    )
    p_ls_append.add_argument("--json", action="store_true", help="Machine-readable output")

    p_ls_list = logstream_sub.add_parser("list", help="List events")
    _add_logstream_filters(p_ls_list)
    p_ls_list.add_argument(
        "--before-event-id",
        default=None,
        help="Only events strictly before this id in append order",
    )
    p_ls_list.add_argument(
        "--order",
        choices=["asc", "desc"],
        default="asc",
        help="asc (oldest first, default) or desc (newest first)",
    )
    p_ls_list.add_argument("--limit", type=int, default=50, help="Max events (default 50)")
    p_ls_list.add_argument("--json", action="store_true", help="Machine-readable output")

    p_ls_wait = logstream_sub.add_parser(
        "wait", help="Block until a matching event exists (exit 2 on timeout)"
    )
    _add_logstream_filters(p_ls_wait)
    p_ls_wait.add_argument(
        "--timeout-ms",
        type=int,
        default=60000,
        help="How long to wait in ms (default 60000, max 300000)",
    )
    p_ls_wait.add_argument(
        "--limit", type=int, default=50, help="Max events to return on match (default 50)"
    )
    p_ls_wait.add_argument("--json", action="store_true", help="Machine-readable output")

    p_ls_watch = logstream_sub.add_parser(
        "watch",
        help="Background watcher: block until interesting events arrive, then wake (exit 2 on idle)",
    )
    p_ls_watch.add_argument(
        "--agent",
        default=None,
        help=(
            "Your identity. Shorthand for --to-agent <id> --exclude-from-agent <id>: "
            "wake for what is addressed to you (broadcasts included) but never for "
            "your own events"
        ),
    )
    p_ls_watch.add_argument(
        "--stream", action="append", default=None, help="Stream (repeatable; matches any)"
    )
    p_ls_watch.add_argument(
        "--room", action="append", default=None, help="Room (repeatable; matches any)"
    )
    p_ls_watch.add_argument(
        "--topic", action="append", default=None, help="Topic (repeatable; matches any)"
    )
    p_ls_watch.add_argument(
        "--type", action="append", default=None, help="Event type (repeatable; matches any)"
    )
    p_ls_watch.add_argument(
        "--status", action="append", default=None, help="Status (repeatable; matches any)"
    )
    p_ls_watch.add_argument(
        "--to-agent", action="append", default=None, help="Target agent (repeatable; '*' matches)"
    )
    p_ls_watch.add_argument(
        "--from-agent", action="append", default=None, help="Writer agent (repeatable)"
    )
    p_ls_watch.add_argument(
        "--exclude-from-agent",
        action="append",
        default=None,
        help="Never wake for events written by this agent (repeatable)",
    )
    p_ls_watch.add_argument(
        "--correlation-id", action="append", default=None, help="Correlation id (repeatable)"
    )
    p_ls_watch.add_argument(
        "--since-event-id",
        default=None,
        help="Start strictly after this event id (overrides --state-file)",
    )
    p_ls_watch.add_argument(
        "--state-file",
        default=None,
        help=(
            "Persist the cursor here so a restart resumes exactly where it stopped. "
            "When omitted with --agent, defaults to "
            "~/.mempalace/watch/<agent>.json with '_' doubled and ':' sanitized to '_'"
        ),
    )
    p_ls_watch.add_argument(
        "--from-start",
        action="store_true",
        help=(
            "Replay the log from the beginning when there is no cursor "
            "(default: start at the tip, like the SSE live-tail)"
        ),
    )
    p_ls_watch.add_argument(
        "--follow",
        action="store_true",
        help="Keep watching after a match instead of exiting on the first one",
    )
    p_ls_watch.add_argument(
        "--idle-exit-ms",
        type=int,
        default=0,
        help="Give up after this long with no match (0 = wait forever)",
    )
    p_ls_watch.add_argument(
        "--poll-timeout-ms",
        type=int,
        default=300000,
        help="Long-poll length per iteration (default 300000, the server maximum)",
    )
    p_ls_watch.add_argument(
        "--limit", type=int, default=50, help="Max events per poll (default 50)"
    )
    p_ls_watch.add_argument("--json", action="store_true", help="Machine-readable output")

    p_ls_ack = logstream_sub.add_parser(
        "ack", help="Acknowledge an event (appends event.ack, never mutates)"
    )
    p_ls_ack.add_argument("event_id", help="Event id to acknowledge")
    p_ls_ack.add_argument("--from-agent", required=True, help="Acknowledging agent identity")
    p_ls_ack.add_argument(
        "--status",
        default=None,
        help="open|claimed|ready|applied|blocked|failed|superseded",
    )
    p_ls_ack.add_argument(
        "--topic", default=None, help="Topic override (defaults to target event's topic)"
    )
    p_ls_ack.add_argument("--body", default=None, help="Verbatim ack notes")
    p_ls_ack.add_argument("--json", action="store_true", help="Machine-readable output")

    p_ls_sync = logstream_sub.add_parser(
        "sync", help="Pull missing events/artifacts from peer replicas (RFC 004)"
    )
    p_ls_sync.add_argument(
        "--peer", default=None, help="Peer base URL (default: all peers in peers.json)"
    )
    p_ls_sync.add_argument("--token", default=None, help="Bearer token for --peer")
    p_ls_sync.add_argument("--json", action="store_true", help="Machine-readable output")

    # task — guided logstream task lifecycle
    p_task = sub.add_parser("task", help="Create or run complete agent tasks over the logstream")
    task_sub = p_task.add_subparsers(dest="task_action")

    p_task_create = task_sub.add_parser(
        "create", help="Create a canonical task.request and print a pasteable handoff"
    )
    p_task_create.add_argument("--project", required=True, help="Project name for routing")
    p_task_create.add_argument("--from-agent", required=True, help="Requesting agent identity")
    p_task_create.add_argument("--to-agent", required=True, help="Worker agent identity")
    task_goal = p_task_create.add_mutually_exclusive_group(required=True)
    task_goal.add_argument("--goal", default=None, help="Verbatim task goal")
    task_goal.add_argument(
        "--goal-file", default=None, help="Read the task goal from a file ('-' for stdin)"
    )
    p_task_create.add_argument("--branch", required=True, help="Git branch for the work")
    p_task_create.add_argument(
        "--base-commit",
        required=True,
        help="Immutable hexadecimal commit id the worker must start from (not a branch or tag)",
    )
    task_done = p_task_create.add_mutually_exclusive_group(required=True)
    task_done.add_argument("--done", default=None, help="Verbatim definition of done")
    task_done.add_argument(
        "--done-file",
        default=None,
        help="Read the definition of done from a file ('-' for stdin)",
    )
    p_task_create.add_argument("--json", action="store_true", help="Machine-readable output")

    p_task_launch = task_sub.add_parser(
        "launch", help="Run an existing task through a supported headless coding agent"
    )
    task_source = p_task_launch.add_mutually_exclusive_group(required=True)
    task_source.add_argument("correlation_id", nargs="?", help="Task correlation id")
    task_source.add_argument(
        "--task-file",
        default=None,
        help="Exact task.request event JSON fetched through remote MCP",
    )
    p_task_launch.add_argument(
        "--runner",
        required=True,
        choices=tuple(_TASK_RUNNER_ADAPTERS),
        help="Headless agent runner",
    )
    p_task_launch.add_argument("--workspace", required=True, help="Trusted workspace directory")
    p_task_launch.add_argument(
        "--agent",
        default=None,
        help="Worker identity (required for broadcasts; must match addressed tasks)",
    )
    p_task_launch.add_argument("--json", action="store_true", help="Machine-readable errors")

    # artifact (RFC 003 exact content exchange)
    p_artifact = sub.add_parser(
        "artifact", help="Exact artifact exchange for agent handoffs (RFC 003)"
    )
    artifact_sub = p_artifact.add_subparsers(dest="artifact_action")

    p_art_put = artifact_sub.add_parser("put", help="Store exact artifact content")
    p_art_put.add_argument("--kind", required=True, help="patch|file|log|json|note")
    p_art_put.add_argument("--created-by", required=True, help="Writer agent identity")
    p_art_put.add_argument("--content", default=None, help="Inline content")
    p_art_put.add_argument(
        "--file", default=None, help="Read content from file ('-' for stdin; default stdin)"
    )
    p_art_put.add_argument("--metadata", default=None, help="Extra fields as a JSON object")
    p_art_put.add_argument("--json", action="store_true", help="Machine-readable output")

    p_art_get = artifact_sub.add_parser(
        "get", help="Fetch exact artifact content (stdout pipes into git apply)"
    )
    p_art_get.add_argument("artifact_id", help="Artifact id")
    p_art_get.add_argument("--out", default=None, help="Write content to this file instead")
    p_art_get.add_argument(
        "--json", action="store_true", help="Metadata as JSON (content omitted with --out)"
    )

    p_palace = sub.add_parser("palace", help="Palace maintenance commands")
    palace_sub = p_palace.add_subparsers(dest="palace_action")
    p_set_embedder = palace_sub.add_parser(
        "set-embedder",
        help="Record/override the palace's embedder identity (resolve 'unknown', or switch models)",
    )
    p_set_embedder.add_argument(
        "--model",
        default=None,
        help="Embedder model to record (default: current configured model). "
        "Records identity on the palace only; does not change the configured "
        "model (prints how to align MEMPALACE_EMBEDDING_MODEL if they differ).",
    )
    p_set_embedder.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing identity that names a different model "
        "(only if you know the stored vectors are compatible)",
    )
    p_set_embedder.add_argument(
        "--backend",
        default=None,
        help="Storage backend (default: config/env/detected/chroma)",
    )

    args = parser.parse_args()
    _apply_backend_arg(args)

    if not args.command:
        parser.print_help()
        return

    # Handle two-level subcommands
    if args.command == "hook":
        if not getattr(args, "hook_action", None):
            p_hook.print_help()
            return
        cmd_hook(args)
        return

    if args.command == "instructions":
        name = getattr(args, "instructions_name", None)
        if not name:
            p_instructions.print_help()
            return
        args.name = name
        cmd_instructions(args)
        return

    if args.command == "palace":
        if getattr(args, "palace_action", None) == "set-embedder":
            cmd_palace_set_embedder(args)
        else:
            p_palace.print_help()
        return

    if args.command == "logstream":
        if not getattr(args, "logstream_action", None):
            p_logstream.print_help()
            return
        cmd_logstream(args)
        return

    if args.command == "task":
        if not getattr(args, "task_action", None):
            p_task.print_help()
            return
        cmd_task(args)
        return

    if args.command == "artifact":
        if not getattr(args, "artifact_action", None):
            p_artifact.print_help()
            return
        cmd_artifact(args)
        return

    if args.command == "daemon":
        if not getattr(args, "daemon_action", None):
            p_daemon.print_help()
            return
        cmd_daemon(args)
        return

    dispatch = {
        "init": cmd_init,
        "rules": cmd_rules,
        "mine": cmd_mine,
        "split": cmd_split,
        "search": cmd_search,
        "sweep": cmd_sweep,
        "sync": cmd_sync,
        "mcp": cmd_mcp,
        "serve": cmd_serve,
        "compress": cmd_compress,
        "wake-up": cmd_wakeup,
        "repair": cmd_repair,
        "repair-status": cmd_repair_status,
        "integrity-check": cmd_integrity_check,
        "migrate": cmd_migrate,
        "migrate-wings": cmd_migrate_wings,
        "migrate-backend": cmd_migrate_backend,
        "hallways": cmd_hallways,
        "audit": cmd_audit,
        "rooms": cmd_rooms,
        "wings": cmd_wings,
        "kg": cmd_kg,
        "tunnels": cmd_tunnels,
        "export": cmd_export,
        "status": cmd_status,
        "update": cmd_update,
    }
    exit_code = 0
    try:
        dispatch[args.command](args)
    except SystemExit as exc:
        if exc.code is None:
            exit_code = 0
        elif isinstance(exc.code, int) and not isinstance(exc.code, bool):
            exit_code = exc.code
        else:
            exit_code = 1
        raise
    except KeyboardInterrupt:
        exit_code = 130
        raise
    except RuntimeError as exc:
        exit_code = 1
        _exit_on_refused_index(exc)
        raise
    except BaseException:
        exit_code = 1
        raise
    finally:
        if args.command == "mine" and os.environ.get("MEMPALACE_MINE_PID_FILE"):
            from ..miner import _arm_hook_mine_exit_watchdog

            _arm_hook_mine_exit_watchdog(exit_code=exit_code)
