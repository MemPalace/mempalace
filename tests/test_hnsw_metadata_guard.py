"""Regression tests for structurally corrupt HNSW index metadata pickles."""

import pickle
import struct

import pytest

from mempalace.backends.chroma import (
    _hnsw_metadata_marker_intact,
    _load_hnsw_metadata_stable,
    _SafePersistentDataUnpickler,
)


def _corrupt_pickle(path, memo_index):
    ids = {f"drawer_example_{i:06d}": i for i in range(500)}
    data = pickle.dumps({"id_to_label": ids}, protocol=3)
    at = data.index(b"X\x15\x00\x00\x00drawer_example_", len(data) // 2)
    data = data[:at] + b"r" + struct.pack("<I", memo_index) + data[at:]
    path.write_bytes(data)
    return len(data)


def test_marker_rejects_memo_index_beyond_file_size(tmp_path):
    path = tmp_path / "index_metadata.pickle"
    _corrupt_pickle(path, 1919252321)

    assert _hnsw_metadata_marker_intact(str(tmp_path)) is False


def test_loader_rejects_memo_index_beyond_file_size(tmp_path):
    path = tmp_path / "index_metadata.pickle"
    data_size = _corrupt_pickle(path, 0)
    _corrupt_pickle(path, data_size + 1024)

    with pytest.raises(pickle.UnpicklingError):
        _SafePersistentDataUnpickler.load(str(path))


def test_marker_accepts_a_valid_pickle(tmp_path):
    path = tmp_path / "index_metadata.pickle"
    path.write_bytes(pickle.dumps({"id_to_label": {"drawer_1": 1}}, protocol=3))

    assert _hnsw_metadata_marker_intact(str(tmp_path)) is True


def test_stable_loader_treats_truncated_pickle_as_transient_not_corrupt(tmp_path):
    path = tmp_path / "index_metadata.pickle"
    full = pickle.dumps({"id_to_label": {"drawer_1": 1}}, protocol=3)
    # Strip the trailing STOP byte to simulate an in-flight / truncated persist.
    path.write_bytes(full[:-1])

    outcome, value = _load_hnsw_metadata_stable(str(path), sleep=lambda _s: None)
    assert outcome == "transient"
    assert value is None


def test_stable_loader_still_marks_impossible_memo_index_as_corrupt(tmp_path):
    path = tmp_path / "index_metadata.pickle"
    data_size = _corrupt_pickle(path, 0)
    _corrupt_pickle(path, data_size + 1024)

    outcome, reason = _load_hnsw_metadata_stable(str(path), sleep=lambda _s: None)
    assert outcome == "corrupt"
    assert reason is not None
