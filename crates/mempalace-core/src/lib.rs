mod filter;
mod math;
mod sqlite;
mod storage;

#[cfg(test)]
mod tests;

pub use filter::{FilterColumn, FilterValue, OwnedFilterValue};
pub use sqlite::{ChangelogWatermark, SnapshotBuilder, CHANGELOG_TRIGGER_NAMES};
pub use storage::{BaseSegment, DeltaSegment, StorageRef};

use filter::TombstoneBits;
use math::{cosine_distance, decode_vector_le, l2_norm};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::path::Path;
use std::sync::Arc;
use storage::{reserve_snapshot, VectorStorage};
use thiserror::Error;

#[derive(Error, Debug)]
pub enum MemPalaceError {
    #[error("Database error: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("SQL type conversion error: {0}")]
    FromSql(#[from] rusqlite::types::FromSqlError),
    #[error("Collection '{0}' not found in database")]
    CollectionNotFound(String),
    #[error("Dimension mismatch: expected {expected}, got {actual}")]
    DimensionMismatch { expected: usize, actual: usize },
    #[error("Invalid argument: {0}")]
    InvalidArgument(String),
    #[error("IO error: {0}")]
    Io(#[from] std::io::Error),
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Hit {
    pub id: String,
    pub distance: f32,
    pub similarity: f32,
    pub wing: Option<String>,
    pub room: Option<String>,
}

#[derive(Clone, Debug)]
pub struct UpsertRow<'a> {
    pub rowid: i64,
    pub id: &'a str,
    pub embedding_blob: &'a [u8],
    pub wing: FilterValue<'a>,
    pub room: FilterValue<'a>,
    pub source_file: FilterValue<'a>,
}

#[derive(Clone, Debug)]
pub struct MetaUpdateRow<'a> {
    pub rowid: i64,
    pub wing: FilterValue<'a>,
    pub room: FilterValue<'a>,
    pub source_file: FilterValue<'a>,
}

#[derive(Clone, Debug, Default)]
pub struct VectorDelta<'a> {
    pub upserts: &'a [UpsertRow<'a>],
    pub meta_updates: &'a [MetaUpdateRow<'a>],
    pub deletes: &'a [i64],
    pub watermark: Option<ChangelogWatermark>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RowRef {
    Base(usize),
    Delta(usize),
}

#[derive(Clone, Copy, Debug)]
struct Candidate {
    rowid: i64,
    slot: RowRef,
    distance: f32,
}

impl PartialEq for Candidate {
    fn eq(&self, other: &Self) -> bool {
        self.distance.total_cmp(&other.distance) == Ordering::Equal && self.rowid == other.rowid
    }
}

impl Eq for Candidate {}

impl PartialOrd for Candidate {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Candidate {
    fn cmp(&self, other: &Self) -> Ordering {
        self.distance
            .total_cmp(&other.distance)
            .then_with(|| self.rowid.cmp(&other.rowid))
    }
}

#[derive(Clone)]
pub struct VectorIndex {
    pub(crate) base: Arc<BaseSegment>,
    pub(crate) base_wings: Arc<FilterColumn>,
    pub(crate) base_rooms: Arc<FilterColumn>,
    pub(crate) base_sources: Arc<FilterColumn>,
    pub(crate) base_filter_gen: (usize, usize, usize),
    pub(crate) base_tombstones: TombstoneBits,
    pub(crate) delta: Arc<DeltaSegment>,
    pub(crate) live_count: usize,
    pub(crate) watermark: Option<ChangelogWatermark>,
}

impl VectorIndex {
    pub fn new(dim: usize) -> Self {
        Self {
            base: Arc::new(BaseSegment::empty(dim)),
            base_wings: Arc::new(FilterColumn::default()),
            base_rooms: Arc::new(FilterColumn::default()),
            base_sources: Arc::new(FilterColumn::default()),
            base_filter_gen: (0, 0, 0),
            base_tombstones: TombstoneBits::new(0),
            delta: Arc::new(DeltaSegment::empty(dim)),
            live_count: 0,
            watermark: None,
        }
    }

    pub fn load_from_sqlite<P: AsRef<Path>>(
        db_path: P,
        collection_name: Option<&str>,
    ) -> Result<Self, MemPalaceError> {
        Self::load_from_sqlite_with_options(db_path, collection_name, false)
    }

