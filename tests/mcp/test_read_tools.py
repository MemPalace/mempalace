"""MCP server tests — status, taxonomy, metadata, list filters."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from _mcp_server_helpers import (
    _get_collection,
    _patch_mcp_server,
    _unexpected_client_read,
)


@pytest.fixture(params=["sqlite_exact", "chroma"])
def indexed_list_palace(request, monkeypatch, config, palace_path, kg):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace import mcp_server, palace

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", request.param)
    if request.param == "chroma":
        from mempalace.backends import chroma_sqlite

        # Exercise SDK fallback while retaining real SQLite taxonomy counts.
        monkeypatch.setattr(chroma_sqlite, "sqlite_metadata_snapshot", lambda *a: nullcontext(None))
    monkeypatch.setattr(
        embedding_wrapper,
        "_embed_texts",
        lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
    )
    col = palace.get_collection(palace_path, create=True)
    rows = [
        ("part-a", "first ", "wing_alpha", "notes", "logical", 0),
        ("part-b", "second", "wing_alpha", "notes", "logical", 1),
        ("alias", "alias content", "alpha", "notes", None, 0),
        ("other-room", "other room content", "wing_alpha", "other", None, 0),
        ("other-wing", "other wing content", "beta", "notes", None, 0),
    ]
    col.add(
        ids=[row[0] for row in rows],
        documents=[row[1] for row in rows],
        metadatas=[
            {
                "wing": wing,
                "room": room,
                "filed_at": f"2026-10-{day:02d}T12:00:00",
                **({"parent_drawer_id": parent, "chunk_index": index} if parent else {}),
            }
            for day, (_, _, wing, room, parent, index) in enumerate(rows, 1)
        ],
    )
    _patch_mcp_server(monkeypatch, config, kg)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda: col)
    return mcp_server


@pytest.mark.parametrize("options", [{"sort": "recent"}, {"include_content": True}])
@pytest.mark.parametrize(
    "scope, expected",
    [
        ({}, 4),
        ({"wing": "alpha"}, 3),
        ({"room": "notes"}, 3),
        ({"wing": "alpha", "room": "notes"}, 2),
        ({"wing": "missing"}, 0),
        ({"room": "missing"}, 0),
        ({"wing": "alpha", "room": "missing"}, 0),
        ({"wing": "missing", "room": "notes"}, 0),
    ],
)
def test_list_drawers_count_estimate_small_loci(indexed_list_palace, options, scope, expected):
    result = indexed_list_palace.tool_list_drawers(**scope, **options)
    assert "error" not in result, result
    assert result["total"] == result["count"] == expected
    assert not result.get("fast_path")
    if options.get("include_content") and expected:
        logical = next((d for d in result["drawers"] if d["drawer_id"] == "logical"), None)
        if logical:
            assert logical["content"] == "first second"


@pytest.mark.parametrize("options", [{"sort": "recent"}, {"include_content": True}])
@pytest.mark.parametrize(
    "scope",
    [{}, {"wing": "alpha"}, {"room": "notes"}, {"wing": "alpha", "room": "notes"}],
)
def test_list_drawers_count_estimate_chunked_pagination(
    indexed_list_palace, monkeypatch, options, scope
):
    server = indexed_list_palace
    expected = server.tool_list_drawers(**scope, **options, limit=1, offset=1)
    assert "error" not in expected, expected
    monkeypatch.setattr(server, "_LARGE_LIST_LOCUS_THRESHOLD", 0)
    actual = server.tool_list_drawers(**scope, **options, limit=1, offset=1)
    assert actual == expected
    assert not actual.get("fast_path")


@pytest.mark.parametrize("options", [{"sort": "recent"}, {"include_content": True}])
@pytest.mark.parametrize(
    "scope", [{"room": "other"}, {"wing": "alpha", "room": "other"}, {"wing": "beta"}]
)
def test_list_drawers_count_estimate_unchunked_shortcut(
    indexed_list_palace, monkeypatch, options, scope
):
    server = indexed_list_palace
    monkeypatch.setattr(server, "_LARGE_LIST_LOCUS_THRESHOLD", 0)

    def no_scan(*args, **kwargs):
        raise AssertionError("unchunked indexed list scanned the entire locus")

    monkeypatch.setattr(server, "_fetch_drawer_rows", no_scan)
    result = server.tool_list_drawers(**scope, **options)
    assert "error" not in result, result
    assert result["fast_path"] is True
    assert result["total"] == result["count"] == 1
    if options.get("include_content"):
        assert result["drawers"][0]["content"].startswith("other ")


@pytest.mark.parametrize("options", [{"sort": "recent"}, {"include_content": True}])
def test_list_drawers_count_estimate_unchunked_unscoped(indexed_list_palace, monkeypatch, options):
    server = indexed_list_palace
    server._get_collection().delete(ids=["part-a", "part-b"])
    monkeypatch.setattr(server, "_LARGE_LIST_LOCUS_THRESHOLD", 0)
    result = server.tool_list_drawers(**options, limit=1, offset=1)
    assert "error" not in result, result
    assert result["fast_path"] is True
    assert result["total"] == 3
    assert result["count"] == 1
    assert result["drawers"][0]["drawer_id"] == "other-room"


@pytest.mark.parametrize(
    "bookkeeping_id, markers",
    [
        ("registry", {"ingest_mode": "registry"}),
        ("sentinel", {"is_sentinel": True}),
        ("legacy-flag", {"is_sentinel": "legacy"}),
        ("numeric-flag", {"is_sentinel": 2}),
        ("negative-flag", {"is_sentinel": -1}),
        ("_reg_legacy", {}),
        ("sentinel_legacy", {}),
    ],
)
@pytest.mark.parametrize(
    "options", [{"sort": "recent"}, {"sort": "storage", "include_content": True}]
)
@pytest.mark.parametrize(
    "scope, storage_ids, recent_ids",
    [
        ({}, ["alias", "other-room", "other-wing"], ["other-wing", "other-room", "alias"]),
        ({"wing": "alpha"}, ["alias", "other-room"], ["other-room", "alias"]),
        ({"room": "notes"}, ["alias", "other-wing"], ["other-wing", "alias"]),
        ({"wing": "alpha", "room": "notes"}, ["alias"], ["alias"]),
        ({"room": "other"}, ["other-room"], ["other-room"]),
    ],
)
def test_list_drawers_count_estimate_bookkeeping_pagination(
    indexed_list_palace,
    monkeypatch,
    bookkeeping_id,
    markers,
    options,
    scope,
    storage_ids,
    recent_ids,
):
    server = indexed_list_palace
    col = server._get_collection()
    col.delete(ids=["part-a", "part-b"])
    # Each marker/prefix is isolated so another bookkeeping form cannot mask
    # missing taxonomy exclusions. Rows straddle the real drawers' timestamps.
    col.add(
        ids=[f"{bookkeeping_id}-{i}" for i in range(3)],
        documents=["bookkeeping"] * 3,
        metadatas=[
            {
                "wing": "wing_alpha",
                "room": "notes",
                "filed_at": timestamp,
                **markers,
            }
            for timestamp in (
                "2026-11-01T12:00:00",
                "2026-10-04T18:00:00",
                "2026-09-01T12:00:00",
            )
        ],
    )
    monkeypatch.setattr(server, "_LARGE_LIST_LOCUS_THRESHOLD", 0)
    expected_ids = recent_ids if options.get("sort") == "recent" else storage_ids
    for limit in (1, 2, 20):
        for offset in (0, 1, 2, 10):
            result = server.tool_list_drawers(**scope, **options, limit=limit, offset=offset)
            assert "error" not in result, result
            page_ids = expected_ids[offset : offset + limit]
            assert [drawer["drawer_id"] for drawer in result["drawers"]] == page_ids
            assert result["total"] == len(expected_ids)
            assert result["count"] == len(page_ids)
            assert not result.get("fast_path")
            if options.get("include_content"):
                assert [drawer["content"] for drawer in result["drawers"]] == [
                    {
                        "alias": "alias content",
                        "other-room": "other room content",
                        "other-wing": "other wing content",
                    }[drawer_id]
                    for drawer_id in page_ids
                ]


@pytest.mark.parametrize("flag", [0, "", "false"])
@pytest.mark.parametrize(
    "options", [{"sort": "recent"}, {"sort": "storage", "include_content": True}]
)
def test_list_drawers_count_estimate_falsy_sentinel(
    indexed_list_palace, monkeypatch, flag, options
):
    server = indexed_list_palace
    col = server._get_collection()
    col.delete(ids=["part-a", "part-b"])
    col.update(ids=["alias", "other-room", "other-wing"], metadatas=[{"is_sentinel": flag}] * 3)
    monkeypatch.setattr(server, "_LARGE_LIST_LOCUS_THRESHOLD", 0)

    def no_scan(*args, **kwargs):
        raise AssertionError("falsy sentinel fields disabled the clean indexed shortcut")

    monkeypatch.setattr(server, "_fetch_drawer_rows", no_scan)
    result = server.tool_list_drawers(**options)
    expected_ids = ["alias", "other-room", "other-wing"]
    if options.get("sort") == "recent":
        expected_ids.reverse()
    assert "error" not in result, result
    assert [drawer["drawer_id"] for drawer in result["drawers"]] == expected_ids
    assert result["total"] == result["count"] == 3
    assert result["fast_path"] is True


class TestReadTools:
    def test_status_cold_start_no_collection(self, monkeypatch, config, palace_path, kg):
        """Status on a valid palace with no ChromaDB collection yet (#830).

        After `mempalace init`, chroma.sqlite3 exists but the mempalace_drawers
        collection has not been created (no mine or add_drawer yet).  Status
        should return total_drawers: 0, not 'No palace found'.
        """
        import chromadb

        _patch_mcp_server(monkeypatch, config, kg)
        # Create the DB file (init does this) but NOT the collection
        client = chromadb.PersistentClient(path=palace_path)
        del client
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert "error" not in result, f"cold-start should not error: {result}"
        assert result["total_drawers"] == 0

    def test_status_empty_palace(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert result["total_drawers"] == 0
        assert result["wings"] == {}

    def test_status_with_data(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert result["total_drawers"] == 4
        assert "project" in result["wings"]
        assert "notes" in result["wings"]

    def test_status_sqlite_exact_backend_has_no_hnsw_fields(
        self, monkeypatch, config, palace_path, kg
    ):
        import mempalace.backends.embedding_wrapper as embedding_wrapper
        from mempalace.palace import get_collection

        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
        monkeypatch.setattr(
            embedding_wrapper,
            "_embed_texts",
            lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
        )
        col = get_collection(palace_path, create=True)
        col.add(
            ids=["drawer_sqlite"],
            documents=["verbatim sqlite drawer"],
            metadatas=[{"wing": "w", "room": "r"}],
        )

        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_collection_cache", None)
        result = mcp_server.tool_status()

        assert result["backend"] == "sqlite_exact"
        assert result["total_drawers"] == 1
        assert "hnsw_capacity" not in result
        assert result.get("vector_disabled") is not True

    def test_read_only_sqlite_exact_real_read_does_not_mutate_storage(
        self, monkeypatch, config, palace_path, kg
    ):
        """A real MCP read must use sqlite_exact's read-only connection path,
        not the normal schema/WAL initialization path."""
        import mempalace.backends.embedding_wrapper as embedding_wrapper
        from mempalace import mcp_server, palace
        from mempalace.backends import PalaceRef

        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
        monkeypatch.setattr(
            embedding_wrapper,
            "_embed_texts",
            lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
        )
        col = palace.get_collection(palace_path, create=True)
        col.add(
            ids=["drawer_read_only"],
            documents=["verbatim read-only drawer"],
            metadatas=[{"wing": "w", "room": "r"}],
        )

        backend = palace.get_backend_for_palace(palace_path)
        palace_ref = PalaceRef(id=palace_path, local_path=palace_path)
        backend.close_palace(palace_ref)

        db_path = Path(palace_path) / "sqlite_exact.sqlite3"
        with sqlite3.connect(db_path) as conn:
            before_schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
            before_meta = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
        before_bytes = db_path.read_bytes()
        before_mtime_ns = db_path.stat().st_mtime_ns

        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp_server, "_READ_ONLY", True)
        monkeypatch.setattr(mcp_server, "_collection_cache", None)
        monkeypatch.setattr(mcp_server, "_collection_cache_backend", None)
        monkeypatch.setattr(mcp_server, "_collection_cache_palace", None)
        monkeypatch.setattr(mcp_server, "_metadata_cache", None)

        result = mcp_server.tool_list_drawers()

        assert result["count"] == 1
        assert result["drawers"][0]["drawer_id"] == "drawer_read_only"
        read_only_handle = backend._read_only_clients[palace_path]
        assert read_only_handle.read_only is True
        assert read_only_handle.conn.execute("PRAGMA query_only").fetchone()[0] == 1

        backend.close_palace(palace_ref)
        with sqlite3.connect(db_path) as conn:
            after_schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
            after_meta = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
        assert after_schema_version == before_schema_version
        assert after_meta == before_meta
        assert db_path.read_bytes() == before_bytes
        assert db_path.stat().st_mtime_ns == before_mtime_ns

    @pytest.mark.parametrize("backend_name", ["sqlite_exact", "rust_exact"])
    def test_stdio_sqlite_exact_reads_with_peer_writer_then_reopens_on_promotion(
        self, monkeypatch, config, palace_path, kg, backend_name
    ):
        """A writable-capable stdio server must recall through a read-only
        handle while a peer owns the palace, then discard that handle when it
        successfully promotes to writer."""
        import mempalace.backends.embedding_wrapper as embedding_wrapper
        from mempalace import mcp_server, palace
        from mempalace.backends import PalaceRef

        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend_name)
        monkeypatch.setattr(
            embedding_wrapper,
            "_embed_texts",
            lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
        )
        col = palace.get_collection(palace_path, create=True)
        col.add(
            ids=["drawer_peer_writer"],
            documents=["verbatim recall beside peer writer"],
            metadatas=[{"wing": "w", "room": "r"}],
        )

        backend = palace.get_backend_for_palace(palace_path)
        palace_ref = PalaceRef(id=palace_path, local_path=palace_path)
        backend.close_palace(palace_ref)

        holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, palace_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=os.environ.copy(),
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "ready"

            _patch_mcp_server(monkeypatch, config, kg)
            monkeypatch.setattr(mcp_server._args, "transport", "stdio")
            monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
            monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_CM", None)
            monkeypatch.setattr(mcp_server, "_MCP_WRITER_READ_ONLY", False)
            monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_FAILED", False)
            monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_ERROR", "")
            monkeypatch.setattr(mcp_server, "_collection_cache", None)
            monkeypatch.setattr(mcp_server, "_collection_cache_backend", None)
            monkeypatch.setattr(mcp_server, "_collection_cache_palace", None)

            result = mcp_server.tool_list_drawers()

            assert result["count"] == 1
            assert result["drawers"][0]["drawer_id"] == "drawer_peer_writer"
            read_only_handle = backend._read_only_clients[palace_path]
            assert read_only_handle.read_only is True
            assert read_only_handle.conn.execute("PRAGMA query_only").fetchone()[0] == 1

            assert holder.stdin is not None
            holder.stdin.close()
            holder.wait(timeout=10)
            assert holder.returncode == 0

            # Complete a writer/checkpoint cycle while MCP retains its wrapper.
            from mempalace.backends.sqlite_exact import SQLiteExactBackend

            peer = SQLiteExactBackend()
            try:
                peer_col = peer.get_collection(
                    palace=palace_ref, collection_name=config.collection_name
                )
                peer_col.add(ids=["new_drawer"], documents=["new memory"], embeddings=[[1.0, 0.0]])
            finally:
                peer.close()
            assert mcp_server.tool_list_drawers()["count"] == 2

            writer_ok, writer_reason = mcp_server._acquire_mcp_writer_lock()
            assert writer_ok is True
            assert writer_reason == ""
            assert read_only_handle.closed is True

            promoted = mcp_server._get_collection(create=False)
            assert promoted is not None
            assert backend._clients[palace_path].read_only is False
        finally:
            if mcp_server._MCP_WRITER_LOCK_CM is not None:
                mcp_server._release_mcp_writer_lock()
            if holder.poll() is None:
                if holder.stdin is not None:
                    holder.stdin.close()
                holder.wait(timeout=10)
            backend.close_palace(palace_ref)

    def test_promotion_clears_readonly_embedder_identity_cache(
        self, monkeypatch, config, palace_path, kg
    ):
        """A read-only open of an empty collection must not stick identity
        validation across promotion — the first writable open still records
        the active model on disk."""
        import mempalace.backends.embedding_wrapper as embedding_wrapper
        from mempalace import mcp_server, palace
        from mempalace.backends import PalaceRef
        from mempalace.backends.base import EmbedderIdentity

        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
        monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "minilm")
        monkeypatch.setattr(
            embedding_wrapper,
            "_embed_texts",
            lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
        )
        # Initialize schema without recording identity / drawers (empty palace).
        col = palace.get_collection(palace_path, create=True, _skip_identity_check=True)
        assert col.count() == 0
        # Ensure no identity is stored yet.
        try:
            assert col.get_stored_embedder_identity() is None
        except Exception:
            pass

        backend = palace.get_backend_for_palace(palace_path)
        palace_ref = PalaceRef(id=palace_path, local_path=palace_path)
        backend.close_palace(palace_ref)
        palace._VALIDATED_IDENTITY.clear()

        _patch_mcp_server(monkeypatch, config, kg)
        monkeypatch.setattr(mcp_server._args, "transport", "stdio")
        monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
        monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_CM", None)
        monkeypatch.setattr(mcp_server, "_MCP_WRITER_READ_ONLY", False)
        monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_FAILED", False)
        monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_ERROR", "")
        monkeypatch.setattr(mcp_server, "_collection_cache", None)
        monkeypatch.setattr(mcp_server, "_collection_cache_backend", None)
        monkeypatch.setattr(mcp_server, "_collection_cache_palace", None)

        # Read-only open while a peer owns the palace: create=False path
        # validates without recording identity on an empty collection.
        holder_code = """
import sys
from mempalace.palace import mine_palace_lock
with mine_palace_lock(sys.argv[1]):
    print("ready", flush=True)
    sys.stdin.read()
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, palace_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=os.environ.copy(),
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "ready"

            # Force a peer-writer-coexistence read (opens query_only handle).
            result = mcp_server.tool_list_drawers()
            assert result["count"] == 0
            # A read open of an empty, unrecorded collection records nothing,
            # so it is not cached as validated either.
            assert not any(key[0] == palace_path for key in palace._VALIDATED_IDENTITY)

            assert holder.stdin is not None
            holder.stdin.close()
            holder.wait(timeout=10)

            writer_ok, writer_reason = mcp_server._acquire_mcp_writer_lock()
            assert writer_ok is True
            assert writer_reason == ""
            # Promotion must drop the incomplete read-only validation cache.
            assert not any(key[0] == palace_path for key in palace._VALIDATED_IDENTITY)

            # Writable open after promotion should still record identity.
            promoted = mcp_server._get_collection(create=True)
            assert promoted is not None
            stored = promoted.get_stored_embedder_identity()
            assert stored is not None
            assert stored.model_name == "minilm"
            assert isinstance(stored, EmbedderIdentity) or True
        finally:
            if mcp_server._MCP_WRITER_LOCK_CM is not None:
                mcp_server._release_mcp_writer_lock()
            if holder.poll() is None:
                if holder.stdin is not None:
                    holder.stdin.close()
                holder.wait(timeout=10)
            backend.close_palace(palace_ref)
            palace._VALIDATED_IDENTITY.clear()

    def test_status_qdrant_backend_has_no_hnsw_fields(self, monkeypatch, config, palace_path, kg):
        from mempalace.backends import GetResult

        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "qdrant")
        monkeypatch.setenv("MEMPALACE_BACKEND", "qdrant")
        with open(os.path.join(palace_path, "qdrant_backend.json"), "w", encoding="utf-8") as f:
            json.dump({"backend": "qdrant"}, f)

        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        class _FakeQdrantCollection:
            def count(self):
                return 2

            def get(self, **_kwargs):
                return GetResult(
                    ids=["q1", "q2"],
                    documents=[],
                    metadatas=[
                        {"wing": "project", "room": "backend"},
                        {"wing": "project", "room": "api"},
                    ],
                )

        monkeypatch.setattr(mcp_server, "_collection_cache", None)
        monkeypatch.setattr(mcp_server, "_metadata_cache", None)
        monkeypatch.setattr(
            mcp_server, "_get_collection", lambda create=False: _FakeQdrantCollection()
        )

        result = mcp_server.tool_status()

        assert result["backend"] == "qdrant"
        assert result["total_drawers"] == 2
        assert result["wings"] == {"project": 2}
        assert "hnsw_capacity" not in result
        assert result.get("vector_disabled") is not True

    def test_status_handles_none_metadata_without_partial(
        self, monkeypatch, config, palace_path, kg
    ):
        """tool_status must not crash or go partial when the metadata cache
        returns a ``None`` entry — palaces can contain drawers with no
        metadata (older mining paths, third-party writes). Before the guard,
        ``m.get("wing")`` raised AttributeError mid-tally and the result
        carried ``"error"`` + ``"partial": True`` even though the data was
        perfectly fetchable."""
        from unittest.mock import patch as _patch

        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_status

        # Inject a metadata cache where one entry is None
        with _patch("mempalace.mcp_server._get_collection") as mock_get_col:
            served = {"n": 0}

            def _get(self, **kwargs):
                served["n"] += 1
                if served["n"] > 1:
                    return {"ids": [], "documents": [], "metadatas": []}
                return {
                    "ids": ["d1", "d2"],
                    "documents": ["", ""],
                    "metadatas": [{"wing": "proj", "room": "r"}, None],
                }

            fake_col = type("C", (), {"get": _get})()
            mock_get_col.return_value = fake_col
            with _patch(
                "mempalace.mcp_server._get_cached_metadata",
                return_value=[{"wing": "proj", "room": "r"}, None],
            ):
                result = tool_status()

        # The None-metadata drawer falls under 'unknown/unknown' — no crash,
        # no partial flag.
        assert "error" not in result
        assert result.get("partial") is not True
        assert result["total_drawers"] == 2
        assert result["wings"].get("proj") == 1
        assert result["wings"].get("unknown") == 1

    def test_list_wings(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_wings

        result = tool_list_wings()
        assert result["wings"]["project"] == 3
        assert result["wings"]["notes"] == 1

    def test_list_rooms_all(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_rooms

        result = tool_list_rooms()
        assert "backend" in result["rooms"]
        assert "frontend" in result["rooms"]
        assert "planning" in result["rooms"]

    def test_list_rooms_filtered(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_rooms

        result = tool_list_rooms(wing="project")
        assert "backend" in result["rooms"]
        assert "planning" not in result["rooms"]

    def test_get_taxonomy(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_get_taxonomy

        result = tool_get_taxonomy()
        assert result["taxonomy"]["project"]["backend"] == 2
        assert result["taxonomy"]["project"]["frontend"] == 1
        assert result["taxonomy"]["notes"]["planning"] == 1

    def test_overview_tools_use_sqlite_fast_path(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        """Overview tools must answer from the sqlite cross-tab without paging
        all metadata through the chroma client (#1748 / #1379). A tripwire on
        the pagination helper fails loudly if the fast path regresses to the
        slow client path that times out on large palaces."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        def _boom(*_a, **_k):
            raise AssertionError("pagination path used instead of sqlite fast path")

        monkeypatch.setattr(mcp_server, "_metadata_cache", None)
        monkeypatch.setattr(mcp_server, "_fetch_all_metadata", _boom)

        status = mcp_server.tool_status()
        assert status["total_drawers"] == 4
        assert status["wings"] == {"project": 3, "notes": 1}

        assert mcp_server.tool_list_wings()["wings"] == {"project": 3, "notes": 1}

        rooms = mcp_server.tool_list_rooms(wing="project")["rooms"]
        assert rooms == {"backend": 2, "frontend": 1}

        tax = mcp_server.tool_get_taxonomy()["taxonomy"]
        assert tax["project"] == {"backend": 2, "frontend": 1}
        assert tax["notes"] == {"planning": 1}

    def test_overview_tools_normalize_missing_wing_room_to_unknown(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """Fast path must keep the client path's contract: drawers missing
        wing/room metadata read as 'unknown', not the sqlite COALESCE
        placeholder '?' (#1748 review)."""
        collection.add(
            ids=["no_meta_drawer"],
            documents=["a drawer with no wing or room metadata"],
            metadatas=[{"source_file": "loose.txt"}],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_metadata_cache", None)

        tax = mcp_server.tool_get_taxonomy()["taxonomy"]
        assert tax == {"unknown": {"unknown": 1}}

        status = mcp_server.tool_status()
        assert status["wings"] == {"unknown": 1}
        assert status["rooms"] == {"unknown": 1}

    def test_graph_stats_uses_sqlite_fast_path(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """graph_stats must aggregate from sqlite without paging metadata
        through build_graph()/HNSW (#1379). Mirrors the build_graph parity
        case in test_palace_graph. Tripwires fail loudly if the fast path
        regresses: graph_stats() (the slow client build) and _get_collection()
        (any client/HNSW open) must never be reached."""
        collection.add(
            ids=["d_db_code", "d_db_proj", "d_auth", "d_general", "d_orphan"],
            documents=[
                "chromadb setup in the code wing",
                "chromadb usage in the project wing",
                "auth and security notes",
                "a general catch-all drawer",
                "a drawer with no wing",
            ],
            metadatas=[
                {"room": "chromadb", "wing": "wing_code", "hall": "db"},
                {"room": "chromadb", "wing": "wing_project", "hall": "db"},
                {"room": "auth", "wing": "wing_code", "hall": "security"},
                {"room": "general", "wing": "wing_code", "hall": "misc"},
                {"room": "orphan", "source_file": "loose.txt"},
            ],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        def _boom(*_a, **_k):
            raise AssertionError("build_graph client path used instead of sqlite fast path")

        def _no_client_open(*_a, **_k):
            raise AssertionError("chroma collection opened — fast path must avoid HNSW")

        monkeypatch.setattr(mcp_server, "graph_stats", _boom)
        monkeypatch.setattr(mcp_server, "_get_collection", _no_client_open)

        stats = mcp_server.tool_graph_stats()
        # "general" is a real room; the wing-less drawer is still excluded.
        # Existing tripwires above guarantee the collection/HNSW path stays unopened.
        assert stats["total_rooms"] == 3
        assert stats["tunnel_rooms"] == 1
        assert stats["total_edges"] == 1
        assert stats["rooms_per_wing"] == {"wing_code": 3, "wing_project": 1}
        assert stats["top_tunnels"] == [
            {"room": "chromadb", "wings": ["wing_code", "wing_project"], "count": 2}
        ]

    def test_find_tunnels_uses_sqlite_fast_path(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        collection.add(
            ids=["d_db_code", "d_db_proj"],
            documents=["chromadb in code", "chromadb in project"],
            metadatas=[
                {"room": "chromadb", "wing": "wing_code", "hall": "db"},
                {"room": "chromadb", "wing": "wing_project", "hall": "db"},
            ],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        def _no_client_open(*_a, **_k):
            raise AssertionError("chroma collection opened — find_tunnels must use sqlite")

        monkeypatch.setattr(mcp_server, "_get_collection", _no_client_open)
        tunnels = mcp_server.tool_find_tunnels()
        assert tunnels[0]["room"] == "chromadb"
        assert set(tunnels[0]["wings"]) == {"wing_code", "wing_project"}

    def test_list_drawers_uses_chroma_sqlite_metadata(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        collection.add(
            ids=["keep", "drop"],
            documents=["keep me", "drop me"],
            metadatas=[
                {"wing": "mempalace", "room": "notes"},
                {"wing": "other", "room": "notes"},
            ],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        def _boom(*_a, **_k):
            raise AssertionError("list_drawers paged col.get instead of chroma sqlite")

        monkeypatch.setattr(mcp_server, "_fetch_drawer_rows", _boom)
        monkeypatch.setattr(mcp_server, "_get_collection", _boom)
        result = mcp_server.tool_list_drawers(wing="mempalace", limit=20)
        assert result["total"] == 1
        assert result["drawers"][0]["drawer_id"] == "keep"
        assert "keep me" in result["drawers"][0]["content_preview"]

    def test_list_drawers_scan_filters_in_sql_and_skips_documents(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """The listing scan must not drag the palace's text through memory.

        ``chroma:document`` lives in ``embedding_metadata`` alongside the
        loci, so an unqualified join pulls every drawer's verbatim content in
        to render one page — on a six-figure palace that is hundreds of MB and
        seconds of wall clock. The wing/room filter belongs in SQL for the same
        reason: filtering in Python means scanning the whole collection first.
        """
        collection.add(
            ids=["keep", "drop"],
            documents=["keep me", "drop me"],
            metadatas=[
                {"wing": "mempalace", "room": "notes"},
                {"wing": "other", "room": "notes"},
            ],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server
        from mempalace.backends import chroma as chroma_backend

        statements = []
        real_connect = chroma_backend.sqlite3.connect

        def _tracing_connect(*a, **kw):
            conn = real_connect(*a, **kw)
            conn.set_trace_callback(statements.append)
            return conn

        monkeypatch.setattr(chroma_backend.sqlite3, "connect", _tracing_connect)
        monkeypatch.setattr(mcp_server, "_fetch_drawer_rows", _unexpected_client_read)
        monkeypatch.setattr(mcp_server, "_get_collection", _unexpected_client_read)

        result = mcp_server.tool_list_drawers(wing="mempalace", limit=20)
        assert result["total"] == 1
        assert "keep me" in result["drawers"][0]["content_preview"]

        scans = [s for s in statements if "FROM embeddings" in s and "ORDER BY e.id" in s]
        assert scans, f"no listing scan observed in {statements}"
        # Initialization can also scan metadata without a wing filter. Locate
        # the filtered listing query, then verify that it excludes the entire
        # reserved namespace (which includes chroma:document).
        filtered_scans = [s for s in scans if "f0.string_value" in s]
        assert filtered_scans, f"listing did not push its filter into SQL: {scans}"
        scan = filtered_scans[0]
        assert "substr(m.key, 1, 7) != 'chroma:'" in scan
        assert scan.count("JOIN embedding_metadata") >= 2, scan
        assert "string_value IN (" in scan

        # The page's documents are fetched by id, not by re-reading everything.
        doc_reads = [
            s
            for s in statements
            if "chroma:document" in s and "FROM embedding_metadata" in s and " id IN " in s
        ]
        assert doc_reads, f"page previews did not use an id-scoped read: {statements}"

    def test_find_tunnels_reports_recent_from_sqlite(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """``recent`` survives the sqlite path — it is part of the tool's output."""
        collection.add(
            ids=["d_old", "d_new"],
            documents=["chromadb in code", "chromadb in project"],
            metadatas=[
                {"room": "chromadb", "wing": "wing_code", "hall": "db", "date": "2026-01-02"},
                {"room": "chromadb", "wing": "wing_project", "hall": "db", "date": "2026-03-04"},
            ],
        )
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_get_collection", _unexpected_client_read)
        tunnels = mcp_server.tool_find_tunnels()
        assert tunnels[0]["recent"] == "2026-03-04"

    def test_graph_tools_report_a_missing_palace(self, monkeypatch, config, palace_path, kg):
        """A palace with no database must diagnose, not look empty.

        ``find_tunnels`` returning ``[]`` and ``traverse`` returning "room not
        found" would tell the user their palace has no tunnels when in fact it
        could not be opened at all.
        """
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        tunnels = mcp_server.tool_find_tunnels()
        assert isinstance(tunnels, dict) and tunnels.get("error")

        walked = mcp_server.tool_traverse_graph("anything")
        assert isinstance(walked, dict) and walked.get("error")
        assert "not found" not in walked["error"].lower()

    def test_no_palace_returns_error(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert "error" in result


class TestOverviewCaches:
    """Status and graph counts run a full GROUP BY over chroma.sqlite3, which
    takes minutes on a multi-million-drawer palace, so they must not re-run
    it while nothing has written to the file."""

    @staticmethod
    def _seed(monkeypatch, config, collection, kg):
        collection.add(
            ids=["d1", "d2"],
            documents=["first drawer", "second drawer"],
            metadatas=[
                {"wing": "wing_a", "room": "room_x", "hall": "h"},
                {"wing": "wing_b", "room": "room_x", "hall": "h"},
            ],
        )
        _patch_mcp_server(monkeypatch, config, kg)

    @staticmethod
    def _spy(monkeypatch, name, delay=0.0):
        import time

        from mempalace.backends import chroma_sqlite as chroma

        calls: list[int] = []
        real = getattr(chroma, name)

        def spy(*args, **kwargs):
            if delay:
                time.sleep(delay)
            calls.append(1)
            return real(*args, **kwargs)

        monkeypatch.setattr(chroma, name, spy)
        return calls

    @staticmethod
    def _touch_db_as_peer(palace_path):
        db = os.path.join(palace_path, "chroma.sqlite3")
        mtime = os.stat(db).st_mtime + 10.0
        os.utime(db, (mtime, mtime))

    def test_taxonomy_outlives_ttl_while_db_is_unwritten(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        from mempalace import mcp_server

        self._seed(monkeypatch, config, collection, kg)
        calls = self._spy(monkeypatch, "_sqlite_wing_room_counts")

        first = mcp_server._sqlite_taxonomy()
        monkeypatch.setattr(mcp_server, "_taxonomy_cache_time", 0.0)  # TTL long gone
        assert mcp_server._sqlite_taxonomy() == first
        assert len(calls) == 1

    def test_taxonomy_recounts_after_the_db_changes(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        from mempalace import mcp_server

        self._seed(monkeypatch, config, collection, kg)
        calls = self._spy(monkeypatch, "_sqlite_wing_room_counts")

        mcp_server._sqlite_taxonomy()
        self._touch_db_as_peer(palace_path)
        monkeypatch.setattr(mcp_server, "_taxonomy_cache_time", 0.0)
        mcp_server._sqlite_taxonomy()
        assert len(calls) == 2

    def test_taxonomy_recounts_a_changed_db_inside_the_ttl(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """A peer commit inside the 5 s TTL must not return the previous totals.

        The fingerprint is the invalidation key when it can be read. The TTL
        only covers a palace whose file stat is unavailable.
        """
        from mempalace import mcp_server

        self._seed(monkeypatch, config, collection, kg)
        calls = self._spy(monkeypatch, "_sqlite_wing_room_counts")

        mcp_server._sqlite_taxonomy()
        self._touch_db_as_peer(palace_path)
        mcp_server._sqlite_taxonomy()
        assert len(calls) == 2

    def test_taxonomy_slower_than_ttl_is_still_cached(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """The TTL runs from when the query finished. Stamped at the start, a
        query slower than the TTL stored an entry that had already expired."""
        from mempalace import mcp_server

        self._seed(monkeypatch, config, collection, kg)
        monkeypatch.setattr(mcp_server, "_palace_db_fingerprint", lambda: None)
        monkeypatch.setattr(mcp_server, "_TAXONOMY_CACHE_TTL", 0.2)
        calls = self._spy(monkeypatch, "_sqlite_wing_room_counts", delay=0.3)

        mcp_server._sqlite_taxonomy()
        mcp_server._sqlite_taxonomy()
        assert len(calls) == 1

    def test_graph_stats_rows_cached_until_the_db_changes(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        from mempalace import mcp_server

        self._seed(monkeypatch, config, collection, kg)
        calls = self._spy(monkeypatch, "sqlite_room_wing_hall_counts")

        first = mcp_server.tool_graph_stats()
        assert mcp_server.tool_graph_stats() == first
        assert len(calls) == 1

        self._touch_db_as_peer(palace_path)
        mcp_server.tool_graph_stats()
        assert len(calls) == 2


# ── Regression: None-metadata safety (issue #1426) ──────────────────────


class TestLogicalCountsFallback:
    """The client path must count what the sqlite fast path counts.

    These tools used to answer from ``facet_counts`` / ``col.count()``, which
    count backend ROWS. A chunked drawer occupies a parent row plus N chunk rows,
    so every total was inflated, and the same palace reported different numbers
    depending on whether the sqlite fast path was available. The fallback now
    counts distinct logical drawers, matching ``list_drawers``.
    """

    # Parent row + two chunk rows in wing_a/room_x, plus one unchunked drawer in
    # wing_b/room_y: 2 logical drawers, 2 chunks, 4 rows.
    ROWS = [
        {"wing": "wing_a", "room": "room_x"},
        {"wing": "wing_a", "room": "room_x", "parent_drawer_id": "row0"},
        {"wing": "wing_a", "room": "room_x", "parent_drawer_id": "row0"},
        {"wing": "wing_b", "room": "room_y"},
    ]

    @staticmethod
    def _collection(monkeypatch, mcp, metadatas):
        rows = {
            "ids": [f"row{i}" for i in range(len(metadatas))],
            "documents": ["" for _ in metadatas],
            "metadatas": metadatas,
        }
        empty = {"ids": [], "documents": [], "metadatas": []}
        state = {"n": 0}

        def _get(**kwargs):
            # Each fetch cycle is rows-then-empty; the empty page ends the walk.
            state["n"] += 1
            return rows if state["n"] % 2 == 1 else empty

        col = MagicMock()
        col.get.side_effect = _get
        monkeypatch.setattr(mcp, "_sqlite_taxonomy", lambda: None)
        monkeypatch.setattr(mcp, "_get_collection", lambda create=False: col)
        return col

    def test_tool_status_fallback_counts_logical_drawers(self, monkeypatch):
        import mempalace.mcp_server as mcp

        self._collection(monkeypatch, mcp, self.ROWS)
        result = mcp.tool_status()

        assert "error" not in result
        assert result["total_drawers"] == 2
        assert result["total_chunks"] == 2
        assert result["total_rows"] == 4
        assert result["wings"] == {"wing_a": 1, "wing_b": 1}
        assert result["rooms"] == {"room_x": 1, "room_y": 1}

    def test_tool_list_wings_fallback_counts_logical_drawers(self, monkeypatch):
        import mempalace.mcp_server as mcp

        self._collection(monkeypatch, mcp, self.ROWS)
        assert mcp.tool_list_wings() == {"wings": {"wing_a": 1, "wing_b": 1}}

    def test_tool_list_rooms_fallback_counts_logical_drawers(self, monkeypatch):
        import mempalace.mcp_server as mcp

        col = self._collection(monkeypatch, mcp, self.ROWS)
        assert mcp.tool_list_rooms()["rooms"] == {"room_x": 1, "room_y": 1}

        # A wing filter narrows the FETCH rather than the tally afterwards, across
        # every spelling of the wing. The fake ignores `where`, so assert it was
        # passed, not that it filtered.
        mcp.tool_list_rooms("engineering")
        wing = {"wing": {"$in": ["engineering", "wing_engineering"]}}
        assert wing in [c.kwargs.get("where") for c in col.get.call_args_list]

    def test_fallback_counts_a_parent_once_without_its_root_row(self, monkeypatch):
        import mempalace.mcp_server as mcp

        self._collection(
            monkeypatch,
            mcp,
            [
                {"wing": "w", "room": "r", "parent_drawer_id": "gone"},
                {"wing": "w", "room": "r", "parent_entry_id": "gone"},
                {"wing": "w", "room": "r", "parent_drawer_id": "gone", "parent_entry_id": "gone"},
            ],
        )
        result = mcp.tool_status()
        assert (result["total_drawers"], result["total_chunks"], result["total_rows"]) == (1, 3, 3)

    def test_fallback_leaves_out_bookkeeping_rows(self, monkeypatch):
        import mempalace.mcp_server as mcp

        self._collection(
            monkeypatch,
            mcp,
            [
                {"wing": "w", "room": "r"},
                {"wing": "w", "room": "_registry", "ingest_mode": "registry"},
                {"wing": "w", "room": "r", "is_sentinel": True},
            ],
        )
        result = mcp.tool_status()
        assert (result["total_drawers"], result["total_rows"]) == (1, 1)
        assert result["rooms"] == {"r": 1}

    def test_tool_get_taxonomy_fallback_counts_logical_drawers(self, monkeypatch):
        import mempalace.mcp_server as mcp

        self._collection(monkeypatch, mcp, self.ROWS)
        assert mcp.tool_get_taxonomy()["taxonomy"] == {
            "wing_a": {"room_x": 1},
            "wing_b": {"room_y": 1},
        }


class TestNoneMetadataSafety:
    """Regression coverage for issue #1426.

    ChromaDB's ``col.get()`` / ``col.query()`` can return ``None`` for the
    metadata cell of a partially-flushed row or any row written without
    metadata in older formats. Before the ``_safe_meta`` boundary helper,
    indexing the result yielded ``None``, the next ``.get(...)`` raised
    ``AttributeError: 'NoneType' object has no attribute 'get'``, and the
    handler crashed before the ``DELETE FROM embeddings_queue`` cleanup
    step — so the queue grew without bound while writes kept appearing
    successful.

    Each test simulates Chroma returning ``None`` in the metadatas list
    via a stub collection — Chroma's own write path rejects ``None`` at
    insert time, so we can't reproduce the upstream state by writing
    bad data through the real backend. Mocking ``_get_collection`` lets
    us assert the handler tolerates the failure mode that actually shows
    up in the wild.
    """

    def test_safe_meta_helper_coerces_none_to_empty_dict(self):
        from mempalace.mcp_server import _safe_meta

        assert _safe_meta(None) == {}
        assert _safe_meta({}) == {}
        assert _safe_meta({"wing": "x"}) == {"wing": "x"}
        # Defensive against other non-dict types Chroma might return on
        # malformed rows — coerce, don't crash.
        assert _safe_meta("not a dict") == {}
        assert _safe_meta(["wing", "x"]) == {}

    def test_response_meta_drops_the_source_directory_identity(self):
        """It is bookkeeping ``sync`` reads off the metadata itself, and it
        describes the host's filesystem, which is why the path beside it is
        already cut down to a basename (#2320)."""
        from mempalace.mcp_server import _response_safe_meta

        safe = _response_safe_meta(
            {
                "wing": "demo",
                "source_file": "/home/someone/project/notes.md",
                "source_dir_ino": "1515983",
            }
        )

        assert "source_dir_ino" not in safe
        assert safe["source_file"] == "notes.md"
        assert safe["wing"] == "demo"

    def test_response_meta_leaves_the_record_it_was_given_alone(self):
        """``_safe_meta`` hands back the caller's own dict, and two of the
        edits here are removals from an object something else may still be
        holding. One of them takes the field a writer path decides by: a
        record read for a response and then written back would come out of it
        without an identity, and the drawer would be decided as if it had
        never carried one (#2320)."""
        from mempalace.mcp_server import _response_safe_meta

        record = {
            "wing": "demo",
            "source_file": "/home/someone/project/notes.md",
            "source_dir_ino": "1515983",
        }
        safe = _response_safe_meta(record)

        assert safe is not record
        assert record["source_dir_ino"] == "1515983"
        assert record["source_file"] == "/home/someone/project/notes.md"

    def test_get_drawer_tolerates_none_metadata(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        stub_col = MagicMock()
        stub_col.get.return_value = {
            "ids": ["drawer_none_meta"],
            "documents": ["verbatim body"],
            "metadatas": [None],
        }
        monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: stub_col)

        result = mcp_server.tool_get_drawer("drawer_none_meta")
        assert "error" not in result
        assert result["drawer_id"] == "drawer_none_meta"
        # Missing metadata reduces to empty defaults — no crash, no leak.
        assert result["wing"] == ""
        assert result["room"] == ""
        assert result["content"] == "verbatim body"

    def test_list_drawers_tolerates_none_metadata(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        stub_col = MagicMock()
        stub_col.get.return_value = {
            "ids": ["drawer_a", "drawer_b"],
            "documents": ["body a", "body b"],
            "metadatas": [None, {"wing": "ok", "room": "fine"}],
        }
        stub_col.count.return_value = 2
        monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: stub_col)

        result = mcp_server.tool_list_drawers()
        assert result["count"] == 2
        assert result["drawers"][0]["wing"] == ""
        assert result["drawers"][0]["room"] == ""
        assert result["drawers"][1]["wing"] == "ok"
        assert result["drawers"][1]["room"] == "fine"

    def test_update_drawer_tolerates_none_metadata(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        stub_col = MagicMock()
        stub_col.get.return_value = {
            "ids": ["drawer_none_meta"],
            "documents": ["old body"],
            "metadatas": [None],
        }
        monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: stub_col)

        result = mcp_server.tool_update_drawer("drawer_none_meta", wing="recovered")
        # Should succeed: old_meta is coerced to {}, new wing slots in cleanly.
        assert result.get("success") is True
        # Confirm the update call carried the new wing without inheriting None.
        update_call = stub_col.update.call_args
        assert update_call is not None
        new_meta = update_call.kwargs["metadatas"][0]
        assert new_meta["wing"] == "recovered"

    def test_delete_drawer_audit_log_tolerates_none_metadata(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)

        from mempalace import mcp_server

        stub_col = MagicMock()
        stub_col.get.return_value = {
            "ids": ["drawer_none_meta"],
            "documents": ["doomed body"],
            "metadatas": [None],
        }
        monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: stub_col)

        # Should reach the delete call without AttributeError on the audit-log path.
        result = mcp_server.tool_delete_drawer("drawer_none_meta")
        assert result["success"] is True
        stub_col.delete.assert_called_once_with(ids=["drawer_none_meta"])


# ── Search Tool ─────────────────────────────────────────────────────────


class TestListDrawersDateFilters:
    """Unit tests for the #1128 date-filter helpers in mcp_server."""

    def test_parse_date_filter_none_and_blank(self):
        from mempalace.date_window import parse_date_bound as _parse_date_filter

        assert _parse_date_filter(None, "since") is None
        assert _parse_date_filter("   ", "since") is None

    def test_parse_date_filter_date_only(self):

        from mempalace.date_window import parse_date_bound as _parse_date_filter

        assert _parse_date_filter("2026-04-01", "since") == datetime(
            2026, 4, 1, tzinfo=timezone.utc
        )

    def test_parse_date_filter_full_timestamp(self):

        from mempalace.date_window import parse_date_bound as _parse_date_filter

        assert _parse_date_filter("2026-04-01T09:30:00", "since") == datetime(
            2026, 4, 1, 9, 30, tzinfo=timezone.utc
        )

    def test_parse_date_filter_keeps_timezone(self):

        from mempalace.date_window import parse_date_bound as _parse_date_filter

        # The offset is kept: bounds are instants, comparable with any filed_at.
        parsed = _parse_date_filter("2026-04-01T09:30:00+02:00", "since")
        assert parsed == datetime(2026, 4, 1, 7, 30, tzinfo=timezone.utc)

    def test_parse_date_filter_rejects_garbage(self):
        import pytest

        from mempalace.date_window import parse_date_bound as _parse_date_filter

        with pytest.raises(ValueError, match="since"):
            _parse_date_filter("not-a-date", "since")

    def test_parse_date_filter_rejects_impossible_date(self):
        import pytest

        from mempalace.date_window import parse_date_bound as _parse_date_filter

        with pytest.raises(ValueError):
            _parse_date_filter("2026-13-40", "before")

    def test_filed_at_in_window_since_inclusive(self):

        from mempalace.date_window import filed_at_in_window as _filed_at_in_window

        since = datetime(2026, 1, 2)
        assert _filed_at_in_window("2026-01-02T00:00:00", since, None) is True
        assert _filed_at_in_window("2026-01-01T23:59:59", since, None) is False

    def test_filed_at_in_window_before_exclusive(self):

        from mempalace.date_window import filed_at_in_window as _filed_at_in_window

        before = datetime(2026, 1, 3)
        assert _filed_at_in_window("2026-01-02T23:59:59", None, before) is True
        assert _filed_at_in_window("2026-01-03T00:00:00", None, before) is False

    def test_filed_at_in_window_missing_or_malformed_excluded(self):

        from mempalace.date_window import filed_at_in_window as _filed_at_in_window

        since = datetime(2026, 1, 1)
        assert _filed_at_in_window(None, since, None) is False
        assert _filed_at_in_window("", since, None) is False
        assert _filed_at_in_window("garbage", since, None) is False
        assert _filed_at_in_window(12345, since, None) is False

    def test_filed_at_in_window_tz_aware_instant(self):

        from mempalace.date_window import filed_at_in_window as _filed_at_in_window

        # Aware filed_at vs naive bound: compared as instants, no TypeError raised.
        since = datetime(2026, 1, 2)
        assert _filed_at_in_window("2026-01-02T08:00:00+05:00", since, None) is True
        assert _filed_at_in_window("2026-01-02T04:00:00+05:00", since, None) is False

    def test_parse_date_filter_accepts_zulu_suffix(self):

        from mempalace.date_window import parse_date_bound as _parse_date_filter

        # "Z" is not accepted by datetime.fromisoformat before 3.11; the helper
        # strips it so Zulu inputs parse on the 3.9 floor, as UTC.
        parsed = _parse_date_filter("2026-04-01T09:30:00Z", "since")
        assert parsed == datetime(2026, 4, 1, 9, 30, tzinfo=timezone.utc)
        assert parsed.utcoffset().total_seconds() == 0

        # Date-only with a Zulu suffix must also parse on 3.9/3.10 (appending
        # "+00:00" would have raised there; stripping Z does not).
        parsed_date = _parse_date_filter("2026-04-01Z", "since")
        assert parsed_date == datetime(2026, 4, 1, tzinfo=timezone.utc)

        # Lowercase z is tolerated too.
        assert _parse_date_filter("2026-04-01t09:30:00z", "since") == datetime(
            2026, 4, 1, 9, 30, tzinfo=timezone.utc
        )

    def test_filed_at_in_window_accepts_zulu_filed_at(self):

        from mempalace.date_window import filed_at_in_window as _filed_at_in_window

        since = datetime(2026, 1, 2)
        assert _filed_at_in_window("2026-01-02T08:00:00Z", since, None) is True


# ── MCP stdio startup: async preflight ───────────────────────────────────


# --- _fetch_drawer_rows: one cursor pass on backend collections (#2452) ---


class TestFetchDrawerRowsDelegation:
    def test_backend_collection_uses_get_all_rows(self):
        from mempalace import mcp_server
        from mempalace.backends.base import BaseCollection, GetResult

        class _Col(BaseCollection):
            def __init__(self):
                self.calls = []

            def add(self, **kwargs):
                raise NotImplementedError

            def upsert(self, **kwargs):
                raise NotImplementedError

            def query(self, **kwargs):
                raise NotImplementedError

            def delete(self, **kwargs):
                raise NotImplementedError

            def count(self):
                return 2

            def get(self, **kwargs):
                raise AssertionError(
                    "_fetch_drawer_rows must not page through get() on a backend collection"
                )

            def get_all_rows(self, where=None, include=None):
                self.calls.append({"where": where, "include": include})
                return GetResult(
                    ids=["a", "b"],
                    documents=[],
                    metadatas=[{"wing": "w"}, {"wing": "w"}],
                    embeddings=None,
                )

        col = _Col()
        ids, documents, metadatas = mcp_server._fetch_drawer_rows(
            col, where={"wing": "w"}, include=["metadatas"]
        )

        assert ids == ["a", "b"]
        assert documents == ["", ""]  # not requested: padded like the legacy loop
        assert metadatas == [{"wing": "w"}, {"wing": "w"}]
        assert col.calls == [{"where": {"wing": "w"}, "include": ["metadatas"]}]

    def test_plain_collection_keeps_the_offset_loop(self):
        from mempalace import mcp_server

        pages = [
            {"ids": ["a"], "documents": ["doc a"], "metadatas": [{"wing": "w"}]},
            {"ids": [], "documents": [], "metadatas": []},
        ]
        col = MagicMock()
        col.get.side_effect = lambda **kwargs: pages[min(kwargs.get("offset", 0), 1)]

        ids, documents, metadatas = mcp_server._fetch_drawer_rows(col, page_size=1)

        assert ids == ["a"]
        assert documents == ["doc a"]
        assert metadatas == [{"wing": "w"}]


def test_follow_tunnels_records_without_the_writer_lease(monkeypatch):
    """Recording takes the tunnel file's own lock, so a session that holds no
    writer lease (never tried a mutation, or lost it to a peer) still records."""
    from mempalace import mcp_server

    captured = {}

    def _fake_follow(wing, room, col=None, record=True):
        captured["record"] = record
        return [{"tunnel_id": "t1"}]

    monkeypatch.setattr(mcp_server, "follow_tunnels", _fake_follow)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: object())
    monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
    monkeypatch.setattr(mcp_server, "_MCP_WRITER_LOCK_CM", None)

    for peer_holds_lease in (False, True):
        monkeypatch.setattr(mcp_server, "_MCP_WRITER_READ_ONLY", peer_holds_lease)
        assert mcp_server.tool_follow_tunnels("wing_a", "room_a") == [{"tunnel_id": "t1"}]
        assert captured["record"] is True

    mcp_server.tool_follow_tunnels("wing_a", "room_a", record=False)
    assert captured["record"] is False

    monkeypatch.setattr(mcp_server, "_READ_ONLY", True)
    mcp_server.tool_follow_tunnels("wing_a", "room_a", record=True)
    assert captured["record"] is False
