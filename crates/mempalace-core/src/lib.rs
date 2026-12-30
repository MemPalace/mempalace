use rayon::prelude::*;
use rusqlite::{types::ValueRef, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};
use std::path::Path;
use std::sync::Arc;
use thiserror::Error;
#[cfg(target_os = "macos")]
use zerocopy::FromBytes;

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
struct Candidate {
    id_idx: usize,
    distance: f32,
}

impl PartialEq for Candidate {
    fn eq(&self, other: &Self) -> bool {
        self.distance == other.distance && self.id_idx == other.id_idx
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
            .then_with(|| self.id_idx.cmp(&other.id_idx))
    }
}

#[inline(always)]
fn dot_product(a: &[f32], b: &[f32]) -> f32 {
    let len = a.len();
    let mut sum = 0.0f32;
    let chunks = len / 8;
    for c in 0..chunks {
        let base = c * 8;
        sum += a[base] * b[base]
            + a[base + 1] * b[base + 1]
            + a[base + 2] * b[base + 2]
            + a[base + 3] * b[base + 3]
            + a[base + 4] * b[base + 4]
            + a[base + 5] * b[base + 5]
            + a[base + 6] * b[base + 6]
            + a[base + 7] * b[base + 7];
    }
    for i in (chunks * 8)..len {
        sum += a[i] * b[i];
    }
    sum
}

#[inline(always)]
fn l2_norm(v: &[f32]) -> f32 {
    let mut sum = 0.0f32;
    for x in v {
        sum += x * x;
    }
    sum.sqrt()
}

// Every finite f32 product and norm fits in f64, including subnormal inputs.
// Keep ordinary embeddings on the f32 path; recompute unsafe intermediates.
fn cosine_wide(a: &[f32], b: &[f32]) -> f32 {
    let (mut dot, mut a_squared, mut b_squared) = (0.0f64, 0.0f64, 0.0f64);
    for (&a, &b) in a.iter().zip(b) {
        let (a, b) = (f64::from(a), f64::from(b));
        dot += a * b;
        a_squared += a * a;
        b_squared += b * b;
    }
    if a_squared == 0.0 || b_squared == 0.0 {
        return 0.0;
    }
    (dot / (a_squared.sqrt() * b_squared.sqrt())).clamp(-1.0, 1.0) as f32
}

/// Compact filter values in vector row order. Zero denotes a missing label.
/// Non-text values need SQLite's typed comparisons in the Python fallback.
#[derive(Default)]
pub struct FilterColumn {
    labels: Vec<Arc<str>>,
    by_name: HashMap<Arc<str>, u32>,
    codes: Vec<u32>,
    has_non_text: bool,
}

impl FilterColumn {
    fn insert(&mut self, value: ValueRef<'_>) -> Result<(), MemPalaceError> {
        let code = match value {
            ValueRef::Null => 0,
            ValueRef::Text(_) => {
                let label = value.as_str()?;
                if let Some(&code) = self.by_name.get(label) {
                    code
                } else {
                    let code = u32::try_from(self.labels.len() + 1)
                        .map_err(|_| MemPalaceError::InvalidArgument("too many labels".into()))?;
                    let name: Arc<str> = label.into();
                    self.labels.push(name.clone());
                    self.by_name.insert(name, code);
                    code
                }
            }
            _ => {
                self.has_non_text = true;
                0
            }
        };
        self.codes.push(code);
        Ok(())
    }

    fn get(&self, row: usize) -> Option<&str> {
        let code = self.codes[row];
        (code != 0).then(|| self.labels[code as usize - 1].as_ref())
    }

    pub fn text_labels(&self) -> Option<&[Arc<str>]> {
        (!self.has_non_text).then_some(&self.labels)
    }

    pub fn codes(&self) -> &[u32] {
        &self.codes
    }
}

/// On macOS malloc can retain a freed large matrix even after the next
/// snapshot outgrows it by a single page. Anonymous mappings go back to the
/// OS when the last owner drops. They never map or modify the SQLite file.
enum VectorStorage {
    Heap(Vec<f32>),
    #[cfg(target_os = "macos")]
    Pages(memmap2::MmapMut),
}

impl VectorStorage {
    fn allocate(len: usize) -> Result<Self, MemPalaceError> {
        #[cfg(target_os = "macos")]
        if len >= 1024 * 1024 / size_of::<f32>() {
            let bytes = len
                .checked_mul(size_of::<f32>())
                .filter(|&size| size <= isize::MAX as usize)
                .ok_or_else(|| MemPalaceError::InvalidArgument("matrix size overflow".into()))?;
            return Ok(Self::Pages(memmap2::MmapMut::map_anon(bytes)?));
        }
        let mut data = Vec::new();
        reserve_snapshot(&mut data, len)?;
        Ok(Self::Heap(data))
    }

