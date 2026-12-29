"""Tests for HNSW native-crash probe and FTS5/BM25 lexical fallback."""

import glob
import os
import signal
import struct
import subprocess
from unittest.mock import MagicMock, patch

import pytest

import mempalace.searcher as searcher


@pytest.fixture(autouse=True)
def _clear_probe_cache(tmp_path, monkeypatch):
    searcher._open_probe_cache.clear()
    monkeypatch.setattr(searcher.tempfile, "gettempdir", lambda: str(tmp_path))
    yield
    searcher._open_probe_cache.clear()


@pytest.mark.parametrize(
    ("returncode", "expected_status"),
    [
        (0, "ok"),
        (1, "ok"),
        (2, "ok"),
        (-signal.SIGSEGV, "crash"),
        (-signal.SIGABRT, "crash"),
        (-signal.SIGBUS, "crash"),
        (3221225477, "crash"),  # 0xC0000005 Windows ACCESS_VIOLATION
        (0xC0000409, "crash"),  # Windows STATUS_STACK_BUFFER_OVERRUN
    ],
)
def test_probe_chromadb_open_classifies_returncodes(returncode, expected_status):
    proc = MagicMock(returncode=returncode)
    with patch.object(searcher.subprocess, "run", return_value=proc):
        assert searcher._probe_chromadb_open("/fake/palace", "mempalace_drawers") == expected_status


def test_probe_chromadb_open_reports_timeout_separately():
    with patch.object(
        searcher.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd=["python"], timeout=15),
    ):
        assert searcher._probe_chromadb_open("/fake/palace", "mempalace_drawers") == "timeout"


def test_probe_chromadb_open_uses_read_only_and_fixed_vector_query():
    proc = MagicMock(returncode=0)
    with patch.object(searcher.subprocess, "run", return_value=proc) as run_mock:
        assert searcher._probe_chromadb_open("/fake/palace", "mempalace_drawers") == "ok"
    cmd = run_mock.call_args[0][0]
    script = cmd[2]
    assert "read_only=True" in script
    assert "query_embeddings=" in script


def test_probe_cache_persists_across_in_memory_reset_and_invalidates_on_change(tmp_path):
    sig_v1 = ("seg1", (("data_level0.bin", (1, 100, 10)),))
    sig_v2 = ("seg1", (("data_level0.bin", (1, 200, 12)),))
    palace = str(tmp_path / "palace")

    with (
        patch("mempalace.backends.chroma.hnsw_segment_signature", return_value=sig_v1),
        patch.object(searcher, "_probe_chromadb_open", return_value="ok") as probe_mock,
    ):
        assert searcher._chromadb_open_status(palace, "mempalace_drawers") == "ok"
        assert searcher._chromadb_open_status(palace, "mempalace_drawers") == "ok"
        assert probe_mock.call_count == 1

        # Simulate a fresh CLI process by clearing only the in-memory cache: disk cache must hit
        searcher._open_probe_cache.clear()
        assert searcher._chromadb_open_status(palace, "mempalace_drawers") == "ok"
        assert probe_mock.call_count == 1

    # Segment file change must invalidate both memory and disk cache
    with (
        patch("mempalace.backends.chroma.hnsw_segment_signature", return_value=sig_v2),
        patch.object(searcher, "_probe_chromadb_open", return_value="crash") as probe_mock,
    ):
        assert searcher._chromadb_open_status(palace, "mempalace_drawers") == "crash"
        assert probe_mock.call_count == 1


