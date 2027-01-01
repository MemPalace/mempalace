use crate::storage::reserve_snapshot;
use crate::MemPalaceError;
use rusqlite::types::ValueRef;
use std::collections::HashMap;
use std::sync::Arc;

/// Compact bitset for tombstoned base slots (or non-text filter rows).
/// Allocates zero heap memory while `count == 0`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct TombstoneBits {
    words: Vec<u64>,
    len: usize,
    count: usize,
}

impl TombstoneBits {
    pub(crate) fn new(len: usize) -> Self {
        Self {
            words: Vec::new(),
            len,
            count: 0,
        }
    }

    #[inline]
    pub(crate) fn count(&self) -> usize {
        self.count
    }

    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.count == 0
    }

    #[inline]
    pub(crate) fn all_dead(&self) -> bool {
        self.count == self.len
    }

    #[inline]
    pub(crate) fn is_dead(&self, idx: usize) -> bool {
        debug_assert!(idx < self.len);
        if self.count == 0 {
            return false;
        }
        (self.words[idx >> 6] & (1u64 << (idx & 63))) != 0
    }

    pub(crate) fn mark_dead(&mut self, idx: usize) -> bool {
        debug_assert!(idx < self.len);
        let word_idx = idx >> 6;
        if self.words.is_empty() {
            self.words.resize(self.len.div_ceil(64), 0);
        }
        let mask = 1u64 << (idx & 63);
        let word = &mut self.words[word_idx];
        if (*word & mask) != 0 {
            return false;
        }
        *word |= mask;
        self.count += 1;
        true
    }

    pub(crate) fn clear(&mut self, idx: usize) -> bool {
        debug_assert!(idx < self.len);
        if self.count == 0 {
            return false;
        }
        let mask = 1u64 << (idx & 63);
        let word = &mut self.words[idx >> 6];
        if (*word & mask) == 0 {
            return false;
        }
        *word &= !mask;
        self.count -= 1;
        true
    }

    pub(crate) fn push_live(&mut self) {
        self.len += 1;
        if !self.words.is_empty() {
            let needed = self.len.div_ceil(64);
            if self.words.len() < needed {
                self.words.resize(needed, 0);
            }
        }
    }

    pub(crate) fn push_dead(&mut self) {
        let idx = self.len;
        self.push_live();
        self.mark_dead(idx);
    }

    pub(crate) fn to_byte_mask(&self) -> Vec<u8> {
        let mut mask = vec![0u8; self.len];
        if self.count == 0 {
            return mask;
        }
        for (idx, slot) in mask.iter_mut().enumerate() {
            if self.is_dead(idx) {
                *slot = 1;
            }
        }
        mask
    }
}

/// Borrowed facet value preserving exact SQLite NULL vs TEXT vs non-TEXT distinction.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FilterValue<'a> {
    Null,
    Text(&'a str),
    NonText,
}

/// Owned facet value for cross-boundary extraction before GIL-free delta application.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum OwnedFilterValue {
    Null,
    Text(String),
    NonText,
}

impl OwnedFilterValue {
    pub fn as_ref(&self) -> FilterValue<'_> {
        match self {
            Self::Null => FilterValue::Null,
            Self::Text(s) => FilterValue::Text(s.as_str()),
            Self::NonText => FilterValue::NonText,
        }
    }
}

/// Compact filter values in vector row order. Zero denotes a missing or non-text label.
/// Non-text values need SQLite's typed comparisons in the Python fallback.
#[derive(Clone, Default)]
pub struct FilterColumn {
    labels: Vec<Arc<str>>,
    by_name: HashMap<Arc<str>, u32>,
    codes: Vec<u32>,
    non_text: TombstoneBits,
}

impl FilterColumn {
    pub(crate) fn reserve_codes(&mut self, count: usize) -> Result<(), MemPalaceError> {
        reserve_snapshot(&mut self.codes, count)
    }

    fn intern(&mut self, label: &str) -> Result<u32, MemPalaceError> {
        if let Some(&code) = self.by_name.get(label) {
            Ok(code)
        } else {
            let code = u32::try_from(self.labels.len() + 1)
                .map_err(|_| MemPalaceError::InvalidArgument("too many labels".into()))?;
            let name: Arc<str> = label.into();
            self.labels.push(name.clone());
            self.by_name.insert(name, code);
            Ok(code)
        }
    }

    pub(crate) fn insert_sql(&mut self, value: ValueRef<'_>) -> Result<(), MemPalaceError> {
        match value {
            ValueRef::Null => self.push_value(FilterValue::Null),
            ValueRef::Text(_) => self.push_value(FilterValue::Text(value.as_str()?)),
            _ => self.push_value(FilterValue::NonText),
        }
    }

    pub(crate) fn push_value(&mut self, value: FilterValue<'_>) -> Result<(), MemPalaceError> {
        match value {
            FilterValue::Null => {
                self.codes.push(0);
                self.non_text.push_live();
            }
            FilterValue::Text(label) => {
                let code = self.intern(label)?;
                self.codes.push(code);
                self.non_text.push_live();
            }
            FilterValue::NonText => {
                self.codes.push(0);
                self.non_text.push_dead();
            }
        }
        Ok(())
    }

    pub(crate) fn value_at(&self, row: usize) -> FilterValue<'_> {
        if self.non_text.is_dead(row) {
            FilterValue::NonText
        } else {
            match self.codes[row] {
                0 => FilterValue::Null,
                code => FilterValue::Text(self.labels[code as usize - 1].as_ref()),
            }
        }
    }

    #[inline]
    pub(crate) fn matches_value(&self, row: usize, value: FilterValue<'_>) -> bool {
        self.value_at(row) == value
    }

    pub(crate) fn set_value(
        &mut self,
        row: usize,
        value: FilterValue<'_>,
    ) -> Result<(), MemPalaceError> {
        self.non_text.clear(row);
        match value {
            FilterValue::Null => {
                self.codes[row] = 0;
            }
            FilterValue::Text(label) => {
                let code = self.intern(label)?;
                self.codes[row] = code;
            }
            FilterValue::NonText => {
                self.codes[row] = 0;
                self.non_text.mark_dead(row);
            }
        }
        Ok(())
    }

    #[inline]
    pub(crate) fn get(&self, row: usize) -> Option<&str> {
        let code = self.codes[row];
        (code != 0).then(|| self.labels[code as usize - 1].as_ref())
    }

    #[inline]
    pub(crate) fn has_non_text(&self) -> bool {
        !self.non_text.is_empty()
    }

    pub fn text_labels(&self) -> Option<&[Arc<str>]> {
        (!self.has_non_text()).then_some(&self.labels)
    }

    pub fn codes(&self) -> &[u32] {
        &self.codes
    }

    pub(crate) fn build_allowed(&self, names: &[&str]) -> Option<Vec<bool>> {
        let mut allowed = vec![false; self.labels.len() + 1];
        let mut any = false;
        for name in names {
            if let Some(&id) = self.by_name.get(*name) {
                allowed[id as usize] = true;
                any = true;
            }
        }
        any.then_some(allowed)
    }
}
