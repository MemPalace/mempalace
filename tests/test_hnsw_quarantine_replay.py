"""Quarantine must not leave a short vector index reported as healthy (#2510).

Chroma rebuilds a renamed HNSW segment by replaying ``embeddings_queue``, and
purges that queue up to the flushed watermark. Vectors the old segment had
already flushed are therefore missing from the replacement while
``collection.count()`` still reports the full total.
"""

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from mempalace.backends.chroma import (
    _DRIFT_SUFFIX,
    _HNSW_LINK_TO_DATA_MAX_RATIO,
    _QUARANTINE_LEDGER_FILENAME,
    _unreplayable_embedding_count,
    hnsw_capacity_status,
    quarantine_invalid_hnsw_metadata,
    quarantine_stale_hnsw,
    reset_hnsw_capacity_cache,
)

COLLECTION_NAME = "mempalace_drawers"
COLLECTION_ID = "c0000000-0000-0000-0000-000000000001"
VECTOR_SEGMENT = "11111111-2222-3333-4444-555555555555"
METADATA_SEGMENT = "99999999-8888-7777-6666-555555555555"


@pytest.fixture(autouse=True)
def _fresh_capacity_cache():
    reset_hnsw_capacity_cache()
    yield
    reset_hnsw_capacity_cache()


