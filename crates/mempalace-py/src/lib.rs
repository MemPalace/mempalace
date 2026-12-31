// pyo3 0.22's #[pymethods] wrappers convert each PyResult into itself;
// the lint fires on that generated code, not on anything written here.
#![allow(clippy::useless_conversion)]

use mempalace_core::{
    ChangelogWatermark, FilterColumn, MemPalaceError, MetaUpdateRow, OwnedFilterValue, StorageRef,
    UpsertRow, VectorDelta, VectorIndex,
};
use pyo3::exceptions::{PyIOError, PyIndexError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyByteArray, PyBytes, PyDict, PyString};
use std::collections::HashMap;

fn to_py_err(err: MemPalaceError) -> PyErr {
    match err {
        MemPalaceError::Sqlite(e) => PyIOError::new_err(format!("SQLite error: {}", e)),
        MemPalaceError::FromSql(e) => PyValueError::new_err(format!("SQL conversion error: {}", e)),
        MemPalaceError::CollectionNotFound(s) => {
            PyValueError::new_err(format!("Collection '{}' not found", s))
        }
        MemPalaceError::DimensionMismatch { expected, actual } => PyValueError::new_err(format!(
            "Dimension mismatch: expected {}, got {}",
            expected, actual
        )),
        MemPalaceError::InvalidArgument(s) => PyValueError::new_err(s),
        MemPalaceError::Io(e) => PyIOError::new_err(format!("IO error: {}", e)),
    }
}

fn array_interface_dict<'py>(
    py: Python<'py>,
    rows: usize,
    dim: usize,
    slice: &[f32],
) -> PyResult<Bound<'py, PyDict>> {
    let info = PyDict::new_bound(py);
    info.set_item("version", 3)?;
    info.set_item("shape", (rows, dim))?;
    info.set_item(
        "typestr",
        if cfg!(target_endian = "little") {
            "<f4"
        } else {
            ">f4"
        },
    )?;
    info.set_item("data", (slice.as_ptr() as usize, true))?;
    Ok(info)
}

fn rowids_to_pybytes<'py>(py: Python<'py>, rowids: &[i64]) -> PyResult<Bound<'py, PyBytes>> {
    PyBytes::new_bound_with(py, std::mem::size_of_val(rowids), |dest| {
        for (chunk, rowid) in dest.as_chunks_mut::<8>().0.iter_mut().zip(rowids) {
            *chunk = rowid.to_le_bytes();
        }
        Ok(())
    })
}

fn filter_columns_to_pydict<'py>(
    py: Python<'py>,
    columns: [(&'static str, &FilterColumn); 3],
) -> PyResult<Bound<'py, PyDict>> {
    let result = PyDict::new_bound(py);
    for (key, column) in columns {
        let labels = column
            .text_labels()
            .map(|names| names.iter().map(|s| s.as_ref()).collect::<Vec<&str>>());
        let codes = column.codes();
        let data = PyBytes::new_bound_with(py, std::mem::size_of_val(codes), |dest| {
            for (chunk, code) in dest.as_chunks_mut::<4>().0.iter_mut().zip(codes) {
                *chunk = code.to_ne_bytes();
            }
            Ok(())
        })?;
        result.set_item(key, (labels, data))?;
    }
    Ok(result)
}

fn extract_filter_value(obj: &Bound<'_, PyAny>) -> PyResult<OwnedFilterValue> {
    if obj.is_none() {
        Ok(OwnedFilterValue::Null)
    } else if let Ok(text) = obj.downcast::<PyString>() {
        Ok(OwnedFilterValue::Text(text.to_str()?.to_owned()))
    } else {
        Ok(OwnedFilterValue::NonText)
    }
}

fn extract_blob(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    if let Ok(bytes) = obj.downcast::<PyBytes>() {
        return Ok(bytes.as_bytes().to_vec());
    }
    if let Ok(array) = obj.downcast::<PyByteArray>() {
        // SAFETY: The GIL is held and the bytes are copied immediately into an owned Vec.
        return Ok(unsafe { array.as_bytes() }.to_vec());
    }
    if obj.hasattr("tobytes")? {
        let raw = obj.call_method0("tobytes")?;
        if let Ok(bytes) = raw.downcast::<PyBytes>() {
            return Ok(bytes.as_bytes().to_vec());
        }
    }
    Err(PyTypeError::new_err("embedding_blob must be bytes-like"))
}

struct OwnedUpsert {
    rowid: i64,
    id: String,
    embedding_blob: Vec<u8>,
    wing: OwnedFilterValue,
    room: OwnedFilterValue,
    source_file: OwnedFilterValue,
}

