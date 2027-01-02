# CLI Commands

All commands accept `--palace <path>` to override the default palace location.
The top-level command also accepts `--backend <name>` to select a storage
backend such as `sqlite_exact`, `milvus`, `qdrant`, or `pgvector`.

## `mempalace update`

Release checks are disabled by default. Enable weekly checks explicitly with
`mempalace update configure --enable --installer uv-tool` (using `pipx` or
`pip` when that is how the runtime was installed), or disable them with `--disable`.
`mempalace update check` performs an explicit check regardless of that setting.
`mempalace update plan` prints the runtime, skill, restart, and tool-refresh
actions but never executes them. Command actions use structured `argv`; for a
`pip` installation the first argument is the exact interpreter running
MemPalace, not whichever `python` happens to be on `PATH`. For an explicit check made without saved setup
state, pass the matching installer to `plan --installer`. Cached state appears in `mempalace_status` so
agents can ask the user to authorize an upgrade without blocking on a network
request.

## `mempalace init`

Scan a project directory for people, projects, and rooms, and set up the palace.

```bash
mempalace init <dir>                 # <dir> is required
mempalace init <dir> --yes           # non-interactive mode
mempalace init ~/projects/myapp      # example
mempalace init .                     # initialize from the current directory
```

| Option  | Description                                                                  |
|---------|------------------------------------------------------------------------------|
| `<dir>` | **Required.** Project directory to scan. Pass `.` for the current directory. |
| `--yes` | Auto-accept all detected entities                                            |
| `--embedding-model` | Record the embedding model in `config.json`: `embeddinggemma` (multilingual, ~300 MB download), `minilm` (English-only, ~30 MB), `embeddinggemma2` or `openai-compat` |

What it does:

1. Scans `<dir>` for people and projects in file content
2. Detects rooms from `<dir>`'s folder structure
3. Saves detected entities to `<dir>/entities.json`
4. Ensures the global `~/.mempalace/` config directory exists

Running `mempalace init` with no argument will exit with
`error: the following arguments are required: dir`.

## `mempalace mine`

Mine files into the palace.

```bash
mempalace mine <dir>
mempalace mine <dir> --mode convos
mempalace mine <dir> --mode convos --extract general
mempalace mine <dir> --wing myapp
```

| Option | Default | Description |
|--------|---------|-------------|
| `<dir>` | — | Directory to mine |
| `--mode` | `projects` | `projects` for code/docs, `convos` for chat exports |
| `--wing` | directory name | Wing name override. Without it, a conversation file already filed in another wing stays there |
| `--keep-wing` | — | With `--mode convos --wing`: only new files go to that wing; files already filed elsewhere are updated where they are instead of filed a second time |
| `--agent` | `mempalace` | Agent name tag |
| `--limit` | `0` (all) | Max files to process |
| `--dry-run` | — | Preview without filing |
| `--extract` | `exchange` | `exchange` or `general` (for convos mode) |
| `--no-gitignore` | — | Don't respect .gitignore |
| `--include-ignored` | — | Always scan these paths even if ignored |

Exits `1` when one or more files could not be mined (a stale-drawer purge failed). The summary shows `Files failed: N`, and stderr reports the failed files. Those files keep their existing drawers and are retried by the next mine.

## `mempalace search`

Find anything by semantic search.

```bash
mempalace search "query"
mempalace search "query" --wing myapp
mempalace search "query" --wing myapp --room auth
mempalace search "query" --results 10
mempalace search "query" --max-distance 0.8
```

| Option | Default | Description |
|--------|---------|-------------|
| `"query"` | — | What to search for |
| `--wing` | all | Filter by wing |
| `--room` | all | Filter by room |
| `--results` | `5` | Number of results |
| `--max-distance` | no cutoff | Drop results further than this on the cosine scale (0 = identical, 2 = opposite), the same cutoff as the MCP `max_distance` parameter. Lower is stricter and may return no results |

## `mempalace split`

Split concatenated transcript mega-files into per-session files.

```bash
mempalace split <dir>
mempalace split <dir> --dry-run
mempalace split <dir> --min-sessions 3
mempalace split <dir> --output-dir ~/split-output/
```

| Option | Default | Description |
|--------|---------|-------------|
| `<dir>` | — | Directory with transcript files |
| `--output-dir` | same dir | Write split files here |
| `--dry-run` | — | Preview without writing |
| `--min-sessions` | `2` | Only split files with N+ sessions |

## `mempalace wake-up`

Show L0 + L1 wake-up context (~600–900 tokens).

```bash
mempalace wake-up
mempalace wake-up --wing driftwood
```

