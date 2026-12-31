use super::*;
use crate::math::{dot_product, l2_norm};
use rusqlite::{types::ValueRef, Connection};

fn blob_of(values: &[f32]) -> Vec<u8> {
    values.iter().flat_map(|v| v.to_le_bytes()).collect()
}

type TestRow<'a> = (
    i64,
    &'a str,
    &'a [f32],
    FilterValue<'a>,
    FilterValue<'a>,
    FilterValue<'a>,
);

fn build_index(dim: usize, rows: &[TestRow<'_>]) -> VectorIndex {
    let mut base = BaseSegment::empty(dim);
    let mut wings = FilterColumn::default();
    let mut rooms = FilterColumn::default();
    let mut sources = FilterColumn::default();
    if !rows.is_empty() {
        base.vectors = VectorStorage::allocate(rows.len() * dim).unwrap();
    }
    for (idx, &(rowid, id, vec, wing, room, source)) in rows.iter().enumerate() {
        assert_eq!(vec.len(), dim);
        base.vectors.write_row(idx * dim, vec.iter().copied());
        base.rowids.push(rowid);
        base.ids.push(id.to_owned());
        base.norms.push(l2_norm(vec));
        wings.push_value(wing).unwrap();
        rooms.push_value(room).unwrap();
        sources.push_value(source).unwrap();
    }
    let count = base.len();
    VectorIndex {
        base: Arc::new(base),
        base_wings: Arc::new(wings),
        base_rooms: Arc::new(rooms),
        base_sources: Arc::new(sources),
        base_filter_gen: (0, 0, 0),
        base_tombstones: TombstoneBits::new(count),
        delta: Arc::new(DeltaSegment::empty(dim)),
        live_count: count,
        watermark: None,
    }
}

fn install_full_changelog_schema(conn: &Connection) {
    conn.execute_batch(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
         CREATE TABLE collections (id INTEGER PRIMARY KEY, name TEXT UNIQUE, dimension INTEGER);
         CREATE TABLE documents (
             collection_id INTEGER NOT NULL,
             id TEXT NOT NULL,
             document TEXT NOT NULL DEFAULT '',
             metadata_json TEXT NOT NULL DEFAULT '{}',
             embedding BLOB NOT NULL,
             dim INTEGER NOT NULL,
             wing TEXT GENERATED ALWAYS AS (json_extract(metadata_json, '$.wing')) VIRTUAL,
             room TEXT GENERATED ALWAYS AS (json_extract(metadata_json, '$.room')) VIRTUAL,
             PRIMARY KEY (collection_id, id)
         );
         CREATE TABLE vector_changelog (
             seq INTEGER PRIMARY KEY AUTOINCREMENT,
             collection_id INTEGER NOT NULL,
             doc_rowid INTEGER NOT NULL,
             op INTEGER NOT NULL
         );
         CREATE INDEX idx_vector_changelog_coll_seq ON vector_changelog(collection_id, seq);
         INSERT INTO meta(key, value) VALUES ('vector_changelog_epoch', '1');
         INSERT INTO meta(key, value) VALUES ('vector_changelog_floor_seq', '0');

         CREATE TRIGGER trg_documents_clog_ai
         AFTER INSERT ON documents BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             VALUES (NEW.collection_id, NEW.rowid, 1);
         END;

         CREATE TRIGGER trg_documents_clog_ad
         AFTER DELETE ON documents BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             VALUES (OLD.collection_id, OLD.rowid, 2);
         END;

         CREATE TRIGGER trg_documents_clog_au_vec
         AFTER UPDATE OF collection_id, id, embedding, dim ON documents BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             SELECT OLD.collection_id, OLD.rowid, 2 WHERE OLD.collection_id != NEW.collection_id;
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             VALUES (NEW.collection_id, NEW.rowid, CASE WHEN OLD.collection_id != NEW.collection_id THEN 1 ELSE 3 END);
         END;

         CREATE TRIGGER trg_documents_clog_au_meta
         AFTER UPDATE OF metadata_json ON documents
         WHEN OLD.metadata_json IS NOT NEW.metadata_json BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             VALUES (NEW.collection_id, NEW.rowid, 4);
         END;

         CREATE TRIGGER trg_documents_clog_bi
         BEFORE INSERT ON documents BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             SELECT collection_id, rowid, 5 FROM documents
             WHERE collection_id = NEW.collection_id AND id = NEW.id;
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             SELECT collection_id, rowid, 5 FROM documents
             WHERE rowid = NEW.rowid
               AND NOT (collection_id = NEW.collection_id AND id = NEW.id);
         END;

         CREATE TRIGGER trg_documents_clog_bu_pk
         BEFORE UPDATE OF collection_id, id ON documents BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             SELECT collection_id, rowid, 5 FROM documents
             WHERE collection_id = NEW.collection_id AND id = NEW.id AND rowid != OLD.rowid;
         END;

         CREATE TRIGGER trg_documents_clog_bu_rowid
         BEFORE UPDATE ON documents WHEN OLD.rowid != NEW.rowid BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             SELECT collection_id, rowid, 5 FROM documents WHERE rowid = NEW.rowid;
         END;

         CREATE TRIGGER trg_documents_clog_au_rowid
         AFTER UPDATE ON documents WHEN OLD.rowid != NEW.rowid BEGIN
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             VALUES (OLD.collection_id, OLD.rowid, 2);
             INSERT INTO vector_changelog(collection_id, doc_rowid, op)
             VALUES (NEW.collection_id, NEW.rowid, 1);
         END;",
    )
    .unwrap();
}

// =========================================================================
// Existing unit tests (preserved)
// =========================================================================

#[cfg(target_os = "macos")]
#[test]
fn large_matrix_uses_anonymous_pages() {
    let len = 1024 * 1024 / size_of::<f32>();
    assert!(matches!(
        VectorStorage::allocate(len - 1).unwrap(),
        VectorStorage::Heap(_)
    ));
    assert!(VectorStorage::allocate(usize::MAX).is_err());
    let mut storage = VectorStorage::allocate(len).unwrap();
    assert!(matches!(storage, VectorStorage::Pages(_)));
    let first = [-0.0, f32::MIN_POSITIVE];
    let last = [f32::MAX, -1.5];
    storage.write_row(0, first.into_iter());
    storage.write_row(len - 2, last.into_iter());
    let values = storage.as_slice();
    assert_eq!(values.len(), len);
    assert_eq!(values[0].to_bits(), first[0].to_bits());
    assert_eq!(values[1], first[1]);
    assert_eq!(values[len - 2..], last);
}

#[test]
fn test_dot_and_norm() {
    let a = vec![1.0, 0.0, 0.0, 0.0];
    let b = vec![0.0, 1.0, 0.0, 0.0];
    assert_eq!(dot_product(&a, &b), 0.0);
    assert_eq!(l2_norm(&a), 1.0);
}

#[test]
fn test_in_memory_index() {
    let index = build_index(
        4,
        &[
            (
                1,
                "doc1",
                &[1.0, 0.0, 0.0, 0.0],
                FilterValue::Null,
                FilterValue::Null,
                FilterValue::Null,
            ),
            (
                2,
                "doc2",
                &[0.0, 1.0, 0.0, 0.0],
                FilterValue::Null,
                FilterValue::Null,
                FilterValue::Null,
            ),
        ],
    );

    let hits = index.query(&[1.0, 0.0, 0.0, 0.0], 1, None).unwrap();
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].id, "doc1");
    assert!(hits[0].distance.abs() < 1e-6);
}

