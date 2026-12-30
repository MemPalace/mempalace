"""Read recovered listing metadata and page previews from one SQLite snapshot."""

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import chromadb
import pytest
from _mcp_server_helpers import _patch_mcp_server
from chromadb.config import Settings, System
from chromadb.db.impl.sqlite import SqliteDB
from chromadb.segment.impl.metadata.sqlite import SqliteMetadataSegment
from chromadb.types import Operation
from test_chroma_metadata_contracts import synthetic_db

from mempalace.backends import chroma as cb, chroma_sqlite
from mempalace.backends._inproc_sqlite import release


def test_listing_hydrates_only_selected_logical_page(monkeypatch, config, palace_path, kg):
    from mempalace import mcp_server as mcp

    client = chromadb.PersistentClient(
        path=palace_path, settings=Settings(anonymized_telemetry=False)
    )
    try:
        col = client.create_collection(config.collection_name, embedding_function=None)
        col.add(
            ids=["a_chunk_1", "a_chunk_0", "z"],
            documents=["second", "first ", "not on first page"],
            metadatas=[
                {"wing": "alpha", "parent_drawer_id": "a", "chunk_index": 1},
                {"wing": "alpha", "parent_drawer_id": "a", "chunk_index": 0},
                {"wing": "alpha"},
            ],
            embeddings=[[1.0, 0.0]] * 3,
        )
        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
        monkeypatch.setattr(
            mcp, "_get_collection", lambda *a, **kw: pytest.fail("ready list opened SDK")
        )
        original = cb.sqlite_documents_for_ids
        fetched = []

        def documents(*args, **kwargs):
            fetched.append(list(args[2]))
            assert kwargs["_connection"].in_transaction
            return original(*args, **kwargs)

        monkeypatch.setattr(chroma_sqlite, "sqlite_documents_for_ids", documents)
        page = mcp.tool_list_drawers(wing="alpha", limit=1)
        assert page["total"] == 2
        assert page["drawers"][0]["content_preview"] == "first second"
        assert fetched == [["a_chunk_0", "a_chunk_1"]]
        second = mcp.tool_list_drawers(wing="alpha", limit=1, offset=1)
        assert second["drawers"][0]["content_preview"] == "not on first page"
        assert fetched[-1] == ["z"]
        assert mcp.tool_list_drawers(offset=10)["drawers"] == []
    finally:
        client.close()
        release(str(Path(palace_path) / "chroma.sqlite3"))