| Option | Description |
|--------|-------------|
| `--wing` | Project-specific wake-up |

## `mempalace compress`

Compress drawers using AAAK Dialect. Summaries go to the `mempalace_aaak`
collection, keyed by drawer id, and never into the closets that search reads.
Drawers are not changed.

```bash
mempalace compress --wing myapp
mempalace compress --wing myapp --dry-run
mempalace compress --config entities.json
```

| Option | Description |
|--------|-------------|
| `--wing` | Wing to compress (default: all) |
| `--dry-run` | Preview without storing |
| `--config` | Entity config JSON file |

## `mempalace status`

Show what's been filed — drawer count, wing/room breakdown.

```bash
mempalace status
```

## `mempalace export`

Write the palace out as a folder of markdown files: an `index.md` table of
contents, then one folder per wing and one file per room, with each drawer's
text as a section. Drawers are streamed in batches, so memory stays bounded on
large palaces.

```bash
mempalace export ~/palace-export
mempalace --palace ~/other-palace export ./out
```

| Option | Description |
|--------|-------------|
| `<output_dir>` | Directory to write the markdown tree into |

### Sharing chosen wings

With `--wing`, or with `MEMPALACE_EXPORT_WINGS` set and no `<output_dir>`, the
command writes only those wings as JSONL: one line per drawer with its id,
verbatim content and metadata. Lines are sorted by drawer id, so the file can
live in Git and a new drawer shows up as one added line.

```bash
mempalace export --wing my_app --output shared/my_app.jsonl
MEMPALACE_EXPORT_WINGS=my_app,docs mempalace export --output shared/team.jsonl
mempalace export --wing my_app | age -r <recipient> > my_app.jsonl.age
```

| Option | Description |
|--------|-------------|
| `--wing` | Wing to export, by its exact stored name. Repeat for more. Replaces `MEMPALACE_EXPORT_WINGS` |
| `--output` | File to write. Without it the JSONL goes to stdout and the summary to stderr |

Without a named wing the command refuses to run. Two optional files in the
config directory (`~/.mempalace` by default) control what may leave, one rule
per line, with `#` for comments:

- `export_blocklist`: wings that are never exported, in any spelling, even when
  `--wing` names them.
- `redact_patterns`: regular expressions. Every match in a drawer's id, content
  or metadata is replaced with `[REDACTED]`.

Home directory user names, email addresses, private keys, passwords in URLs, and
common API key and token formats are always redacted. Pattern matching can't
recognize every secret, so read an export before you share it. If either file
exists but can't be read, or a pattern is invalid, nothing is exported.

## `mempalace repair`

Rebuild palace vector index from stored data. Fixes segfaults after database corruption.

```bash
mempalace repair
```

Creates a backup at `<palace_path>.backup` before rebuilding, replacing any backup already there.

| Flag | Description |
|------|-------------|
| `rebuild-index` | Positional alias for `--mode from-sqlite --archive-existing` |
| `--mode` | `legacy` (default), `max-seq-id`, `from-sqlite`, `fts-rebuild`, or offline `salvage-sqlite` |
| `--dry-run` | Print what the repair would do and exit without modifying the palace |
| `--yes` | Skip confirmation for destructive changes |
| `--backup` | Back up SQLite before mutation (default: on) |
| `--source` | Source palace for `from-sqlite` (defaults to `--palace`); required archived source for `salvage-sqlite` |
| `--salvage-timeout` | Combined SQLite subprocess timeout for `salvage-sqlite`, in seconds (default: 300) |
| `--archive-existing` | Rename the existing palace to `<palace>.pre-rebuild-<timestamp>` first |
| `--segment` | Segment UUID filter for `--mode max-seq-id` |
| `--from-sidecar` | Pre-corruption `chroma.sqlite3` to copy clean `max_seq_id` values from |
| `--confirm-truncation-ok` | Override the truncation safety guard. Disables the abort that protects you when the collection layer returns fewer drawers than SQLite holds |

### Rebuilding only the full-text index

When search or `repair` reports a malformed FTS5 index (`malformed inverted
index for FTS5 table`, or `fts5: corruption found reading blob ...`), rebuild
just that index:

```bash
mempalace repair --mode fts-rebuild --dry-run   # show status, write nothing
mempalace repair --mode fts-rebuild
```

This mode touches only the FTS5 index inside `chroma.sqlite3`: drawers,
embeddings and HNSW files are left alone, and no backup is written because the
work runs in one SQLite transaction. It holds the palace writer lease (exit 2 if
another writer has it), restores any FTS5 content row that disagrees with the
stored drawer text before rebuilding from it, and prints quick_check and FTS5
`integrity-check` status before and after. It succeeds only when both checks
are clean afterwards. If quick_check reports damage anywhere outside the FTS5
index, it refuses and changes nothing; use the recovery steps it prints instead.

