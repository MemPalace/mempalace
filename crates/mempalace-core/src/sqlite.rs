use crate::filter::{FilterColumn, TombstoneBits};
use crate::math::{decode_vector_le_into, l2_norm};
use crate::storage::{reserve_snapshot, BaseSegment, DeltaSegment, VectorStorage};
use crate::{MemPalaceError, VectorIndex};
use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use std::fmt::Write as _;
use std::path::Path;
use std::sync::Arc;

/// Exact set of 8 SQLite triggers required for incremental changelog sync.
pub const CHANGELOG_TRIGGER_NAMES: [&str; 8] = [
    "trg_documents_clog_ai",
    "trg_documents_clog_ad",
    "trg_documents_clog_au_vec",
    "trg_documents_clog_au_meta",
    "trg_documents_clog_bi",
    "trg_documents_clog_bu_pk",
    "trg_documents_clog_bu_rowid",
    "trg_documents_clog_au_rowid",
];

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChangelogWatermark {
    pub epoch: String,
    pub seq: i64,
    pub min_rowid: i64,
    pub max_rowid: i64,
}

fn percent_encode_uri_path(out: &mut String, bytes: &[u8], allow_drive_colon: bool) {
    for (idx, &b) in bytes.iter().enumerate() {
        let keep = b.is_ascii_alphanumeric()
            || matches!(b, b'-' | b'_' | b'.' | b'~' | b'/')
            || (allow_drive_colon && idx == 1 && b == b':' && bytes[0].is_ascii_alphabetic());
        if keep {
            out.push(b as char);
        } else {
            let _ = write!(out, "%{b:02X}");
        }
    }
}

/// Encode a filesystem path (or existing `file:` URI) as an immutable read-only SQLite URI.
pub(crate) fn sqlite_immutable_uri(path: &Path) -> Result<String, MemPalaceError> {
    if let Some(raw) = path.to_str() {
        if raw.starts_with("file:") {
            if raw.contains("immutable=") {
                return Ok(raw.to_owned());
            }
            let sep = if raw.contains('?') { '&' } else { '?' };
            let mut uri = String::with_capacity(raw.len() + 24);
            uri.push_str(raw);
            if !raw.contains("mode=") {
                uri.push(sep);
                uri.push_str("mode=ro&immutable=1");
            } else {
                uri.push(sep);
                uri.push_str("immutable=1");
            }
            return Ok(uri);
        }
    }

    let abs = std::path::absolute(path)?;
    let mut uri = String::from("file://");

    #[cfg(windows)]
    {
        let raw = abs.to_str().ok_or_else(|| {
            MemPalaceError::InvalidArgument("non-UTF-8 Windows database path".into())
        })?;
        if let Some(rest) = raw.strip_prefix(r"\\?\UNC\") {
            let normalized = rest.replace('\\', "/");
            percent_encode_uri_path(&mut uri, normalized.as_bytes(), false);
        } else if let Some(rest) = raw.strip_prefix(r"\\?\") {
            uri.push('/');
            let normalized = rest.replace('\\', "/");
            percent_encode_uri_path(&mut uri, normalized.as_bytes(), true);
        } else if let Some(rest) = raw.strip_prefix(r"\\") {
            let normalized = rest.replace('\\', "/");
            percent_encode_uri_path(&mut uri, normalized.as_bytes(), false);
        } else {
            let normalized = raw.replace('\\', "/");
            if !normalized.starts_with('/') {
                uri.push('/');
            }
            percent_encode_uri_path(&mut uri, normalized.as_bytes(), true);
        }
    }

    #[cfg(not(windows))]
    {
        let bytes = abs.as_os_str().as_encoded_bytes();
        if !bytes.starts_with(b"/") {
            uri.push('/');
        }
        percent_encode_uri_path(&mut uri, bytes, false);
    }

    uri.push_str("?mode=ro&immutable=1");
    Ok(uri)
}