struct OwnedMetaUpdate {
    rowid: i64,
    wing: OwnedFilterValue,
    room: OwnedFilterValue,
    source_file: OwnedFilterValue,
}

/// Zero-copy read-only view over a single immutable vector segment (base or delta).
/// NumPy retains this frozen object as its `base`, keeping only the segment `Arc` alive.
#[pyclass(name = "NativeVectorStorage", frozen)]
pub struct PyNativeVectorStorage {
    storage: StorageRef,
}

#[pymethods]
impl PyNativeVectorStorage {
    pub fn len(&self) -> usize {
        self.storage.len()
    }

    pub fn is_empty(&self) -> bool {
        self.storage.is_empty()
    }

    pub fn dim(&self) -> usize {
        self.storage.dim()
    }

    #[getter]
    fn __array_interface__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        array_interface_dict(
            py,
            self.storage.len(),
            self.storage.dim(),
            self.storage.as_slice(),
        )
    }
}

#[pyclass(name = "NativeVectorIndex", frozen)]
pub struct PyNativeVectorIndex {
    inner: VectorIndex,
}

/// One query hit as Python sees it: (id, distance, similarity, wing, room).
type QueryHit = (String, f32, f32, Option<String>, Option<String>);

#[pymethods]
impl PyNativeVectorIndex {
    #[staticmethod]
    #[pyo3(signature = (db_path, collection_name=None, immutable=false))]
    pub fn load_from_sqlite(
        py: Python<'_>,
        db_path: &str,
        collection_name: Option<&str>,
        immutable: bool,
    ) -> PyResult<Self> {
        let index = py
            .allow_threads(|| {
                VectorIndex::load_from_sqlite_with_options(db_path, collection_name, immutable)
            })
            .map_err(to_py_err)?;
        Ok(Self { inner: index })
    }

    pub fn len(&self) -> usize {
        self.inner.len()
    }