fn filled(count: usize) -> VectorIndex {
    let mut base = BaseSegment::empty(2);
    let mut wings = FilterColumn::default();
    let mut rooms = FilterColumn::default();
    let mut sources = FilterColumn::default();
    if count > 0 {
        base.vectors = VectorStorage::allocate(count * 2).unwrap();
    }
    for i in 0..count {
        base.rowids.push((i + 1) as i64);
        base.ids.push(i.to_string());
        base.vectors.write_row(i * 2, [1.0, 0.0].into_iter());
        base.norms.push(1.0);
        wings.push_value(FilterValue::Null).unwrap();
        rooms.push_value(FilterValue::Null).unwrap();
        sources.push_value(FilterValue::Null).unwrap();
    }
    VectorIndex {
        base: Arc::new(base),
        base_wings: Arc::new(wings),
        base_rooms: Arc::new(rooms),
        base_sources: Arc::new(sources),
        base_filter_gen: (0, 0, 0),
        base_tombstones: TombstoneBits::new(count),
        delta: Arc::new(DeltaSegment::empty(2)),
        live_count: count,
        watermark: None,
    }
}

#[test]
fn parallel_boundaries_and_ties_match_serial() {
    for count in [0, 9999, 10000, 10001] {
        let index = filled(count);
        for k in [0, 1, 7, count + 1] {
            let serial = index.query(&[1.0, 0.0], k, None).unwrap();
            let parallel = index.query_parallel(&[1.0, 0.0], k, None).unwrap();
            assert_eq!(
                serial.iter().map(|h| &h.id).collect::<Vec<_>>(),
                parallel.iter().map(|h| &h.id).collect::<Vec<_>>()
            );
            assert_eq!(serial.len(), k.min(count));
            for (i, hit) in parallel.iter().enumerate() {
                assert_eq!(hit.id, i.to_string());
            }
        }
        assert!(index
            .query_parallel(&[1.0, 0.0], 5, Some("missing"))
            .unwrap()
            .is_empty());
    }
}

#[test]
fn validates_queries_and_wing_ids_do_not_wrap() {
    let index = filled(10000);
    assert!(index.query_parallel(&[1.0], 1, None).is_err());
    assert!(index.query_parallel(&[f32::NAN, 0.0], 1, None).is_err());
    let mut col = FilterColumn::default();
    for i in 0..65537u32 {
        col.insert_sql(ValueRef::Text(i.to_string().as_bytes()))
            .unwrap();
        assert_eq!(col.codes().last(), Some(&(i + 1)));
    }
}

#[test]
fn sqlite_load_is_scoped_and_validates_blobs() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("vectors.sqlite3");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(
        "CREATE TABLE collections(id INTEGER, name TEXT, dimension INTEGER);
         CREATE TABLE documents(id TEXT, embedding BLOB, wing TEXT, room TEXT, collection_id INTEGER);
         INSERT INTO collections VALUES(1, 'mempalace_drawers', 2), (2, 'mempalace_closets', 1);",
    )
    .unwrap();
    let blob = blob_of(&[1.0, 0.0]);
    conn.execute(
        "INSERT INTO documents VALUES('odd-length-id', ?1, 'wing', NULL, 1)",
        [&blob],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO documents VALUES('closet', ?1, NULL, NULL, 2)",
        [1.0f32.to_le_bytes().as_slice()],
    )
    .unwrap();
    let index = VectorIndex::load_from_sqlite(&path, None).unwrap();
    assert_eq!(index.len(), 1);
    assert_eq!(index.watermark(), None);
    assert_eq!(
        index.query(&[1.0, 0.0], 2, Some("wing")).unwrap()[0].id,
        "odd-length-id"
    );
    assert_eq!(
        VectorIndex::load_from_sqlite(&path, Some("mempalace_closets"))
            .unwrap()
            .dim(),
        1
    );
    assert!(matches!(
        VectorIndex::load_from_sqlite(&path, Some("missing")),
        Err(MemPalaceError::CollectionNotFound(_))
    ));
    conn.execute(
        "UPDATE documents SET embedding=x'0001' WHERE collection_id=1",
        [],
    )
    .unwrap();
    assert!(VectorIndex::load_from_sqlite(&path, None).is_err());
}

#[test]
fn migrated_null_dimension_is_inferred_and_validated() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("legacy.sqlite3");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(
        "CREATE TABLE collections(id INTEGER, name TEXT, dimension INTEGER);
         CREATE TABLE documents(id TEXT, embedding BLOB, wing TEXT, room TEXT, collection_id INTEGER);
         INSERT INTO collections VALUES(1, 'mempalace_drawers', NULL);
         INSERT INTO documents VALUES('a', x'0000803f00000000', NULL, NULL, 1);",
    )
    .unwrap();
    let index = VectorIndex::load_from_sqlite(&path, None).unwrap();
    assert_eq!(index.dim(), 2);
    assert_eq!(index.query(&[1.0, 0.0], 1, None).unwrap()[0].id, "a");
    let dimension: Option<i64> = conn
        .query_row("SELECT dimension FROM collections", [], |r| r.get(0))
        .unwrap();
    assert_eq!(dimension, None); // Inference must not migrate a read-only database.
    conn.execute(
        "INSERT INTO documents VALUES('b', x'0000803f', NULL, NULL, 1)",
        [],
    )
    .unwrap();
    assert!(VectorIndex::load_from_sqlite(&path, None).is_err());
    conn.execute("DELETE FROM documents", []).unwrap();
    assert!(VectorIndex::load_from_sqlite(&path, None)
        .unwrap()
        .is_empty());
    conn.execute(
        "INSERT INTO documents VALUES('bad', x'0000803f00', NULL, NULL, 1)",
        [],
    )
    .unwrap();
    assert!(VectorIndex::load_from_sqlite(&path, None).is_err());
}