### Unreadable SQLite: offline salvage

If a damaged `chroma.sqlite3` header prevents SQLite from opening it, preserve
the original palace and stop its writers. Try recovery from an archived copy
into a **new, absent directory**:

```bash
mempalace repair --mode salvage-sqlite --source /path/to/archived-palace \
  --palace /path/to/new-salvage --dry-run
# Remove --dry-run to attempt recovery.
```

This optional mode uses a local `sqlite3` CLI with working `.recover` and `-safe`
support. It snapshots SQLite and any WAL/SHM sidecars under the existing writer
lease, detects file changes during copying, and runs recovery against that
private copy. A live cooperating writer prevents the snapshot. Paths cannot
alias or nest inside one another; database and sidecar symlinks are refused.
Dry-run writes nothing and launches no SQLite process.

Some system SQLite builds list `.recover` in help but lack its required
`sqlite_dbpage` extension. Such a build cannot perform salvage; the command
reports the SQLite error and preserves its forensic snapshot. Use a local CLI
with the recovery extension enabled, as described in
[SQLite's recovery build requirements](https://www.sqlite.org/recovery.html#source_code_files).

The result contains `chroma.sqlite3`, `recovery.sql`, the source snapshot, and
`salvage-manifest.json` with input/output hashes, integrity results, recovered
collection/text counts and queued/unassigned record counts. Failures leave
forensic staging files at the printed location. The command never opens Chroma,
loads an embedding model, overwrites the source, or activates the result.

Recovery is best effort: [SQLite's recovery documentation](https://www.sqlite.org/recovery.html)
explains that records may be missing, changed, or resurrected. A clean integrity
check proves database structure, not complete original text. Compare the
recovered text with backups and transcripts, and review queued writes before
using `repair --mode from-sqlite --source /path/to/new-salvage --palace
/path/to/another-new-palace`. Knowledge graph and media files need separate
recovery. Missing document text cannot be reconstructed from HNSW vectors.

## `mempalace mcp`

Helper command that outputs setup syntax (like `claude mcp add...`) to connect MemPalace to your AI client, automatically handling paths.

```bash
mempalace mcp
mempalace mcp --palace ~/.custom-palace
```

## `mempalace hook`

Run hook logic for Claude Code / Codex integration.

```bash
mempalace hook run --hook stop --harness claude-code
mempalace hook run --hook precompact --harness claude-code
mempalace hook run --hook session-start --harness codex
```

| Option | Values | Description |
|--------|--------|-------------|
| `--hook` | `session-start`, `stop`, `precompact` | Hook name |
| `--harness` | `claude-code`, `codex` | Harness type |

## `mempalace instructions`

Output skill instructions to stdout.

```bash
mempalace instructions init
mempalace instructions search
mempalace instructions mine
mempalace instructions help
mempalace instructions status
```

## `mempalace rules`

Render the canonical shared-brain system-prompt block, marker-wrapped so
a later re-render can replace it in place. Identity is
`host:harness:project` (stable lowercase tokens). `--project` is the
example workspace name; the block tells the agent to compose the project
component from the current workspace.

```bash
mempalace rules --host mac --harness claude --project myapp
mempalace rules --host windows --harness grok --project mempalace --mcp light
mempalace rules --host mac --harness claude --project myapp --coordination skill
```

`--mcp full` (default) names the 47-tool `mempalace-mcp` tools.
`--mcp light` names the 3-tool triad. Prose is identical.

`--coordination inline` (default) renders the whole block. `--coordination
skill` keeps the identity, memory rules and declared-idle rule in the block
and replaces the rest of the logstream rules with a pointer to the
`mempalace-logstream` skill, so an agent loads them only when it starts
coordinating. Install that skill before using it.

## `mempalace logstream`

Agent coordination events — delegate work, wait for replies, acknowledge
outcomes (RFC 003). Operates on `logstream.sqlite3` in the palace directory;
safe to run alongside a live hub. See [Agent Logstream](/concepts/agent-logstream).

```bash
mempalace logstream append --type task.request --stream project/myapp \
  --room delegation --from-agent mac --to-agent windows \
  --correlation-id task_123 --body "Please fix the flaky test."

mempalace logstream list --stream project/myapp --room delegation --json
mempalace logstream wait --correlation-id task_123 --type patch.ready \
  --timeout-ms 300000 --json
mempalace logstream ack evt_... --from-agent mac --status applied

# Background watcher: blocks, wakes on what needs you, exits 0 on a match
mempalace logstream watch --agent mac:claude:myapp --type task.request --type task.reply --type patch.ready \
  --json
```

| Subcommand | Description |
|------------|-------------|
| `append` | Append an immutable event (`--type`, `--stream`, `--room`, `--from-agent` required; `--body`/`--body-file`, `--artifact-id` repeatable) |
| `list` | List events, oldest first (all routing fields as filters, `--since-event-id`, `--limit`) |
| `wait` | Long-poll until a match or timeout (`--timeout-ms`, max 300000; exits `2` on timeout) |
| `watch` | Background watcher: re-arms past the `wait` cap, carries the cursor, and exits `0` on a match / `2` on `--idle-exit-ms`. `--agent ID` is shorthand for `--to-agent ID --exclude-from-agent ID` so your own `*` broadcasts never wake you. Filters repeat to mean "or"; `--state-file` resumes exactly (defaults from `--agent`, with `_` doubled and `:` sanitized to `_`); `--follow` stays alive past the first match; a cursorless first run starts at the tip (`--from-start` to replay); exits `130` if interrupted; `--follow --json` emits NDJSON — one batch envelope per line (`{"events": [...], "count": N, "cursor": ...}`), not one event per line |
| `ack` | Append an `event.ack` for an event (`--from-agent` required, `--status`, `--body`) |
| `sync` | Pull missing events/artifacts from peer replicas (`--peer URL --token T`, or all peers in `peers.json`) |

All subcommands accept `--json` for scriptable output.

## `mempalace task`

High-level task creation and controlled execution over the logstream. This
interface creates the complete canonical `task.request` envelope and prints a
short handoff that can be pasted into a destination agent; callers do not need
to construct event fields or correlation ids themselves. Like the other
logstream CLI commands, it operates on the local palace. A client connected to
a remote shared-brain hub should call the equivalent
`mempalace_task_create` MCP tool so the task is appended on the hub.

```bash
mempalace task create \
  --project myapp \
  --from-agent mac-claude \
  --to-agent windows-codex \
  --goal "Fix the flaky integration test." \
  --branch fix/flaky-integration \
  --base-commit 2668053 \
  --done "The focused test passes and a patch is submitted."
```

The command appends an immutable `task.request`, generates a
`task_<goal>_<entropy>` correlation id, and prints a `Ready to paste` line.
Use `--goal-file` or `--done-file` when the exact text is multiline. `--json`
returns `{"task": <event>, "handoff": <line>}`.
`--base-commit` must be an immutable hexadecimal object id (abbreviated or
full), not a branch or tag whose target could move after the event is stored.

An explicitly controlled workflow can start a supported headless runner from
the stored task:

```bash
mempalace task launch task_fix_the_flaky_integration_test_7f3a9c10 \
  --runner codex --workspace /path/to/trusted/checkout
```

For a remote-only MCP client, fetch the full single `task.request` event through
`mempalace_event_list`, save the exact event object as JSON on the destination
machine, and use `--task-file` instead of a task id. This avoids accidentally
resolving the task from an unrelated local palace:

```bash
mempalace task launch --task-file task-request.json \
  --runner codex --workspace /path/to/trusted/checkout
```

Supported runners are `codex` and `claude`. The launcher verifies the task's
addressed identity, refuses to override it, rejects a runner that conflicts
with a conventional `*-codex` or `*-claude` identity, releases its logstream
connection, and starts the runner without a shell. Broadcast tasks require a
concrete `--agent`. It does not add permission-bypass flags or weaken the
runner's sandbox and approval policy.

| Subcommand | Description |
|------------|-------------|
| `create` | Append a canonical task request and print a pasteable handoff (`--project`, `--from-agent`, `--to-agent`, `--goal`/`--goal-file`, `--branch`, `--base-commit`, and `--done`/`--done-file`) |
| `launch` | Resolve and execute an existing task with `--runner codex\|claude` in a trusted `--workspace`; `--agent` accepts broadcasts but cannot impersonate an addressed worker |

## `mempalace artifact`

Exact artifact exchange for agent handoffs — unified diffs, files, logs.
Content is stored verbatim with a SHA-256.

```bash
git diff | mempalace artifact put --kind patch --created-by windows --json
mempalace artifact get art_... | git apply --3way
mempalace artifact get art_... --out /tmp/handoff.patch
```

| Subcommand | Description |
|------------|-------------|
| `put` | Store content (`--kind patch\|file\|log\|json\|note`, `--created-by` required; `--content`, `--file`, or stdin) |
| `get` | Print exact content to stdout, or `--out FILE`; `--json` for metadata |