def test_storage_pages_match_full_scan_with_chunks_filters_and_bookkeeping(
    monkeypatch, config, palace_path, kg
):
    from mempalace import mcp_server as mcp

    client = chromadb.PersistentClient(
        path=palace_path, settings=Settings(anonymized_telemetry=False)
    )
    try:
        col = client.create_collection(config.collection_name, embedding_function=None)
        rows = [
            ("alpha", "alpha body", {"wing": "alpha", "room": "notes"}),
            (
                "bravo_chunk_1",
                "second",
                {"wing": "alpha", "room": "notes", "parent_drawer_id": "bravo", "chunk_index": 1},
            ),
            (
                "bravo_chunk_0",
                "first ",
                {"wing": "alpha", "room": "notes", "parent_drawer_id": "bravo", "chunk_index": 0},
            ),
            (
                "charlie_chunk_1",
                "entry second",
                {"wing": "alpha", "room": "notes", "parent_entry_id": "charlie", "chunk_index": 1},
            ),
            (
                "charlie_chunk_0",
                "entry first ",
                {"wing": "alpha", "room": "notes", "parent_entry_id": "charlie", "chunk_index": 0},
            ),
            ("delta", "other wing", {"wing": "other", "room": "notes"}),
            ("echo", "other room", {"wing": "alpha", "room": "ideas"}),
            ("foxtrot", "legacy body", {"wing": "alpha", "room": "notes"}),
            (
                "foxtrot_chunk_1",
                "legacy second",
                {
                    "wing": "alpha",
                    "room": "notes",
                    "parent_drawer_id": "foxtrot",
                    "chunk_index": 1,
                },
            ),
            (
                "foxtrot_chunk_0",
                "legacy first ",
                {
                    "wing": "alpha",
                    "room": "notes",
                    "parent_drawer_id": "foxtrot",
                    "chunk_index": 0,
                },
            ),
            (
                "_reg_0123456789abcdef",
                "[registry]",
                {"wing": "alpha", "room": "notes", "ingest_mode": "registry"},
            ),
            (
                "sentinel_alpha_0123456789abcdef",
                "[empty]",
                {"wing": "alpha", "room": "notes", "is_sentinel": True},
            ),
        ]
        col.add(
            ids=[row[0] for row in rows],
            documents=[row[1] for row in rows],
            metadatas=[row[2] for row in rows],
            embeddings=[[float(i + 1), 1.0] for i in range(len(rows))],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
        monkeypatch.setattr(mcp, "_get_collection", lambda *a, **kw: col)
        cases = [
            {"limit": 2, "offset": 0},
            {"limit": 2, "offset": 2},
            {"limit": 2, "offset": 4},
            {"limit": 2, "offset": 20},
            {"wing": "alpha", "limit": 2, "offset": 1},
            {"wing": "alpha", "room": "notes", "limit": 3},
            {"wing": "other", "limit": 3},
            {"limit": 3, "offset": 1, "include_content": True},
        ]

        paged_reader = chroma_sqlite.sqlite_list_drawer_page
        monkeypatch.setattr(chroma_sqlite, "sqlite_list_drawer_page", lambda *a, **kw: None)
        expected = [mcp.tool_list_drawers(**case) for case in cases]
        monkeypatch.setattr(chroma_sqlite, "sqlite_list_drawer_page", paged_reader)
        actual = [mcp.tool_list_drawers(**case) for case in cases]

        assert actual == expected
        assert actual[0]["total"] == 6
        assert [d["drawer_id"] for d in actual[0]["drawers"]] == ["alpha", "bravo"]
        assert actual[0]["drawers"][1]["content_preview"] == "first second"
        assert actual[2]["drawers"][1]["chunk_ids"] == [
            "foxtrot_chunk_0",
            "foxtrot_chunk_1",
        ]
    finally:
        client.close()
        release(str(Path(palace_path) / "chroma.sqlite3"))


def test_storage_page_decodes_only_selected_physical_rows(monkeypatch, config, palace_path, kg):
    from mempalace import mcp_server as mcp

    client = chromadb.PersistentClient(
        path=palace_path, settings=Settings(anonymized_telemetry=False)
    )
    try:
        col = client.create_collection(config.collection_name, embedding_function=None)
        ids = []
        documents = []
        metadatas = []
        for i in range(75):
            for chunk_index in range(3):
                ids.append(f"drawer_{i:03d}_chunk_{chunk_index}")
                documents.append(f"drawer {i} part {chunk_index} ")
                metadatas.append(
                    {
                        "wing": "alpha",
                        "parent_drawer_id": f"drawer_{i:03d}",
                        "chunk_index": chunk_index,
                    }
                )
        col.add(
            ids=ids,
            documents=documents,
            metadatas=metadatas,
            embeddings=[[float(i + 1), 1.0] for i in range(len(ids))],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
        monkeypatch.setattr(
            mcp, "_get_collection", lambda *a, **kw: pytest.fail("ready list opened SDK")
        )
        decode = chroma_sqlite._decode_id_metadata_rows
        decoded_ids = []

        def selected_rows(rows, value_columns):
            rows = list(rows)
            decoded_ids.append({row[0] for row in rows})
            return decode(rows, value_columns)

        monkeypatch.setattr(chroma_sqlite, "_decode_id_metadata_rows", selected_rows)
        page = mcp.tool_list_drawers(limit=2, offset=50)
        expected_chunks = {
            f"drawer_{i:03d}_chunk_{chunk_index}" for i in (50, 51) for chunk_index in range(3)
        }
        assert page["total"] == 75
        assert [d["drawer_id"] for d in page["drawers"]] == ["drawer_050", "drawer_051"]
        assert decoded_ids == [expected_chunks]
    finally:
        client.close()
        release(str(Path(palace_path) / "chroma.sqlite3"))


def test_storage_page_caches_follow_metadata_watermark(monkeypatch, config, palace_path, kg):
    from mempalace import mcp_server as mcp

    client = chromadb.PersistentClient(
        path=palace_path, settings=Settings(anonymized_telemetry=False)
    )
    try:
        col = client.create_collection(config.collection_name, embedding_function=None)
        col.add(
            ids=["alpha"],
            documents=["first"],
            metadatas=[{"wing": "alpha"}],
            embeddings=[[1.0, 0.0]],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
        monkeypatch.setattr(
            mcp, "_get_collection", lambda *a, **kw: pytest.fail("ready list opened SDK")
        )
        assert mcp.tool_list_drawers()["total"] == 1

        col.add(
            ids=["bravo"],
            documents=["second"],
            metadatas=[{"wing": "alpha"}],
            embeddings=[[0.0, 1.0]],
        )
        assert mcp.tool_list_drawers()["total"] == 2

        col.add(
            ids=["charlie_chunk_0"],
            documents=["chunked"],
            metadatas=[{"wing": "alpha", "parent_drawer_id": "charlie", "chunk_index": 0}],
            embeddings=[[1.0, 1.0]],
        )
        listed = mcp.tool_list_drawers()
        assert listed["total"] == 3
        assert [drawer["drawer_id"] for drawer in listed["drawers"]] == [
            "alpha",
            "bravo",
            "charlie",
        ]
    finally:
        client.close()
        release(str(Path(palace_path) / "chroma.sqlite3"))


def test_preview_failure_retries_listing_through_collection(monkeypatch, config, palace_path, kg):
    from mempalace import mcp_server as mcp

    client = chromadb.PersistentClient(
        path=palace_path, settings=Settings(anonymized_telemetry=False)
    )
    try:
        col = client.create_collection(config.collection_name, embedding_function=None)
        col.add(
            ids=["doc"],
            documents=["complete preview"],
            metadatas=[{"wing": "alpha"}],
            embeddings=[[1.0, 0.0]],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
        monkeypatch.setattr(mcp, "_get_collection", lambda *a, **kw: col)
        monkeypatch.setattr(chroma_sqlite, "sqlite_documents_for_ids", lambda *a, **kw: None)
        page = mcp.tool_list_drawers()
        assert page["drawers"][0]["content_preview"] == "complete preview"
    finally:
        client.close()
        release(str(Path(palace_path) / "chroma.sqlite3"))


def test_pending_queue_cannot_hydrate_old_preview(tmp_path):
    palace = str(tmp_path)
    client = chromadb.PersistentClient(path=palace, settings=Settings(anonymized_telemetry=False))
    system = segment = None
    db = tmp_path / "chroma.sqlite3"
    try:
        col = client.create_collection("review_preview", embedding_function=None)
        col.add(
            ids=["doc"],
            documents=["old document"],
            embeddings=[[1.0, 0.0]],
            metadatas=[{"wing": "alpha"}],
        )
        cid = col.id
        client.close()
        with sqlite3.connect(db) as conn:
            sid = conn.execute(
                "SELECT id FROM segments WHERE collection=? AND scope='METADATA'", (str(cid),)
            ).fetchone()[0]
        system = System(
            Settings(is_persistent=True, persist_directory=palace, anonymized_telemetry=False)
        )
        producer = system.instance(SqliteDB)
        system.start()
        segment = SqliteMetadataSegment(system, {"id": UUID(sid), "collection": cid})
        assert cb.sqlite_list_id_metadata(palace, "review_preview") is not None
        producer.submit_embeddings(
            cid,
            [
                {
                    "id": "doc",
                    "embedding": None,
                    "encoding": None,
                    "metadata": {"chroma:document": "queued replacement"},
                    "operation": Operation.UPDATE,
                }
            ],
        )
        assert cb.sqlite_list_id_metadata(palace, "review_preview") is None
        actual = cb.sqlite_documents_for_ids(palace, "review_preview", ["doc"])
        assert actual is None, {
            "metadata_reader": "refused pending state",
            "preview_reader": actual,
        }
    finally:
        if segment is not None:
            segment.stop()
        if system is not None:
            system.stop()
        client.close()
        release(str(db))


def test_public_listing_does_not_mix_old_metadata_and_new_preview(
    monkeypatch, config, palace_path, kg
):
    from mempalace import mcp_server as mcp

    client = chromadb.PersistentClient(
        path=palace_path, settings=Settings(anonymized_telemetry=False)
    )
    try:
        col = client.create_collection(config.collection_name, embedding_function=None)
        col.add(
            ids=["doc"],
            documents=["old document"],
            metadatas=[{"wing": "alpha", "room": "notes"}],
            embeddings=[[1.0, 0.0]],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
        original = chroma_sqlite.sqlite_list_drawer_page

        writer_errors = []

        def write_new_version():
            try:
                cb.ChromaCollection(col, palace_path=palace_path).update(
                    ids=["doc"],
                    documents=["new document"],
                    metadatas=[{"wing": "bravo"}],
                    embeddings=[[0.0, 1.0]],
                )
            except Exception as exc:  # surfaced after the listing returns
                writer_errors.append(exc)

        # The write is a concurrent writer, not a call made from inside the
        # reader's open transaction. On Windows, SQLite locks are per handle,
        # so the snapshot's SHARED lock makes a same-thread write wait on
        # itself until it fails with "database is locked". POSIX locks are
        # per process, so there the write can still land mid-snapshot.
        writer = threading.Thread(target=write_new_version)

        def interleaved(*args, **kwargs):
            result = original(*args, **kwargs)
            writer.start()
            writer.join(timeout=0.5)
            return result

        monkeypatch.setattr(chroma_sqlite, "sqlite_list_drawer_page", interleaved)
        page = mcp.tool_list_drawers()
        writer.join(timeout=120)
        assert not writer.is_alive(), "concurrent writer never finished"
        assert not writer_errors, writer_errors
        assert "drawers" in page, page
        drawer = page["drawers"][0]
        actual = (drawer["wing"], drawer["content_preview"])
        assert actual in [("alpha", "old document"), ("bravo", "new document")], page
    finally:
        client.close()
        release(str(Path(palace_path) / "chroma.sqlite3"))


def test_mixed_case_metadata_survives_both_fast_readers(tmp_path):
    db = synthetic_db(tmp_path)
    with sqlite3.connect(db) as writer:
        writer.execute(
            "INSERT INTO embedding_metadata(id,key,string_value) VALUES(1,'Chroma:note','keep')"
        )
    try:
        listed = cb.sqlite_list_id_metadata(str(tmp_path), "independent_repairs")[1]
        streamed = list(
            cb.ChromaCollection(
                SimpleNamespace(name="independent_repairs", id="col"), palace_path=str(tmp_path)
            ).iter_metadata()
        )
        assert listed == streamed, {"list": listed, "stream": streamed}
    finally:
        release(str(db))


def test_not_bookkeeping_sql_matches_python_legacy_sentinel_semantics():
    from mempalace.backends.chroma_sqlite import not_bookkeeping_sql
    from mempalace.metadata_types import is_bookkeeping

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE embedding_metadata ("
            "id INTEGER, key TEXT, string_value TEXT, int_value INTEGER, "
            "float_value REAL, bool_value INTEGER)"
        )
        cases = [
            (1, {"is_sentinel": ""}, ("", None, None, None)),
            (2, {"is_sentinel": "   "}, ("   ", None, None, None)),
            (3, {"is_sentinel": "\tfalse\t"}, ("\tfalse\t", None, None, None)),
            (4, {"is_sentinel": "\t0\n"}, ("\t0\n", None, None, None)),
            (5, {"is_sentinel": "TRUE"}, ("TRUE", None, None, None)),
            (6, {"is_sentinel": 2}, (None, 2, None, None)),
            (7, {"is_sentinel": 0}, (None, 0, None, None)),
        ]
        for row_id, _meta, vals in cases:
            conn.execute("INSERT INTO embeddings(id) VALUES (?)", (row_id,))
            conn.execute(
                "INSERT INTO embedding_metadata(id, key, string_value, int_value, float_value, bool_value) "
                "VALUES (?, 'is_sentinel', ?, ?, ?, ?)",
                (row_id, *vals),
            )
        sql = f"SELECT e.id FROM embeddings e WHERE {not_bookkeeping_sql(conn)} ORDER BY e.id"
        kept_ids = {row[0] for row in conn.execute(sql).fetchall()}
        expected_ids = {row_id for row_id, meta, _ in cases if not is_bookkeeping(meta)}
        assert kept_ids == expected_ids == {1, 3, 4, 7}
    finally:
        conn.close()