#[test]
fn finite_extreme_magnitudes_keep_cosine_distances_finite() {
    for magnitude in [1e20f32, 1e-30, f32::from_bits(1)] {
        for count in [4, 10004] {
            let mut base = BaseSegment::empty(2);
            let mut wings = FilterColumn::default();
            let mut rooms = FilterColumn::default();
            let mut sources = FilterColumn::default();
            base.vectors = VectorStorage::allocate(count * 2).unwrap();
            for i in 0..count {
                let vector = match i {
                    0 => [magnitude, 0.0],
                    1 => [0.0, magnitude],
                    2 => [0.0, 0.0],
                    _ => [-magnitude, 0.0],
                };
                base.rowids.push((i + 1) as i64);
                base.ids.push(i.to_string());
                base.vectors.write_row(i * 2, vector.into_iter());
                base.norms.push(l2_norm(&vector));
                wings.push_value(FilterValue::Null).unwrap();
                rooms.push_value(FilterValue::Null).unwrap();
                sources.push_value(FilterValue::Null).unwrap();
            }
            let index = VectorIndex {
                base: Arc::new(base),
                base_wings: Arc::new(wings),
                base_rooms: Arc::new(rooms),
                base_sources: Arc::new(sources),
                base_filter_gen: (0, 0, 0),
                base_tombstones: TombstoneBits::new(count),
                delta: Arc::new(DeltaSegment::empty(2)),
                live_count: count,
                watermark: None,
            };
            for query in [[magnitude, 0.0], [0.0, 0.0]] {
                let expected = if query[0] == 0.0 {
                    [1.0, 1.0, 1.0, 1.0]
                } else {
                    [0.0, 1.0, 1.0, 2.0]
                };
                for hits in [
                    index.query(&query, 4, None).unwrap(),
                    index.query_parallel(&query, 4, None).unwrap(),
                ] {
                    for (i, hit) in hits.iter().enumerate() {
                        assert_eq!(hit.id, i.to_string());
                        assert_eq!(hit.distance, expected[i]);
                        assert!(hit.similarity.is_finite());
                    }
                }
            }
        }
    }
}

#[test]
fn pre_locus_schema_is_readable_without_migration() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("old.sqlite3");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(
        r#"CREATE TABLE collections(id INTEGER, name TEXT);
           CREATE TABLE documents(id TEXT, embedding BLOB, metadata_json TEXT, collection_id INTEGER);
           INSERT INTO collections VALUES(1, 'mempalace_drawers');
           INSERT INTO documents VALUES('a', x'0000803f00000000', '{"wing":"project","room":"notes"}', 1);"#,
    )
    .unwrap();
    let before = std::fs::read(&path).unwrap();
    let index = VectorIndex::load_from_sqlite(&path, None).unwrap();
    let hits = index.query(&[1.0, 0.0], 1, Some("project")).unwrap();
    assert_eq!(hits[0].id, "a");
    assert_eq!(hits[0].room.as_deref(), Some("notes"));
    assert_eq!(index.watermark(), None);
    assert_eq!(std::fs::read(&path).unwrap(), before);
}

// =========================================================================
// New incremental delta, tombstone, CoW, compaction, and SQLite tests
// =========================================================================

#[test]
fn delta_inserts_deletes_tombstones_and_wing_counts() {
    let base = build_index(
        2,
        &[
            (
                10,
                "a",
                &[1.0, 0.0],
                FilterValue::Text("w1"),
                FilterValue::Text("r1"),
                FilterValue::Text("f1"),
            ),
            (
                20,
                "b",
                &[0.0, 1.0],
                FilterValue::Text("w2"),
                FilterValue::Text("r2"),
                FilterValue::Text("f2"),
            ),
        ],
    );
    let base_ptr = base.base_ptr();
    assert!(!base.has_delta());
    assert!(base.base_tombstones_mask().is_none());

    // Insert a brand-new row in a brand-new wing "w3" and delete rowid 20 ("b").
    let c_blob = blob_of(&[1.0, 0.0]);
    let wm = ChangelogWatermark {
        epoch: "1".into(),
        seq: 5,
        min_rowid: 10,
        max_rowid: 30,
    };
    let next = base
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 30,
                id: "c",
                embedding_blob: &c_blob,
                wing: FilterValue::Text("w3"),
                room: FilterValue::Text("r3"),
                source_file: FilterValue::Text("f3"),
            }],
            meta_updates: &[],
            deletes: &[20],
            watermark: Some(wm.clone()),
        })
        .unwrap()
        .unwrap();

    // Base segment is shared without copying.
    assert_eq!(next.base_ptr(), base_ptr);
    assert!(next.has_delta());
    assert_eq!(next.len(), 2);
    assert_eq!(next.base_len(), 2);
    assert_eq!(next.delta_len(), 1);
    assert_eq!(next.tombstone_count(), 1);
    assert_eq!(next.base_tombstones_mask(), Some(vec![0, 1]));
    assert_eq!(next.watermark(), Some(&wm));

    // Clean-only accessors reject indexes with delta/tombstones.
    assert!(next.vectors().is_err());
    assert!(next.id_at(0).is_err());
    assert!(next.filter_columns().is_err());
    assert!(next.rank_distances([0.0, 1.0].into_iter(), 1).is_err());

    // Segment accessors remain valid.
    assert_eq!(next.base_id_at(0), Some("a"));
    assert_eq!(next.base_id_at(1), Some("b"));
    assert_eq!(next.delta_id_at(0), Some("c"));
    assert_eq!(next.base_rowids(), &[10, 20]);
    assert_eq!(next.delta_rowids(), &[30]);

    // Global query returns live rows in exact rowid tie order ("a" rowid 10 before "c" rowid 30).
    let hits = next.query(&[1.0, 0.0], 5, None).unwrap();
    assert_eq!(
        hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
        vec!["a", "c"]
    );

    // Wing filter finds delta-only wing "w3", excludes tombstoned wing "w2".
    assert_eq!(next.query(&[1.0, 0.0], 5, Some("w3")).unwrap()[0].id, "c");
    assert!(next.query(&[0.0, 1.0], 5, Some("w2")).unwrap().is_empty());

    // Union wing query spans base + delta with exact rowid tie order.
    let union = next
        .query_wings(&[1.0, 0.0], 5, &["w3", "w1"], true)
        .unwrap();
    assert_eq!(
        union.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
        vec!["a", "c"]
    );

    // wing_counts excludes tombstoned base row and includes delta row.
    let counts = next.wing_counts();
    assert_eq!(counts.get("w1"), Some(&1));
    assert_eq!(counts.get("w2"), None);
    assert_eq!(counts.get("w3"), Some(&1));

    // Delete-only from delta leaves tombstones-only -> still has_delta() == true!
    let tombstones_only = next
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[],
            deletes: &[30],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert_eq!(tombstones_only.base_ptr(), base_ptr);
    assert_eq!(tombstones_only.len(), 1);
    assert_eq!(tombstones_only.delta_len(), 0);
    assert_eq!(tombstones_only.tombstone_count(), 1);
    assert!(tombstones_only.has_delta());
    assert!(tombstones_only.vectors().is_err());
    assert_eq!(
        tombstones_only.query(&[1.0, 0.0], 5, None).unwrap()[0].id,
        "a"
    );
}

