# Authored dates and search-result provenance

Conversation transcripts carry a per-line timestamp: ISO-8601 `timestamp` on Claude Code,
Codex, Gemini CLI, and Pi JSONL, and epoch-millis `time` on Kimi Code `wire.jsonl` after a
`metadata` header with `protocol_version`. The miner records the most recent one of each exchange (a user message and
everything up to the next one) as the **`authored_at`** of that exchange's drawers, so a
session that spans several days keeps the date of each part. Where transcript timestamps
are available, this records a source timestamp rather than the time the transcript was
imported.

- An exchange split over several drawers has one date for all of them. If it was first
  saved while the answer was still being written, the drawers filed then keep the date
  they had.
- A drawer that also holds a very short next exchange has the date of the first one.
- An exchange without a valid timestamp falls back to `filed_at`. If its drawers are already
  filed and nothing else about them changes, they keep the date they have.
- `--extract general` files memories, not exchanges, and gives them the most recent date
  in the file.

This is distinct from the ingest date:

| Field | Meaning |
|-------|---------|
| `filed_at` / result `created_at` | When the drawer was **mined** (written to the palace). If a drawer is re-imported, this reflects that import rather than its original authorship. |
| `authored_at` | The stored authorship timestamp, with the historical `filed_at` fallback when that metadata key is absent. Inspect `authored_at_source` before treating it as an authorship date. |
| `authored_at_source` | `authored_at` for a stored authorship timestamp; `filed_at` for the filing-time fallback; `unknown` for missing, empty, null, or unknown values. This labels the metadata field used, not independent verification of its accuracy. |
| `content_date` | A separate date inferred during file mining. It is not substituted for `authored_at` and is not necessarily the date the content was written. |
| `content_date_source` | `filename`, `frontmatter`, `body`, or `mtime` for newly recorded file-date provenance; `unknown` when no derivation was recorded. |

`authored_at` is surfaced in structured search results and is
used as a deterministic tie-break in hybrid ranking: candidates with identical scores
order by descending `authored_at` value, which may itself be a filing-time fallback.
Drawers without stored authorship metadata (e.g. project Markdown files) fall back
to `filed_at`.

The legacy `created_at` and `authored_at` result values are unchanged. Search now
also returns `filed_at` explicitly, equal to `created_at`. The additive provenance
fields are available on vector, union, and lexical-only search paths, including
results forwarded by the lightweight MCP server.

## Inferred content dates

File mining looks for a date in this order: filename, YAML frontmatter, content
body, then filesystem modification time. It records which source supplied the
date. A filename may name an event rather than an authoring date, and copying a
file may change its modification time; none of these heuristics proves authorship.

For example, a file without authorship metadata, imported on September 6 but
carrying an August 27 frontmatter date, can produce:

```json
{
  "created_at": "2026-09-06T12:00:00",
  "filed_at": "2026-09-06T12:00:00",
  "authored_at": "2026-09-06T12:00:00",
  "authored_at_source": "filed_at",
  "content_date": "2026-08-27",
  "content_date_source": "frontmatter"
}
```

The September date is visibly an ingestion fallback, not evidence that the note
was authored that day. The August date remains a separately labeled clue.

Existing stored `content_date` values are exposed without re-mining. Their
`content_date_source` remains `unknown` unless it was recorded at ingestion;
search never reconstructs historical provenance from today's file or timestamp.
An absent content date is returned as `null`. No migration or automatic re-mine
is required, and unchanged files skipped by incremental mining retain their
existing metadata.

**Filtering and ranking are unchanged:** `since` and `before` filter the filing
timestamp, not `authored_at` or `content_date`. Hybrid tie-breaking retains its
existing behavior. Content-date filtering would require a separate explicit API.

## Backfilling existing memory

New conversation mines populate `authored_at` automatically. Drawers mined before this
feature only have `filed_at`, and drawers mined by 3.12 and earlier have the most recent
date of the whole transcript. When a mine reads such a transcript again, it replaces a date
that is too late with the exchange's own; the text and its embedding are kept. A drawer that
needs only this correction also keeps its `filed_at`, so `since` and `before` find it as they
did. Drawers without a verified source fingerprint, such as those from 3.12.1, are refiled once
as described next, and that sets a new `filed_at`.

Normal mining reprocesses legacy transcripts without a
verified source fingerprint once; it skips unchanged, verified transcripts at the
current normalization and chunker versions. The same applies to verified drawers whose
timestamp was previously selected by text order across different UTC offsets or fractional
precision. For a metadata-only backfill or an explicit rebuild:

1. **In-place backfill for Chroma, for transcripts that have moved (no re-embedding).** `scripts/backfill_authored_at.py`
   reads each convos drawer's source transcript and updates only the `authored_at` metadata. It sets
   the most recent date of the file on drawers that have no date from it. A date that occurs in the
   transcript is kept, and so is every stored date when the transcript cannot be parsed. Only a
   transcript without dated exchanges has an earlier date from it replaced.
   Idempotent and safe to re-run; embeddings are untouched.

   ```bash
   python scripts/backfill_authored_at.py \
       --palace ~/.mempalace/palace \
       --sessions ~/.claude --sessions ~/.codex          # dry run
   python scripts/backfill_authored_at.py \
       --palace ~/.mempalace/palace \
       --sessions ~/.claude --sessions ~/.codex --apply  # write
   ```

   For the Docker MCP image, mount the volume and session dirs read-only — see the header of
   `scripts/backfill_authored_at.py` for the exact `docker run` invocation.

   > Back up first: `tar czf palace-backup.tgz -C <palace-dir> .` (or snapshot the
   > `mempalace-data` volume).

2. **Drop and recreate.** Delete the affected drawers and re-mine the transcripts; the fresh
   mine stamps `authored_at`. Simpler, but re-embeds everything.
