# CLI count-drop warnings

With the Chroma backend, `mempalace status` and `mempalace repair-status` share a baseline of the last successful count observations. The first observation is quiet. A subsequent observation prints a warning to stderr if a collection drops from a positive count to zero, or drops by **more than 1,000 records and more than 1% of its previous count**. Small decreases, growth and unchanged counts are quiet. A successful observation updates the baseline, so the same change does not trigger repeated warnings. Existing stdout and exit behavior are unchanged.

The observer counts physical records in the METADATA segments of the configured `collection_name` (default `mempalace_drawers`) and the fixed `mempalace_closets` collection separately. These counts may differ from logical counts displayed by other commands that exclude bookkeeping records or combine chunks. The original status output continues to use its existing counting behavior; each warning names its collection explicitly. Internal Python and MCP status and repair return values are unchanged and do not include this metadata.

Each palace stores its baseline at `<palace>/.mempalace/status_counts.json`:

```json
{
  "version": 1,
  "collections": {
    "mempalace_drawers": 1202,
    "mempalace_closets": 1
  }
}
```

The metadata contains only the schema version, collection names and counts, not drawer contents, drawer IDs, queries or credentials. Newly created directories and files use POSIX modes `0700` and `0600` respectively; on Windows, actual access is governed by filesystem ACLs. The snapshot is published using a temporary file in the same directory, fsync and atomic replacement, without falling back to in-place truncation.

The adjacent `status_counts.lock` is an independent nonblocking observation lock. It covers reading the baseline, observing database counts, comparing and publishing the snapshot. A contender skips the observation instead of overwriting a newer baseline with counts read outside the lock. The lock file is retained to preserve a stable lock inode. This lock does not acquire the palace writer lease or prevent normal writes. Collection identity, recovery readiness and counts are read in one SQLite transaction, reusing the existing SQLite reader without loading an embedding model or HNSW. No SQL data writes are performed; ordinary SQLite read initialization can still create WAL/shared-memory bookkeeping files when needed.

A missing database, failed read, missing or ambiguous collection identity, ambiguous METADATA segment, or pending recovery is unknown, not zero. Unknown observations do not overwrite a known count. Malformed or oversized state, inaccessible files, symbolic links, insufficient permissions or an unavailable lock cause the observer to skip quietly while the original command proceeds normally; warnings are not guaranteed in those cases. Observation can resume when the state is restored. When no observer is running, removing both sidecar files allows the next successful observation to establish a new quiet baseline. The observer does not automatically repair or reset malformed metadata.

This is a count-change warning between two CLI observations, not proof of corruption or a record of who deleted what, when, or why. Legitimate deletions or collection replacements may trigger warnings. A drop followed by recovery between observations, successive small drops, or a change before the first observation might go undetected. A normal writer may commit between the status display and the observation, so the displayed counts and warning need not describe the exact same instant. This feature does not audit deletions, change database contents, automatically repair anything, or change search or deletion algorithms.
