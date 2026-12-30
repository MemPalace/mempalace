// pyo3 0.22's #[pymethods] wrappers convert each PyResult into itself;
// the lint fires on that generated code, not on anything written here.
#![allow(clippy::useless_conversion)]

use mempalace_core::{MemPalaceError, VectorIndex};
use pyo3::exceptions::{PyIOError, PyIndexError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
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

#[pyclass(name = "NativeVectorIndex", frozen)]
pub struct PyNativeVectorIndex {
    inner: VectorIndex,
}

/// One query hit as Python sees it: (id, distance, similarity, wing, room).
type QueryHit = (String, f32, f32, Option<String>, Option<String>);

#[pymethods]
impl PyNativeVectorIndex {
    #[staticmethod]
    #[pyo3(signature = (db_path, collection_name=None))]
    pub fn load_from_sqlite(
        py: Python<'_>,
        db_path: &str,
        collection_name: Option<&str>,
    ) -> PyResult<Self> {
        let index = py
            .allow_threads(|| VectorIndex::load_from_sqlite(db_path, collection_name))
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

    /// NumPy retains this frozen object as its base. Never resize or mutate
    /// the backing storage after publication, including during GIL-free queries.
    #[getter]
    fn __array_interface__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let info = PyDict::new_bound(py);
        info.set_item("version", 3)?;
        info.set_item("shape", (self.len(), self.dim()))?;
        info.set_item(
            "typestr",
            if cfg!(target_endian = "little") {
                "<f4"
            } else {
                ">f4"
            },
        )?;
        info.set_item("data", (self.inner.vectors().as_ptr() as usize, true))?;
        Ok(info)
    }

    fn id_at(&self, row: usize) -> PyResult<&str> {
        self.inner
            .id_at(row)
            .ok_or_else(|| PyIndexError::new_err(row))
    }

    /// Export only dictionary labels and compact uint32 codes. Python handles
    /// decoding escaped metadata and falls back to SQLite for typed columns.
    fn filter_columns<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let result = PyDict::new_bound(py);
        for (key, column) in self.inner.filter_columns() {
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

    /// Accept native-endian float32 distances from a NumPy matrix scan.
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
    m.add_class::<PyNativeVectorIndex>()?;
    Ok(())
}
