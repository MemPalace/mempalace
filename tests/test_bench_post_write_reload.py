"""Regression tests for benchmarks/bench_post_write_reload.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_SCRIPT = REPO_ROOT / "benchmarks" / "bench_post_write_reload.py"


def _load_bench_module():
    spec = importlib.util.spec_from_file_location("bench_post_write_reload", BENCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_backup_sqlite_palace_never_mutates_source(tmp_path):
    """backup_sqlite_palace uses SQLite backup API read-only and leaves source unchanged."""
    bench = _load_bench_module()
    src_dir = tmp_path / "src_palace"
    dst_dir = tmp_path / "dst_palace"
    manifest = bench.generate_synthetic_palace(src_dir, num_drawers=24, dim=8, seed=7)
    assert manifest["num_drawers"] == 24

    src_db = src_dir / "sqlite_exact.sqlite3"
    before_hash = _sha256(src_db)
    bench.backup_sqlite_palace(src_dir, dst_dir)

    assert _sha256(src_db) == before_hash
    assert not (src_dir / "sqlite_exact.sqlite3-wal").exists()
    assert not (src_dir / "sqlite_exact.sqlite3-shm").exists()
    assert (dst_dir / "sqlite_exact.sqlite3").is_file()

    with pytest.raises(ValueError, match="onto itself"):
        bench.backup_sqlite_palace(src_dir, src_dir)


@pytest.mark.parametrize("backend", ["rust_exact", "sqlite_exact"])
def test_post_write_reload_benchmark_end_to_end(tmp_path, backend):
    """Verify full benchmark phases, stats tracking, and 100% parity on tiny palace."""
    bench = _load_bench_module()
    seed_dir = tmp_path / f"seed_{backend}"
    args = bench.build_parser().parse_args(
        [
            "--backend",
            backend,
            "--synthetic-drawers",
            "32",
            "--dim",
            "16",
            "--warm-repeats",
            "2",
            "--post-write-warm-repeats",
            "2",
            "--batch-size",
            "4",
            "--consecutive-writes",
            "6",
            "--concurrent-readers",
            "2",
            "--concurrent-writes",
            "4",
            "--seed-cache",
            str(seed_dir),
        ]
    )
    report = bench.run_benchmark(args)
    assert report["all_parity_passed"] is True
    assert report["dataset"]["rows"] == 32
    assert report["dataset"]["dim"] == 16
    baseline = report["phase_a_baseline"]
    assert baseline["parity"]["passed"] is True

    cold = baseline["initial_vector_load"]
    cache = cold["cache_after"]
    assert cache["detailed"]["full_reloads"] == 1
    assert cold["reloads"]["native_full_loads"] == cache["native_indexes"]
    assert cold["reloads"]["total_full_reloads"] == cache["detailed"]["full_reloads"]
    warm = baseline["warm_search"]["global_vector"]
    assert warm["cache"]["detailed"]["full_reloads"] == 1
    assert warm["reloads"]["total_full_reloads"] == 0

    assert report["phase_c_consecutive_writes"]["parity"]["passed"] is True
    assert report["phase_c_consecutive_writes"]["total_reloads"]["total_full_reloads"] == 0

    pb = report["phase_b_write_workloads"]
    for wl in (
        "single_insert",
        "batch_insert",
        "update_full",
        "delete",
        "metadata_only_update",
        "unrelated_collection_write",
        "external_commit_rw_reader",
        "external_commit_ro_reader",
        "external_commit_ro_steady_state",
        "external_commit_active_wal",
    ):
        assert pb[wl]["visibility_assertions_passed"] is True
        assert pb[wl]["parity"]["passed"] is True
        fq = pb[wl]["first_query_after_write"]
        assert fq["reloads"]["total_full_reloads"] == 0, f"{wl} unexpectedly triggered full reload"
        assert fq["cache_stats_delta"] is not None

    assert (
        pb["unrelated_collection_write"]["first_query_after_write"]["cache_stats_delta"][
            "noop_syncs"
        ]
        >= 1
    )
    assert (
        pb["metadata_only_update"]["first_query_after_write"]["cache_stats_delta"][
            "metadata_only_syncs"
        ]
        >= 1
    )
    assert pb["concurrent_readers_during_writes"]["parity"]["passed"] is True


@pytest.mark.parametrize("loader", ["load_from_rows", "load_from_sqlite"])
def test_reload_tracker_counts_only_completed_native_loads(monkeypatch, loader):
    from mempalace.backends import rust_exact, sqlite_exact

    bench = _load_bench_module()

    class Index:
        pass

    def load(*, fail=False):
        if fail:
            raise RuntimeError("load failed")
        return Index()

    setattr(Index, loader, staticmethod(load))
    monkeypatch.setattr(rust_exact, "_NativeVectorIndex", Index)
    original_python = sqlite_exact.SQLiteExactCollection._load_all_vectors
    with bench.ReloadTracker() as tracker:
        proxy = rust_exact._NativeVectorIndex
        assert hasattr(proxy, "load_from_rows") == (loader == "load_from_rows")
        with pytest.raises(RuntimeError, match="load failed"):
            getattr(proxy, loader)(fail=True)
        assert tracker.snapshot() == bench.ReloadCounts()
        assert isinstance(getattr(proxy, loader)(), proxy)
        assert tracker.snapshot() == bench.ReloadCounts(native_full_loads=1)
        assert hasattr(proxy, "load_from_sqlite") == (loader == "load_from_sqlite")

    assert rust_exact._NativeVectorIndex is Index
    assert sqlite_exact.SQLiteExactCollection._load_all_vectors is original_python


def test_reload_tracker_restores_loaders_after_python_error(monkeypatch):
    from mempalace.backends import rust_exact, sqlite_exact

    bench = _load_bench_module()
    native = rust_exact._NativeVectorIndex
    collection = sqlite_exact.SQLiteExactCollection

    def fail(*args):
        raise RuntimeError("no matrix")

    monkeypatch.setattr(collection, "_load_all_vectors", fail)
    with pytest.raises(RuntimeError, match="no matrix"), bench.ReloadTracker() as tracker:
        collection._load_all_vectors(None)

    assert tracker.snapshot() == bench.ReloadCounts()
    assert collection._load_all_vectors is fail
    assert rust_exact._NativeVectorIndex is native


def test_post_write_reload_cli_palace_backup_mode(tmp_path):
    """CLI --palace mode writes valid JSON report and leaves source DB byte-identical."""
    bench = _load_bench_module()
    seed_dir = tmp_path / "palace_src"
    bench.generate_synthetic_palace(seed_dir, num_drawers=24, dim=8, seed=11)
    src_db = seed_dir / "sqlite_exact.sqlite3"
    before_hash = _sha256(src_db)
    json_out = tmp_path / "cli_report.json"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.bench_post_write_reload",
            "--backend",
            "rust_exact",
            "--palace",
            str(seed_dir),
            "--warm-repeats",
            "2",
            "--post-write-warm-repeats",
            "2",
            "--batch-size",
            "3",
            "--consecutive-writes",
            "4",
            "--concurrent-readers",
            "2",
            "--concurrent-writes",
            "3",
            "--json-out",
            str(json_out),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert _sha256(src_db) == before_hash
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["all_parity_passed"] is True
    assert report["dataset"]["source"] == "palace_backup"


@pytest.mark.parametrize("manifest", [None, "not JSON", "[]", '{"seed": 12}'])
def test_seed_cache_refuses_existing_unrecognized_directory(tmp_path, manifest):
    bench = _load_bench_module()
    cache = tmp_path / "existing"
    cache.mkdir()
    (cache / "keep").write_text("untouched")
    (cache / "sqlite_exact.sqlite3").write_bytes(b"not a benchmark")
    if manifest is not None:
        (cache / "seed_manifest.json").write_text(manifest)
    before = {p.name: p.read_bytes() for p in cache.iterdir()}
    with pytest.raises(FileExistsError, match="choose a new path"):
        bench.generate_synthetic_palace(cache, num_drawers=24, dim=8)
    assert {p.name: p.read_bytes() for p in cache.iterdir()} == before


def test_seed_cache_reuses_matching_seed_only(tmp_path):
    bench = _load_bench_module()
    cache = tmp_path / "new"
    first = bench.generate_synthetic_palace(cache, num_drawers=24, dim=8)
    before = _sha256(cache / "sqlite_exact.sqlite3")
    assert bench.generate_synthetic_palace(cache, num_drawers=24, dim=8) == first
    with pytest.raises(FileExistsError):
        bench.generate_synthetic_palace(cache, num_drawers=24, dim=8, seed=99)
    assert _sha256(cache / "sqlite_exact.sqlite3") == before