#[test]
fn in_place_update_preserves_lower_rowid_tie_break_and_rowid_reuse() {
    let base = build_index(
        2,
        &[
            (
                5,
                "first",
                &[0.0, 1.0],
                FilterValue::Text("w"),
                FilterValue::Null,
                FilterValue::Null,
            ),
            (
                10,
                "second",
                &[1.0, 0.0],
                FilterValue::Text("w"),
                FilterValue::Null,
                FilterValue::Null,
            ),
            (
                15,
                "third",
                &[1.0, 0.0],
                FilterValue::Text("w"),
                FilterValue::Null,
                FilterValue::Null,
            ),
        ],
    );

    // Update rowid 5 in-place so it ties with rowid 10 and 15 at distance 0.0.
    // Even though rowid 5 now lives in delta, it must beat base rowids 10 and 15.
    let v = blob_of(&[1.0, 0.0]);
    let updated = base
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 5,
                id: "first",
                embedding_blob: &v,
                wing: FilterValue::Text("w"),
                room: FilterValue::Text("updated"),
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();

    for hits in [
        updated.query(&[1.0, 0.0], 3, None).unwrap(),
        updated.query_parallel(&[1.0, 0.0], 3, None).unwrap(),
        updated.query_wings(&[1.0, 0.0], 3, &["w"], true).unwrap(),
    ] {
        assert_eq!(
            hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
            vec!["first", "second", "third"]
        );
        assert_eq!(hits[0].room.as_deref(), Some("updated"));
    }

    // Rowid reuse: delete rowid 10 ("second"), then reuse rowid 10 for a brand-new id "reused".
    let deleted = updated
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[],
            deletes: &[10],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert_eq!(deleted.len(), 2);

    let reused = deleted
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 10,
                id: "reused",
                embedding_blob: &v,
                wing: FilterValue::Text("w"),
                room: FilterValue::Null,
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert_eq!(reused.len(), 3);
    let hits = reused.query(&[1.0, 0.0], 3, None).unwrap();
    assert_eq!(
        hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
        vec!["first", "reused", "third"]
    );

    // Compacting preserves exact ordering and produces a clean base.
    let compacted = reused.compact().unwrap();
    assert!(!compacted.has_delta());
    assert_eq!(compacted.base_rowids(), &[5, 10, 15]);
    assert_eq!(compacted.id_at(0).unwrap(), Some("first"));
    assert_eq!(compacted.id_at(1).unwrap(), Some("reused"));
    assert_eq!(compacted.id_at(2).unwrap(), Some("third"));
    let c_hits = compacted.query(&[1.0, 0.0], 3, None).unwrap();
    assert_eq!(
        c_hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
        vec!["first", "reused", "third"]
    );
}

#[test]
fn metadata_only_cow_updates_share_unchanged_filter_columns() {
    let base = build_index(
        2,
        &[
            (
                1,
                "a",
                &[1.0, 0.0],
                FilterValue::Text("w1"),
                FilterValue::Text("r1"),
                FilterValue::Text("s1"),
            ),
            (
                2,
                "b",
                &[0.0, 1.0],
                FilterValue::Text("w2"),
                FilterValue::Text("r2"),
                FilterValue::Text("s2"),
            ),
        ],
    );

    // 1. Non-facet metadata update (e.g. filed_at changed, facets identical) -> 0 clones!
    let noop_meta = base
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 1,
                wing: FilterValue::Text("w1"),
                room: FilterValue::Text("r1"),
                source_file: FilterValue::Text("s1"),
            }],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();

    assert_eq!(noop_meta.base_ptr(), base.base_ptr());
    assert!(!noop_meta.has_delta());
    assert_eq!(noop_meta.base_filter_gen(), (0, 0, 0));
    assert!(Arc::ptr_eq(&base.base_wings, &noop_meta.base_wings));
    assert!(Arc::ptr_eq(&base.base_rooms, &noop_meta.base_rooms));
    assert!(Arc::ptr_eq(&base.base_sources, &noop_meta.base_sources));

    // 2. Change ONLY room on rowid 1 -> ONLY base_rooms is CoW-cloned!
    let room_updated = noop_meta
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 1,
                wing: FilterValue::Text("w1"),
                room: FilterValue::Text("r1_new"),
                source_file: FilterValue::Text("s1"),
            }],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();

    assert_eq!(room_updated.base_ptr(), base.base_ptr());
    assert!(!room_updated.has_delta());
    assert_eq!(room_updated.base_filter_gen(), (0, 1, 0));
    assert!(Arc::ptr_eq(&base.base_wings, &room_updated.base_wings));
    assert!(!Arc::ptr_eq(&base.base_rooms, &room_updated.base_rooms));
    assert!(Arc::ptr_eq(&base.base_sources, &room_updated.base_sources));
    assert_eq!(
        room_updated.query(&[1.0, 0.0], 1, None).unwrap()[0]
            .room
            .as_deref(),
        Some("r1_new")
    );
    // Original snapshot remains immutable.
    assert_eq!(
        base.query(&[1.0, 0.0], 1, None).unwrap()[0].room.as_deref(),
        Some("r1")
    );

    // 3. Unknown or dead rowid in meta_updates returns Ok(None) to force safe reload.
    assert!(room_updated
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 999,
                wing: FilterValue::Null,
                room: FilterValue::Null,
                source_file: FilterValue::Null,
            }],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .is_none());

    let after_del = room_updated
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[],
            deletes: &[2],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert!(after_del
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 2,
                wing: FilterValue::Text("w2"),
                room: FilterValue::Text("r2"),
                source_file: FilterValue::Text("s2"),
            }],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .is_none());
}

