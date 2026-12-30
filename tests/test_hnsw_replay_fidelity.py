"""Recovery must prove vector history, not just ID/count coverage."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from test_hnsw_quarantine_replay import COLLECTION_ID, VECTOR_SEGMENT, _make_palace

from mempalace.backends import chroma

TOPIC = f"persistent://default/default/{COLLECTION_ID}"


@pytest.mark.parametrize("operation", [1, 2])
def test_missing_latest_vector_operation_is_unknown(tmp_path, operation):
    palace = _make_palace(tmp_path, embedded=1, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("UPDATE embeddings SET seq_id=2")
        conn.execute(
            "INSERT INTO embeddings_queue VALUES (2, ?, 'd1', ?, ?)",
            (TOPIC, operation, b"new vector"),
        )
        conn.commit()
        assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 0
        conn.execute("DELETE FROM embeddings_queue WHERE seq_id=2")
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None


def test_missing_intermediate_vector_with_retained_metadata_tail_is_unknown(tmp_path):
    palace = _make_palace(tmp_path, embedded=1, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("UPDATE embeddings SET seq_id=3")
        conn.execute("INSERT INTO embeddings_queue VALUES (3, ?, 'd1', 1, NULL)", (TOPIC,))
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None


def test_ignored_add_does_not_replace_original_creation(tmp_path):
    palace = _make_palace(tmp_path, embedded=1, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("INSERT INTO embeddings_queue VALUES (2, ?, 'd1', 0, ?)", (TOPIC, b"other"))
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 0
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("DELETE FROM embeddings_queue WHERE seq_id=1")
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None


def test_foreign_events_fill_global_sequence_but_purged_history_is_unknown(tmp_path):
    palace = _make_palace(tmp_path, embedded=1, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("INSERT INTO embeddings_queue VALUES (2, 'foreign', 'other', 0, ?)", (b"v",))
        conn.execute("INSERT INTO embeddings_queue VALUES (3, ?, 'd1', 1, NULL)", (TOPIC,))
        conn.execute("UPDATE embeddings SET seq_id=3")
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 0
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("DELETE FROM embeddings_queue WHERE seq_id=2")
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None


def test_missing_delete_cannot_resurrect_an_absent_id(tmp_path):
    palace = _make_palace(tmp_path, embedded=1, queued_from=1)
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("DELETE FROM embeddings")
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) is None
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        conn.execute("INSERT INTO embeddings_queue VALUES (2, ?, 'd1', 3, NULL)", (TOPIC,))
    assert chroma._unreplayable_embedding_count(str(palace), VECTOR_SEGMENT) == 0


BUILD = """
import json, sqlite3, sys
from pathlib import Path
import mempalace
assert Path(mempalace.__file__).resolve() == Path(sys.argv[2]) / 'mempalace/__init__.py'
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
p, mode = sys.argv[1], sys.argv[3]
b = ChromaBackend()
try:
    c = b.get_collection(palace=PalaceRef(id=p, local_path=p),
        collection_name='mempalace_drawers', create=True,
        options={'caller_vectors': True, 'hnsw_space': 'l2',
                 'batch_size': 10, 'sync_threshold': 10})
    with sqlite3.connect(Path(p)/'chroma.sqlite3') as db:
        db.execute('UPDATE embeddings_queue_config SET config_json_str=?',
            (json.dumps({'automatically_purge': False,
                        '_type': 'EmbeddingsQueueConfigurationInternal'}),))
    ids = [f'd{i}' for i in range(10)]
    c.add(ids=ids, documents=[f'public synthetic {i}' for i in range(10)],
          embeddings=[[float(i), 1., 0., 1.] for i in range(10)])
    if mode.startswith('update') or mode == 'upsert':
        kwargs = {'documents': [f'public synthetic {i}' for i in range(10)]} if mode == 'upsert' else {}
        getattr(c, 'upsert' if mode == 'upsert' else 'update')(
            ids=ids, embeddings=[[100.+i, 1., 0., 1.] for i in range(10)], **kwargs)
    elif mode.startswith('duplicate'):
        c.add(ids=ids, documents=[f'ignored {i}' for i in range(10)],
              embeddings=[[100.+i, 1., 0., 1.] for i in range(10)])
    if 'metadata' in mode:
        c.update(ids=ids, metadatas=[{'changed': True}]*10)
    rows = c.get(ids=ids, include=['embeddings', 'documents', 'metadatas'])
    print(json.dumps({key: {'vector': list(map(float, rows.embeddings[j])),
        'document': rows.documents[j], 'metadata': rows.metadatas[j]}
        for j, key in enumerate(rows.ids)}))