    pub fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }

    pub fn dim(&self) -> usize {
        self.inner.dim()
    }

    /// Stream a single SQLite read transaction without opening the live DB
    /// via another SQLite runtime. No borrowed Python buffer escapes a row.
    #[staticmethod]
    #[pyo3(signature = (rows, count, dim, watermark=None))]
    fn load_from_rows(
        rows: &Bound<'_, PyAny>,
        count: usize,
        dim: usize,
        watermark: Option<(String, i64, i64, i64)>,
    ) -> PyResult<Self> {
        let mut builder = mempalace_core::SnapshotBuilder::new(dim, count);
        for item in rows.iter()? {
            let item = item?;
            #[allow(clippy::type_complexity)]
            let (rowid, id, blob, wing, room, source): (
                i64,
                String,
                Bound<'_, PyBytes>,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
            ) = item.extract()?;
            let wing = extract_filter_value(&wing)?;
            let room = extract_filter_value(&room)?;
            let source = extract_filter_value(&source)?;
            builder
                .push(
                    rowid,
                    id,
                    blob.as_bytes(),
                    [wing.as_ref(), room.as_ref(), source.as_ref()],
                )
                .map_err(to_py_err)?;
        }
        let wm = watermark.map(|(epoch, seq, min_rowid, max_rowid)| ChangelogWatermark {
            epoch,
            seq,
            min_rowid,
            max_rowid,
        });
        Ok(Self {
            inner: builder.finish(wm).map_err(to_py_err)?,
        })
    }

    pub fn base_len(&self) -> usize {
        self.inner.base_len()
    }

    pub fn delta_len(&self) -> usize {
        self.inner.delta_len()
    }

    pub fn tombstone_count(&self) -> usize {
        self.inner.tombstone_count()
    }

    pub fn has_delta(&self) -> bool {
        self.inner.has_delta()
    }

    pub fn base_ptr(&self) -> usize {
        self.inner.base_ptr()
    }

    pub fn base_filter_gen(&self) -> (usize, usize, usize) {
        self.inner.base_filter_gen()
    }

    pub fn base_view(&self) -> PyNativeVectorStorage {
        PyNativeVectorStorage {
            storage: self.inner.base_storage(),
        }
    }

    pub fn delta_view(&self) -> PyNativeVectorStorage {
        PyNativeVectorStorage {
            storage: self.inner.delta_storage(),
        }
    }

    pub fn watermark(&self) -> Option<(String, i64, i64, i64)> {
        self.inner
            .watermark()
            .map(|w| (w.epoch.clone(), w.seq, w.min_rowid, w.max_rowid))
    }

    pub fn with_watermark(&self, epoch: String, seq: i64, min_rowid: i64, max_rowid: i64) -> Self {
        Self {
            inner: self.inner.with_watermark(ChangelogWatermark {
                epoch,
                seq,
                min_rowid,
                max_rowid,
            }),
        }
    }

    /// NumPy retains this frozen object as its base on clean indices. Never resize
    /// or mutate the backing storage after publication, including during GIL-free queries.
    /// Raises ValueError when delta rows or tombstones are present so stale rows are never exported.
    #[getter]
    fn __array_interface__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let vectors = self.inner.vectors().map_err(to_py_err)?;
        array_interface_dict(py, self.inner.base_len(), self.inner.dim(), vectors)
    }

    fn id_at(&self, row: usize) -> PyResult<&str> {
        self.inner
            .id_at(row)
            .map_err(to_py_err)?
            .ok_or_else(|| PyIndexError::new_err(row))
    }

    fn base_id_at(&self, row: usize) -> PyResult<&str> {
        self.inner
            .base_id_at(row)
            .ok_or_else(|| PyIndexError::new_err(row))
    }

    fn delta_id_at(&self, row: usize) -> PyResult<&str> {
        self.inner
            .delta_id_at(row)
            .ok_or_else(|| PyIndexError::new_err(row))
    }

    fn base_rowids_bytes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        rowids_to_pybytes(py, self.inner.base_rowids())
    }

    fn delta_rowids_bytes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        rowids_to_pybytes(py, self.inner.delta_rowids())
    }

    fn base_tombstones_bytes<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyBytes>>> {
        Ok(self
            .inner
            .base_tombstones_mask()
            .map(|mask| PyBytes::new_bound(py, &mask)))
    }

    /// Export only dictionary labels and compact uint32 codes for a clean index.
    /// Python handles decoding escaped metadata and falls back to SQLite for typed columns.
    fn filter_columns<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let columns = self.inner.filter_columns().map_err(to_py_err)?;
        filter_columns_to_pydict(py, columns)
    }

    fn base_filter_columns<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        filter_columns_to_pydict(py, self.inner.base_filter_columns())
    }

    fn delta_filter_columns<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        filter_columns_to_pydict(py, self.inner.delta_filter_columns())
    }

    #[pyo3(signature = (upserts, meta_updates, deletes, watermark=None))]
    fn apply_delta(
        &self,
        py: Python<'_>,
        upserts: &Bound<'_, PyAny>,
        meta_updates: &Bound<'_, PyAny>,
        deletes: &Bound<'_, PyAny>,
        watermark: Option<(String, i64, i64, i64)>,
    ) -> PyResult<Option<Self>> {
        let mut owned_upserts = Vec::new();
        for item in upserts.iter()? {
            let item = item?;
            #[allow(clippy::type_complexity)]
            let (rowid, id, blob_obj, wing_obj, room_obj, source_obj): (
                i64,
                String,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
            ) = item.extract()?;
            owned_upserts.push(OwnedUpsert {
                rowid,
                id,
                embedding_blob: extract_blob(&blob_obj)?,
                wing: extract_filter_value(&wing_obj)?,
                room: extract_filter_value(&room_obj)?,
                source_file: extract_filter_value(&source_obj)?,
            });
        }

        let mut owned_meta = Vec::new();
        for item in meta_updates.iter()? {
            let item = item?;
            let (rowid, wing_obj, room_obj, source_obj): (
                i64,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
                Bound<'_, PyAny>,
            ) = item.extract()?;
            owned_meta.push(OwnedMetaUpdate {
                rowid,
                wing: extract_filter_value(&wing_obj)?,
                room: extract_filter_value(&room_obj)?,
                source_file: extract_filter_value(&source_obj)?,
            });
        }

        let mut delete_rowids = Vec::new();
        for item in deletes.iter()? {
            delete_rowids.push(item?.extract::<i64>()?);
        }

        let wm = watermark.map(|(epoch, seq, min_rowid, max_rowid)| ChangelogWatermark {
            epoch,
            seq,
            min_rowid,
            max_rowid,
        });

        let updated = py
            .allow_threads(|| {
                let upsert_refs: Vec<UpsertRow<'_>> = owned_upserts
                    .iter()
                    .map(|u| UpsertRow {
                        rowid: u.rowid,
                        id: u.id.as_str(),
                        embedding_blob: u.embedding_blob.as_slice(),
                        wing: u.wing.as_ref(),
                        room: u.room.as_ref(),
                        source_file: u.source_file.as_ref(),
                    })
                    .collect();
                let meta_refs: Vec<MetaUpdateRow<'_>> = owned_meta
                    .iter()
                    .map(|m| MetaUpdateRow {
                        rowid: m.rowid,
                        wing: m.wing.as_ref(),
                        room: m.room.as_ref(),
                        source_file: m.source_file.as_ref(),
                    })
                    .collect();
                let delta = VectorDelta {
                    upserts: &upsert_refs,
                    meta_updates: &meta_refs,
                    deletes: &delete_rowids,
                    watermark: wm,
                };
                self.inner.apply_delta(&delta)
            })
            .map_err(to_py_err)?;

        Ok(updated.map(|inner| Self { inner }))
    }

    fn compact(&self, py: Python<'_>) -> PyResult<Self> {
        let compacted = py
            .allow_threads(|| self.inner.compact())
            .map_err(to_py_err)?;
        Ok(Self { inner: compacted })
    }

    /// Accept native-endian float32 distances from a NumPy matrix scan on a clean index.
    fn rank_distances(
        &self,
        py: Python<'_>,
        data: &[u8],
        k: usize,
    ) -> PyResult<Vec<(String, f32)>> {
        let (values, tail) = data.as_chunks::<4>();
        if !tail.is_empty() {
            return Err(PyValueError::new_err("truncated float32 distance"));
        }
        let hits = py
            .allow_threads(|| {
                self.inner
                    .rank_distances(values.iter().copied().map(f32::from_ne_bytes), k)
            })
            .map_err(to_py_err)?;
        Ok(hits.into_iter().map(|h| (h.id, h.distance)).collect())
    }

    /// Accept native-endian float32 distances for both base (skipping tombstones) and delta.
    fn rank_segment_distances(
        &self,
        py: Python<'_>,
        base_data: &[u8],
        delta_data: &[u8],
        k: usize,
    ) -> PyResult<Vec<(String, f32)>> {
        let (base_values, base_tail) = base_data.as_chunks::<4>();
        if !base_tail.is_empty() {
            return Err(PyValueError::new_err("truncated float32 distance"));
        }
        let (delta_values, delta_tail) = delta_data.as_chunks::<4>();
        if !delta_tail.is_empty() {
            return Err(PyValueError::new_err("truncated float32 distance"));
        }
        let hits = py
            .allow_threads(|| {
                self.inner.rank_segment_distances(
                    base_values.iter().copied().map(f32::from_ne_bytes),
                    delta_values.iter().copied().map(f32::from_ne_bytes),
                    k,
                )
            })
            .map_err(to_py_err)?;
        Ok(hits.into_iter().map(|h| (h.id, h.distance)).collect())
    }

    #[pyo3(signature = (query_embedding, k=10, filter_wing=None))]
    pub fn query(
        &self,
        py: Python<'_>,
        query_embedding: Vec<f32>,
        k: usize,
        filter_wing: Option<&str>,
    ) -> PyResult<Vec<QueryHit>> {
        let hits = py
            .allow_threads(|| self.inner.query(&query_embedding, k, filter_wing))
            .map_err(to_py_err)?;
        Ok(hits
            .into_iter()
            .map(|h| (h.id, h.distance, h.similarity, h.wing, h.room))
            .collect())
    }

    #[pyo3(signature = (query_embedding, k=10, filter_wing=None))]
    pub fn query_parallel(
        &self,
        py: Python<'_>,
        query_embedding: Vec<f32>,
        k: usize,
        filter_wing: Option<&str>,
    ) -> PyResult<Vec<QueryHit>> {
        let hits = py
            .allow_threads(|| self.inner.query_parallel(&query_embedding, k, filter_wing))
            .map_err(to_py_err)?;
        Ok(hits
            .into_iter()
            .map(|h| (h.id, h.distance, h.similarity, h.wing, h.room))
            .collect())
    }

    fn query_wings(
        &self,
        py: Python<'_>,
        query_embedding: Vec<f32>,
        k: usize,
        names: Vec<String>,
    ) -> PyResult<Vec<(String, f32)>> {
        let wings: Vec<_> = names.iter().map(String::as_str).collect();
        let hits = py
            .allow_threads(|| self.inner.query_wings(&query_embedding, k, &wings, true))
            .map_err(to_py_err)?;
        Ok(hits.into_iter().map(|h| (h.id, h.distance)).collect())
    }

    pub fn wing_counts(&self) -> HashMap<String, usize> {
        self.inner.wing_counts()
    }
}

#[pymodule]
fn mempalace_core_rs(_py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyNativeVectorStorage>()?;
    m.add_class::<PyNativeVectorIndex>()?;
    Ok(())
}
