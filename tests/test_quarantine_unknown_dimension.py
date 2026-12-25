"""Regression coverage for native persisted metadata with unknown dimensionality."""

import gc
import json
import pickle

import chromadb
import pytest

from mempalace.backends import chroma as backend


def close_native():
    gc.collect()
    assert backend._clear_chroma_system_cache()


def native_collection(path):
    client = chromadb.PersistentClient(path=str(path))
    collection = client.get_collection("records", embedding_function=None)
    return client, collection


def test_native_unknown_dimension_keeps_working_index_across_opens(tmp_path):
    palace = tmp_path / "palace"
    client = chromadb.PersistentClient(path=str(palace))
    collection = client.create_collection(
        "records",
        embedding_function=None,
        metadata={"hnsw:batch_size": 10, "hnsw:sync_threshold": 10},
    )
    collection.add(
        ids=[f"row-{i}" for i in range(12)],
        documents=[f"document {i}" for i in range(12)],
        embeddings=[[float(i), 1.0] for i in range(12)],
    )
    del collection, client
    close_native()
    metadata = next(palace.glob("*/index_metadata.pickle"))
    state = backend._SafePersistentDataUnpickler.load(str(metadata))
    dimension, labels = backend._persisted_metadata_fields(state)
    print(
        json.dumps(
            {
                "chromadb": chromadb.__version__,
                "native_dimension": dimension,
                "labels": len(labels),
                "total": backend._persisted_metadata_value(state, "total_elements_added"),
                "recoverable": backend._missing_dimensionality_appears_recoverable(
                    state, labels, str(metadata.parent)
                ),
            }
        )
    )
    assert dimension is None, "native runtime did not produce the reported shape"
    assert labels
    for _ in range(2):
        client, collection = native_collection(palace)
        assert collection.count() == 12
        assert collection.query(query_embeddings=[[3.0, 1.0]], n_results=1)["ids"] == [["row-3"]]
        del collection, client
        close_native()
        before = metadata.read_bytes()
        assert backend.quarantine_invalid_hnsw_metadata(str(palace), require_replay=True) == []
        assert metadata.read_bytes() == before
        assert not list(palace.glob("*.corrupt-*"))


@pytest.mark.parametrize("dimension", [0, -1, True, "unknown", 1.5])
def test_explicit_invalid_dimensions_still_refuse_unproven_replay(tmp_path, monkeypatch, dimension):
    monkeypatch.setattr(backend, "_unreplayable_embedding_count", lambda *_: None)
    segment = tmp_path / "11111111-2222-3333-4444-555555555555"
    segment.mkdir()
    metadata = segment / "index_metadata.pickle"
    metadata.write_bytes(pickle.dumps({"dimensionality": dimension, "id_to_label": {"a": 1}}))
    before = metadata.read_bytes()
    with pytest.raises(backend.HNSWReplayIncompleteError):
        backend.quarantine_invalid_hnsw_metadata(str(tmp_path), require_replay=True)
    assert metadata.read_bytes() == before
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_unreadable_metadata_still_refuses_unproven_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "_unreplayable_embedding_count", lambda *_: None)
    segment = tmp_path / "11111111-2222-3333-4444-555555555555"
    segment.mkdir()
    metadata = segment / "index_metadata.pickle"
    metadata.write_bytes(b"invalid pickle opcode!")
    before = metadata.read_bytes()
    with pytest.raises(backend.HNSWReplayIncompleteError):
        backend.quarantine_invalid_hnsw_metadata(str(tmp_path), require_replay=True)
    assert metadata.read_bytes() == before
    assert not list(tmp_path.glob("*.corrupt-*"))
