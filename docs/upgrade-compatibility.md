# Upgrade compatibility & `DIVERGED`-index recovery (v3.0.x → v3.9.x)

What is and isn't affected by the upgrade, and how to recover a palace whose
vector index reports `DIVERGED` right after you upgrade.

## `search … --wing` is stable across v3.0.x → v3.9.x

`mempalace search "<query>" --wing <name>` (and `--room`) keeps the same
shape and meaning from v3.0.0 through the current v3.9.x line. External
callers and legacy CLI wrappers that shell out to these commands need **no
source changes**: the flags are still accepted, still filter to one project,
and still return hybrid results (vector similarity re-ranked with BM25).

## A `DIVERGED` index right after upgrading is expected, not a bug

Immediately after a package upgrade, a large palace can report
`repair-status` = `DIVERGED` — the SQLite row count is ahead of the flushed
HNSW vector count (flush-lag plus a rebuild boundary). In the reporter's case
that was 119,862 SQLite rows → 119,000 HNSW vectors → an 862-row gap (~0.7%):
less than one flush of the default 1,000-row `sync_threshold`, i.e. recent
writes that haven't reached the next flush yet.

`DIVERGED` does **not** mean "within flush-lag tolerance and safe" — it is the
opposite result of the same check (`hnsw_capacity_status` in
`mempalace/backends/chroma.py`). On a palace with no recorded `hnsw:sync_threshold`
(older palaces), even a gap this small turns into `DIVERGED` once the index
metadata is more than 300 seconds old. A palace that does record
`hnsw:sync_threshold` stays `ok` within tolerance however stale the metadata
gets. The v3.9.0 code applies the same rule, which also explains why #2449's
reporter saw 862 as `DIVERGED` before the rebuild and `OK` after it.

What that means in practice: **the drawers are intact in SQLite**, but vector
search is off while the status is `DIVERGED`, and waiting does not clear it —
only a rebuild does (next section).

## Rebuilding from SQLite is required, not optional

While the status is `DIVERGED`, `search` matches keywords only: results come
from BM25-ranked SQLite rows and no vector leg runs, so a drawer that says the
same thing in other words can be missed. The MCP server also refuses tools
that write vectors ("Palace vector index is diverged; refusing the write until
it is rebuilt"), so writes cannot reach the vector leg either. Both behaviours
apply in v3.9.0 as well — do not leave a palace sitting in `DIVERGED`.

Rebuild from SQLite — do **not** re-mine (re-mining drops MCP-added drawers
and diary entries, which have no source file):

```bash
mempalace repair --mode from-sqlite --archive-existing --yes
mempalace repair-status   # look for `status: OK`
```

After it finishes, verify with `repair-status`: check for `status: OK`. Do not
look for the gap itself to clear — in #2449 a successful rebuild left 862 rows
unflushed; what changes is the status, not the count.

`--mode from-sqlite` reads rows straight from `chroma.sqlite3` (never opening
a ChromaDB client against the diverged palace), re-embeds under your configured
embedding function, rebuilds FTS5, VACUUMs, and requires a clean final
`PRAGMA quick_check`. `--archive-existing` renames the current palace to
`<palace>.pre-rebuild-<timestamp>` first, so nothing is lost.

## Cross-references

- `CHANGELOG.md` (3.9.0) — "Diverged-index recovery now points at
  `repair --mode from-sqlite`, not a re-mine"; "SQLite recovery is bounded,
  atomic, and honest."
- `.claude-plugin/skills/mempalace-recall/SKILL.md` — "Palace index corrupt /
  compactor error" (the same command, in the agent-facing skill).
- `docs/recovery/index-metadata-recovery.md` — the *distinct* `dimensionality:
  None` segment-quarantine case (a different corruption shape, not this one).