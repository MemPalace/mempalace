"""Tiny public-backend recovery probes; explicit vectors, no model/download."""

import json
import os
import pickle
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from mempalace.backends import chroma

BUILD = """
import sys
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
b = ChromaBackend()
c = b.get_collection(palace=PalaceRef(id=sys.argv[1], local_path=sys.argv[1]), collection_name='mempalace_drawers', create=True,
    options={'caller_vectors': True, 'sync_threshold': 20, 'batch_size': 10,
             'hnsw_space': 'l2'})
n = int(sys.argv[2])
for start in range(0, n, 10):
    ids = list(range(start, min(start + 10, n)))
    c.add(ids=[f'd{i}' for i in ids], documents=[f'document {i}' for i in ids],
          metadatas=[{'wing': 'even' if i % 2 == 0 else 'odd'} for i in ids],
          embeddings=[[float(i), 1., 0., 1.] for i in ids])
b.close()
"""

READ = """
import json,sys
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
b = ChromaBackend()
c = b.get_collection(palace=PalaceRef(id=sys.argv[1], local_path=sys.argv[1]), collection_name='mempalace_drawers',
    options={'caller_vectors': True, 'read_only': True})
rows = c.get(include=['documents', 'metadatas'])
result = {'count': c.count(), 'ids': rows.ids,
          'documents': dict(zip(rows.ids, rows.documents))}
for name, where in [('all', None), ('even', {'wing': 'even'}), ('odd', {'wing': 'odd'})]:
    try:
        result[name] = c.query(query_embeddings=[[0., 1., 0., 1.]], n_results=100,
                              where=where, include=[]).ids[0]
    except Exception as e:
        result[name] = {'error': str(e)}
print(json.dumps(result))
b.close()
"""


def fresh(script, *args):
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def build(tmp_path, count=50):
    palace = tmp_path / "palace"
    fresh(BUILD, palace, count)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        segment = conn.execute("SELECT id FROM segments WHERE scope='VECTOR'").fetchone()[0]
    return palace, segment


def disable_purge(palace):
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute(
            "UPDATE embeddings_queue_config SET config_json_str = ?",
            (
                json.dumps(
                    {"automatically_purge": False, "_type": "EmbeddingsQueueConfigurationInternal"}
                ),
            ),
        )
        conn.commit()


def update_metadata(palace):
    fresh(
        """
import sys
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
b=ChromaBackend()
c=b.get_collection(palace=PalaceRef(id=sys.argv[1], local_path=sys.argv[1]),
    collection_name='mempalace_drawers', options={'caller_vectors': True})
c.update(ids=[f'd{i}' for i in range(50)], metadatas=[{'updated': True}]*50)
b.close()
""",
        palace,
    )


def corrupt(palace, segment, kind):
    meta = palace / segment / "index_metadata.pickle"
    original = meta.read_bytes()
    if kind == "stale":
        meta.write_bytes(b"\x80")
        old = os.path.getmtime(palace / "chroma.sqlite3") - 3600
        os.utime(palace / segment / "data_level0.bin", (old, old))
    else:
        content = chroma._SafePersistentDataUnpickler.load(str(meta))
        if kind == "collision":
            # A second real drawer claims an existing label. Neither mapping
            # is proof of which drawer owns its binary vector (#3010).
            content["id_to_label"]["d49"] = content["id_to_label"]["d0"]
            content["total_elements_added"] += 1
        else:
            content["dimensionality"] = 0
        meta.write_bytes(pickle.dumps(content))
    return original


def assert_full(result, count):
    assert set(result["ids"]) == {f"d{i}" for i in range(count)}
    assert result["documents"] == {f"d{i}": f"document {i}" for i in range(count)}
    assert set(result["all"]) == {f"d{i}" for i in range(count)}
    for parity, wing in enumerate(["even", "odd"]):
        assert set(result[wing]) == {f"d{i}" for i in range(count) if i % 2 == parity}