#[test]
fn non_text_facet_preservation_across_cow_delta_and_compact() {
    let base = build_index(
        2,
        &[
            (
                1,
                "a",
                &[1.0, 0.0],
                FilterValue::Text("w"),
                FilterValue::Text("r"),
                FilterValue::Text("s"),
            ),
            (
                2,
                "b",
                &[0.0, 1.0],
                FilterValue::Text("w"),
                FilterValue::Text("r"),
                FilterValue::Text("s"),
            ),
        ],
    );
    assert!(base.base_filter_columns()[2].1.text_labels().is_some());

    // Update rowid 1 source_file to NonText -> must set has_non_text (text_labels == None).
    let with_non_text = base
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 1,
                wing: FilterValue::Text("w"),
                room: FilterValue::Text("r"),
                source_file: FilterValue::NonText,
            }],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert_eq!(with_non_text.base_filter_gen(), (0, 0, 1));
    assert!(with_non_text.base_filter_columns()[2]
        .1
        .text_labels()
        .is_none());

    // Insert a delta row with NonText room.
    let v = blob_of(&[1.0, 1.0]);
    let with_delta = with_non_text
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 3,
                id: "c",
                embedding_blob: &v,
                wing: FilterValue::Text("w"),
                room: FilterValue::NonText,
                source_file: FilterValue::Text("s3"),
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert!(with_delta.delta_filter_columns()[1]
        .1
        .text_labels()
        .is_none());
    assert!(with_delta.delta_filter_columns()[2]
        .1
        .text_labels()
        .is_some());

    // Compacting preserves NonText on live rows (both room from delta and source_file from base).
    let compacted = with_delta.compact().unwrap();
    assert!(compacted.filter_columns().unwrap()[0]
        .1
        .text_labels()
        .is_some());
    assert!(compacted.filter_columns().unwrap()[1]
        .1
        .text_labels()
        .is_none());
    assert!(compacted.filter_columns().unwrap()[2]
        .1
        .text_labels()
        .is_none());

    // Deleting the NonText rows and compacting restores pure-text labels!
    let cleaned = compacted
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[],
            deletes: &[1, 3],
            watermark: None,
        })
        .unwrap()
        .unwrap()
        .compact()
        .unwrap();
    for (_, col) in cleaned.filter_columns().unwrap() {
        assert!(col.text_labels().is_some());
    }
}

#[test]
fn dead_base_auto_promotion_and_empty_collection_bootstrap() {
    // 1. Empty untyped collection (dim == 0) bootstraps into clean BaseSegment on first insert.
    let empty = VectorIndex::new(0);
    let v1 = blob_of(&[1.0, 0.0]);
    let boot = empty
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 7,
                id: "only",
                embedding_blob: &v1,
                wing: FilterValue::Text("w"),
                room: FilterValue::Text("r"),
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: Some(ChangelogWatermark {
                epoch: "1".into(),
                seq: 1,
                min_rowid: 7,
                max_rowid: 7,
            }),
        })
        .unwrap()
        .unwrap();
    assert!(!boot.has_delta());
    assert_eq!(boot.dim(), 2);
    assert_eq!(boot.len(), 1);
    assert_eq!(boot.base_len(), 1);
    assert_eq!(boot.delta_len(), 0);
    assert_eq!(boot.base_rowids(), &[7]);

    // 2. Updating the sole 1/1 row kills 100% of base -> auto-promotes delta to new clean BaseSegment!
    let v2 = blob_of(&[0.0, 1.0]);
    let replaced = boot
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 7,
                id: "only",
                embedding_blob: &v2,
                wing: FilterValue::Text("w"),
                room: FilterValue::Text("r2"),
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: Some(ChangelogWatermark {
                epoch: "1".into(),
                seq: 2,
                min_rowid: 7,
                max_rowid: 7,
            }),
        })
        .unwrap()
        .unwrap();
    assert!(!replaced.has_delta());
    assert_ne!(replaced.base_ptr(), boot.base_ptr());
    assert_eq!(replaced.len(), 1);
    assert_eq!(replaced.base_len(), 1);
    assert_eq!(replaced.delta_len(), 0);
    assert_eq!(replaced.vectors().unwrap(), &[0.0, 1.0]);

    // 3. Deleting the sole 1/1 row -> auto-promotes to clean empty BaseSegment preserving dim.
    let emptied = replaced
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[],
            deletes: &[7],
            watermark: Some(ChangelogWatermark {
                epoch: "1".into(),
                seq: 3,
                min_rowid: 0,
                max_rowid: 0,
            }),
        })
        .unwrap()
        .unwrap();
    assert!(!emptied.has_delta());
    assert!(emptied.is_empty());
    assert_eq!(emptied.base_len(), 0);
    assert_eq!(emptied.delta_len(), 0);
    assert_eq!(emptied.tombstone_count(), 0);
    assert_eq!(emptied.dim(), 2);
    assert!(emptied.vectors().unwrap().is_empty());
}