/// Atomically probe changelog schema, triggers, meta keys, and head sequence
/// inside the caller's already-open `BEGIN` read transaction.
pub(crate) fn probe_watermark(
    conn: &Connection,
    rowids: &[i64],
) -> Result<Option<ChangelogWatermark>, MemPalaceError> {
    let table_count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master \
         WHERE type = 'table' AND name IN ('meta', 'vector_changelog')",
        [],
        |r| r.get(0),
    )?;
    if table_count != 2 {
        return Ok(None);
    }

    let trigger_count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master \
         WHERE type = 'trigger' AND name IN (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
        rusqlite::params![
            CHANGELOG_TRIGGER_NAMES[0],
            CHANGELOG_TRIGGER_NAMES[1],
            CHANGELOG_TRIGGER_NAMES[2],
            CHANGELOG_TRIGGER_NAMES[3],
            CHANGELOG_TRIGGER_NAMES[4],
            CHANGELOG_TRIGGER_NAMES[5],
            CHANGELOG_TRIGGER_NAMES[6],
            CHANGELOG_TRIGGER_NAMES[7],
        ],
        |r| r.get(0),
    )?;
    if trigger_count != CHANGELOG_TRIGGER_NAMES.len() as i64 {
        return Ok(None);
    }

    let mut epoch: Option<String> = None;
    let mut floor_seq: Option<i64> = None;
    {
        let mut stmt = conn.prepare(
            "SELECT key, value FROM meta \
             WHERE key IN ('vector_changelog_epoch', 'vector_changelog_floor_seq')",
        )?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let key: String = row.get(0)?;
            let value: String = row.get(1)?;
            match key.as_str() {
                "vector_changelog_epoch" => {
                    if !value.is_empty() {
                        epoch = Some(value);
                    }
                }
                "vector_changelog_floor_seq" => {
                    floor_seq = value.parse::<i64>().ok();
                }
                _ => {}
            }
        }
    }

    let (Some(epoch), Some(floor_seq)) = (epoch, floor_seq) else {
        return Ok(None);
    };

    let max_seq: i64 = conn.query_row(
        "SELECT COALESCE(MAX(seq), 0) FROM vector_changelog",
        [],
        |r| r.get(0),
    )?;
    let seq = max_seq.max(floor_seq);

    let (min_rowid, max_rowid) = match (rowids.first(), rowids.last()) {
        (Some(&first), Some(&last)) => (first, last),
        _ => (0, 0),
    };

    Ok(Some(ChangelogWatermark {
        epoch,
        seq,
        min_rowid,
        max_rowid,
    }))
}