    fn as_slice(&self) -> &[f32] {
        match self {
            Self::Heap(data) => data,
            #[cfg(target_os = "macos")]
            Self::Pages(data) => {
                <[f32]>::ref_from_bytes(data).expect("page-aligned mapping sized in whole floats")
            }
        }
    }

    /// Called only while building the index, before publishing any views.
    fn write_row(&mut self, start: usize, values: impl ExactSizeIterator<Item = f32>) -> &[f32] {
        match self {
            Self::Heap(data) => {
                debug_assert_eq!(data.len(), start);
                data.extend(values);
                &data[start..]
            }
            #[cfg(target_os = "macos")]
            Self::Pages(data) => {
                let floats = <[f32]>::mut_from_bytes(data)
                    .expect("page-aligned mapping sized in whole floats");
                let row = &mut floats[start..start + values.len()];
                for (slot, value) in row.iter_mut().zip(values) {
                    *slot = value;
                }
                row
            }
        }
    }
}

fn reserve_snapshot<T>(items: &mut Vec<T>, count: usize) -> Result<(), MemPalaceError> {
    items
        .try_reserve_exact(count)
        .map_err(|_| MemPalaceError::InvalidArgument("cannot allocate vector snapshot".into()))
}

pub struct VectorIndex {
    ids: Vec<String>,
    vectors: VectorStorage,
    norms: Vec<f32>,
    dim: usize,
    wings: FilterColumn,
    rooms: FilterColumn,
    sources: FilterColumn,
}

impl VectorIndex {
    pub fn new(dim: usize) -> Self {
        Self {
            ids: Vec::new(),
            vectors: VectorStorage::Heap(Vec::new()),
            norms: Vec::new(),
            dim,
            wings: FilterColumn::default(),
            rooms: FilterColumn::default(),
            sources: FilterColumn::default(),
        }
    }

    pub fn len(&self) -> usize {
        self.ids.len()
    }

    pub fn is_empty(&self) -> bool {
        self.ids.is_empty()
    }

    pub fn dim(&self) -> usize {
        self.dim
    }

    /// Immutable row-major storage. The Python view keeps the index alive.
    pub fn vectors(&self) -> &[f32] {
        self.vectors.as_slice()
    }

    pub fn id_at(&self, row: usize) -> Option<&str> {
        self.ids.get(row).map(String::as_str)
    }

