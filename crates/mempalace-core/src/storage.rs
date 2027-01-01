use crate::filter::FilterColumn;
use crate::MemPalaceError;
use std::sync::Arc;
#[cfg(target_os = "macos")]
use zerocopy::FromBytes;

/// On macOS malloc can retain a freed large matrix even after the next
/// snapshot outgrows it by a single page. Anonymous mappings go back to the
/// OS when the last owner drops. They never map or modify the SQLite file.
pub(crate) enum VectorStorage {
    Heap(Vec<f32>),
    #[cfg(target_os = "macos")]
    Pages(memmap2::MmapMut),
}

impl VectorStorage {
    pub(crate) fn allocate(len: usize) -> Result<Self, MemPalaceError> {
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

    pub(crate) fn as_slice(&self) -> &[f32] {
        match self {
            Self::Heap(data) => data,
            #[cfg(target_os = "macos")]
            Self::Pages(data) => {
                <[f32]>::ref_from_bytes(data).expect("page-aligned mapping sized in whole floats")
            }
        }
    }

    /// Called only while building the index, before publishing any views.
    pub(crate) fn write_row(
        &mut self,
        start: usize,
        values: impl ExactSizeIterator<Item = f32>,
    ) -> &[f32] {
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

pub(crate) fn reserve_snapshot<T>(items: &mut Vec<T>, count: usize) -> Result<(), MemPalaceError> {
    items
        .try_reserve_exact(count)
        .map_err(|_| MemPalaceError::InvalidArgument("cannot allocate vector snapshot".into()))
}

/// Strictly immutable bulk vector segment shared across incremental snapshots.
pub struct BaseSegment {
    pub(crate) dim: usize,
    pub(crate) rowids: Vec<i64>,
    pub(crate) ids: Vec<String>,
    pub(crate) vectors: VectorStorage,
    pub(crate) norms: Vec<f32>,
}

impl BaseSegment {
    pub(crate) fn empty(dim: usize) -> Self {
        Self {
            dim,
            rowids: Vec::new(),
            ids: Vec::new(),
            vectors: VectorStorage::Heap(Vec::new()),
            norms: Vec::new(),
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

    pub fn rowids(&self) -> &[i64] {
        &self.rowids
    }

    pub fn vectors(&self) -> &[f32] {
        self.vectors.as_slice()
    }

    pub fn id_at(&self, row: usize) -> Option<&str> {
        self.ids.get(row).map(String::as_str)
    }

    #[inline]
    pub(crate) fn find_rowid(&self, rowid: i64) -> Option<usize> {
        self.rowids.binary_search(&rowid).ok()
    }
}

/// Compact, strictly rowid-sorted immutable delta segment for recent writes.
pub struct DeltaSegment {
    pub(crate) dim: usize,
    pub(crate) rowids: Vec<i64>,
    pub(crate) ids: Vec<String>,
    pub(crate) vectors: Vec<f32>,
    pub(crate) norms: Vec<f32>,
    pub(crate) wings: FilterColumn,
    pub(crate) rooms: FilterColumn,
    pub(crate) sources: FilterColumn,
}

impl DeltaSegment {
    pub(crate) fn empty(dim: usize) -> Self {
        Self {
            dim,
            rowids: Vec::new(),
            ids: Vec::new(),
            vectors: Vec::new(),
            norms: Vec::new(),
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

    pub fn rowids(&self) -> &[i64] {
        &self.rowids
    }

    pub fn vectors(&self) -> &[f32] {
        &self.vectors
    }

    pub fn id_at(&self, row: usize) -> Option<&str> {
        self.ids.get(row).map(String::as_str)
    }

    #[inline]
    pub(crate) fn find_rowid(&self, rowid: i64) -> Option<usize> {
        self.rowids.binary_search(&rowid).ok()
    }
}

/// Retained immutable backing storage for zero-copy NumPy views.
#[derive(Clone)]
pub enum StorageRef {
    Base(Arc<BaseSegment>),
    Delta(Arc<DeltaSegment>),
}

impl StorageRef {
    pub fn len(&self) -> usize {
        match self {
            Self::Base(seg) => seg.len(),
            Self::Delta(seg) => seg.len(),
        }
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn dim(&self) -> usize {
        match self {
            Self::Base(seg) => seg.dim(),
            Self::Delta(seg) => seg.dim(),
        }
    }

    pub fn as_slice(&self) -> &[f32] {
        match self {
            Self::Base(seg) => seg.vectors(),
            Self::Delta(seg) => seg.vectors(),
        }
    }
}