def _make_palace(tmp_path: Path, *, embedded: int, queued_from: int | None) -> Path:
    """Palace whose sqlite holds ``embedded`` rows and a queue starting at ``queued_from``.

    ``queued_from=None`` leaves the queue empty; ``queued_from=1`` keeps every
    row replayable, which is what a never-flushed index looks like.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    conn = sqlite3.connect(palace / "chroma.sqlite3")
    conn.executescript(
        """
        CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE segments (id TEXT PRIMARY KEY, scope TEXT, collection TEXT);
        CREATE TABLE embeddings (
            id INTEGER PRIMARY KEY, segment_id TEXT, embedding_id TEXT, seq_id
        );
        CREATE TABLE embeddings_queue (seq_id INTEGER PRIMARY KEY, topic TEXT, id TEXT,
            operation INTEGER, vector BLOB);
        """
    )
    conn.execute("INSERT INTO collections VALUES (?, ?)", (COLLECTION_ID, COLLECTION_NAME))
    conn.executemany(
        "INSERT INTO segments VALUES (?, ?, ?)",
        [
            (VECTOR_SEGMENT, "VECTOR", COLLECTION_ID),
            (METADATA_SEGMENT, "METADATA", COLLECTION_ID),
        ],
    )
    conn.executemany(
        "INSERT INTO embeddings (segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
        [(METADATA_SEGMENT, f"d{seq}", seq) for seq in range(1, embedded + 1)],
    )
    if queued_from is not None:
        conn.executemany(
            "INSERT INTO embeddings_queue VALUES (?, ?, ?, 0, ?)",
            [
                (seq, f"persistent://default/default/{COLLECTION_ID}", f"d{seq}", b"\x00" * 16)
                for seq in range(queued_from, embedded + 1)
            ],
        )
    conn.commit()
    conn.close()
    return palace


def _write_bloated_segment(palace: Path, name: str = VECTOR_SEGMENT) -> Path:
    """Segment the payload-ratio check quarantines regardless of mtime."""
    seg_dir = palace / name
    seg_dir.mkdir()
    (seg_dir / "data_level0.bin").write_bytes(b"\0" * 100)
    (seg_dir / "link_lists.bin").write_bytes(b"\0" * int(100 * (_HNSW_LINK_TO_DATA_MAX_RATIO + 1)))
    (seg_dir / "index_metadata.pickle").write_bytes(b"\x80" + b"x" * 16 + b"\x2e")
    return seg_dir


def _ledger(palace: Path) -> dict:
    ledger_path = palace / _QUARANTINE_LEDGER_FILENAME
    if not ledger_path.exists():
        return {}
    return json.loads(ledger_path.read_text(encoding="utf-8"))


def test_purged_queue_counts_flushed_rows_as_unreplayable(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)

    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 40


def test_empty_queue_counts_every_row_as_unreplayable(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=None)

    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 50


def test_queue_gap_is_not_hidden_by_an_older_retained_row(tmp_path):
    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("DELETE FROM embeddings_queue WHERE id = 'd2'")
    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 1


@pytest.mark.parametrize(
    "operation, vector, expected",
    [(1, None, 1), (1, b"vector", None), (2, b"vector", 0), (99, b"vector", None)],
)
def test_replay_respects_deletion_and_operation_semantics(tmp_path, operation, vector, expected):
    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        topic = f"persistent://default/default/{COLLECTION_ID}"
        conn.execute("INSERT INTO embeddings_queue VALUES (6, ?, 'd2', 3, NULL)", (topic,))
        conn.execute(
            "INSERT INTO embeddings_queue VALUES (7, ?, 'd2', ?, ?)", (topic, operation, vector)
        )
        conn.execute("UPDATE embeddings SET seq_id=7 WHERE embedding_id='d2'")
    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == expected


def test_foreign_collection_vector_does_not_supply_missing_payload(tmp_path):
    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute(
            "UPDATE embeddings_queue SET topic='persistent://default/default/other' WHERE id='d2'"
        )
    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 1


@pytest.mark.parametrize("missing", [None, b"", "not a blob"])
def test_empty_or_nonblob_payload_is_not_a_vector(tmp_path, missing):
    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("UPDATE embeddings_queue SET vector=? WHERE id='d2'", (missing,))
    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 1


def test_required_replay_refuses_unknown_without_moving_bytes(tmp_path):
    from mempalace.backends.chroma import HNSWReplayIncompleteError

    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    segment = _write_bloated_segment(palace)
    before = {p.name: p.read_bytes() for p in segment.iterdir()}
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("DROP TABLE embeddings_queue")
    for _ in range(2):
        with pytest.raises(HNSWReplayIncompleteError, match="could not be established"):
            quarantine_stale_hnsw(str(palace), require_replay=True)
        assert before == {p.name: p.read_bytes() for p in segment.iterdir()}
        assert _ledger(palace) == {}


@pytest.mark.parametrize("quarantine", [quarantine_stale_hnsw, quarantine_invalid_hnsw_metadata])
def test_required_replay_does_not_swallow_failed_rename(tmp_path, monkeypatch, quarantine):
    from mempalace.backends.chroma import HNSWReplayIncompleteError

    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    segment = _write_bloated_segment(palace)
    (segment / "index_metadata.pickle").write_bytes(b"invalid metadata")
    before = {p.name: p.read_bytes() for p in segment.iterdir()}

    def fail_rename(*args):
        raise PermissionError("synthetic rename failure")

    monkeypatch.setattr(os, "rename", fail_rename)
    with pytest.raises(HNSWReplayIncompleteError, match="quarantine failed"):
        quarantine(str(palace), require_replay=True)
    assert before == {p.name: p.read_bytes() for p in segment.iterdir()}
    assert _ledger(palace) == {}


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to rename around an open file")
@pytest.mark.parametrize("quarantine", [quarantine_stale_hnsw, quarantine_invalid_hnsw_metadata])
def test_quarantine_waits_out_a_file_another_process_holds_briefly(
    tmp_path, monkeypatch, quarantine
):
    from mempalace import fsio

    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    segment = _write_bloated_segment(palace)
    (segment / "index_metadata.pickle").write_bytes(b"invalid metadata")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; f = open(sys.argv[1], 'rb'); print('held', flush=True); sys.stdin.read()",
            str(segment / "data_level0.bin"),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    waits = []

    def release_on_second_wait(delay):
        # The holder lets go after the rename was refused twice, so the test
        # does not depend on how fast this machine is.
        waits.append(delay)
        if len(waits) == 2:
            holder.communicate()

    try:
        assert holder.stdout.readline().strip() == b"held"
        monkeypatch.setattr(fsio, "time", SimpleNamespace(sleep=release_on_second_wait))
        moved = quarantine(str(palace), require_replay=True)
    finally:
        holder.kill()
        holder.wait()

    assert len(waits) >= 2
    assert len(moved) == 1
    assert Path(moved[0]).is_dir()
    assert not segment.exists()


def test_full_queue_and_unknown_segments_lose_nothing(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=1)

    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 0
    assert _unreplayable_embedding_count(str(palace), "aaaaaaaa-0000-0000-0000-000000000000") == 0


def test_unreadable_database_is_unmeasured_not_zero(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("not a database")

    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None


def test_legacy_blob_seq_ids_are_unmeasured(tmp_path):
    palace = _make_palace(tmp_path, embedded=5, queued_from=1)
    conn = sqlite3.connect(palace / "chroma.sqlite3")
    conn.execute("UPDATE embeddings SET seq_id = ? WHERE embedding_id = 'd2'", (b"\x00\x02",))
    conn.commit()
    conn.close()

    assert _unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None


def test_quarantine_with_purged_queue_reports_index_diverged(tmp_path):
    # 40 lost vectors is far below the probe's flush-lag threshold, so only
    # the ledger can make this state visible.
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    _write_bloated_segment(palace)

    moved = quarantine_stale_hnsw(str(palace))

    assert len(moved) == 1 and _DRIFT_SUFFIX in moved[0]
    entry = _ledger(palace)[VECTOR_SEGMENT]
    assert entry["unreplayable"] == 40
    assert entry["quarantined_to"] == os.path.basename(moved[0])
    assert os.path.isdir(moved[0]), "the old index must stay recoverable"

    status = hnsw_capacity_status(str(palace), COLLECTION_NAME)
    assert status["diverged"] is True
    assert status["status"] == "diverged"
    assert status["divergence"] == 40
    assert "mempalace repair" in status["message"]
    assert os.path.basename(moved[0]) in status["message"]


def test_diverged_verdict_survives_the_replacement_segment(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    _write_bloated_segment(palace)
    quarantine_stale_hnsw(str(palace))

    # Chroma recreates the directory under the same segment id on next open.
    replacement = palace / VECTOR_SEGMENT
    replacement.mkdir()
    (replacement / "data_level0.bin").write_bytes(b"\0" * 17200)
    (replacement / "link_lists.bin").write_bytes(b"")

    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is True


def test_cached_ok_verdict_is_dropped_when_quarantine_records_a_loss(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    before = hnsw_capacity_status(str(palace), COLLECTION_NAME)
    assert before["diverged"] is False

    _write_bloated_segment(palace)
    quarantine_stale_hnsw(str(palace))

    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is True


def test_quarantine_with_replayable_queue_writes_no_ledger(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=1)
    _write_bloated_segment(palace)

    moved = quarantine_stale_hnsw(str(palace))

    assert len(moved) == 1
    assert not (palace / _QUARANTINE_LEDGER_FILENAME).exists()
    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is False


def test_ledger_entry_is_inert_once_the_collection_has_a_new_segment(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    _write_bloated_segment(palace)
    quarantine_stale_hnsw(str(palace))

    # A rebuild recreates the collection, which gives it a new VECTOR segment.
    conn = sqlite3.connect(palace / "chroma.sqlite3")
    conn.execute(
        "UPDATE segments SET id = 'eeeeeeee-0000-0000-0000-000000000000' WHERE scope = 'VECTOR'"
    )
    conn.commit()
    conn.close()

    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is False


def test_failed_rename_leaves_no_ledger_entry(tmp_path, monkeypatch):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    seg_dir = _write_bloated_segment(palace)

    def refuse_rename(src, dst):
        raise PermissionError("held open")

    monkeypatch.setattr(os, "rename", refuse_rename)

    assert quarantine_stale_hnsw(str(palace)) == []
    assert seg_dir.is_dir()
    assert _ledger(palace) == {}
    # The unsafe segment is still in place, and the next open would refuse it.
    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is True


def test_failed_second_rename_preserves_existing_ledger_entry(tmp_path, monkeypatch):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    _write_bloated_segment(palace)
    moved = quarantine_stale_hnsw(str(palace))
    assert len(moved) == 1
    original_entry = dict(_ledger(palace)[VECTOR_SEGMENT])

    # A replacement segment later trips quarantine again, but rename fails.
    _write_bloated_segment(palace)

    def refuse_rename(src, dst):
        raise PermissionError("held open")

    monkeypatch.setattr(os, "rename", refuse_rename)

    assert quarantine_stale_hnsw(str(palace)) == []
    assert _ledger(palace)[VECTOR_SEGMENT] == original_entry
    status = hnsw_capacity_status(str(palace), COLLECTION_NAME)
    assert status["diverged"] is True
    assert status["divergence"] == 40


def test_invalid_metadata_quarantine_records_the_loss_too(tmp_path):
    palace = _make_palace(tmp_path, embedded=50, queued_from=41)
    seg_dir = palace / VECTOR_SEGMENT
    seg_dir.mkdir()
    (seg_dir / "data_level0.bin").write_bytes(b"\0" * 4096)
    (seg_dir / "index_metadata.pickle").write_bytes(b"\x80\x04not a pickle\x2e")

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert _ledger(palace)[VECTOR_SEGMENT]["unreplayable"] == 40
    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is True


_BUILD_REAL_PALACE = textwrap.dedent(
    """
    import sys
    import chromadb

    path, total = sys.argv[1], int(sys.argv[2])
    collection = chromadb.PersistentClient(path=path).create_collection(
        "mempalace_drawers",
        metadata={"hnsw:space": "cosine", "hnsw:batch_size": 100, "hnsw:sync_threshold": 200},
    )
    for start in range(0, total, 100):
        ids = [f"d{i}" for i in range(start, start + 100)]
        collection.add(
            ids=ids,
            embeddings=[[float(i % 7 + 1), float(i % 11 + 1), float(i % 13 + 1), 1.0] for i in
                        range(start, start + 100)],
            documents=ids,
        )
    """
)

_COUNT_REACHABLE = textwrap.dedent(
    """
    import sys
    import chromadb

    path, total = sys.argv[1], int(sys.argv[2])
    collection = chromadb.PersistentClient(path=path).get_collection("mempalace_drawers")
    found = collection.query(query_embeddings=[[1.0, 1.0, 1.0, 1.0]], n_results=total, include=[])
    print(collection.count(), len(set(found["ids"][0])))
    """
)


def _run_in_fresh_process(script: str, *arguments: str) -> str:
    finished = subprocess.run(
        [sys.executable, "-c", script, *arguments],
        capture_output=True,
        text=True,
        timeout=180,
        check=True,
    )
    return finished.stdout.strip()


def test_real_chroma_palace_with_purged_queue_is_reported_diverged(tmp_path):
    """End to end against chromadb: the loss is real and the probe says so."""
    palace = tmp_path / "palace"
    palace.mkdir()
    total = 500
    _run_in_fresh_process(_BUILD_REAL_PALACE, str(palace), str(total))

    conn = sqlite3.connect(palace / "chroma.sqlite3")
    segment_id = conn.execute("SELECT id FROM segments WHERE scope = 'VECTOR'").fetchone()[0]
    queued = conn.execute("SELECT COUNT(*) FROM embeddings_queue").fetchone()[0]
    conn.close()
    assert queued < total, "chromadb no longer purges its queue; this scenario needs revisiting"
    assert hnsw_capacity_status(str(palace), COLLECTION_NAME)["diverged"] is False

    # Truncate the flushed metadata so the staleness scan sees a failed persist.
    seg_dir = palace / segment_id
    (seg_dir / "index_metadata.pickle").write_bytes(b"\x80")
    stale = os.path.getmtime(palace / "chroma.sqlite3") - 3600
    os.utime(seg_dir / "data_level0.bin", (stale, stale))

    moved = quarantine_stale_hnsw(str(palace))
    assert len(moved) == 1

    count, reachable = map(
        int, _run_in_fresh_process(_COUNT_REACHABLE, str(palace), str(total)).split()
    )
    assert count == total, "count() keeps reporting the full corpus"
    assert reachable < total, "replay alone restored the index; the ledger would be a false alarm"

    lost = _ledger(palace)[segment_id]["unreplayable"]
    assert lost == total - reachable
    reset_hnsw_capacity_cache()
    status = hnsw_capacity_status(str(palace), COLLECTION_NAME)
    assert status["diverged"] is True
    assert status["divergence"] == lost