#[test]
fn apply_delta_validates_blobs_and_dimension_mismatch() {
    let base = build_index(
        2,
        &[(
            1,
            "a",
            &[1.0, 0.0],
            FilterValue::Null,
            FilterValue::Null,
            FilterValue::Null,
        )],
    );

    // Truncated blob -> Err
    assert!(base
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 2,
                id: "bad_len",
                embedding_blob: &[0, 1, 2],
                wing: FilterValue::Null,
                room: FilterValue::Null,
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .is_err());

    // Non-finite float -> Err
    let nan_blob = blob_of(&[f32::NAN, 0.0]);
    assert!(base
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 2,
                id: "bad_nan",
                embedding_blob: &nan_blob,
                wing: FilterValue::Null,
                room: FilterValue::Null,
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .is_err());

    // Valid finite blob with different dimension against non-empty base -> Ok(None) (safe reload)
    let dim3 = blob_of(&[1.0, 0.0, 0.0]);
    assert!(base
        .apply_delta(&VectorDelta {
            upserts: &[UpsertRow {
                rowid: 2,
                id: "wrong_dim",
                embedding_blob: &dim3,
                wing: FilterValue::Null,
                room: FilterValue::Null,
                source_file: FilterValue::Null,
            }],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .is_none());
}

#[test]
fn rank_segment_distances_skips_tombstones_and_breaks_ties_by_rowid() {
    let base = build_index(
        2,
        &[
            (
                10,
                "b10",
                &[1.0, 0.0],
                FilterValue::Null,
                FilterValue::Null,
                FilterValue::Null,
            ),
            (
                20,
                "b20",
                &[1.0, 0.0],
                FilterValue::Null,
                FilterValue::Null,
                FilterValue::Null,
            ),
            (
                30,
                "b30",
                &[1.0, 0.0],
                FilterValue::Null,
                FilterValue::Null,
                FilterValue::Null,
            ),
        ],
    );
    let v = blob_of(&[1.0, 0.0]);
    let idx = base
        .apply_delta(&VectorDelta {
            upserts: &[
                UpsertRow {
                    rowid: 10,
                    id: "d10",
                    embedding_blob: &v,
                    wing: FilterValue::Null,
                    room: FilterValue::Null,
                    source_file: FilterValue::Null,
                },
                UpsertRow {
                    rowid: 25,
                    id: "d25",
                    embedding_blob: &v,
                    wing: FilterValue::Null,
                    room: FilterValue::Null,
                    source_file: FilterValue::Null,
                },
            ],
            meta_updates: &[],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();

    // Base slot 0 (rowid 10) is tombstoned; even with NaN/0.0 in tombstoned slot it is ignored.
    let hits = idx
        .rank_segment_distances([f32::NAN, 0.5, 0.5].into_iter(), [0.5, 0.5].into_iter(), 4)
        .unwrap();
    assert_eq!(
        hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
        vec!["d10", "b20", "d25", "b30"]
    );

    // Length and finiteness validation on live slots.
    assert!(idx
        .rank_segment_distances([0.5, 0.5].into_iter(), [0.5, 0.5].into_iter(), 2)
        .is_err());
    assert!(idx
        .rank_segment_distances([0.5, 0.5, 0.5].into_iter(), [0.5].into_iter(), 2)
        .is_err());
    assert!(idx
        .rank_segment_distances([0.5, f32::NAN, 0.5].into_iter(), [0.5, 0.5].into_iter(), 2)
        .is_err());
    assert!(idx
        .rank_segment_distances(
            [0.5, 0.5, 0.5].into_iter(),
            [0.5, f32::INFINITY].into_iter(),
            2
        )
        .is_err());
}

#[test]
fn float32_extremes_match_identically_across_base_delta_and_compacted() {
    for magnitude in [1e20f32, 1e-30, f32::from_bits(1)] {
        let base = build_index(
            2,
            &[
                (
                    1,
                    "r1",
                    &[magnitude, 0.0],
                    FilterValue::Null,
                    FilterValue::Null,
                    FilterValue::Null,
                ),
                (
                    2,
                    "r2",
                    &[0.0, magnitude],
                    FilterValue::Null,
                    FilterValue::Null,
                    FilterValue::Null,
                ),
            ],
        );
        let zero_blob = blob_of(&[0.0, 0.0]);
        let neg_blob = blob_of(&[-magnitude, 0.0]);
        let with_delta = base
            .apply_delta(&VectorDelta {
                upserts: &[
                    UpsertRow {
                        rowid: 3,
                        id: "r3",
                        embedding_blob: &zero_blob,
                        wing: FilterValue::Null,
                        room: FilterValue::Null,
                        source_file: FilterValue::Null,
                    },
                    UpsertRow {
                        rowid: 4,
                        id: "r4",
                        embedding_blob: &neg_blob,
                        wing: FilterValue::Null,
                        room: FilterValue::Null,
                        source_file: FilterValue::Null,
                    },
                ],
                meta_updates: &[],
                deletes: &[],
                watermark: None,
            })
            .unwrap()
            .unwrap();
        let compacted = with_delta.compact().unwrap();

        for query in [[magnitude, 0.0], [0.0, 0.0]] {
            let delta_hits = with_delta.query(&query, 4, None).unwrap();
            let comp_hits = compacted.query(&query, 4, None).unwrap();
            assert_eq!(delta_hits.len(), 4);
            for (dh, ch) in delta_hits.iter().zip(comp_hits.iter()) {
                assert_eq!(dh.id, ch.id);
                assert_eq!(dh.distance.to_bits(), ch.distance.to_bits());
                assert_eq!(dh.similarity.to_bits(), ch.similarity.to_bits());
                assert!(dh.distance.is_finite());
            }
        }
    }
}

#[test]
fn sqlite_watermark_probe_and_immutable_uri_loading() {
    let dir = tempfile::tempdir().unwrap();
    // Include spaces, #, %, and Unicode in path to verify URI percent-encoding.
    let nested = dir.path().join("my #palace %20 日本語");
    std::fs::create_dir_all(&nested).unwrap();
    let path = nested.join("sqlite_exact.sqlite3");

    {
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch("PRAGMA journal_mode=WAL;").unwrap();
        install_full_changelog_schema(&conn);
        conn.execute(
            "INSERT INTO collections(id, name, dimension) VALUES (1, 'mempalace_drawers', 2)",
            [],
        )
        .unwrap();
        let b1 = blob_of(&[1.0, 0.0]);
        let b2 = blob_of(&[0.0, 1.0]);
        conn.execute(
            "INSERT INTO documents(rowid, collection_id, id, document, metadata_json, embedding, dim) \
             VALUES (10, 1, 'a', 'alpha', '{\"wing\":\"w1\",\"room\":\"r1\",\"source_file\":\"s1\"}', ?1, 2)",
            [&b1],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO documents(rowid, collection_id, id, document, metadata_json, embedding, dim) \
             VALUES (25, 1, 'b', 'beta', '{\"wing\":\"w2\",\"room\":\"r2\",\"source_file\":42}', ?1, 2)",
            [&b2],
        )
        .unwrap();
        // Checkpoint and close so no -wal / -shm sidecars remain on disk.
        conn.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")
            .unwrap();
    }

    let wal_path = format!("{}-wal", path.display());
    let shm_path = format!("{}-shm", path.display());
    assert!(!Path::new(&wal_path).exists());
    assert!(!Path::new(&shm_path).exists());

    // Immutable open must read rows + atomic watermark without creating -wal/-shm sidecars!
    let idx = VectorIndex::load_from_sqlite_with_options(&path, None, true).unwrap();
    assert!(!Path::new(&wal_path).exists());
    assert!(!Path::new(&shm_path).exists());
    assert_eq!(idx.len(), 2);
    assert_eq!(idx.base_rowids(), &[10, 25]);
    assert_eq!(
        idx.watermark(),
        Some(&ChangelogWatermark {
            epoch: "1".into(),
            seq: 2,
            min_rowid: 10,
            max_rowid: 25,
        })
    );
    // Non-text source_file (integer 42) detected properly.
    assert!(idx.filter_columns().unwrap()[2].1.text_labels().is_none());
    assert!(idx.filter_columns().unwrap()[0].1.text_labels().is_some());

    // Pruned changelog where floor_seq > MAX(seq): watermark.seq must be max(floor_seq, MAX(seq)).
    {
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(
            "DELETE FROM vector_changelog;
             UPDATE meta SET value = '500' WHERE key = 'vector_changelog_floor_seq';",
        )
        .unwrap();
    }
    let pruned = VectorIndex::load_from_sqlite_with_options(&path, None, false).unwrap();
    assert_eq!(pruned.watermark().unwrap().seq, 500);

    // Dropping even ONE of the 8 triggers causes watermark to be None (safe legacy fallback).
    {
        let conn = Connection::open(&path).unwrap();
        conn.execute("DROP TRIGGER trg_documents_clog_au_rowid", [])
            .unwrap();
    }
    let missing_trg = VectorIndex::load_from_sqlite_with_options(&path, None, false).unwrap();
    assert_eq!(missing_trg.watermark(), None);

    // with_watermark updates watermark in O(1) while preserving base_ptr.
    let updated_wm = ChangelogWatermark {
        epoch: "2".into(),
        seq: 777,
        min_rowid: 10,
        max_rowid: 25,
    };
    let bumped = pruned.with_watermark(updated_wm.clone());
    assert_eq!(bumped.base_ptr(), pruned.base_ptr());
    assert_eq!(bumped.watermark(), Some(&updated_wm));
}

#[test]
fn empty_collection_watermark_uses_zero_rowid_bounds() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("empty_clog.sqlite3");
    {
        let conn = Connection::open(&path).unwrap();
        install_full_changelog_schema(&conn);
        conn.execute(
            "INSERT INTO collections(id, name, dimension) VALUES (1, 'mempalace_drawers', NULL)",
            [],
        )
        .unwrap();
    }
    let idx = VectorIndex::load_from_sqlite_with_options(&path, None, false).unwrap();
    assert!(idx.is_empty());
    assert_eq!(idx.dim(), 0);
    assert_eq!(
        idx.watermark(),
        Some(&ChangelogWatermark {
            epoch: "1".into(),
            seq: 0,
            min_rowid: 0,
            max_rowid: 0,
        })
    );
}

#[test]
fn tombstone_bits_and_non_text_across_word_boundaries() {
    let mut bits = TombstoneBits::new(200);
    assert!(bits.is_empty());
    assert!(!bits.all_dead());
    for idx in [0, 63, 64, 65, 127, 128, 199] {
        assert!(!bits.is_dead(idx));
        assert!(bits.mark_dead(idx));
        assert!(!bits.mark_dead(idx)); // idempotent
        assert!(bits.is_dead(idx));
    }
    assert_eq!(bits.count(), 7);
    let mask = bits.to_byte_mask();
    assert_eq!(mask.len(), 200);
    assert_eq!(mask.iter().filter(|&&b| b == 1).count(), 7);
    for idx in [0, 63, 64, 65, 127, 128, 199] {
        assert_eq!(mask[idx], 1);
        assert!(bits.clear(idx));
        assert!(!bits.clear(idx));
        assert!(!bits.is_dead(idx));
    }
    assert!(bits.is_empty());

    // Push past 64-bit word boundary with NonText interleaved.
    let mut col = FilterColumn::default();
    for i in 0..135 {
        if i == 64 || i == 129 {
            col.push_value(FilterValue::NonText).unwrap();
        } else {
            col.push_value(FilterValue::Text("ok")).unwrap();
        }
    }
    assert!(col.text_labels().is_none());
    col.set_value(64, FilterValue::Null).unwrap();
    assert!(col.text_labels().is_none());
    col.set_value(129, FilterValue::Text("ok")).unwrap();
    assert!(col.text_labels().is_some());
}

#[test]
fn multi_step_dead_base_auto_promotion_with_surviving_delta() {
    let base = build_index(
        2,
        &[
            (
                1,
                "b1",
                &[1.0, 0.0],
                FilterValue::Text("w1"),
                FilterValue::Null,
                FilterValue::Null,
            ),
            (
                2,
                "b2",
                &[0.0, 1.0],
                FilterValue::Text("w2"),
                FilterValue::Null,
                FilterValue::Null,
            ),
        ],
    );
    let v3 = blob_of(&[1.0, 0.0]);
    let v4 = blob_of(&[0.0, 1.0]);

    // Step 1: delete b1, insert d3 & d4 (1 of 2 base dead -> keeps shared base).
    let step1 = base
        .apply_delta(&VectorDelta {
            upserts: &[
                UpsertRow {
                    rowid: 4,
                    id: "d4",
                    embedding_blob: &v4,
                    wing: FilterValue::Text("w4"),
                    room: FilterValue::Text("r4"),
                    source_file: FilterValue::Null,
                },
                UpsertRow {
                    rowid: 3,
                    id: "d3",
                    embedding_blob: &v3,
                    wing: FilterValue::Text("w3"),
                    room: FilterValue::Text("r3"),
                    source_file: FilterValue::Null,
                },
            ],
            meta_updates: &[],
            deletes: &[1],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert_eq!(step1.base_ptr(), base.base_ptr());
    assert!(step1.has_delta());
    assert_eq!(step1.delta_rowids(), &[3, 4]); // delta stays strictly rowid-sorted

    // Step 2: meta-update d3 inside delta, then delete b2 (2/2 base dead -> auto-promotes d3, d4!).
    let wm = ChangelogWatermark {
        epoch: "1".into(),
        seq: 10,
        min_rowid: 3,
        max_rowid: 4,
    };
    let step2 = step1
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 3,
                wing: FilterValue::Text("w3_new"),
                room: FilterValue::Text("r3_new"),
                source_file: FilterValue::Null,
            }],
            deletes: &[2],
            watermark: Some(wm.clone()),
        })
        .unwrap()
        .unwrap();
    assert!(!step2.has_delta());
    assert_ne!(step2.base_ptr(), base.base_ptr());
    assert_eq!(step2.len(), 2);
    assert_eq!(step2.base_len(), 2);
    assert_eq!(step2.delta_len(), 0);
    assert_eq!(step2.tombstone_count(), 0);
    assert_eq!(step2.base_rowids(), &[3, 4]);
    assert_eq!(step2.watermark(), Some(&wm));
    let hits = step2.query(&[1.0, 0.0], 2, Some("w3_new")).unwrap();
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].id, "d3");
    assert_eq!(hits[0].room.as_deref(), Some("r3_new"));
}