pub(crate) fn load_from_sqlite_with_options<P: AsRef<Path>>(
    db_path: P,
    collection_name: Option<&str>,
    immutable: bool,
) -> Result<VectorIndex, MemPalaceError> {
    let conn = if immutable {
        let uri = sqlite_immutable_uri(db_path.as_ref())?;
        Connection::open_with_flags(
            uri,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?
    } else {
        Connection::open_with_flags(
            db_path.as_ref(),
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?
    };

    conn.execute_batch(
        "PRAGMA busy_timeout=5000;
         PRAGMA mmap_size=0;
         PRAGMA cache_size=-8192;
         BEGIN;",
    )?;

    // The public default is the verbatim drawer collection, never an
    // unscoped scan that mixes drawers, closets, and embedding dimensions.
    let col_name = collection_name.unwrap_or("mempalace_drawers");
    let collection_columns = conn
        .prepare("PRAGMA table_info(collections)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .collect::<Result<Vec<_>, _>>()?;
    let document_columns = conn
        .prepare("PRAGMA table_xinfo(documents)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .collect::<Result<Vec<_>, _>>()?;
    let dimension_expr = if collection_columns.iter().any(|c| c == "dimension") {
        "dimension"
    } else {
        "NULL"
    };
    let row: Result<(i64, Option<i64>), rusqlite::Error> = conn.query_row(
        // Older migrations add a nullable dimension column. Infer from
        // the first encoded vector; every blob is validated below, so
        // mixed dimensions and truncated floats still fail explicitly.
        &format!(
            "SELECT id, COALESCE({dimension_expr}, (
            SELECT length(embedding) / 4 FROM documents
            WHERE collection_id = collections.id ORDER BY rowid LIMIT 1
        )) FROM collections WHERE name = ?1"
        ),
        [col_name],
        |r| Ok((r.get(0)?, r.get(1)?)),
    );
    let (collection_id, dim) = match row {
        Ok(row) => row,
        Err(rusqlite::Error::QueryReturnedNoRows) => {
            return Err(MemPalaceError::CollectionNotFound(col_name.to_string()));
        }
        Err(err) => return Err(err.into()),
    };
    let dim = usize::try_from(dim.unwrap_or(0))
        .map_err(|_| MemPalaceError::InvalidArgument("negative dimension".into()))?;
    let expected_bytes = dim
        .checked_mul(std::mem::size_of::<f32>())
        .ok_or_else(|| MemPalaceError::InvalidArgument("dimension overflow".into()))?;

    let wing = if document_columns.iter().any(|c| c == "wing") {
        "wing"
    } else {
        "json_extract(metadata_json, '$.wing')"
    };
    let room = if document_columns.iter().any(|c| c == "room") {
        "room"
    } else {
        "json_extract(metadata_json, '$.room')"
    };
    let source = if document_columns.iter().any(|c| c == "metadata_json") {
        "json_extract(metadata_json, '$.source_file')"
    } else {
        "NULL"
    };
    let count: usize = conn.query_row(
        "SELECT COUNT(*) FROM documents WHERE collection_id = ?1",
        [collection_id],
        |row| row.get(0),
    )?;

    let mut base = BaseSegment::empty(dim);
    let mut wings = FilterColumn::default();
    let mut rooms = FilterColumn::default();
    let mut sources = FilterColumn::default();

    {
        let mut stmt = conn.prepare(&format!(
            "SELECT rowid, id, embedding, {wing}, {room}, {source} \
             FROM documents WHERE collection_id = ?1 ORDER BY rowid"
        ))?;
        let mut rows = stmt.query([collection_id])?;

        while let Some(row) = rows.next()? {
            let rowid: i64 = row.get(0)?;
            let id: String = row.get(1)?;
            let blob_ref = row.get_ref(2)?.as_blob()?;

            if dim == 0 || blob_ref.len() != expected_bytes {
                return Err(MemPalaceError::InvalidArgument(format!(
                    "invalid embedding length for document {id}"
                )));
            }

            if base.len() >= count {
                return Err(MemPalaceError::InvalidArgument(
                    "more embedding rows than expected".into(),
                ));
            }

            if let Some(&prev) = base.rowids.last() {
                if rowid <= prev {
                    return Err(MemPalaceError::InvalidArgument(
                        "document rowids are not strictly ascending".into(),
                    ));
                }
            }

            // Validate the first blob before reserving. Counting and scanning
            // in one read transaction avoids resize peaks on large collections.
            if base.is_empty() {
                let size = count.checked_mul(dim).ok_or_else(|| {
                    MemPalaceError::InvalidArgument("matrix size overflow".into())
                })?;
                base.vectors = VectorStorage::allocate(size)?;
                // Reserving the known row count also avoids leaving large
                // retired allocations behind on each cache invalidation.
                reserve_snapshot(&mut base.rowids, count)?;
                reserve_snapshot(&mut base.ids, count)?;
                reserve_snapshot(&mut base.norms, count)?;
                for column in [&mut wings, &mut rooms, &mut sources] {
                    column.reserve_codes(count)?;
                }
            }

            let vector =
                decode_vector_le_into(blob_ref, dim, &id, &mut base.vectors, base.ids.len() * dim)?;
            base.norms.push(l2_norm(vector));
            base.rowids.push(rowid);
            base.ids.push(id);

            wings.insert_sql(row.get_ref(3)?)?;
            rooms.insert_sql(row.get_ref(4)?)?;
            sources.insert_sql(row.get_ref(5)?)?;
        }
    }

    if base.len() != count {
        return Err(MemPalaceError::InvalidArgument(
            "fewer embedding rows than expected".into(),
        ));
    }

    let watermark = probe_watermark(&conn, &base.rowids)?;
    let _ = conn.execute_batch("COMMIT;");

    let live_count = base.len();
    Ok(VectorIndex {
        base: Arc::new(base),
        base_wings: Arc::new(wings),
        base_rooms: Arc::new(rooms),
        base_sources: Arc::new(sources),
        base_filter_gen: (0, 0, 0),
        base_tombstones: TombstoneBits::new(live_count),
        delta: Arc::new(DeltaSegment::empty(dim)),
        live_count,
        watermark,
    })
}
