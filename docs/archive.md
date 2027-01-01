# Earlier drawer text

Use `mempalace archive` to look in the selected Palace’s **local** revision
journal. Ordinary search and recall do not read it.

```console
mempalace archive "dragon"
mempalace archive --source /path/to/book.docx
mempalace archive --drawer book --limit 10
mempalace archive --drawer book --limit 10 --offset 10
mempalace --palace /path/to/palace archive --revision REVISION_ID --json
```

This is a literal, case-insensitive search of the saved text. Results are newest
first, 20 by default. The timestamp is when the backup was made, not the
original creation time. Use JSON to retrieve exact text, including line endings.
Only run it where it is appropriate to display the old contents.

* **SUPERSEDED** means the writer recorded a successful replacement or removal during a re-mine after saving
  the old text. The ID identifies that saved revision, not a current search hit.
* **ARCHIVED** is a saved snapshot without a confirmed replacement. It may be
  older than this feature, from a metadata-only rewrite, or from an interrupted edit. It may still match the current text.

The archive reads existing drawer revisions, not whole original files. A miner
can store several separate passages from one document. It cannot recover
versions never journaled, edits made directly in SQLite, or deleted history.
The existing drawer/source deletion rules still apply. No duplicate search
index or background job is required.

Re-mining projects, extracted documents, conversations and diaries now keeps
displaced drawer text by default. Old words can remain on disk after they
disappear from a working file, including secrets. Protect the Palace and its
backups accordingly. History grows with edits and has no automatic expiry.
Deleting the current drawer does not erase a re-mine's history for that source;
use explicit source deletion if you intend to remove that history. This is
not a backup of media, PDFs, or other original file bytes. Separate sync
and deletion operations are not edits and keep their existing semantics.