    pub fn load_from_sqlite_with_options<P: AsRef<Path>>(
        db_path: P,
        collection_name: Option<&str>,
        immutable: bool,
    ) -> Result<Self, MemPalaceError> {
        sqlite::load_from_sqlite_with_options(db_path, collection_name, immutable)
    }

    /// Number of live rows across base (excluding tombstones) and delta.
    pub fn len(&self) -> usize {
        self.live_count
    }

    pub fn is_empty(&self) -> bool {
        self.live_count == 0
    }

    pub fn dim(&self) -> usize {
        self.base.dim
    }

    pub fn base_len(&self) -> usize {
        self.base.len()
    }

    pub fn delta_len(&self) -> usize {
        self.delta.len()
    }

    pub fn tombstone_count(&self) -> usize {
        self.base_tombstones.count()
    }

    /// True whenever delta rows or base tombstones are present.
    pub fn has_delta(&self) -> bool {
        !self.delta.is_empty() || !self.base_tombstones.is_empty()
    }

    /// Identity token of the shared immutable base segment.
    pub fn base_ptr(&self) -> usize {
        Arc::as_ptr(&self.base) as usize
    }

    /// Monotonic per-column CoW generation for `(wing, room, source_file)` on base.
    pub fn base_filter_gen(&self) -> (usize, usize, usize) {
        self.base_filter_gen
    }

    pub fn base_storage(&self) -> StorageRef {
        StorageRef::Base(Arc::clone(&self.base))
    }

    pub fn delta_storage(&self) -> StorageRef {
        StorageRef::Delta(Arc::clone(&self.delta))
    }

    /// Immutable row-major storage for a clean index (no delta or tombstones).
    pub fn vectors(&self) -> Result<&[f32], MemPalaceError> {
        if self.has_delta() {
            return Err(MemPalaceError::InvalidArgument(
                "clean vector view unavailable when delta or tombstones exist".into(),
            ));
        }
        Ok(self.base.vectors())
    }

    pub fn base_vectors(&self) -> &[f32] {
        self.base.vectors()
    }

    pub fn delta_vectors(&self) -> &[f32] {
        self.delta.vectors()
    }

    pub fn base_rowids(&self) -> &[i64] {
        self.base.rowids()
    }

    pub fn delta_rowids(&self) -> &[i64] {
        self.delta.rowids()
    }

    /// 1 byte (`0` live / `1` dead) per base slot when tombstones exist, else `None`.
    pub fn base_tombstones_mask(&self) -> Option<Vec<u8>> {
        (!self.base_tombstones.is_empty()).then(|| self.base_tombstones.to_byte_mask())
    }

    pub fn watermark(&self) -> Option<&ChangelogWatermark> {
        self.watermark.as_ref()
    }

    /// O(1) snapshot clone advancing only the changelog watermark.
    pub fn with_watermark(&self, watermark: ChangelogWatermark) -> Self {
        let mut next = self.clone();
        next.watermark = Some(watermark);
        next
    }

    pub fn id_at(&self, row: usize) -> Result<Option<&str>, MemPalaceError> {
        if self.has_delta() {
            return Err(MemPalaceError::InvalidArgument(
                "id_at requires a clean index without delta or tombstones".into(),
            ));
        }
        Ok(self.base.id_at(row))
    }

    pub fn base_id_at(&self, row: usize) -> Option<&str> {
        self.base.id_at(row)
    }

    pub fn delta_id_at(&self, row: usize) -> Option<&str> {
        self.delta.id_at(row)
    }

