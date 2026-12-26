"""A palace whose damaged HNSW index is refused must still answer, and say why.

The pre-open pass refuses to open a damaged segment that Chroma's queue cannot
rebuild. The drawers stay readable in ``chroma.sqlite3``, so every search falls
back to keywords and names the repair, and the health probe reports the damage.
"""

import os
import shutil
import sqlite3
import sys
from contextlib import closing

import pytest

from mempalace import cli
from mempalace.backends import PalaceRef, chroma
from mempalace.backends.chroma import (
    REBUILD_FROM_SQLITE_COMMAND,
    ChromaBackend,
    HNSWReplayIncompleteError,
    hnsw_capacity_status,
)
from mempalace.layers import Layer2, Layer3
from mempalace.searcher import search_memories
from tests.test_hnsw_recovery_public import corrupt, disable_purge

DAMAGE = ["links", "stale", "invalid"]


def _add_drawers(palace, count, collection_name="mempalace_drawers"):
    """Write ``count`` drawers with explicit vectors and return the VECTOR segment id."""
    backend = ChromaBackend()
    try:
        collection = backend.get_collection(
            palace=PalaceRef(id=str(palace), local_path=str(palace)),
            collection_name=collection_name,
            create=True,
            options={"caller_vectors": True, "sync_threshold": 20, "batch_size": 10},
        )
        for start in range(0, count, 10):
            ids = range(start, start + 10)
            collection.add(
                ids=[f"d{i}" for i in ids],
                documents=[f"document {i}" for i in ids],
                metadatas=[{"wing": "odd" if i % 2 else "even", "room": "r"} for i in ids],
                embeddings=[[float(i), 1.0, 0.0, 1.0] for i in ids],
            )
    finally:
        backend.close()
    return chroma._vector_segment_id(str(palace), collection_name)


@pytest.fixture(scope="module")
def flushed_palace(tmp_path_factory):
    """50 drawers, flushed, with the queue purged behind the flush."""
    palace = tmp_path_factory.mktemp("flushed") / "palace"
    segment = _add_drawers(palace, 50)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        assert conn.execute("SELECT count(*) FROM embeddings_queue").fetchone()[0] < 50
    return palace, segment


@pytest.fixture(scope="module")
def replayable_palace(tmp_path_factory):
    """50 drawers, flushed, with every write still in the queue."""
    palace = tmp_path_factory.mktemp("replayable") / "palace"
    _add_drawers(palace, 0)
    disable_purge(palace)
    return palace, _add_drawers(palace, 50)


def _copy(source, tmp_path):
    palace, segment = source
    shutil.copytree(palace, tmp_path / "palace")
    return tmp_path / "palace", segment


@pytest.fixture
def palace(flushed_palace, tmp_path):
    return _copy(flushed_palace, tmp_path)


def _damage(palace, segment, kind):
    if kind == "links":
        data_size = (palace / segment / "data_level0.bin").stat().st_size
        os.truncate(palace / segment / "link_lists.bin", data_size * 25)
    else:
        corrupt(palace, segment, kind)


def _segment_bytes(palace, segment):
    return {p.name: p.read_bytes() for p in (palace / segment).iterdir()}


def test_healthy_palace_is_not_reported(palace):
    path, _segment = palace
    status = hnsw_capacity_status(str(path))
    assert (status["status"], status["hnsw_count"]) == ("ok", 40)


@pytest.mark.parametrize("kind", DAMAGE)
def test_probe_reports_an_index_the_open_would_refuse(palace, kind):
    path, segment = palace
    _damage(path, segment, kind)
    before = _segment_bytes(path, segment)

    status = hnsw_capacity_status(str(path))

    assert status["diverged"] is True and status["status"] == "diverged"
    assert segment in status["message"]
    assert REBUILD_FROM_SQLITE_COMMAND in status["message"]
    with pytest.raises(HNSWReplayIncompleteError):
        ChromaBackend.make_client(str(path))
    assert _segment_bytes(path, segment) == before


@pytest.mark.parametrize("kind", DAMAGE)
def test_probe_does_not_report_damage_the_open_heals(replayable_palace, tmp_path, kind):
    path, segment = _copy(replayable_palace, tmp_path)
    _damage(path, segment, kind)

    assert hnsw_capacity_status(str(path))["diverged"] is False
    ChromaBackend._prepare_palace_for_open(str(path))
    assert not (path / segment).exists()


def test_damage_in_another_collection_blocks_the_drawers_too(palace):
    path, drawers_segment = palace
    closets_segment = _add_drawers(path, 50, "mempalace_closets")
    assert closets_segment != drawers_segment
    assert hnsw_capacity_status(str(path))["diverged"] is False

    _damage(path, closets_segment, "links")

    status = hnsw_capacity_status(str(path))
    assert status["diverged"] is True
    assert closets_segment in status["message"]


def test_cached_verdict_notices_damage_and_recovery(palace):
    path, segment = palace
    links = path / segment / "link_lists.bin"
    original = links.read_bytes()
    assert hnsw_capacity_status(str(path))["diverged"] is False

    _damage(path, segment, "links")
    assert hnsw_capacity_status(str(path))["diverged"] is True

    links.write_bytes(original)
    assert hnsw_capacity_status(str(path))["diverged"] is False