#[test]
fn non_text_to_null_and_text_meta_updates_clear_flag() {
    let base = build_index(
        2,
        &[
            (
                1,
                "a",
                &[1.0, 0.0],
                FilterValue::Text("w"),
                FilterValue::NonText,
                FilterValue::NonText,
            ),
            (
                2,
                "b",
                &[0.0, 1.0],
                FilterValue::Text("w"),
                FilterValue::Text("r"),
                FilterValue::Text("s"),
            ),
        ],
    );
    assert!(base.base_filter_columns()[1].1.text_labels().is_none());
    assert!(base.base_filter_columns()[2].1.text_labels().is_none());

    let updated = base
        .apply_delta(&VectorDelta {
            upserts: &[],
            meta_updates: &[MetaUpdateRow {
                rowid: 1,
                wing: FilterValue::Text("w"),
                room: FilterValue::Null,
                source_file: FilterValue::Text("s1"),
            }],
            deletes: &[],
            watermark: None,
        })
        .unwrap()
        .unwrap();
    assert_eq!(updated.base_filter_gen(), (0, 1, 1));
    assert!(Arc::ptr_eq(&base.base_wings, &updated.base_wings));
    assert!(updated.base_filter_columns()[1].1.text_labels().is_some());
    assert!(updated.base_filter_columns()[2].1.text_labels().is_some());
}