    pub fn filter_columns(&self) -> Result<[(&'static str, &FilterColumn); 3], MemPalaceError> {
        if self.has_delta() {
            return Err(MemPalaceError::InvalidArgument(
                "filter_columns requires a clean index without delta or tombstones".into(),
            ));
        }
        Ok(self.base_filter_columns())
    }

    pub fn base_filter_columns(&self) -> [(&'static str, &FilterColumn); 3] {
        [
            ("wing", &self.base_wings),
            ("room", &self.base_rooms),
            ("source_file", &self.base_sources),
        ]
    }

    pub fn delta_filter_columns(&self) -> [(&'static str, &FilterColumn); 3] {
        [
            ("wing", &self.delta.wings),
            ("room", &self.delta.rooms),
            ("source_file", &self.delta.sources),
        ]
    }

    /// Apply an incremental batch of upserts, metadata-only updates, and deletes.
    ///
    /// Returns:
    /// - `Err(...)` if any embedding blob has invalid byte length or non-finite values.
    /// - `Ok(None)` if a metadata update targets an unknown/dead rowid or an upsert
    ///   dimension mismatches a non-zero index dimension (caller should full-reload).
    /// - `Ok(Some(next))` with shared `Arc<BaseSegment>` (or auto-promoted clean base
    ///   when the base becomes empty/100% dead) and CoW-cloned changed base filter columns.
    pub fn apply_delta(&self, delta_in: &VectorDelta<'_>) -> Result<Option<Self>, MemPalaceError> {
        struct DecodedUpsert<'a> {
            rowid: i64,
            id: &'a str,
            vector: Vec<f32>,
            norm: f32,
            wing: FilterValue<'a>,
            room: FilterValue<'a>,
            source_file: FilterValue<'a>,
        }

        // 1. Validate all upsert blobs up front before mutating/allocating snapshot state.
        let mut target_dim = self.base.dim;
        let mut decoded_upserts = Vec::with_capacity(delta_in.upserts.len());
        let mut upserts_by_rowid: HashMap<i64, usize> =
            HashMap::with_capacity(delta_in.upserts.len());

        for upsert in delta_in.upserts {
            let blob = upsert.embedding_blob;
            if blob.is_empty() || blob.len() % std::mem::size_of::<f32>() != 0 {
                return Err(MemPalaceError::InvalidArgument(format!(
                    "invalid embedding length for document {}",
                    upsert.id
                )));
            }
            let blob_dim = blob.len() / std::mem::size_of::<f32>();
            let vector = decode_vector_le(blob, blob_dim, upsert.id)?;
            if target_dim == 0 {
                target_dim = blob_dim;
            } else if blob_dim != target_dim {
                if self.base.dim > 0 {
                    return Ok(None);
                }
                return Err(MemPalaceError::InvalidArgument(format!(
                    "invalid embedding length for document {}",
                    upsert.id
                )));
            }
            let norm = l2_norm(&vector);
            let idx = decoded_upserts.len();
            decoded_upserts.push(DecodedUpsert {
                rowid: upsert.rowid,
                id: upsert.id,
                vector,
                norm,
                wing: upsert.wing,
                room: upsert.room,
                source_file: upsert.source_file,
            });
            upserts_by_rowid.insert(upsert.rowid, idx);
        }

        // 2. Compute updated tombstones and determine whether DeltaSegment needs rebuilding.
        let mut new_tombstones = self.base_tombstones.clone();
        let mut deleted_rowids: HashSet<i64> = HashSet::with_capacity(delta_in.deletes.len());
        let mut delta_dirty = !decoded_upserts.is_empty();

        for &rowid in delta_in.deletes {
            deleted_rowids.insert(rowid);
            if let Some(base_idx) = self.base.find_rowid(rowid) {
                new_tombstones.mark_dead(base_idx);
            }
            if !delta_dirty && self.delta.find_rowid(rowid).is_some() {
                delta_dirty = true;
            }
        }

        for &rowid in upserts_by_rowid.keys() {
            if let Some(base_idx) = self.base.find_rowid(rowid) {
                new_tombstones.mark_dead(base_idx);
            }
        }

        // 3. Classify metadata-only updates into delta overrides vs live base updates.
        // Coalesce repeated updates to the same rowid (last update wins).
        let mut delta_meta_overrides: HashMap<
            i64,
            (FilterValue<'_>, FilterValue<'_>, FilterValue<'_>),
        > = HashMap::new();
        let mut base_meta_by_row: HashMap<
            usize,
            (FilterValue<'_>, FilterValue<'_>, FilterValue<'_>),
        > = HashMap::new();

        for update in delta_in.meta_updates {
            let in_post_delta = upserts_by_rowid.contains_key(&update.rowid)
                || (self.delta.find_rowid(update.rowid).is_some()
                    && !deleted_rowids.contains(&update.rowid));
            if in_post_delta {
                delta_meta_overrides
                    .insert(update.rowid, (update.wing, update.room, update.source_file));
                delta_dirty = true;
            } else if let Some(base_idx) = self.base.find_rowid(update.rowid) {
                if new_tombstones.is_dead(base_idx) {
                    return Ok(None);
                }
                base_meta_by_row.insert(base_idx, (update.wing, update.room, update.source_file));
            } else {
                return Ok(None);
            }
        }

        // 4. Rebuild DeltaSegment compactly in strictly ascending rowid order when touched.
        let new_delta: Arc<DeltaSegment> = if !delta_dirty {
            Arc::clone(&self.delta)
        } else {
            let mut sorted_upserts: Vec<&DecodedUpsert<'_>> = upserts_by_rowid
                .values()
                .map(|&idx| &decoded_upserts[idx])
                .collect();
            sorted_upserts.sort_unstable_by_key(|u| u.rowid);

            let surviving_old = self
                .delta
                .rowids
                .iter()
                .filter(|r| !deleted_rowids.contains(r) && !upserts_by_rowid.contains_key(r))
                .count();
            let total = surviving_old + sorted_upserts.len();

            let mut seg = DeltaSegment::empty(target_dim);
            if total > 0 {
                let vec_len = total.checked_mul(target_dim).ok_or_else(|| {
                    MemPalaceError::InvalidArgument("delta matrix size overflow".into())
                })?;
                reserve_snapshot(&mut seg.rowids, total)?;
                reserve_snapshot(&mut seg.ids, total)?;
                reserve_snapshot(&mut seg.vectors, vec_len)?;
                reserve_snapshot(&mut seg.norms, total)?;
                for col in [&mut seg.wings, &mut seg.rooms, &mut seg.sources] {
                    col.reserve_codes(total)?;
                }

                let mut old_i = 0usize;
                let mut new_i = 0usize;
                let old_len = self.delta.len();
                let new_len = sorted_upserts.len();

                loop {
                    while old_i < old_len
                        && (deleted_rowids.contains(&self.delta.rowids[old_i])
                            || upserts_by_rowid.contains_key(&self.delta.rowids[old_i]))
                    {
                        old_i += 1;
                    }
                    let take_old = match (old_i < old_len, new_i < new_len) {
                        (true, true) => self.delta.rowids[old_i] < sorted_upserts[new_i].rowid,
                        (true, false) => true,
                        (false, true) => false,
                        (false, false) => break,
                    };
                    if take_old {
                        let rowid = self.delta.rowids[old_i];
                        seg.rowids.push(rowid);
                        seg.ids.push(self.delta.ids[old_i].clone());
                        let start = old_i * target_dim;
                        seg.vectors
                            .extend_from_slice(&self.delta.vectors[start..start + target_dim]);
                        seg.norms.push(self.delta.norms[old_i]);
                        let (wing, room, source) = delta_meta_overrides
                            .get(&rowid)
                            .copied()
                            .unwrap_or_else(|| {
                                (
                                    self.delta.wings.value_at(old_i),
                                    self.delta.rooms.value_at(old_i),
                                    self.delta.sources.value_at(old_i),
                                )
                            });
                        seg.wings.push_value(wing)?;
                        seg.rooms.push_value(room)?;
                        seg.sources.push_value(source)?;
                        old_i += 1;
                    } else {
                        let u = sorted_upserts[new_i];
                        seg.rowids.push(u.rowid);
                        seg.ids.push(u.id.to_owned());
                        seg.vectors.extend_from_slice(&u.vector);
                        seg.norms.push(u.norm);
                        let (wing, room, source) = delta_meta_overrides
                            .get(&u.rowid)
                            .copied()
                            .unwrap_or((u.wing, u.room, u.source_file));
                        seg.wings.push_value(wing)?;
                        seg.rooms.push_value(room)?;
                        seg.sources.push_value(source)?;
                        new_i += 1;
                    }
                }
            }
            Arc::new(seg)
        };

        // 5. Auto-promote when base is empty with incoming delta, or 100% dead.
        let base_fully_dead = !self.base.is_empty() && new_tombstones.all_dead();
        let empty_base_with_delta = self.base.is_empty() && !new_delta.is_empty();
        if base_fully_dead || empty_base_with_delta {
            return Ok(Some(Self::promote_delta_to_base(
                &new_delta,
                target_dim,
                delta_in.watermark.clone(),
            )?));
        }

        // Empty base remaining empty: share the existing empty BaseSegment cleanly.
        if self.base.is_empty() {
            return Ok(Some(Self {
                base: Arc::clone(&self.base),
                base_wings: Arc::clone(&self.base_wings),
                base_rooms: Arc::clone(&self.base_rooms),
                base_sources: Arc::clone(&self.base_sources),
                base_filter_gen: self.base_filter_gen,
                base_tombstones: new_tombstones,
                delta: new_delta,
                live_count: 0,
                watermark: delta_in.watermark.clone(),
            }));
        }

        // 6. CoW-update ONLY base filter columns where at least one live row changes value.
        let (base_wings, wing_gen) = Self::cow_update_filter_column(
            &self.base_wings,
            self.base_filter_gen.0,
            &base_meta_by_row,
            |vals| vals.0,
        )?;
        let (base_rooms, room_gen) = Self::cow_update_filter_column(
            &self.base_rooms,
            self.base_filter_gen.1,
            &base_meta_by_row,
            |vals| vals.1,
        )?;
        let (base_sources, source_gen) = Self::cow_update_filter_column(
            &self.base_sources,
            self.base_filter_gen.2,
            &base_meta_by_row,
            |vals| vals.2,
        )?;

        let live_count = (self.base.len() - new_tombstones.count()) + new_delta.len();
        Ok(Some(Self {
            base: Arc::clone(&self.base),
            base_wings,
            base_rooms,
            base_sources,
            base_filter_gen: (wing_gen, room_gen, source_gen),
            base_tombstones: new_tombstones,
            delta: new_delta,
            live_count,
            watermark: delta_in.watermark.clone(),
        }))
    }

    fn cow_update_filter_column<'a, F>(
        column: &Arc<FilterColumn>,
        generation: usize,
        updates: &HashMap<usize, (FilterValue<'a>, FilterValue<'a>, FilterValue<'a>)>,
        select: F,
    ) -> Result<(Arc<FilterColumn>, usize), MemPalaceError>
    where
        F: Fn(&(FilterValue<'a>, FilterValue<'a>, FilterValue<'a>)) -> FilterValue<'a>,
    {
        if updates.is_empty() {
            return Ok((Arc::clone(column), generation));
        }
        let any_changed = updates
            .iter()
            .any(|(&row, vals)| !column.matches_value(row, select(vals)));
        if !any_changed {
            return Ok((Arc::clone(column), generation));
        }
        let mut cloned = (**column).clone();
        for (&row, vals) in updates {
            cloned.set_value(row, select(vals))?;
        }
        Ok((Arc::new(cloned), generation + 1))
    }

    fn promote_delta_to_base(
        delta: &DeltaSegment,
        dim: usize,
        watermark: Option<ChangelogWatermark>,
    ) -> Result<Self, MemPalaceError> {
        let count = delta.len();
        let mut base = BaseSegment::empty(dim);
        let mut wings = FilterColumn::default();
        let mut rooms = FilterColumn::default();
        let mut sources = FilterColumn::default();

        if count > 0 {
            let size = count
                .checked_mul(dim)
                .ok_or_else(|| MemPalaceError::InvalidArgument("matrix size overflow".into()))?;
            base.vectors = VectorStorage::allocate(size)?;
            reserve_snapshot(&mut base.rowids, count)?;
            reserve_snapshot(&mut base.ids, count)?;
            reserve_snapshot(&mut base.norms, count)?;
            for col in [&mut wings, &mut rooms, &mut sources] {
                col.reserve_codes(count)?;
            }
            for i in 0..count {
                let start = i * dim;
                base.vectors
                    .write_row(start, delta.vectors[start..start + dim].iter().copied());
                base.rowids.push(delta.rowids[i]);
                base.ids.push(delta.ids[i].clone());
                base.norms.push(delta.norms[i]);
                wings.push_value(delta.wings.value_at(i))?;
                rooms.push_value(delta.rooms.value_at(i))?;
                sources.push_value(delta.sources.value_at(i))?;
            }
        }

        Ok(Self {
            base: Arc::new(base),
            base_wings: Arc::new(wings),
            base_rooms: Arc::new(rooms),
            base_sources: Arc::new(sources),
            base_filter_gen: (0, 0, 0),
            base_tombstones: TombstoneBits::new(count),
            delta: Arc::new(DeltaSegment::empty(dim)),
            live_count: count,
            watermark,
        })
    }

    /// Merge live base rows and delta rows sorted by `rowid` into a clean index.
    pub fn compact(&self) -> Result<Self, MemPalaceError> {
        if !self.has_delta() {
            return Ok(self.clone());
        }

        let total = self.live_count;
        let dim = self.dim();
        let mut base = BaseSegment::empty(dim);
        let mut wings = FilterColumn::default();
        let mut rooms = FilterColumn::default();
        let mut sources = FilterColumn::default();

        if total > 0 {
            let size = total
                .checked_mul(dim)
                .ok_or_else(|| MemPalaceError::InvalidArgument("matrix size overflow".into()))?;
            base.vectors = VectorStorage::allocate(size)?;
            reserve_snapshot(&mut base.rowids, total)?;
            reserve_snapshot(&mut base.ids, total)?;
            reserve_snapshot(&mut base.norms, total)?;
            for col in [&mut wings, &mut rooms, &mut sources] {
                col.reserve_codes(total)?;
            }

            let base_vecs = self.base.vectors();
            let base_len = self.base.len();
            let delta_len = self.delta.len();
            let mut b = 0usize;
            let mut d = 0usize;

            loop {
                while b < base_len && self.base_tombstones.is_dead(b) {
                    b += 1;
                }
                let take_base = match (b < base_len, d < delta_len) {
                    (true, true) => self.base.rowids[b] < self.delta.rowids[d],
                    (true, false) => true,
                    (false, true) => false,
                    (false, false) => break,
                };
                let dst_start = base.ids.len() * dim;
                if take_base {
                    let src_start = b * dim;
                    base.vectors.write_row(
                        dst_start,
                        base_vecs[src_start..src_start + dim].iter().copied(),
                    );
                    base.rowids.push(self.base.rowids[b]);
                    base.ids.push(self.base.ids[b].clone());
                    base.norms.push(self.base.norms[b]);
                    wings.push_value(self.base_wings.value_at(b))?;
                    rooms.push_value(self.base_rooms.value_at(b))?;
                    sources.push_value(self.base_sources.value_at(b))?;
                    b += 1;
                } else {
                    let src_start = d * dim;
                    base.vectors.write_row(
                        dst_start,
                        self.delta.vectors[src_start..src_start + dim]
                            .iter()
                            .copied(),
                    );
                    base.rowids.push(self.delta.rowids[d]);
                    base.ids.push(self.delta.ids[d].clone());
                    base.norms.push(self.delta.norms[d]);
                    wings.push_value(self.delta.wings.value_at(d))?;
                    rooms.push_value(self.delta.rooms.value_at(d))?;
                    sources.push_value(self.delta.sources.value_at(d))?;
                    d += 1;
                }
            }
        }

        Ok(Self {
            base: Arc::new(base),
            base_wings: Arc::new(wings),
            base_rooms: Arc::new(rooms),
            base_sources: Arc::new(sources),
            base_filter_gen: (0, 0, 0),
            base_tombstones: TombstoneBits::new(total),
            delta: Arc::new(DeltaSegment::empty(dim)),
            live_count: total,
            watermark: self.watermark.clone(),
        })
    }

    fn validate_query(&self, query_vec: &[f32]) -> Result<(), MemPalaceError> {
        if query_vec.len() != self.dim() {
            return Err(MemPalaceError::DimensionMismatch {
                expected: self.dim(),
                actual: query_vec.len(),
            });
        }
        if query_vec.iter().any(|x| !x.is_finite()) {
            return Err(MemPalaceError::InvalidArgument(
                "query must contain finite floats".into(),
            ));
        }
        Ok(())
    }

    #[inline]
    fn retain(heap: &mut BinaryHeap<Candidate>, candidate: Candidate, k: usize) {
        if heap.len() < k {
            heap.push(candidate);
        } else if heap.peek().is_some_and(|top| candidate < *top) {
            *heap.peek_mut().unwrap() = candidate;
        }
    }

    fn scan_base(
        &self,
        query_vec: &[f32],
        q_norm: f32,
        k: usize,
        wings: Option<&[bool]>,
        range: std::ops::Range<usize>,
    ) -> BinaryHeap<Candidate> {
        let mut heap = BinaryHeap::with_capacity(k.min(range.len()));
        let vectors = self.base.vectors();
        let dim = self.base.dim;
        let wing_codes = self.base_wings.codes();
        let has_tombstones = !self.base_tombstones.is_empty();
        for i in range {
            if has_tombstones && self.base_tombstones.is_dead(i) {
                continue;
            }
            if wings.is_some_and(|allowed| !allowed[wing_codes[i] as usize]) {
                continue;
            }
            let vec_start = i * dim;
            let vector = &vectors[vec_start..vec_start + dim];
            let distance = cosine_distance(vector, self.base.norms[i], query_vec, q_norm);
            Self::retain(
                &mut heap,
                Candidate {
                    rowid: self.base.rowids[i],
                    slot: RowRef::Base(i),
                    distance,
                },
                k,
            );
        }
        heap
    }

    fn scan_delta(
        &self,
        query_vec: &[f32],
        q_norm: f32,
        k: usize,
        wings: Option<&[bool]>,
        range: std::ops::Range<usize>,
    ) -> BinaryHeap<Candidate> {
        let mut heap = BinaryHeap::with_capacity(k.min(range.len()));
        let vectors = self.delta.vectors();
        let dim = self.delta.dim;
        let wing_codes = self.delta.wings.codes();
        for i in range {
            if wings.is_some_and(|allowed| !allowed[wing_codes[i] as usize]) {
                continue;
            }
            let vec_start = i * dim;
            let vector = &vectors[vec_start..vec_start + dim];
            let distance = cosine_distance(vector, self.delta.norms[i], query_vec, q_norm);
            Self::retain(
                &mut heap,
                Candidate {
                    rowid: self.delta.rowids[i],
                    slot: RowRef::Delta(i),
                    distance,
                },
                k,
            );
        }
        heap
    }

    fn hits(&self, heap: BinaryHeap<Candidate>) -> Vec<Hit> {
        heap.into_sorted_vec()
            .into_iter()
            .map(|c| match c.slot {
                RowRef::Base(idx) => Hit {
                    id: self.base.ids[idx].clone(),
                    distance: c.distance,
                    similarity: (1.0 - c.distance).max(0.0),
                    wing: self
                        .base_wings
                        .get(idx)
                        .filter(|s| !s.is_empty())
                        .map(str::to_owned),
                    room: self.base_rooms.get(idx).map(str::to_owned),
                },
                RowRef::Delta(idx) => Hit {
                    id: self.delta.ids[idx].clone(),
                    distance: c.distance,
                    similarity: (1.0 - c.distance).max(0.0),
                    wing: self
                        .delta
                        .wings
                        .get(idx)
                        .filter(|s| !s.is_empty())
                        .map(str::to_owned),
                    room: self.delta.rooms.get(idx).map(str::to_owned),
                },
            })
            .collect()
    }

    /// Stable top-k for an external scorer over a clean index (no delta/tombstones).
    /// Only one distance per row crosses the language boundary.
    pub fn rank_distances(
        &self,
        distances: impl ExactSizeIterator<Item = f32>,
        k: usize,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        if self.has_delta() {
            return Err(MemPalaceError::InvalidArgument(
                "rank_distances requires a clean index without delta or tombstones".into(),
            ));
        }
        if distances.len() != self.base.len() {
            return Err(MemPalaceError::InvalidArgument(
                "expected one distance per row".into(),
            ));
        }
        let k = k.min(self.base.len());
        let mut heap = BinaryHeap::with_capacity(k);
        for (idx, distance) in distances.enumerate() {
            if !distance.is_finite() {
                return Err(MemPalaceError::InvalidArgument(
                    "distances must be finite".into(),
                ));
            }
            Self::retain(
                &mut heap,
                Candidate {
                    rowid: self.base.rowids[idx],
                    slot: RowRef::Base(idx),
                    distance,
                },
                k,
            );
        }
        Ok(self.hits(heap))
    }

    /// Stable top-k for an external scorer across live `base` (skipping tombstones) + `delta`
    /// with exact `rowid` ascending tie-breaking.
    pub fn rank_segment_distances(
        &self,
        base_distances: impl ExactSizeIterator<Item = f32>,
        delta_distances: impl ExactSizeIterator<Item = f32>,
        k: usize,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        if base_distances.len() != self.base.len() {
            return Err(MemPalaceError::InvalidArgument(
                "expected one distance per base row".into(),
            ));
        }
        if delta_distances.len() != self.delta.len() {
            return Err(MemPalaceError::InvalidArgument(
                "expected one distance per delta row".into(),
            ));
        }
        let k = k.min(self.live_count);
        let mut heap = BinaryHeap::with_capacity(k);
        let has_tombstones = !self.base_tombstones.is_empty();

        for (idx, distance) in base_distances.enumerate() {
            if has_tombstones && self.base_tombstones.is_dead(idx) {
                continue;
            }
            if !distance.is_finite() {
                return Err(MemPalaceError::InvalidArgument(
                    "distances must be finite".into(),
                ));
            }
            Self::retain(
                &mut heap,
                Candidate {
                    rowid: self.base.rowids[idx],
                    slot: RowRef::Base(idx),
                    distance,
                },
                k,
            );
        }

        for (idx, distance) in delta_distances.enumerate() {
            if !distance.is_finite() {
                return Err(MemPalaceError::InvalidArgument(
                    "distances must be finite".into(),
                ));
            }
            Self::retain(
                &mut heap,
                Candidate {
                    rowid: self.delta.rowids[idx],
                    slot: RowRef::Delta(idx),
                    distance,
                },
                k,
            );
        }

        Ok(self.hits(heap))
    }

    pub fn query(
        &self,
        query_vec: &[f32],
        k: usize,
        filter_wing: Option<&str>,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        self.query_wings(query_vec, k, filter_wing.as_slice(), false)
    }

    pub fn query_parallel(
        &self,
        query_vec: &[f32],
        k: usize,
        filter_wing: Option<&str>,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        self.query_wings(query_vec, k, filter_wing.as_slice(), true)
    }

    /// One scan over the union keeps rowid-order ties stable across wing aliases and segments.
    pub fn query_wings(
        &self,
        query_vec: &[f32],
        k: usize,
        names: &[&str],
        parallel: bool,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        self.validate_query(query_vec)?;
        let k = k.min(self.live_count);
        if k == 0 {
            return Ok(Vec::new());
        }

        let live_base = self.base.len() - self.base_tombstones.count();
        let (base_allowed, delta_allowed, scan_base, scan_delta) = if names.is_empty() {
            (None, None, live_base > 0, !self.delta.is_empty())
        } else {
            let base_opt = (live_base > 0)
                .then(|| self.base_wings.build_allowed(names))
                .flatten();
            let delta_opt = (!self.delta.is_empty())
                .then(|| self.delta.wings.build_allowed(names))
                .flatten();
            let sb = base_opt.is_some();
            let sd = delta_opt.is_some();
            (base_opt, delta_opt, sb, sd)
        };

        if !scan_base && !scan_delta {
            return Ok(Vec::new());
        }

        let q_norm = l2_norm(query_vec);
        let mut heap = BinaryHeap::with_capacity(k);

        if scan_base {
            let allowed = base_allowed.as_deref();
            if !parallel || self.base.len() < 10000 {
                for candidate in self.scan_base(query_vec, q_norm, k, allowed, 0..self.base.len()) {
                    Self::retain(&mut heap, candidate, k);
                }
            } else {
                let chunks = rayon::current_num_threads().max(1);
                let chunk_size = self.base.len().div_ceil(chunks);
                let heaps: Vec<_> = (0..chunks)
                    .into_par_iter()
                    .map(|chunk| {
                        let start = (chunk * chunk_size).min(self.base.len());
                        self.scan_base(
                            query_vec,
                            q_norm,
                            k,
                            allowed,
                            start..(start + chunk_size).min(self.base.len()),
                        )
                    })
                    .collect();
                for candidate in heaps.into_iter().flatten() {
                    Self::retain(&mut heap, candidate, k);
                }
            }
        }

        if scan_delta {
            let allowed = delta_allowed.as_deref();
            if !parallel || self.delta.len() < 10000 {
                for candidate in self.scan_delta(query_vec, q_norm, k, allowed, 0..self.delta.len())
                {
                    Self::retain(&mut heap, candidate, k);
                }
            } else {
                let chunks = rayon::current_num_threads().max(1);
                let chunk_size = self.delta.len().div_ceil(chunks);
                let heaps: Vec<_> = (0..chunks)
                    .into_par_iter()
                    .map(|chunk| {
                        let start = (chunk * chunk_size).min(self.delta.len());
                        self.scan_delta(
                            query_vec,
                            q_norm,
                            k,
                            allowed,
                            start..(start + chunk_size).min(self.delta.len()),
                        )
                    })
                    .collect();
                for candidate in heaps.into_iter().flatten() {
                    Self::retain(&mut heap, candidate, k);
                }
            }
        }

        Ok(self.hits(heap))
    }

    pub fn wing_counts(&self) -> HashMap<String, usize> {
        let mut counts = HashMap::new();
        let has_tombstones = !self.base_tombstones.is_empty();
        for row in 0..self.base.len() {
            if has_tombstones && self.base_tombstones.is_dead(row) {
                continue;
            }
            if let Some(name) = self.base_wings.get(row).filter(|s| !s.is_empty()) {
                *counts.entry(name.to_owned()).or_insert(0) += 1;
            }
        }
        for row in 0..self.delta.len() {
            if let Some(name) = self.delta.wings.get(row).filter(|s| !s.is_empty()) {
                *counts.entry(name.to_owned()).or_insert(0) += 1;
            }
        }
        counts
    }
}
