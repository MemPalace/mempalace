use crate::storage::VectorStorage;
use crate::MemPalaceError;

#[inline(always)]
pub(crate) fn dot_product(a: &[f32], b: &[f32]) -> f32 {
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
pub(crate) fn l2_norm(v: &[f32]) -> f32 {
    let mut sum = 0.0f32;
    for x in v {
        sum += x * x;
    }
    sum.sqrt()
}

// Every finite f32 product and norm fits in f64, including subnormal inputs.
// Keep ordinary embeddings on the f32 path; recompute unsafe intermediates.
pub(crate) fn cosine_wide(a: &[f32], b: &[f32]) -> f32 {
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

#[inline(always)]
pub(crate) fn cosine_distance(vector: &[f32], norm: f32, query_vec: &[f32], q_norm: f32) -> f32 {
    let dot = dot_product(vector, query_vec);
    let denom = norm * q_norm;
    let cos = if dot.is_finite() && denom.is_normal() && denom > 0.0 {
        (dot / denom).clamp(-1.0, 1.0)
    } else {
        cosine_wide(vector, query_vec)
    };
    1.0 - cos
}

#[inline]
fn validate_blob_chunks<'a>(
    blob: &'a [u8],
    dim: usize,
    doc_id: &str,
) -> Result<&'a [[u8; 4]], MemPalaceError> {
    let expected_bytes = dim
        .checked_mul(std::mem::size_of::<f32>())
        .ok_or_else(|| MemPalaceError::InvalidArgument("dimension overflow".into()))?;
    if dim == 0 || blob.len() != expected_bytes {
        return Err(MemPalaceError::InvalidArgument(format!(
            "invalid embedding length for document {doc_id}"
        )));
    }
    let (chunks, tail) = blob.as_chunks::<4>();
    debug_assert!(tail.is_empty());
    Ok(chunks)
}

/// Decode a little-endian float32 embedding blob into an owned vector and validate finiteness.
#[inline]
pub(crate) fn decode_vector_le(
    blob: &[u8],
    dim: usize,
    doc_id: &str,
) -> Result<Vec<f32>, MemPalaceError> {
    let chunks = validate_blob_chunks(blob, dim, doc_id)?;
    let mut vector = Vec::with_capacity(dim);
    for &chunk in chunks {
        let value = f32::from_le_bytes(chunk);
        if !value.is_finite() {
            return Err(MemPalaceError::InvalidArgument(format!(
                "non-finite embedding for document {doc_id}"
            )));
        }
        vector.push(value);
    }
    Ok(vector)
}

/// Decode a little-endian float32 embedding blob directly into contiguous storage.
#[inline]
pub(crate) fn decode_vector_le_into<'a>(
    blob: &[u8],
    dim: usize,
    doc_id: &str,
    storage: &'a mut VectorStorage,
    start: usize,
) -> Result<&'a [f32], MemPalaceError> {
    let chunks = validate_blob_chunks(blob, dim, doc_id)?;
    let vector = storage.write_row(start, chunks.iter().copied().map(f32::from_le_bytes));
    if !vector.iter().all(|value| value.is_finite()) {
        return Err(MemPalaceError::InvalidArgument(format!(
            "non-finite embedding for document {doc_id}"
        )));
    }
    Ok(vector)
}