def test_cli_search_distinguishes_crash_and_timeout_notices(capsys):
    fake_bm25 = {
        "results": [
            {
                "text": "fallback drawer text",
                "wing": "w",
                "room": "r",
                "source_file": "notes.md",
                "bm25_score": 1.5,
            }
        ]
    }
    with (
        patch.object(searcher, "resolve_backend_name", return_value="chroma"),
        patch.object(searcher, "_hnsw_capacity_diverged", return_value=False),
        patch.object(searcher, "_chromadb_open_status", return_value="crash"),
        patch.object(searcher, "_bm25_only_via_sqlite", return_value=fake_bm25),
    ):
        searcher.search("fallback", "/fake/palace")
    out_crash = capsys.readouterr().out
    assert "crashed while probing the HNSW index" in out_crash
    assert "fallback drawer text" in out_crash

    with (
        patch.object(searcher, "resolve_backend_name", return_value="chroma"),
        patch.object(searcher, "_hnsw_capacity_diverged", return_value=False),
        patch.object(searcher, "_chromadb_open_status", return_value="timeout"),
        patch.object(searcher, "_bm25_only_via_sqlite", return_value=fake_bm25),
    ):
        searcher.search("fallback", "/fake/palace")
    out_timeout = capsys.readouterr().out
    assert "probe timed out" in out_timeout
    assert "crashed" not in out_timeout


def test_cli_search_skips_probe_when_collection_already_provided():
    fake_col = MagicMock()
    fake_col.metadata = {"hnsw:space": "cosine"}
    fake_col.query.return_value = {"documents": [[]], "metadatas": [[]], "distances": [[]]}
    with patch.object(searcher, "_chromadb_open_status") as probe_mock:
        searcher.search("hello", "/fake/palace", collection=fake_col)
    probe_mock.assert_not_called()


def test_search_memories_falls_back_to_bm25_on_probe_crash():
    fake_bm25 = {"results": [{"text": "mcp lexical hit", "wing": "w", "room": "r"}], "filters": {}}
    with (
        patch.object(searcher, "resolve_backend_name", return_value="chroma"),
        patch.object(searcher, "_chromadb_open_status", return_value="crash"),
        patch.object(searcher, "_vector_disabled_search", return_value=fake_bm25),
    ):
        res = searcher.search_memories("lexical", "/fake/palace")
    assert res["vector_disabled"] is True
    assert "crashed" in res["vector_disabled_reason"]
    assert res["results"][0]["text"] == "mcp lexical hit"


def test_real_damaged_data_level0_segment_detected_by_probe(tmp_path):
    chromadb = pytest.importorskip("chromadb")
    palace_dir = tmp_path / "palace"
    palace_dir.mkdir()

    client = chromadb.PersistentClient(path=str(palace_dir))
    col = client.get_or_create_collection(
        "mempalace_drawers",
        metadata={"hnsw:space": "cosine", "hnsw:sync_threshold": 10, "hnsw:batch_size": 10},
    )
    n = 40
    col.add(
        ids=[f"d{i}" for i in range(n)],
        documents=[f"drawer {i} about resilient search fallback" for i in range(n)],
        embeddings=[[float((i + j) % 17) / 17.0 for j in range(32)] for i in range(n)],
        metadatas=[{"wing": "w", "room": "r", "source_file": f"f{i}.md"} for i in range(n)],
    )
    del col, client

    # Healthy palace passes the real subprocess probe
    assert searcher._chromadb_open_status(str(palace_dir), "mempalace_drawers") == "ok"

    # Overwrite level-0 neighbour links with out-of-range node IDs so query() segfaults
    bins = glob.glob(os.path.join(str(palace_dir), "*", "data_level0.bin"))
    assert bins, "expected persisted data_level0.bin"
    hdr_path = os.path.join(os.path.dirname(bins[0]), "header.bin")
    _ver, _off0, _max_el, cur_el, size_per_el = struct.unpack_from(
        "<IQQQQ", open(hdr_path, "rb").read(), 0
    )
    assert cur_el > 0
    data = bytearray(open(bins[0], "rb").read())
    for i in range(cur_el):
        struct.pack_into("<HHI", data, i * size_per_el, 1, 0, 0x3FFFFFFF)
    open(bins[0], "wb").write(data)

    # Disk + memory cache must invalidate on file change and catch the real native crash
    assert searcher._chromadb_open_status(str(palace_dir), "mempalace_drawers") == "crash"
    assert searcher._chromadb_open_crashes(str(palace_dir), "mempalace_drawers") is True
