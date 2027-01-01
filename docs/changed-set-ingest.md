# Changed-set sync

`mempalace sync --manifest` updates a palace from a producer-supplied list of
changed and deleted files instead of walking the full project directory tree.
Git is not required; an IDE, file watcher, or build tool can emit the same JSON
manifest:

```json
{
  "changed": ["src/app.py", "README.md"],
  "deleted": ["src/old.py"]
}
```

## Usage

Preview without modifying the palace (default):

```bash
mempalace sync /path/to/project --manifest changed.json --wing project
```

Apply the update under the palace writer lock:

```bash
mempalace sync /path/to/project --manifest changed.json --wing project --apply
```

Optional flags:

- `--wing <name>`: target wing (defaults to `mempalace.yaml` or project dir).
- `--agent <name>`: agent recorded on reindexed drawers.
- `--include-ignored <path>`: repeatable project-relative path to force-include
  even if filtered by extension, `.gitignore`, or `exclude_patterns`.
- `--daemon`: route the parsed manifest through the local background daemon
  instead of acquiring the palace lock directly in the CLI process.

## Guarantees and scope

- **Root containment:** Every path in `changed` and `deleted` must be
  project-relative and stay within the project root. Absolute paths, `..`
  escapes, and symlinks pointing outside the root are rejected.
- **Filter and chunking parity with `mine`:** `changed` entries pass through the
  same filters as `mempalace mine` (readable extensions, `SKIP_FILENAMES`,
  skipped directories, `.gitignore`, `.git/info/exclude`, `exclude_patterns` in
  `mempalace.yaml`, symlinks, and max file size) and use the configured chunk
  size, overlap, minimum chunk size, and per-file chunk cap.
- **Stale cleanup:** `deleted` sources are never opened. Previously indexed
  project drawers for `deleted`, listed newly ignored/excluded/symlinked, or
  shrunk/emptied files are removed for the target wing. Editing `.gitignore`
  alone does not scan unlisted files — run plain `mempalace sync` for a
  full-tree prune. Closets are purged only when no non-bookkeeping drawers
  remain for that source in the target wing.
- **Preserved and non-project safety:** Manual, conversation, diary, and
  registry drawers (`mempalace.retention.is_preserved`) and drawers in other
  wings are kept intact. Files skipped for non-ignore reasons (`extension`,
  `skip_filename`, `stat_error`, `too_large`, `not_regular`) are not purged, so
  force-included or format-mined drawers are preserved unless explicitly
  deleted.
- **Error propagation:** Per-file purge or read failures finish the rest of the
  batch and then raise `MineFileErrors` (non-zero CLI exit / failed daemon job)
  so producers never advance past failed updates.
- **Execution boundaries:** Manifest sync runs directly under the palace lock
  (or via `--daemon`). It is not forwarded to a live HTTP hub and does not
  recompute hallways or tunnels.
