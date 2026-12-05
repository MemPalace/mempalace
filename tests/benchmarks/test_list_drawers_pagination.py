"""Synthetic drawer-pagination latency; run with ``pytest -s`` and ``--bench-report``."""

import math
import statistics
import time
from pathlib import Path

import chromadb
import pytest
from chromadb.config import Settings

from mempalace.backends._inproc_sqlite import release
from mempalace.config import MempalaceConfig
from tests.benchmarks.report import record_metric


@pytest.mark.benchmark
@pytest.mark.parametrize("drawer_count", [5_000, 20_000])
def test_storage_page_latency(drawer_count, tmp_path, monkeypatch):
    from mempalace import mcp_server

    palace = str(tmp_path / "palace")
    client = chromadb.PersistentClient(path=palace, settings=Settings(anonymized_telemetry=False))
    try:
        collection = client.create_collection("mempalace_drawers", embedding_function=None)
        for start in range(0, drawer_count, 500):
            stop = min(start + 500, drawer_count)
            collection.add(
                ids=[f"drawer_{i:05d}" for i in range(start, stop)],
                documents=[f"Verbatim synthetic drawer {i}" for i in range(start, stop)],
                metadatas=[
                    {
                        "wing": "benchmark",
                        "room": "pagination",
                        "filed_at": f"2026-01-{(i % 28) + 1:02d}T00:00:00",
                    }
                    for i in range(start, stop)
                ],
                embeddings=[[float(i + 1), 1.0] for i in range(start, stop)],
            )

        monkeypatch.setattr(mcp_server, "_config", MempalaceConfig(palace_path=palace))
        monkeypatch.setattr(mcp_server, "_is_chroma_backend", lambda: True)
        monkeypatch.setattr(mcp_server, "_palace_known_wings", lambda: {"benchmark"})
        monkeypatch.setattr(
            mcp_server,
            "_get_collection",
            lambda: pytest.fail("ready SQLite listing opened the collection"),
        )

        for offset in (0, drawer_count - 20):
            expected = [f"drawer_{i:05d}" for i in range(offset, offset + 20)]
            mcp_server.tool_list_drawers(wing="benchmark", limit=20, offset=offset)
            samples = []
            for _ in range(30):
                started = time.perf_counter()
                result = mcp_server.tool_list_drawers(wing="benchmark", limit=20, offset=offset)
                samples.append((time.perf_counter() - started) * 1000)
                assert result["total"] == drawer_count
                assert [drawer["drawer_id"] for drawer in result["drawers"]] == expected
                assert all(
                    drawer["content_preview"] == f"Verbatim synthetic drawer {i}"
                    for i, drawer in zip(range(offset, offset + 20), result["drawers"])
                )

            p50 = statistics.median(samples)
            p95 = sorted(samples)[math.ceil(len(samples) * 0.95) - 1]
            category = "list_drawers_pagination"
            record_metric(category, f"drawers_{drawer_count}_offset_{offset}_p50_ms", p50)
            record_metric(category, f"drawers_{drawer_count}_offset_{offset}_p95_ms", p95)
            print(f"drawers={drawer_count} offset={offset} p50={p50:.1f}ms p95={p95:.1f}ms")
    finally:
        client.close()
        release(str(Path(palace) / "chroma.sqlite3"))