    pub fn filter_columns(&self) -> [(&'static str, &FilterColumn); 3] {
        [
            ("wing", &self.wings),
            ("room", &self.rooms),
            ("source_file", &self.sources),
        ]
    }

    pub fn load_from_sqlite<P: AsRef<Path>>(
        db_path: P,
        collection_name: Option<&str>,
    ) -> Result<Self, MemPalaceError> {
        let conn = Connection::open_with_flags(
            db_path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?;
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
        let mut index = Self::new(dim);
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
        let mut stmt = conn.prepare(&format!(
            "SELECT id, embedding, {wing}, {room}, {source} FROM documents WHERE collection_id = ?1 ORDER BY rowid"
        ))?;
        let mut rows = stmt.query([collection_id])?;

        while let Some(row) = rows.next()? {
            let id: String = row.get(0)?;
            let blob_ref = row.get_ref(1)?.as_blob()?;

            if dim == 0 || blob_ref.len() != expected_bytes {
                return Err(MemPalaceError::InvalidArgument(format!(
                    "invalid embedding length for document {id}"
                )));
            }

            if index.len() >= count {
                return Err(MemPalaceError::InvalidArgument(
                    "more embedding rows than expected".into(),
                ));
            }

            // Validate the first blob before reserving. Counting and scanning
            // in one read transaction avoids resize peaks on large collections.
            if index.is_empty() {
                let size = count.checked_mul(dim).ok_or_else(|| {
                    MemPalaceError::InvalidArgument("matrix size overflow".into())
                })?;
                index.vectors = VectorStorage::allocate(size)?;
                // Reserving the known row count also avoids leaving large
                // retired allocations behind on each cache invalidation.
                reserve_snapshot(&mut index.ids, count)?;
                reserve_snapshot(&mut index.norms, count)?;
                for column in [&mut index.wings, &mut index.rooms, &mut index.sources] {
                    reserve_snapshot(&mut column.codes, count)?;
                }
            }

            // SQLite exposes bytes with no f32 alignment guarantee. Decode
            // little-endian floats directly into our owned contiguous buffer.
            let (chunks, _) = blob_ref.as_chunks::<4>();
            let vector = index.vectors.write_row(
                index.ids.len() * dim,
                chunks.iter().copied().map(f32::from_le_bytes),
            );
            if !vector.iter().all(|value| value.is_finite()) {
                return Err(MemPalaceError::InvalidArgument(format!(
                    "non-finite embedding for document {id}"
                )));
            }
            index.norms.push(l2_norm(vector));
            index.ids.push(id);

            index.wings.insert(row.get_ref(2)?)?;
            index.rooms.insert(row.get_ref(3)?)?;
            index.sources.insert(row.get_ref(4)?)?;
        }

        if index.len() != count {
            return Err(MemPalaceError::InvalidArgument(
                "fewer embedding rows than expected".into(),
            ));
        }
        Ok(index)
    }

    fn validate_query(&self, query_vec: &[f32]) -> Result<(), MemPalaceError> {
        if query_vec.len() != self.dim {
            return Err(MemPalaceError::DimensionMismatch {
                expected: self.dim,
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

    fn retain(heap: &mut BinaryHeap<Candidate>, candidate: Candidate, k: usize) {
        if heap.len() < k {
            heap.push(candidate);
        } else if heap.peek().is_some_and(|top| candidate < *top) {
            *heap.peek_mut().unwrap() = candidate;
        }
    }

    fn scan(
        &self,
        query_vec: &[f32],
        k: usize,
        wings: Option<&[bool]>,
        range: std::ops::Range<usize>,
    ) -> BinaryHeap<Candidate> {
        let mut heap = BinaryHeap::with_capacity(k.min(range.len()));
        let q_norm = l2_norm(query_vec);
        let vectors = self.vectors();
        for i in range {
            if wings.is_some_and(|allowed| !allowed[self.wings.codes[i] as usize]) {
                continue;
            }
            let vec_start = i * self.dim;
            let vector = &vectors[vec_start..vec_start + self.dim];
            let dot = dot_product(vector, query_vec);
            let denom = self.norms[i] * q_norm;
            let cos = if dot.is_finite() && denom.is_normal() && denom > 0.0 {
                (dot / denom).clamp(-1.0, 1.0)
            } else {
                cosine_wide(vector, query_vec)
            };
            Self::retain(
                &mut heap,
                Candidate {
                    id_idx: i,
                    distance: 1.0 - cos,
                },
                k,
            );
        }
        heap
    }

    fn hits(&self, heap: BinaryHeap<Candidate>) -> Vec<Hit> {
        heap.into_sorted_vec()
            .into_iter()
            .map(|c| Hit {
                id: self.ids[c.id_idx].clone(),
                distance: c.distance,
                similarity: (1.0 - c.distance).max(0.0),
                wing: self
                    .wings
                    .get(c.id_idx)
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned),
                room: self.rooms.get(c.id_idx).map(str::to_owned),
            })
            .collect()
    }

    /// Stable top-k for an external scorer over this exact row order.
    /// Only one distance per row crosses the language boundary.
    pub fn rank_distances(
        &self,
        distances: impl ExactSizeIterator<Item = f32>,
        k: usize,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        if distances.len() != self.len() {
            return Err(MemPalaceError::InvalidArgument(
                "expected one distance per row".into(),
            ));
        }
        let k = k.min(self.len());
        let mut heap = BinaryHeap::with_capacity(k);
        for (id_idx, distance) in distances.enumerate() {
            if !distance.is_finite() {
                return Err(MemPalaceError::InvalidArgument(
                    "distances must be finite".into(),
                ));
            }
            Self::retain(&mut heap, Candidate { id_idx, distance }, k);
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

    /// One scan over the union keeps row-order ties stable across wing aliases.
    pub fn query_wings(
        &self,
        query_vec: &[f32],
        k: usize,
        names: &[&str],
        parallel: bool,
    ) -> Result<Vec<Hit>, MemPalaceError> {
        self.validate_query(query_vec)?;
        let k = k.min(self.len());
        if k == 0 {
            return Ok(Vec::new());
        }
        let mut allowed = Vec::new();
        let wings = if names.is_empty() {
            None
        } else {
            allowed.resize(self.wings.labels.len() + 1, false);
            for name in names {
                if let Some(&id) = self.wings.by_name.get(*name) {
                    allowed[id as usize] = true;
                }
            }
            if !allowed.contains(&true) {
                return Ok(Vec::new());
            }
            Some(allowed.as_slice())
        };
        if !parallel || self.len() < 10000 {
            return Ok(self.hits(self.scan(query_vec, k, wings, 0..self.len())));
        }
        let chunks = rayon::current_num_threads().max(1);
        let chunk_size = self.len().div_ceil(chunks);
        let heaps: Vec<_> = (0..chunks)
            .into_par_iter()
            .map(|chunk| {
                let start = (chunk * chunk_size).min(self.len());
                self.scan(
                    query_vec,
                    k,
                    wings,
                    start..(start + chunk_size).min(self.len()),
                )
            })
            .collect();
        let mut heap = BinaryHeap::with_capacity(k);
        for candidate in heaps.into_iter().flatten() {
            Self::retain(&mut heap, candidate, k);
        }
        Ok(self.hits(heap))
    }

    pub fn wing_counts(&self) -> HashMap<String, usize> {
        let mut counts = HashMap::new();
        for row in 0..self.len() {
            if let Some(name) = self.wings.get(row).filter(|s| !s.is_empty()) {
                *counts.entry(name.to_owned()).or_insert(0) += 1;
            }
        }
        counts
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
        let mut index = VectorIndex::new(4);
        index.ids.push("doc1".to_string());
        index.vectors.write_row(0, [1.0, 0.0, 0.0, 0.0].into_iter());
        index.norms.push(1.0);
        index.wings.codes.push(0);
        index.rooms.codes.push(0);

        index.ids.push("doc2".to_string());
        index.vectors.write_row(4, [0.0, 1.0, 0.0, 0.0].into_iter());
        index.norms.push(1.0);
        index.wings.codes.push(0);
        index.rooms.codes.push(0);

        let hits = index.query(&[1.0, 0.0, 0.0, 0.0], 1, None).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].id, "doc1");
        assert!(hits[0].distance.abs() < 1e-6);
    }

    fn filled(count: usize) -> VectorIndex {
        let mut index = VectorIndex::new(2);
        for i in 0..count {
            index.ids.push(i.to_string());
            index.vectors.write_row(i * 2, [1.0, 0.0].into_iter());
            index.norms.push(1.0);
            index.wings.codes.push(0);
            index.rooms.codes.push(0);
        }
        index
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
        let mut index = filled(10000);
        assert!(index.query_parallel(&[1.0], 1, None).is_err());
        assert!(index.query_parallel(&[f32::NAN, 0.0], 1, None).is_err());
        for i in 0..65537 {
            index
                .wings
                .insert(ValueRef::Text(i.to_string().as_bytes()))
                .unwrap();
            assert_eq!(index.wings.codes.last(), Some(&(i + 1)));
        }
    }

    #[test]
    fn sqlite_load_is_scoped_and_validates_blobs() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("vectors.sqlite3");
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch("CREATE TABLE collections(id INTEGER, name TEXT, dimension INTEGER);
            CREATE TABLE documents(id TEXT, embedding BLOB, wing TEXT, room TEXT, collection_id INTEGER);
            INSERT INTO collections VALUES(1, 'mempalace_drawers', 2), (2, 'mempalace_closets', 1);").unwrap();
        let blob: Vec<u8> = [1.0f32, 0.0].iter().flat_map(|v| v.to_le_bytes()).collect();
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
        conn.execute_batch("CREATE TABLE collections(id INTEGER, name TEXT, dimension INTEGER);
            CREATE TABLE documents(id TEXT, embedding BLOB, wing TEXT, room TEXT, collection_id INTEGER);
            INSERT INTO collections VALUES(1, 'mempalace_drawers', NULL);
            INSERT INTO documents VALUES('a', x'0000803f00000000', NULL, NULL, 1);").unwrap();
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
                let mut index = VectorIndex::new(2);
                for i in 0..count {
                    let vector = match i {
                        0 => [magnitude, 0.0],
                        1 => [0.0, magnitude],
                        2 => [0.0, 0.0],
                        _ => [-magnitude, 0.0],
                    };
                    index.ids.push(i.to_string());
                    index.vectors.write_row(i * 2, vector.into_iter());
                    index.norms.push(l2_norm(&vector));
                    index.wings.codes.push(0);
                    index.rooms.codes.push(0);
                }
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
        conn.execute_batch(r#"CREATE TABLE collections(id INTEGER, name TEXT);
            CREATE TABLE documents(id TEXT, embedding BLOB, metadata_json TEXT, collection_id INTEGER);
            INSERT INTO collections VALUES(1, 'mempalace_drawers');
            INSERT INTO documents VALUES('a', x'0000803f00000000', '{"wing":"project","room":"notes"}', 1);"#).unwrap();
        let before = std::fs::read(&path).unwrap();
        let index = VectorIndex::load_from_sqlite(&path, None).unwrap();
        let hits = index.query(&[1.0, 0.0], 1, Some("project")).unwrap();
        assert_eq!(hits[0].id, "a");
        assert_eq!(hits[0].room.as_deref(), Some("notes"));
        assert_eq!(std::fs::read(&path).unwrap(), before);
    }
}