finally:
    b.close()
"""

READ = """
import json, sys
from pathlib import Path
import mempalace
assert Path(mempalace.__file__).resolve() == Path(sys.argv[2]) / 'mempalace/__init__.py'
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
p = sys.argv[1]
b = ChromaBackend()
try:
    c = b.get_collection(palace=PalaceRef(id=p, local_path=p),
        collection_name='mempalace_drawers',
        options={'caller_vectors': True, 'read_only': True})
    rows = c.get(include=['embeddings', 'documents', 'metadatas'])
    print(json.dumps({key: {'vector': list(map(float, rows.embeddings[j])),
        'document': rows.documents[j], 'metadata': rows.metadatas[j]}
        for j, key in enumerate(rows.ids)}))
finally:
    b.close()
"""


def _fresh(script, palace, *args):
    source = Path(chroma.__file__).resolve().parents[2]
    return subprocess.run(
        [sys.executable, "-B", "-c", script, str(palace), str(source), *args],
        cwd=palace.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _snapshot(path):
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in path.iterdir() if p.is_file()
    }


@pytest.mark.parametrize(
    "mode,gap",
    [
        ("update", "latest"),
        ("upsert", "latest"),
        ("duplicate", "prefix"),
        ("update-metadata", "middle"),
        ("duplicate-metadata", "prefix"),
    ],
)
def test_native_incomplete_history_refuses_before_quarantine(tmp_path, mode, gap):
    palace = tmp_path / "native"
    built = _fresh(BUILD, palace, mode)
    assert built.returncode == 0, built.stderr
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        segment = conn.execute("SELECT id FROM segments WHERE scope='VECTOR'").fetchone()[0]
        events = conn.execute("SELECT seq_id FROM embeddings_queue ORDER BY seq_id").fetchall()
        assert [r[0] for r in events] == list(range(1, len(events) + 1))
        if gap == "prefix":
            conn.execute("DELETE FROM embeddings_queue WHERE seq_id <= 10")
        else:
            conn.execute("DELETE FROM embeddings_queue WHERE seq_id BETWEEN 11 AND 20")
    assert chroma._unreplayable_embedding_count(str(palace), segment) is None
    (palace / segment / "index_metadata.pickle").write_bytes(b"\x80")
    before = _snapshot(palace / segment)
    for _ in range(2):
        read = _fresh(READ, palace)
        assert read.returncode != 0
        assert "HNSWReplayIncompleteError" in read.stderr, read.stderr
        assert _snapshot(palace / segment) == before
        assert not list(palace.glob(segment + ".corrupt-*"))
        assert not list(palace.glob(segment + ".drift-*"))
        assert not (palace / chroma._QUARANTINE_LEDGER_FILENAME).exists()


@pytest.mark.parametrize(
    "mode", ["update", "upsert", "metadata", "duplicate", "duplicate-metadata", "update-metadata"]
)
def test_native_complete_history_preserves_exact_vectors(tmp_path, mode):
    palace = tmp_path / "native"
    built = _fresh(BUILD, palace, mode)
    assert built.returncode == 0, built.stderr
    expected = json.loads(built.stdout.strip().splitlines()[-1])
    with sqlite3.connect(palace / "chroma.sqlite3") as conn:
        segment = conn.execute("SELECT id FROM segments WHERE scope='VECTOR'").fetchone()[0]
    assert chroma._unreplayable_embedding_count(str(palace), segment) == 0
    (palace / segment / "index_metadata.pickle").write_bytes(b"\x80")
    before = _snapshot(palace / segment)
    read = _fresh(READ, palace)
    assert read.returncode == 0, read.stderr
    assert json.loads(read.stdout.strip().splitlines()[-1]) == expected
    archived = list(palace.glob(segment + ".corrupt-*")) + list(palace.glob(segment + ".drift-*"))
    assert len(archived) == 1
    assert _snapshot(archived[0]) == before
    assert not (palace / chroma._QUARANTINE_LEDGER_FILENAME).exists()