#[test]
fn parallel_query_with_delta_and_tombstones_matches_serial_and_compacted() {
    let base = filled(10005);
    let v = blob_of(&[1.0, 0.0]);
    // Tombstone rowid 1, replace rowid 3 in-place (keeps lower rowid tie-break!), insert rowid 20000.
    let with_delta = base
        .apply_delta(&VectorDelta {
            upserts: &[
                UpsertRow {
                    rowid: 3,
                    id: "updated_2",
                    embedding_blob: &v,
                    wing: FilterValue::Text("special"),
                    room: FilterValue::Null,
                    source_file: FilterValue::Null,
                },
                UpsertRow {
                    rowid: 20000,
                    id: "tail",
                    embedding_blob: &v,
                    wing: FilterValue::Text("special"),
                    room: FilterValue::Null,
                    source_file: FilterValue::Null,
                },
            ],
            meta_updates: &[],
            deletes: &[1],
            watermark: None,
        })
        .unwrap()
        .unwrap();

    let compacted = with_delta.compact().unwrap();
    assert_eq!(with_delta.len(), 10005);
    assert_eq!(compacted.len(), 10005);

    let serial = with_delta.query(&[1.0, 0.0], 5, None).unwrap();
    let parallel = with_delta.query_parallel(&[1.0, 0.0], 5, None).unwrap();
    let comp_par = compacted.query_parallel(&[1.0, 0.0], 5, None).unwrap();

    let expected = vec!["1", "updated_2", "3", "4", "5"];
    for hits in [&serial, &parallel, &comp_par] {
        assert_eq!(
            hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
            expected
        );
    }

    // Wing filter hitting only delta rows across a large base.
    let wing_hits = with_delta
        .query_parallel(&[1.0, 0.0], 5, Some("special"))
        .unwrap();
    assert_eq!(
        wing_hits.iter().map(|h| h.id.as_str()).collect::<Vec<_>>(),
        vec!["updated_2", "tail"]
    );
}

#[test]
fn sqlite_immutable_uri_encodes_special_chars_and_preserves_file_uris() {
    let encoded = sqlite::sqlite_immutable_uri(Path::new("dir #1/db?x=%20&y.sqlite3")).unwrap();
    assert!(encoded.starts_with("file:///"));
    assert!(encoded.ends_with("?mode=ro&immutable=1"));
    assert!(encoded.contains("%23"));
    assert!(encoded.contains("%3F"));
    assert!(encoded.contains("%2520"));
    assert!(encoded.contains("%26"));

    assert_eq!(
        sqlite::sqlite_immutable_uri(Path::new("file:///tmp/a.db")).unwrap(),
        "file:///tmp/a.db?mode=ro&immutable=1"
    );
    assert_eq!(
        sqlite::sqlite_immutable_uri(Path::new("file:///tmp/a.db?mode=ro")).unwrap(),
        "file:///tmp/a.db?mode=ro&immutable=1"
    );
    assert_eq!(
        sqlite::sqlite_immutable_uri(Path::new("file:///tmp/a.db?mode=ro&immutable=1")).unwrap(),
        "file:///tmp/a.db?mode=ro&immutable=1"
    );
}