def test_unchanged_segment_is_unpickled_once(palace, monkeypatch):
    path, _segment = palace
    loads = []
    load = chroma._SafePersistentDataUnpickler.load
    monkeypatch.setattr(
        chroma._SafePersistentDataUnpickler,
        "load",
        lambda meta_path: loads.append(meta_path) or load(meta_path),
    )
    for tick in range(3):
        os.utime(path / "chroma.sqlite3", (tick + 1, tick + 1))  # a write without a flush
        assert hnsw_capacity_status(str(path))["hnsw_count"] == 40
    assert len(loads) == 1


def test_flush_in_progress_is_not_reported_as_damage(palace, monkeypatch):
    path, segment = palace
    meta = path / segment / "index_metadata.pickle"
    complete = meta.read_bytes()
    corrupt(path, segment, "stale")
    # The writer finishes its pickle while the probe waits.
    monkeypatch.setattr(chroma.time, "sleep", lambda _seconds: meta.write_bytes(complete))

    assert hnsw_capacity_status(str(path))["diverged"] is False


@pytest.mark.parametrize("strategy", ["vector", "union", "lexical"])
def test_library_search_answers_from_keywords(palace, strategy):
    path, segment = palace
    _damage(path, segment, "links")
    before = _segment_bytes(path, segment)

    result = search_memories(
        "document 17", str(path), wing="odd", n_results=3, candidate_strategy=strategy
    )

    assert "error" not in result
    assert result["results"][0]["text"] == "document 17"
    assert {hit["wing"] for hit in result["results"]} == {"odd"}
    assert result["vector_disabled"] is True
    assert segment in result["vector_disabled_reason"]
    assert REBUILD_FROM_SQLITE_COMMAND in result["hint"]
    assert _segment_bytes(path, segment) == before


def test_unexpected_open_error_is_not_a_missing_palace(palace, monkeypatch):
    path, _segment = palace

    def fail(*args, **kwargs):
        raise OSError("disk unplugged")

    monkeypatch.setattr("mempalace.searcher.get_collection", fail)
    result = search_memories("document", str(path))
    assert result["error"] == "Could not open the palace"
    assert result["details"] == "disk unplugged"


def test_cli_search_prints_keyword_hits_and_the_repair(palace, monkeypatch, capsys):
    path, segment = palace
    _damage(path, segment, "links")
    monkeypatch.setattr(sys, "argv", ["mempalace", "--palace", str(path), "search", "document 17"])
    cli.main()
    out = capsys.readouterr().out
    assert "document 17" in out
    assert "vector search disabled" in out and REBUILD_FROM_SQLITE_COMMAND in out


@pytest.mark.parametrize("mode", ["projects", "convos"])
def test_cli_mine_names_the_repair_without_a_traceback(palace, tmp_path, monkeypatch, capsys, mode):
    path, segment = palace
    _damage(path, segment, "links")
    before = _segment_bytes(path, segment)
    source = tmp_path / "source"
    source.mkdir()
    (source / "chat.md").write_text(
        "> How is the pump rated?\nThe pump seal is rated for nine bar.\n\n" * 5, encoding="utf-8"
    )
    monkeypatch.setattr(
        sys, "argv", ["mempalace", "--palace", str(path), "mine", str(source), "--mode", mode]
    )
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    err = capsys.readouterr().err
    assert exit_info.value.code == 1
    assert segment in err and REBUILD_FROM_SQLITE_COMMAND in err
    assert "Traceback" not in err
    assert _segment_bytes(path, segment) == before


def test_memory_stack_search_answers_from_keywords(palace, capsys):
    path, segment = palace
    _damage(path, segment, "links")
    layer = Layer3(str(path))

    text = layer.search("document 17", wing="odd", n_results=2)
    assert "document 17" in text and "odd/" in text
    assert "Keyword matches only" in text and REBUILD_FROM_SQLITE_COMMAND in text

    hits = layer.search_raw("document 17", n_results=2)
    assert hits[0]["text"] == "document 17" and hits[0]["similarity"] is None
    assert "Keyword matches only" in capsys.readouterr().err

    recalled = Layer2(str(path)).retrieve(wing="odd")
    assert "No palace found" not in recalled and REBUILD_FROM_SQLITE_COMMAND in recalled


def test_memory_stack_search_survives_a_failed_vector_query(palace, monkeypatch, capsys):
    path, _segment = palace

    class BrokenIndex:
        metadata = {}

        def query(self, **kwargs):
            raise RuntimeError("Error executing plan: Error finding id")

    monkeypatch.setattr("mempalace.layers._open_for_read", lambda _path: BrokenIndex())
    layer = Layer3(str(path))
    assert "document 17" in layer.search("document 17", wing="odd")
    assert layer.search_raw("document 17", wing="odd")[0]["text"] == "document 17"
    assert "Keyword matches only" in capsys.readouterr().err