def test_metadata_updates_do_not_restore_purged_vector_payloads(tmp_path):
    palace, segment = build(tmp_path)
    disable_purge(palace)
    update_metadata(palace)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        print(
            "QUEUE",
            conn.execute(
                "SELECT MIN(seq_id), MAX(seq_id), COUNT(*), SUM(vector IS NOT NULL) FROM embeddings_queue"
            ).fetchone(),
        )
        print(
            "EMBED",
            conn.execute("SELECT MIN(seq_id),MAX(seq_id), COUNT(*) FROM embeddings").fetchone(),
        )
    predicted = chroma._unreplayable_embedding_count(str(palace), segment)
    print("PREDICTED_LOSS", predicted)
    corrupt(palace, segment, "stale")
    # Explicit maintenance quarantine retains its ledger behavior. Ordinary
    # public opens must refuse instead (separate tests below).
    moved = chroma.quarantine_stale_hnsw(str(palace))
    assert len(moved) == 1
    result = json.loads(fresh(READ, palace))
    print("PUBLIC_READ", result)
    assert predicted == 50 - len(result["all"])
    assert predicted > 0
    assert chroma.hnsw_capacity_status(str(palace), "mempalace_drawers")["diverged"]


@pytest.mark.parametrize("count", [5, 50])
def test_rust_persist_shapes_and_public_full_retrieval(tmp_path, count):
    palace, segment = build(tmp_path, count)
    files = {p.name: p.stat().st_size for p in (palace / segment).iterdir()}
    print("NATIVE_SHAPE", count, files)
    assert ("index_metadata.pickle" in files) == (count >= 20)
    if count < 20:
        assert files["link_lists.bin"] == 0
    result = json.loads(fresh(READ, palace))
    assert_full(result, count)


@pytest.mark.parametrize("kind", ["stale", "invalid", "collision"])
@pytest.mark.parametrize("metadata_updated", [False, True])
def test_public_open_refuses_unreplayable_and_preserves_original(tmp_path, kind, metadata_updated):
    palace, segment = build(tmp_path)
    if metadata_updated:
        disable_purge(palace)
        update_metadata(palace)
    assert_full(json.loads(fresh(READ, palace)), 50)
    original = corrupt(palace, segment, kind)
    before = {p.name: p.read_bytes() for p in (palace / segment).iterdir()}
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-B", "-c", READ, str(palace)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode != 0
        assert "HNSWReplayIncompleteError" in result.stderr, result.stderr
        assert "separate destination" in result.stderr
        assert before == {p.name: p.read_bytes() for p in (palace / segment).iterdir()}
        assert not list(palace.glob("*.corrupt-*"))
        assert not list(palace.glob("*.drift-*"))
    # Undo only our injected fault. Refusal preserved the original vectors;
    # retrieval of every ID/document through both filters still succeeds.
    (palace / segment / "index_metadata.pickle").write_bytes(original)
    assert_full(json.loads(fresh(READ, palace)), 50)


@pytest.mark.parametrize("kind", ["stale", "invalid"])
def test_public_open_replays_complete_retained_queue_with_watermark(tmp_path, kind):
    palace, segment = build(tmp_path, 0)
    disable_purge(palace)
    fresh(BUILD, palace, 50)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embeddings_queue").fetchone()[0] == 50
        assert (
            conn.execute("SELECT seq_id FROM max_seq_id WHERE segment_id=?", (segment,)).fetchone()
            is not None
        )
    corrupt(palace, segment, kind)
    before = {p.name: p.read_bytes() for p in (palace / segment).iterdir()}
    assert_full(json.loads(fresh(READ, palace)), 50)
    quarantined = list(palace.glob("*.corrupt-*")) + list(palace.glob("*.drift-*"))
    assert len(quarantined) == 1
    assert before == {p.name: p.read_bytes() for p in quarantined[0].iterdir()}
