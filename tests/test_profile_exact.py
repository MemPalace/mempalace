"""The exact profile should be local, reproducible and safe to share as counts."""

import json
import subprocess
import sys
from pathlib import Path

from mempalace.backends.sqlite_exact import SQLiteExactBackend


def test_exact_profile_read_only_and_text_free(tmp_path):
    backend = SQLiteExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "mempalace_drawers", create=True)
        col.add(
            ids=["private-id-1", "private-id-2"],
            documents=["needle private-a", "needle private-b"],
            metadatas=[{"wing": "private-wing", "room": "private-room"}, {"wing": "other"}],
            embeddings=[[1, 0], [0, 1]],
        )
    finally:
        backend.close()
    database = tmp_path / "sqlite_exact.sqlite3"
    before = database.read_bytes()
    args = [
        sys.executable,
        "-m",
        "benchmarks.profile_exact",
        "--backend",
        "sqlite_exact",
        "--palace",
        str(tmp_path),
        "--wing",
        "private-wing",
        "--room",
        "private-room",
        "--lexical",
        "needle",
        "--repeat",
        "2",
    ]

    def run():
        out = subprocess.check_output(args, text=True, cwd=Path(__file__).parents[1], timeout=30)
        assert "private-" not in out and "needle" not in out and str(tmp_path) not in out
        return json.loads(out)

    first, second = run(), run()
    assert before == database.read_bytes()
    assert first["rows"] == first["dimension"] == 2
    assert first["before_mib"]["rss"] > 0
    assert list(first["stages"]) == ["all", "wing", "room", "lexical"]
    for name, stage in first["stages"].items():
        assert stage["hits"] == (6 if name == "all" else 3)
        assert stage["cache"]["numpy_matrices"] == 1
        assert stage["cache"]["vector_bytes"] == 16
        assert stage["ranked_ids_sha256"] == second["stages"][name]["ranked_ids_sha256"]


def test_shared_profile_requires_native_and_can_start_filtered(tmp_path, monkeypatch):
    import argparse
    import runpy

    import pytest

    from mempalace.backends import rust_exact

    # Pytest also places tests/benchmarks on the import path.
    profile = runpy.run_path(str(Path(__file__).parents[1] / "benchmarks/profile_exact.py"))[
        "profile"
    ]

    backend = SQLiteExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "mempalace_drawers", create=True)
        col.add(
            ids=["one", "two"],
            documents=["abc", "def"],
            metadatas=[{"wing": "w", "room": "r"}, {"wing": "z", "room": "r"}],
            embeddings=[[1, 0], [0, 1]],
        )
    finally:
        backend.close()
    opts = argparse.Namespace(
        backend="rust_exact",
        palace=tmp_path,
        collection="mempalace_drawers",
        wing="w",
        room="r",
        lexical=None,
        repeat=2,
        k=2,
        seed=42,
        require_shared=True,
        return_embeddings=True,
        room_first=True,
    )
    if hasattr(rust_exact._NativeVectorIndex, "__array_interface__"):
        stages = profile(opts)["stages"]
        assert list(stages) == ["room", "all", "wing", "embeddings"]
        assert stages["all"]["ranked_ids_sha256"] == stages["embeddings"]["ranked_ids_sha256"]
        assert all(stage["cache"]["vector_bytes"] == 16 for stage in stages.values())
        assert all(stage["cache"]["shared_matrices"] == 1 for stage in stages.values())
    monkeypatch.setattr(rust_exact, "_NativeVectorIndex", None)
    with pytest.raises(RuntimeError, match="one shared float32 matrix"):
        profile(opts)


def test_text_profile_cycles_private_queries_and_checks_records_without_vectors(tmp_path):
    backend = SQLiteExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "mempalace_closets", create=True)
        col.add(
            ids=["private-a", "private-b"],
            documents=["needle privateword", "second privateword"],
            metadatas=[{"wing": "private-wing", "room": "notes"}, {"wing": "elsewhere"}],
            embeddings=[[1, 0], [0, 1]],
        )
    finally:
        backend.close()
    queries = tmp_path / "input.txt"
    queries.write_text("needle\n\nsecond\n", encoding="utf-8")
    database = tmp_path / "sqlite_exact.sqlite3"
    before = database.read_bytes()
    cmd = [
        sys.executable,
        "-m",
        "benchmarks.profile_exact",
        "--backend",
        "rust_exact",
        "--palace",
        str(tmp_path),
        "--collection",
        "mempalace_closets",
        "--wing",
        "private-wing",
        "--room",
        "notes",
        "--lexical-only",
        "--lexical-file",
        str(queries),
        "--repeat",
        "3",
    ]

    def run():
        raw = subprocess.check_output(cmd, text=True, cwd=Path(__file__).parents[1], timeout=30)
        assert all(secret not in raw for secret in ("private", "needle", "second", str(tmp_path)))
        stages = json.loads(raw)["stages"]
        assert [stage["hits"] for stage in stages.values()] == [4, 2, 2]
        for stage in stages.values():
            assert stage["cache"]["vector_bytes"] == 0
            assert stage["cache"]["numpy_matrices"] == stage["cache"]["native_indexes"] == 0
        return stages["all"]

    first = run()
    assert database.read_bytes() == before
    backend = SQLiteExactBackend()
    try:
        col = backend.get_collection(str(tmp_path), "mempalace_closets")
        col.update(ids=["private-b"], documents=["second different"], embeddings=[[0, 1]])
    finally:
        backend.close()
    after = run()
    assert first["ranked_ids_sha256"] == after["ranked_ids_sha256"]
    assert first["records_sha256"] != after["records_sha256"]
