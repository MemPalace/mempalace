# Upgrade compatibility & `DIVERGED`-index recovery (v3.0.x → v3.9.x)

What is and isn't affected by the upgrade, and how to recover a palace whose
vector index reports `DIVERGED` right after you upgrade.

## Search flags and wrapper compatibility

`mempalace search "<query>" --wing <name>` and `--room` remain available
for scoping searches. Accepted flags do **not** guarantee identical output
formatting or ranking across versions. External CLI wrappers should check
how they parse results after upgrading; flag compatibility alone is not a
promise that they need no source changes or that results remain identical.

## Understanding `DIVERGED` after an upgrade

In #2449, `repair-status` reported `DIVERGED` after upgrading, with 119,862
SQLite rows and 119,000 flushed HNSW vectors — an 862-row gap (~0.7%). That
is below the default 1,000-row `sync_threshold`, but the count alone does not
establish index health or the cause of the gap.

`DIVERGED` does **not** mean "within flush-lag tolerance and safe" — it is the
opposite result of the same check (`hnsw_capacity_status` in
`mempalace/backends/chroma.py`). On a palace with no recorded `hnsw:sync_threshold`
(older palaces), even a gap this small turns into `DIVERGED` once the index
metadata is at least 300 seconds old. A palace that does record
`hnsw:sync_threshold` stays `ok` within tolerance however stale the metadata
gets. The v3.9.0 code applies the same rule, which also explains why #2449's
reporter saw 862 as `DIVERGED` before the rebuild and `OK` after it.

What that means in practice: vector search is off while the status is
`DIVERGED`. This count check does not establish the integrity of every SQLite
row. Follow the rebuild guidance below rather than assuming that waiting will
restore a healthy index.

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
`<palace>.pre-rebuild-<timestamp>` to retain the original for recovery. Keep
that archive until the rebuilt palace and its contents have been verified;
the archive is not a guarantee that every source row was recoverable.

## Cross-references

- `CHANGELOG.md` (3.5.0) — "Diverged-index recovery now points at
  `repair --mode from-sqlite`, not a re-mine."
- `CHANGELOG.md` (3.6.0) — "SQLite recovery is bounded, atomic, and honest."
- `.claude-plugin/skills/mempalace-recall/SKILL.md` — "Palace index corrupt /
  compactor error" (the same command, in the agent-facing skill).
- `docs/recovery/index-metadata-recovery.md` — the *distinct* `dimensionality:
  None` segment-quarantine case (a different corruption shape, not this one).
