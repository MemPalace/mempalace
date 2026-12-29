"""Recovery of tiny label allocation races without orphaning HNSW hits."""

import gc
import pickle
import sys

import chromadb
import pytest

from mempalace.backends import _hnsw_collisions as collisions, chroma as backend


def maps(count=30_000, labels=(7, 8, 9)):
    reverse = {i: str(i) for i in range(1, count + 1)}
    forward = {v: k for k, v in reverse.items()}
    forward.update({f"extra-{label}": label for label in labels})
    return dict(
        dimensionality=None,
        id_to_label=forward,
        label_to_id=reverse,
        total_elements_added=count + 50,
        id_to_seq_id={},
        max_seq_id=None,
    )


def test_prune_preserves_monotonic_counter_and_drops_both_claimants():
    state = maps()
    assert collisions.prune_collisions(state) == {i: [str(i), f"extra-{i}"] for i in (7, 8, 9)}
    assert state["total_elements_added"] == 30_050
    assert len(state["id_to_label"]) == 29_997
    assert {v: k for k, v in state["id_to_label"].items()} == state["label_to_id"]


@pytest.mark.parametrize("count,labels", [(9999, (7,)), (100_000, range(1, 10)), (30000, (1, 3))])
def test_rejects_threshold_and_scattered_collisions(count, labels):
    assert collisions.prune_collisions(maps(count, labels)) is None


@pytest.mark.parametrize(
    "fault", ["counter", "reverse", "missing", "triple", "bool", "legacy", "dimension"]
)
def test_rejects_other_damage(fault):
    state = maps()
    if fault == "counter":
        state["total_elements_added"] = 29_999
    elif fault == "reverse":
        state["label_to_id"][5] = "4"
    elif fault == "missing":
        state["id_to_label"]["extra-7"] = 100_000
    elif fault == "triple":
        state["id_to_label"]["extra-8"] = 7
    elif fault == "bool":
        state["id_to_label"]["1"] = True
    elif fault == "legacy":
        state["id_to_seq_id"]["7"] = 12
    else:
        state["dimensionality"] = 1
    assert collisions.prune_collisions(state) is None


@pytest.fixture(scope="module")
def native(tmp_path_factory):
    if sys.platform != "linux":
        pytest.skip("atomic directory exchange requires Linux")
    palace = tmp_path_factory.mktemp("native")
    client = chromadb.PersistentClient(path=str(palace))
    collection = client.create_collection(
        "records",
        embedding_function=None,
        metadata={"hnsw:batch_size": 100, "hnsw:sync_threshold": 1000},
    )
    for start in range(0, 11000, 1000):
        rows = range(start, start + 1000)
        collection.add(ids=[f"row-{i}" for i in rows], embeddings=[[float(i), 1.0] for i in rows])
    del collection, client
    gc.collect()
    assert backend._clear_chroma_system_cache()
    meta = next(palace.glob("*/index_metadata.pickle"))
    state = backend._SafePersistentDataUnpickler.load(str(meta))
    state["id_to_label"]["other-wing"] = state["id_to_label"]["row-3"]
    meta.write_bytes(pickle.dumps(state, protocol=3))
    return palace


@pytest.fixture
def damaged(native, tmp_path, monkeypatch):
    import shutil

    palace = tmp_path / "palace"
    shutil.copytree(native, palace)
    monkeypatch.setattr(backend, "_HNSW_METADATA_STABILITY_DELAY_SECONDS", 0)
    monkeypatch.setattr(backend, "_unreplayable_embedding_count", lambda *_: 1)
    return palace


def test_native_recovery_preserves_search_and_original(damaged, caplog):
    meta = next(damaged.glob("*/index_metadata.pickle"))
    original = meta.read_bytes()
    assert backend._refused_open_reason(str(damaged))
    assert meta.read_bytes() == original
    assert backend._quarantine_hnsw_under_palace_lock(str(damaged))
    (backup,) = damaged.glob(".*.collision-*")
    assert (backup / meta.name).read_bytes() == original
    assert "other-wing" in caplog.text and "row-3" in caplog.text
    state = backend._SafePersistentDataUnpickler.load(str(meta))
    assert not {"row-3", "other-wing"}.intersection(state["id_to_label"])
    assert backend._refused_open_reason(str(damaged)) is None
    client = chromadb.PersistentClient(path=str(damaged))
    collection = client.get_collection("records", embedding_function=None)
    try:
        assert collection.count() == 11000
        hits = collection.query(query_embeddings=[[3.0, 1.0]], n_results=5)["ids"][0]
        assert set(hits[:2]) == {"row-2", "row-4"}
        assert "row-3" not in hits
        collection.upsert(ids=["row-3"], embeddings=[[3.0, 1.0]])
        assert collection.query(query_embeddings=[[3.0, 1.0]], n_results=1)["ids"] == [["row-3"]]
    finally:
        del collection, client
        gc.collect()
        assert backend._clear_chroma_system_cache()


@pytest.mark.parametrize(
    "fault", ["held", "late_holder", "copy", "header", "orphan", "links", "rewrite"]
)
def test_failed_repair_never_publishes_partial_files(damaged, monkeypatch, fault):
    meta = next(damaged.glob("*/index_metadata.pickle"))
    segment = meta.parent
    if fault == "header":
        (segment / "header.bin").write_bytes(b"invalid")
    elif fault == "orphan":
        state = backend._SafePersistentDataUnpickler.load(str(meta))
        del state["label_to_id"][state["id_to_label"].pop("row-5")]
        meta.write_bytes(pickle.dumps(state))
    elif fault == "copy":

        def fail(*args):
            raise OSError("disk full")

        monkeypatch.setattr(collisions.shutil, "copy2", fail)
    elif fault == "links":
        links = segment / "link_lists.bin"
        links.write_bytes(links.read_bytes()[:-1])
    elif fault == "rewrite":
        real_snapshot = backend._hnsw_metadata_snapshot
        snapshots = iter(
            [real_snapshot(str(meta)), (backend._stat_signature(str(meta)), "different")]
        )
        monkeypatch.setattr(backend, "_hnsw_metadata_snapshot", lambda *_: next(snapshots))
    elif fault == "late_holder":
        held = iter([False, True])
        monkeypatch.setattr(backend, "_segment_is_held", lambda *_: next(held))
    else:
        monkeypatch.setattr(backend, "_segment_is_held", lambda *_: True)
    before = {f: f.read_bytes() for f in segment.iterdir()}
    if fault == "held":
        assert backend.quarantine_invalid_hnsw_metadata(str(damaged), require_replay=True) == []
    else:
        with pytest.raises(backend.HNSWReplayIncompleteError):
            backend.quarantine_invalid_hnsw_metadata(str(damaged), require_replay=True)
    assert before == {f: f.read_bytes() for f in segment.iterdir()}
    assert not list(damaged.glob(".*.collision-*"))
