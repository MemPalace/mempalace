"""Tiny native recovery paths: source preservation, both indexes, cold reads."""

import hashlib
import json
import pickle
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import chromadb

from mempalace import repair
from mempalace.backends.base import PalaceRef
from mempalace.backends.chroma import ChromaBackend, _vector_segment_id
from mempalace.cli import main


def snapshot(path):
    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in path.rglob("*")
        if p.is_file()
    }


def seed(path):
    backend = ChromaBackend()
    try:
        for name, count in [("mempalace_drawers", 30), ("mempalace_closets", 3)]:
            col = backend.get_collection(
                palace=PalaceRef(id=str(path), local_path=str(path)),
                collection_name=name,
                create=True,
                options={"caller_vectors": True, "sync_threshold": 10, "batch_size": 10},
            )
            col.add(
                ids=[f"{name}-{i}" for i in range(count)],
                documents=[f"alpha beta gamma document {i}" for i in range(count)],
                metadatas=[{"wing": "even" if i % 2 == 0 else "odd"} for i in range(count)],
                embeddings=[[float(i + 1)] + [1.0] * 383 for i in range(count)],
            )
    finally:
        backend.close()


def cold_read(path):
    code = """
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[2])
import mempalace
assert Path(mempalace.__file__) == Path(sys.argv[2])/'mempalace/__init__.py'
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
# Rebuilt collections have an embedding function; these explicit-vector reads
# neither resolve nor invoke a model in the fresh process.
ChromaBackend._resolve_embedding_function = staticmethod(lambda **_: None)
b=ChromaBackend(); result={}
try:
    for name in ('mempalace_drawers','mempalace_closets'):
        c=b.get_collection(palace=PalaceRef(id=sys.argv[1],local_path=sys.argv[1]),
            collection_name=name,options={'read_only':True})
        rows=c.get(include=['documents','metadatas'])
        values={'rows':dict(zip(rows.ids,zip(rows.documents,rows.metadatas)))}
        for label,where in [('all',None),('even',{'wing':'even'}),('odd',{'wing':'odd'})]:
            values[label]=c.query(query_embeddings=[[1.0]*384],n_results=100,
                where=where,include=[]).ids[0]
        result[name]=values
finally:
    b.close()
print(json.dumps(result))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(path), str(Path(__file__).resolve().parents[1])],
        cwd=path.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def assert_recovered(path):
    for name, values in cold_read(path).items():
        count = 30 if name == "mempalace_drawers" else 3
        expected = {f"{name}-{i}" for i in range(count)}
        assert set(values["rows"]) == expected
        assert set(values["all"]) == expected
        for parity, remainder in [("even", 0), ("odd", 1)]:
            assert set(values[parity]) == {
                f"{name}-{i}" for i in range(count) if i % 2 == remainder
            }
        for i in range(count):
            assert values["rows"][f"{name}-{i}"] == [
                f"alpha beta gamma document {i}",
                {"wing": "even" if i % 2 == 0 else "odd"},
            ]
    assert repair.fts5_index_status(str(path)).clean
    with closing(sqlite3.connect(path / "chroma.sqlite3")) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM embedding_fulltext_search WHERE embedding_fulltext_search MATCH 'gamma'"
            ).fetchone()[0]
            == 33
        )
    assert not any(".corrupt-" in p.name or ".drift-" in p.name for p in path.iterdir())


def test_cli_from_sqlite_recovers_both_indexes_without_opening_source(tmp_path, monkeypatch):
    source, dest = tmp_path / "source", tmp_path / "dest"
    seed(source)
    segment = source / _vector_segment_id(str(source), "mempalace_drawers")
    metadata = segment / "index_metadata.pickle"
    with metadata.open("rb") as stream:
        data = pickle.load(stream)
    if isinstance(data, dict):
        data["dimensionality"] = None
    else:
        data.dimensionality = None
    metadata.write_bytes(pickle.dumps(data))
    with closing(sqlite3.connect(source / "chroma.sqlite3")) as conn:
        conn.execute(
            "UPDATE embedding_fulltext_search_data SET block=zeroblob(length(block)) "
            "WHERE id=(SELECT max(id) FROM embedding_fulltext_search_data)"
        )
        conn.commit()
    assert repair.fts5_index_status(str(source)).fts5_errors
    before = snapshot(source)
    real_client = chromadb.PersistentClient
    opened = []

    def track_client(*args, **kwargs):
        path = str(kwargs.get("path", args[0] if args else ""))
        assert path != str(source), "repair opened the damaged source index"
        opened.append(path)
        return real_client(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(chromadb, "PersistentClient", track_client)
        mp.setattr(
            sys,
            "argv",
            [
                "mempalace",
                "--palace",
                str(dest),
                "repair",
                "--mode",
                "from-sqlite",
                "--source",
                str(source),
                "--yes",
            ],
        )
        main()
    # The CLI opens destination again for its existing post-rebuild AAAK move.
    assert opened and set(opened) == {str(dest)}
    assert snapshot(source) == before
    assert_recovered(dest)


def test_multi_batch_rebuild_keeps_one_destination_client(tmp_path, monkeypatch):
    source, dest = tmp_path / "source", tmp_path / "dest"
    seed(source)
    before = snapshot(source)
    real_client = chromadb.PersistentClient
    opened = []

    def track_client(*args, **kwargs):
        opened.append(str(kwargs.get("path", args[0] if args else "")))
        return real_client(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(chromadb, "PersistentClient", track_client)
        counts = repair.rebuild_from_sqlite(str(source), str(dest), batch_size=7)
    assert counts == {"mempalace_drawers": 30, "mempalace_closets": 3}
    assert opened == [str(dest)]
    assert snapshot(source) == before
    assert_recovered(dest)
