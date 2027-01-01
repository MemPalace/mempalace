"""Post-write reload benchmark and exact-reference parity profiler.

Measures exact vector search startup, warm search latency (p50/p95/p99), write
latency, first-query reload cost after each write type, subsequent warm queries,
CPU + wall time, process memory (RSS, peak RSS, private/commit bytes), cached
matrix bytes, full matrix reload counts, concurrent reader/writer behavior, and
memory growth across 64+ consecutive writes.

Safety guarantee:
    Every destructive or mutating benchmark scenario ALWAYS operates on a
    disposable SQLite copy created through ``sqlite3.Connection.backup`` inside
    a temporary directory, with isolated HOME / MemPalace config state so no
    live palace or hub is ever touched.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import ctypes
import gc
import hashlib
import io
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from mempalace._blas_threads import cap_server_blas_threads

# Apply server BLAS thread caps before importing numpy so timings match server runs.
cap_server_blas_threads()

import numpy as np  # noqa: E402

SCHEMA_SEED_VERSION = 1
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)

# Realistic multi-wing distribution including an explicit wing-alias family
# ("my_app", "wing_my_app", "my-app", "My App") and a unique suffix wing
# ("project_omega") for Light MCP fuzzy wing resolution.
_SYNTHETIC_WINGS: tuple[tuple[str, float], ...] = (
    ("my_app", 0.09),
    ("wing_my_app", 0.07),
    ("my-app", 0.05),
    ("My App", 0.03),
    ("project_omega", 0.10),
    ("wing_backend", 0.15),
    ("wing_frontend", 0.12),
    ("wing_infra", 0.11),
    ("wing_research", 0.10),
    ("wing_ops", 0.09),
    ("wing_security", 0.09),
)

_SYNTHETIC_ROOMS: tuple[str, ...] = (
    "architecture",
    "auth",
    "auth-flow",
    "search-perf",
    "sqlite-tuning",
    "deploy",
    "notes",
    "incidents",
    "roadmap",
    "general",
)

_SYNTHETIC_HALLS: tuple[str, ...] = (
    "hall_facts",
    "hall_events",
    "hall_discoveries",
    "hall_preferences",
    "hall_advice",
)

_SYNTHETIC_TOPICS: tuple[str, ...] = (
    "oauth_rotation",
    "wal_checkpoint",
    "vector_cosine",
    "sqlite_fts5",
    "matrix_reload",
    "rust_rayon",
    "mmap_pages",
    "hybrid_bm25",
    "tombstone_compaction",
    "wing_alias",
)

_NEEDLE_TOKENS: tuple[str, ...] = (
    "quasar_exact_needle",
    "zephyr_canary_token",
    "solstice_parity_anchor",
)


# ---------------------------------------------------------------------------
# Environment isolation & stdio-safe MCP imports
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _isolated_mempalace_env(work_root: Path):
    """Isolate HOME/USERPROFILE and ambient MEMPALACE_* env vars to ``work_root``.

    Prevents any MemPalace helper (config, lock, KG, taxonomy, hub discovery)
    from touching the user's live ``~/.mempalace`` directory.
    """
    home_dir = work_root / "_isolated_home"
    cfg_dir = home_dir / ".mempalace"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    preserve = {"MEMPALACE_REQUIRE_NATIVE"}
    saved: dict[str, Optional[str]] = {}

    def _set(key: str, value: Optional[str]) -> None:
        if key not in saved:
            saved[key] = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    for key in list(os.environ):
        if key.startswith(("MEMPALACE_", "MEMPAL_")) and key not in preserve:
            _set(key, None)

    home_str = str(home_dir)
    drive, tail = os.path.splitdrive(home_str)
    _set("HOME", home_str)
    _set("USERPROFILE", home_str)
    if drive:
        _set("HOMEDRIVE", drive)
        _set("HOMEPATH", tail or "\\")
    _set("MEMPALACE_CONFIG_DIR", str(cfg_dir))
    _set("XDG_CONFIG_HOME", str(home_dir / ".config"))
    try:
        yield home_dir
    finally:
        for key, prev in saved.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


def _import_mcp_modules_preserving_stdout():
    """Import ``mcp_server`` and ``mcp_light_server`` without losing stdout."""
    saved_stdout = sys.stdout
    saved_fd: Optional[int] = None
    try:
        saved_fd = os.dup(1)
    except OSError:
        saved_fd = None
    try:
        import mempalace.mcp_light_server as light_mod
        import mempalace.mcp_server as srv_mod
    finally:
        if saved_fd is not None:
            try:
                os.dup2(saved_fd, 1)
            finally:
                os.close(saved_fd)
        sys.stdout = saved_stdout
    dup_fd = getattr(srv_mod, "_REAL_STDOUT_FD", None)
    if isinstance(dup_fd, int) and dup_fd >= 0:
        with contextlib.suppress(OSError):
            os.close(dup_fd)
        srv_mod._REAL_STDOUT_FD = None
    srv_mod._REAL_STDOUT = sys.stdout
    light_mod._REAL_STDOUT = sys.stdout
    light_mod._STDOUT_RESTORED = True
    return srv_mod, light_mod


# ---------------------------------------------------------------------------
# Deterministic in-process embedder (for hybrid & Light MCP search)
# ---------------------------------------------------------------------------


def _hash_embed_text(text: str, dim: int) -> list[float]:
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall((text or "").lower())
    if not tokens:
        tokens = [""]
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [float(np.float32(v / norm)) for v in vec]


class _DeterministicEmbedder:
    """Fast, offline, dimension-parameterized embedder for hybrid/Light MCP."""

    def __init__(self, dim: int):
        self.dim = int(dim)

    def embed_query(self, input: list[str] | str) -> list[list[float]]:
        items = [input] if isinstance(input, str) else list(input or [])
        return [_hash_embed_text(str(t), self.dim) for t in items]

    def embed_documents(self, input: list[str] | str) -> list[list[float]]:
        return self.embed_query(input)

    def __call__(self, input: list[str] | str) -> list[list[float]]:
        return self.embed_query(input)


@contextlib.contextmanager
def _patched_search_runtime(palace_path: Path, backend_name: str, dim: int):
    """Configure hybrid ``search_memories`` and Light MCP against ``palace_path``."""
    from mempalace import embedding as emb_mod, palace as palace_mod, search_util
    from mempalace.backends import embedding_wrapper
    from mempalace.config import MempalaceConfig
    from mempalace.knowledge_graph import KnowledgeGraph
    from mempalace.palace_graph import invalidate_graph_cache

    srv_mod, light_mod = _import_mcp_modules_preserving_stdout()
    ef = _DeterministicEmbedder(dim)
    kg_path = palace_path / "_bench_kg.sqlite3"
    kg = KnowledgeGraph(db_path=str(kg_path))

    saved_env_backend = os.environ.get("MEMPALACE_BACKEND")
    saved_env_model = os.environ.get("MEMPALACE_EMBEDDING_MODEL")
    saved_get_ef = emb_mod.get_embedding_function
    saved_cfg_ef = emb_mod.configured_embedding_function
    saved_cur_model = emb_mod.current_model_name
    saved_embed_texts = embedding_wrapper._embed_texts
    saved_srv_cfg = srv_mod._config
    saved_srv_kg = srv_mod._get_kg
    saved_srv_ro = srv_mod._READ_ONLY
    saved_srv_vd = srv_mod._vector_disabled
    saved_tax = srv_mod._taxonomy_cache
    saved_tax_t = srv_mod._taxonomy_cache_time

    os.environ["MEMPALACE_BACKEND"] = backend_name
    os.environ["MEMPALACE_EMBEDDING_MODEL"] = "minilm"
    emb_mod.get_embedding_function = lambda *a, **kw: ef
    emb_mod.configured_embedding_function = lambda *a, **kw: ef
    emb_mod.current_model_name = lambda *a, **kw: "minilm"
    embedding_wrapper._embed_texts = lambda texts, **kw: ef.embed_query(list(texts))

    cfg = MempalaceConfig(palace_path=str(palace_path))
    cfg._file_config["backend"] = backend_name
    cfg._file_config["embedding_model"] = "minilm"
    srv_mod._config = cfg
    srv_mod._get_kg = lambda *a, **kw: kg
    srv_mod._READ_ONLY = False
    srv_mod._vector_disabled = False
    srv_mod._taxonomy_cache = None
    srv_mod._taxonomy_cache_time = 0.0
    search_util._known_wings_cache.clear()
    palace_mod.clear_validated_embedder_identity()
    invalidate_graph_cache()

    try:
        yield srv_mod, light_mod
    finally:
        if saved_env_backend is None:
            os.environ.pop("MEMPALACE_BACKEND", None)
        else:
            os.environ["MEMPALACE_BACKEND"] = saved_env_backend
        if saved_env_model is None:
            os.environ.pop("MEMPALACE_EMBEDDING_MODEL", None)
        else:
            os.environ["MEMPALACE_EMBEDDING_MODEL"] = saved_env_model
        emb_mod.get_embedding_function = saved_get_ef
        emb_mod.configured_embedding_function = saved_cfg_ef
        emb_mod.current_model_name = saved_cur_model
        embedding_wrapper._embed_texts = saved_embed_texts
        srv_mod._config = saved_srv_cfg
        srv_mod._get_kg = saved_srv_kg
        srv_mod._READ_ONLY = saved_srv_ro
        srv_mod._vector_disabled = saved_srv_vd
        srv_mod._taxonomy_cache = saved_tax
        srv_mod._taxonomy_cache_time = saved_tax_t
        search_util._known_wings_cache.clear()
        palace_mod.clear_validated_embedder_identity()
        invalidate_graph_cache()
        with contextlib.suppress(Exception):
            kg.close()


# ---------------------------------------------------------------------------
# Cross-platform memory measurement
# ---------------------------------------------------------------------------


if sys.platform == "win32":
    from ctypes import wintypes

    class _ProcessMemoryCountersEx(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _get_mem_info = getattr(_kernel32, "K32GetProcessMemoryInfo", None)
    if _get_mem_info is None:
        _psapi = ctypes.WinDLL("psapi", use_last_error=True)
        _get_mem_info = _psapi.GetProcessMemoryInfo
    _get_mem_info.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ProcessMemoryCountersEx),
        wintypes.DWORD,
    ]
    _get_mem_info.restype = wintypes.BOOL


def memory_snapshot() -> dict[str, float]:
    """Return cross-platform process memory metrics in MiB."""
    mib = float(2**20)
    if sys.platform == "win32":
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(_ProcessMemoryCountersEx)
        ok = _get_mem_info(
            _kernel32.GetCurrentProcess(),
            ctypes.byref(counters),
            counters.cb,
        )
        if not ok:
            raise OSError(f"GetProcessMemoryInfo failed: {ctypes.get_last_error()}")
        return {
            "rss_mib": round(counters.WorkingSetSize / mib, 2),
            "peak_rss_mib": round(counters.PeakWorkingSetSize / mib, 2),
            "private_mib": round(counters.PrivateUsage / mib, 2),
            "peak_commit_mib": round(counters.PeakPagefileUsage / mib, 2),
        }

    if sys.platform == "darwin":
        import resource

        usage = (ctypes.c_uint64 * 12)()
        if ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 0, ctypes.byref(usage)):
            raise OSError("proc_pid_rusage failed")
        return {
            "rss_mib": round(usage[8] / mib, 2),
            "footprint_mib": round(usage[9] / mib, 2),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / mib, 2),
        }

    import resource

    peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    out = {"peak_rss_mib": round(peak_kib / 1024.0, 2)}
    try:
        import psutil

        mi = psutil.Process().memory_info()
        out["rss_mib"] = round(mi.rss / mib, 2)
        out["private_mib"] = round(getattr(mi, "data", mi.vms) / mib, 2)
    except Exception:
        status_path = Path("/proc/self/status")
        if status_path.is_file():
            for line in status_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    out["rss_mib"] = round(int(line.split()[1]) / 1024.0, 2)
    return out


# ---------------------------------------------------------------------------
# Reload instrumentation (works pre- and post-optimization without editing core)
# ---------------------------------------------------------------------------


@dataclass
class ReloadCounts:
    native_full_loads: int = 0
    python_full_loads: int = 0

    @property
    def total_full_reloads(self) -> int:
        return self.native_full_loads + self.python_full_loads

    def diff(self, before: ReloadCounts) -> dict[str, int]:
        return {
            "native_full_loads": self.native_full_loads - before.native_full_loads,
            "python_full_loads": self.python_full_loads - before.python_full_loads,
            "total_full_reloads": self.total_full_reloads - before.total_full_reloads,
        }


class ReloadTracker:
    """Instrument full SQLite vector matrix reloads on Rust and Python paths."""

    def __init__(self):
        self._lock = threading.Lock()
        self._native_full_loads = 0
        self._python_full_loads = 0
        self._orig_native_cls = None
        self._orig_py_load = None

    def snapshot(self) -> ReloadCounts:
        with self._lock:
            return ReloadCounts(
                native_full_loads=self._native_full_loads,
                python_full_loads=self._python_full_loads,
            )

    def _inc_native(self) -> None:
        with self._lock:
            self._native_full_loads += 1

    def _inc_python(self) -> None:
        with self._lock:
            self._python_full_loads += 1

    def __enter__(self) -> ReloadTracker:
        from mempalace.backends import rust_exact, sqlite_exact

        def counted(loader, increment):
            def load(*args, **kwargs):
                result = loader(*args, **kwargs)
                increment()  # A failed native attempt can fall back to a single Python load.
                return result

            return load

        orig_native = rust_exact._NativeVectorIndex
        self._orig_native_cls = orig_native
        if orig_native is not None:

            class _ProxyMeta(type):
                def __getattr__(cls, name: str):
                    return getattr(orig_native, name)

                def __instancecheck__(cls, instance: Any) -> bool:
                    return isinstance(instance, orig_native)

            # Wrap only supported loaders: the backend probes capabilities with hasattr.
            namespace: dict[str, Any] = {
                name: staticmethod(counted(getattr(orig_native, name), self._inc_native))
                for name in ("load_from_rows", "load_from_sqlite")
                if hasattr(orig_native, name)
            }
            if hasattr(orig_native, "__array_interface__"):
                namespace["__array_interface__"] = orig_native.__array_interface__

            proxy_cls = _ProxyMeta("CountingNativeVectorIndex", (), namespace)
            rust_exact._NativeVectorIndex = proxy_cls

        orig_py = sqlite_exact.SQLiteExactCollection._load_all_vectors
        self._orig_py_load = orig_py

        sqlite_exact.SQLiteExactCollection._load_all_vectors = counted(orig_py, self._inc_python)
        return self

    def __exit__(self, *_exc) -> None:
        from mempalace.backends import rust_exact, sqlite_exact

        if self._orig_native_cls is not None:
            rust_exact._NativeVectorIndex = self._orig_native_cls
        if self._orig_py_load is not None:
            sqlite_exact.SQLiteExactCollection._load_all_vectors = self._orig_py_load


# ---------------------------------------------------------------------------
# Timing & stats helpers
# ---------------------------------------------------------------------------


def percentile(samples: list[float], quantile: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = max(0, min(len(ordered) - 1, math.ceil(quantile * len(ordered)) - 1))
    return ordered[idx]


def summarize_timings(
    wall_ms: list[float],
    cpu_ms: list[float],
    *,
    batch_cpu_ms: Optional[float] = None,
) -> dict[str, float | int]:
    count = len(wall_ms)
    total_cpu = batch_cpu_ms if batch_cpu_ms is not None else sum(cpu_ms)
    return {
        "count": count,
        "wall_p50_ms": round(statistics.median(wall_ms), 3) if wall_ms else 0.0,
        "wall_p95_ms": round(percentile(wall_ms, 0.95), 3),
        "wall_p99_ms": round(percentile(wall_ms, 0.99), 3),
        "wall_mean_ms": round(statistics.fmean(wall_ms), 3) if wall_ms else 0.0,
        "wall_min_ms": round(min(wall_ms), 3) if wall_ms else 0.0,
        "wall_max_ms": round(max(wall_ms), 3) if wall_ms else 0.0,
        "cpu_p50_ms": round(statistics.median(cpu_ms), 3) if cpu_ms else 0.0,
        "cpu_p95_ms": round(percentile(cpu_ms, 0.95), 3),
        "cpu_p99_ms": round(percentile(cpu_ms, 0.99), 3),
        "cpu_total_ms": round(total_cpu, 3),
        "cpu_mean_ms": round(total_cpu / count, 3) if count else 0.0,
    }


def timed_call(fn: Callable[[], Any]) -> tuple[Any, float, float]:
    w0 = time.perf_counter()
    c0 = time.process_time()
    result = fn()
    cpu_ms = (time.process_time() - c0) * 1000.0
    wall_ms = (time.perf_counter() - w0) * 1000.0
    return result, round(wall_ms, 3), round(cpu_ms, 3)


def cache_status_with_mib(backend, palace_path: str) -> dict[str, Any]:
    status = dict(backend.exact_cache_status(palace_path))
    status["vector_mib"] = round(status.get("vector_bytes", 0) / float(2**20), 2)
    stats_fn = getattr(backend, "exact_cache_stats", None)
    if callable(stats_fn):
        with contextlib.suppress(Exception):
            status["detailed"] = dict(stats_fn(palace_path))
    else:
        with contextlib.suppress(TypeError):
            detailed = backend.exact_cache_status(palace_path, detailed=True)
            if isinstance(detailed, dict) and set(detailed) - set(status):
                status["detailed"] = dict(detailed)
    return status


_CACHE_STAT_COUNTERS = (
    "full_reloads",
    "incremental_syncs",
    "metadata_only_syncs",
    "noop_syncs",
    "compactions",
)
_CACHE_STAT_GAUGES = ("delta_rows", "delta_bytes", "tombstone_rows")


def snapshot_cache_stats(backend, palace_path: str) -> Optional[dict[str, int]]:
    stats_fn = getattr(backend, "exact_cache_stats", None)
    if not callable(stats_fn):
        return None
    try:
        return {k: int(v) for k, v in stats_fn(palace_path).items()}
    except Exception:
        return None


def diff_cache_stats(
    before: Optional[dict[str, int]], after: Optional[dict[str, int]]
) -> Optional[dict[str, int]]:
    if before is None or after is None:
        return None
    out: dict[str, int] = {}
    for key in _CACHE_STAT_COUNTERS:
        out[key] = int(after.get(key, 0)) - int(before.get(key, 0))
    for key in _CACHE_STAT_GAUGES:
        out[key] = int(after.get(key, 0))
    return out


def _db_has_vector_changelog(palace_dir: Path) -> bool:
    db_path = palace_dir / "sqlite_exact.sqlite3"
    wal_exists = (palace_dir / "sqlite_exact.sqlite3-wal").is_file()
    uri = db_path.resolve().as_uri()
    src_uri = f"{uri}?mode=ro" if wal_exists else f"{uri}?mode=ro&immutable=1"
    conn = sqlite3.connect(src_uri, uri=True)
    try:
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vector_changelog'"
        ).fetchone()
        if tbl is None:
            return False
        trg_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='trigger' AND name LIKE 'trg_documents_clog_%'"
            ).fetchone()[0]
        )
        return trg_count >= 4
    finally:
        conn.close()


def _preupgrade_palace_schema_clean(palace_dir: Path, collection_name: str) -> None:
    """Run one-time schema migration on a disposable copy and checkpoint cleanly.

    Leaves no ``-wal`` / ``-shm`` sidecars behind so a subsequent ``read_only=True``
    open exercises the ``immutable=True`` steady-state path.
    """
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    upgrader = SQLiteExactBackend()
    try:
        upgrader.get_collection(str(palace_dir), collection_name, create=False)
    finally:
        upgrader.close()
    db_path = palace_dir / "sqlite_exact.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# SQLite Backup API snapshot (mandatory safety boundary)
# ---------------------------------------------------------------------------


def backup_sqlite_palace(src_palace_dir: Path, dst_palace_dir: Path) -> Path:
    """Create a disposable copy of ``sqlite_exact.sqlite3`` via SQLite backup API.

    Opens the source database strictly read-only so no live palace is ever
    mutated or given stray WAL sidecars.
    """
    src_resolved = src_palace_dir.resolve()
    dst_resolved = dst_palace_dir.resolve()
    if src_resolved == dst_resolved:
        raise ValueError("Refusing to back up a palace onto itself")

    src_db = src_resolved / "sqlite_exact.sqlite3"
    if not src_db.is_file():
        raise FileNotFoundError(f"Expected sqlite_exact database at {src_db}")

    wal_exists = (src_resolved / "sqlite_exact.sqlite3-wal").is_file()
    shm_exists = (src_resolved / "sqlite_exact.sqlite3-shm").is_file()
    if wal_exists != shm_exists:
        raise RuntimeError(f"Incomplete WAL sidecar set in source palace {src_resolved}")

    uri = src_db.as_uri()
    src_uri = f"{uri}?mode=ro" if wal_exists else f"{uri}?mode=ro&immutable=1"

    dst_resolved.mkdir(parents=True, exist_ok=True)
    dst_db = dst_resolved / "sqlite_exact.sqlite3"
    if dst_db.exists():
        dst_db.unlink()

    src_conn = sqlite3.connect(src_uri, uri=True)
    try:
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode=WAL")
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    return dst_resolved


# ---------------------------------------------------------------------------
# Realistic synthetic palace generator
# ---------------------------------------------------------------------------


def _wing_schedule(count: int) -> list[str]:
    wings: list[str] = []
    for wing, frac in _SYNTHETIC_WINGS:
        wings.extend([wing] * max(1, int(round(frac * 100))))
    return [wings[i % len(wings)] for i in range(count)]


def _normalize_rows(mat: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 0, norms, 1.0)
    return (mat / norms).astype(np.float32, copy=False)


def _topic_basis(dim: int) -> np.ndarray:
    basis = np.empty((len(_SYNTHETIC_TOPICS), dim), dtype=np.float32)
    for idx, topic in enumerate(_SYNTHETIC_TOPICS):
        basis[idx] = np.asarray(_hash_embed_text(topic, dim), dtype=np.float32)
    return basis


def _make_drawer_text(idx: int, wing: str, room: str, hall: str, topic: str) -> str:
    parts = [
        f"Drawer {idx:06d} in {wing}/{room} ({hall}) covering {topic} architecture.",
        f"Exact cosine search and sqlite WAL verification note #{idx % 997} for {topic}.",
    ]
    if idx % 1000 == 0:
        needle = _NEEDLE_TOKENS[(idx // 1000) % len(_NEEDLE_TOKENS)]
        parts.append(f"Special marker {needle} recorded for parity testing.")
    return " ".join(parts)


def generate_synthetic_palace(
    seed_dir: Path,
    *,
    num_drawers: int,
    dim: int,
    seed: int = 42,
) -> dict[str, Any]:
    """Generate a realistic multi-wing, multi-room, multi-collection palace."""
    from mempalace.backends.sqlite_exact import SQLiteExactBackend

    manifest_path = seed_dir / "seed_manifest.json"
    db_path = seed_dir / "sqlite_exact.sqlite3"
    expected_manifest = {
        "schema_seed_version": SCHEMA_SEED_VERSION,
        "num_drawers": num_drawers,
        "dim": dim,
        "seed": seed,
    }
    if manifest_path.is_file() and db_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and all(
                existing.get(k) == v for k, v in expected_manifest.items()
            ):
                return existing
        except (OSError, ValueError):
            pass

    # A missing, interrupted or mismatched manifest is not evidence of
    # ownership. Acquire a new directory atomically; never clear a user path.
    try:
        seed_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise FileExistsError(
            f"Cannot reuse seed cache {seed_dir}: choose a new path or a matching cache"
        ) from exc

    t0 = time.perf_counter()
    # Initialize canonical SQLiteExactBackend schema & collections first.
    backend = SQLiteExactBackend()
    try:
        for cname in ("mempalace_drawers", "mempalace_closets", "mempalace_aaak"):
            backend.get_collection(str(seed_dir), cname, create=True)
    finally:
        backend.close()

    rng = np.random.default_rng(seed)
    basis = _topic_basis(dim)
    tie_vec = _normalize_rows(rng.standard_normal((1, dim), dtype=np.float32))[0]
    tie_blob = tie_vec.tobytes()

    base_dt = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    wing_cycle = _wing_schedule(100)
    num_closets = max(20, min(5000, num_drawers // 25))
    num_aaak = max(10, min(500, num_drawers // 100))

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-131072")
        cids = dict(conn.execute("SELECT name, id FROM collections").fetchall())
        drawers_cid = int(cids["mempalace_drawers"])
        closets_cid = int(cids["mempalace_closets"])
        aaak_cid = int(cids["mempalace_aaak"])

        # Drop secondary indexes during bulk insert, then rebuild cleanly at the end.
        secondary_indexes = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='index' AND tbl_name='documents' AND sql IS NOT NULL"
        ).fetchall()
        for idx_name, _ in secondary_indexes:
            conn.execute(f"DROP INDEX IF EXISTS {idx_name}")

        conn.execute("BEGIN")
        chunk_size = 4096
        rowid_cursor = 1
        closet_sources: list[tuple[str, str, str, str]] = []

        for start in range(0, num_drawers, chunk_size):
            end = min(num_drawers, start + chunk_size)
            n = end - start
            raw = rng.standard_normal((n, dim), dtype=np.float32)
            topic_indices = np.arange(start, end) % len(_SYNTHETIC_TOPICS)
            vecs = _normalize_rows(0.75 * raw + 0.25 * basis[topic_indices])
            doc_rows = []
            fts_rows = []
            for offset in range(n):
                i = start + offset
                doc_id = f"drw_{i:06d}"
                wing = wing_cycle[i % len(wing_cycle)]
                room = _SYNTHETIC_ROOMS[i % len(_SYNTHETIC_ROOMS)]
                hall = _SYNTHETIC_HALLS[i % len(_SYNTHETIC_HALLS)]
                topic = _SYNTHETIC_TOPICS[i % len(_SYNTHETIC_TOPICS)]
                source_file = f"/workspace/{wing}/{room}/doc_{i % 200:04d}.md"
                ts = (base_dt + timedelta(seconds=i * 120)).strftime("%Y-%m-%dT%H:%M:%SZ")
                date_str = ts[:10]
                meta = {
                    "wing": wing,
                    "room": room,
                    "hall": hall,
                    "source_file": source_file,
                    "filed_at": ts,
                    "authored_at": ts,
                    "date": date_str,
                    "chunk_index": i % 5,
                    "importance": (i % 5) + 1,
                    "topic": topic,
                    "added_by": "synthetic-seeder",
                }
                doc = _make_drawer_text(i, wing, room, hall, topic)
                # Plant deliberate exact-tie vectors on rows 10..12 to test tie-breaking parity.
                blob = tie_blob if i in (10, 11, 12) else vecs[offset].tobytes()
                doc_rows.append(
                    (
                        rowid_cursor,
                        drawers_cid,
                        doc_id,
                        doc,
                        json.dumps(meta, separators=(",", ":"), sort_keys=True),
                        blob,
                        dim,
                        ts,
                        ts,
                    )
                )
                fts_rows.append((rowid_cursor, drawers_cid, doc_id, doc))
                if (
                    len(closet_sources) < num_closets
                    and (i % max(1, num_drawers // num_closets)) == 0
                ):
                    closet_sources.append((wing, room, topic, source_file))
                rowid_cursor += 1

            conn.executemany(
                "INSERT INTO documents "
                "(rowid, collection_id, id, document, metadata_json, embedding, dim, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                doc_rows,
            )
            conn.executemany(
                "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES (?, ?, ?, ?)",
                fts_rows,
            )

        # Populate mempalace_closets with realistic pointer lines.
        closet_vecs = _normalize_rows(
            rng.standard_normal((len(closet_sources), dim), dtype=np.float32)
        )
        closet_doc_rows = []
        closet_fts_rows = []
        for idx, (wing, room, topic, source_file) in enumerate(closet_sources):
            cid_doc = f"cls_{idx:06d}"
            ts = (base_dt + timedelta(seconds=idx * 300)).strftime("%Y-%m-%dT%H:%M:%SZ")
            doc = f"{topic}|{wing},{room}|->drw_{idx:06d} closet pointer for {topic}"
            meta = {
                "wing": wing,
                "room": room,
                "source_file": source_file,
                "filed_at": ts,
                "topic": topic,
            }
            closet_doc_rows.append(
                (
                    rowid_cursor,
                    closets_cid,
                    cid_doc,
                    doc,
                    json.dumps(meta, separators=(",", ":"), sort_keys=True),
                    closet_vecs[idx].tobytes(),
                    dim,
                    ts,
                    ts,
                )
            )
            closet_fts_rows.append((rowid_cursor, closets_cid, cid_doc, doc))
            rowid_cursor += 1
        conn.executemany(
            "INSERT INTO documents "
            "(rowid, collection_id, id, document, metadata_json, embedding, dim, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            closet_doc_rows,
        )
        conn.executemany(
            "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES (?, ?, ?, ?)",
            closet_fts_rows,
        )

        # Populate mempalace_aaak (unrelated secondary collection).
        aaak_vecs = _normalize_rows(rng.standard_normal((num_aaak, dim), dtype=np.float32))
        aaak_doc_rows = []
        aaak_fts_rows = []
        for idx in range(num_aaak):
            aid = f"aaak_{idx:06d}"
            ts = (base_dt + timedelta(seconds=idx * 600)).strftime("%Y-%m-%dT%H:%M:%SZ")
            doc = f"AAAK: PROJ:{_SYNTHETIC_TOPICS[idx % len(_SYNTHETIC_TOPICS)]} | drw_{idx:06d}"
            meta = {"wing": "wing_backend", "room": "notes", "kind": "aaak", "filed_at": ts}
            aaak_doc_rows.append(
                (
                    rowid_cursor,
                    aaak_cid,
                    aid,
                    doc,
                    json.dumps(meta, separators=(",", ":"), sort_keys=True),
                    aaak_vecs[idx].tobytes(),
                    dim,
                    ts,
                    ts,
                )
            )
            aaak_fts_rows.append((rowid_cursor, aaak_cid, aid, doc))
            rowid_cursor += 1
        conn.executemany(
            "INSERT INTO documents "
            "(rowid, collection_id, id, document, metadata_json, embedding, dim, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            aaak_doc_rows,
        )
        conn.executemany(
            "INSERT INTO docs_fts(rowid, collection_id, doc_id, document) VALUES (?, ?, ?, ?)",
            aaak_fts_rows,
        )

        for cid in (drawers_cid, closets_cid, aaak_cid):
            conn.execute("UPDATE collections SET dimension = ? WHERE id = ?", (dim, cid))
        for k, v in (
            ("fts5_available", "1"),
            ("fts5_rowid_synced", "1"),
            ("write_generation", "1"),
            ("embedder_model:mempalace_drawers", "minilm"),
            ("embedder_model:mempalace_closets", "minilm"),
            ("embedder_model:mempalace_aaak", "minilm"),
        ):
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
        conn.commit()

        for _, idx_sql in secondary_indexes:
            conn.execute(idx_sql)
        conn.execute("ANALYZE")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()

    build_sec = round(time.perf_counter() - t0, 2)
    db_mib = round(db_path.stat().st_size / float(2**20), 2)
    manifest = {
        **expected_manifest,
        "num_closets": len(closet_sources),
        "num_aaak": num_aaak,
        "expected_matrix_bytes": num_drawers * dim * 4,
        "expected_matrix_mib": round((num_drawers * dim * 4) / float(2**20), 2),
        "db_size_mib": db_mib,
        "build_seconds": build_sec,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# Dataset metadata discovery (works for both --synthetic and --palace)
# ---------------------------------------------------------------------------


@dataclass
class DatasetProfile:
    collection_name: str
    num_rows: int
    dim: int
    target_wing: str
    alias_wing: str
    fuzzy_wing_query: str
    target_room: str
    alias_rooms: list[str]
    combined_equality_where: dict[str, Any]
    combined_where: dict[str, Any]
    lexical_query: str
    hybrid_query: str
    unrelated_collection: str
    sample_ids: list[str]
    tie_probe: Optional[list[float]]
    is_synthetic: bool


def inspect_dataset_profile(
    palace_dir: Path, collection_name: str, *, is_synthetic: bool
) -> DatasetProfile:
    """Inspect a disposable backup copy to configure realistic filters/queries."""
    db_path = palace_dir / "sqlite_exact.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT id, dimension FROM collections WHERE name = ?", (collection_name,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Collection {collection_name!r} not found in {db_path}")
        cid, dim = int(row[0]), row[1]
        num_rows = int(
            conn.execute(
                "SELECT COUNT(*) FROM documents WHERE collection_id = ?", (cid,)
            ).fetchone()[0]
        )
        if not dim:
            rdim = conn.execute(
                "SELECT dim FROM documents WHERE collection_id = ? LIMIT 1", (cid,)
            ).fetchone()
            dim = int(rdim[0]) if rdim else 0
        if num_rows == 0 or not dim:
            raise ValueError(f"Collection {collection_name!r} must be non-empty with dim > 0")

        other_cols = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM collections WHERE name != ? ORDER BY id", (collection_name,)
            ).fetchall()
        ]
        unrelated_col = (
            "mempalace_closets"
            if "mempalace_closets" in other_cols
            else (other_cols[0] if other_cols else "mempalace_closets")
        )

        sample_ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM documents WHERE collection_id = ? ORDER BY rowid LIMIT 40",
                (cid,),
            ).fetchall()
        ]

        tie_probe: Optional[list[float]] = None
        if is_synthetic and num_rows > 12:
            blob_row = conn.execute(
                "SELECT embedding FROM documents WHERE collection_id = ? AND id = 'drw_000010'",
                (cid,),
            ).fetchone()
            if blob_row is not None:
                tie_probe = np.frombuffer(blob_row[0], dtype=np.float32).astype(float).tolist()

        if is_synthetic:
            return DatasetProfile(
                collection_name=collection_name,
                num_rows=num_rows,
                dim=int(dim),
                target_wing="wing_backend",
                alias_wing="my_app",
                fuzzy_wing_query="omega",
                target_room="search-perf",
                alias_rooms=["auth", "auth-flow"],
                combined_equality_where={
                    "$and": [
                        {"wing": "wing_backend"},
                        {"room": "architecture"},
                        {"hall": "hall_facts"},
                    ]
                },
                combined_where={
                    "$and": [
                        {"wing": "wing_backend"},
                        {"room": "architecture"},
                        {"hall": "hall_facts"},
                        {"importance": {"$gte": 4}},
                    ]
                },
                lexical_query="oauth_rotation wal_checkpoint",
                hybrid_query="oauth_rotation exact cosine search",
                unrelated_collection=unrelated_col,
                sample_ids=sample_ids,
                tie_probe=tie_probe,
                is_synthetic=True,
            )

        # Generic discovery for arbitrary --palace SQLite exact databases.
        wing_rows = conn.execute(
            "SELECT json_extract(metadata_json, '$.wing') AS w, COUNT(*) "
            "FROM documents WHERE collection_id = ? AND w IS NOT NULL "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 10",
            (cid,),
        ).fetchall()
        room_rows = conn.execute(
            "SELECT json_extract(metadata_json, '$.room') AS r, COUNT(*) "
            "FROM documents WHERE collection_id = ? AND r IS NOT NULL "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 10",
            (cid,),
        ).fetchall()
        target_wing = str(wing_rows[0][0]) if wing_rows else "general"
        alias_wing = str(wing_rows[min(1, len(wing_rows) - 1)][0]) if wing_rows else target_wing
        target_room = str(room_rows[0][0]) if room_rows else "general"
        alias_rooms = [str(r[0]) for r in room_rows[:2]] or [target_room]

        sample_row = conn.execute(
            "SELECT document, metadata_json FROM documents "
            "WHERE collection_id = ? AND json_extract(metadata_json, '$.wing') = ? LIMIT 1",
            (cid, target_wing),
        ).fetchone()
        sample_meta = json.loads(sample_row[1]) if sample_row and sample_row[1] else {}
        sample_doc = (sample_row[0] or "") if sample_row else ""
        tokens = [t for t in _TOKEN_RE.findall(sample_doc) if len(t) >= 4][:3]
        lex_q = " ".join(tokens) if tokens else "memory"
        clauses: list[dict[str, Any]] = [{"wing": target_wing}]
        if sample_meta.get("room"):
            clauses.append({"room": sample_meta["room"]})
        for extra_key in ("hall", "source_file", "added_by"):
            if isinstance(sample_meta.get(extra_key), str) and sample_meta[extra_key]:
                clauses.append({extra_key: sample_meta[extra_key]})
                break
        combined_where = {"$and": clauses} if len(clauses) > 1 else clauses[0]
        return DatasetProfile(
            collection_name=collection_name,
            num_rows=num_rows,
            dim=int(dim),
            target_wing=target_wing,
            alias_wing=alias_wing,
            fuzzy_wing_query=target_wing,
            target_room=target_room,
            alias_rooms=alias_rooms,
            combined_equality_where=combined_where,
            combined_where=combined_where,
            lexical_query=lex_q,
            hybrid_query=lex_q,
            unrelated_collection=unrelated_col,
            sample_ids=sample_ids,
            tie_probe=tie_probe,
            is_synthetic=False,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Exact-reference parity verification across all 8 query modes
# ---------------------------------------------------------------------------


def _compare_query_results(
    mode: str,
    actual,
    expected,
    *,
    dist_tol: float,
    check_embeddings: bool = False,
    allow_near_tie_swap: bool = False,
) -> dict[str, Any]:
    """Compare QueryResult against an exact reference and report discrepancies."""
    act_ids = actual.ids[0] if actual.ids else []
    exp_ids = expected.ids[0] if expected.ids else []
    act_dists = actual.distances[0] if actual.distances else []
    exp_dists = expected.distances[0] if expected.distances else []
    act_docs = actual.documents[0] if actual.documents else []
    exp_docs = expected.documents[0] if expected.documents else []
    act_metas = actual.metadatas[0] if actual.metadatas else []
    exp_metas = expected.metadatas[0] if expected.metadatas else []

    errors: list[str] = []
    if len(act_ids) != len(exp_ids):
        errors.append(f"length mismatch: actual={len(act_ids)} expected={len(exp_ids)}")

    ids_exact = act_ids == exp_ids
    if not ids_exact:
        # Check if difference is strictly a near-equal float32 distance tie boundary.
        if (
            allow_near_tie_swap
            and set(act_ids) == set(exp_ids)
            and all(abs(a - b) <= dist_tol for a, b in zip(act_dists, exp_dists))
        ):
            pass
        else:
            errors.append(f"ordered ids mismatch: actual={act_ids[:5]} expected={exp_ids[:5]}")

    max_dist_diff = 0.0
    for a, b in zip(act_dists, exp_dists):
        diff = abs(float(a) - float(b))
        if diff > max_dist_diff:
            max_dist_diff = diff
    if max_dist_diff > dist_tol:
        errors.append(f"distance diff {max_dist_diff:.2e} > tol {dist_tol:.2e}")

    if ids_exact:
        if act_docs != exp_docs:
            errors.append("documents mismatch")
        if act_metas != exp_metas:
            errors.append("metadatas mismatch")
    else:
        act_doc_map = dict(zip(act_ids, act_docs))
        exp_doc_map = dict(zip(exp_ids, exp_docs))
        if act_doc_map != exp_doc_map:
            errors.append("documents map mismatch")
        act_meta_map = dict(zip(act_ids, act_metas))
        exp_meta_map = dict(zip(exp_ids, exp_metas))
        if act_meta_map != exp_meta_map:
            errors.append("metadatas map mismatch")

    max_emb_diff = 0.0
    if check_embeddings:
        act_embs = actual.embeddings[0] if actual.embeddings else []
        exp_embs = expected.embeddings[0] if expected.embeddings else []
        if len(act_embs) != len(exp_embs):
            errors.append(f"embeddings count mismatch: {len(act_embs)} vs {len(exp_embs)}")
        else:
            act_map = dict(zip(act_ids, act_embs))
            exp_map = dict(zip(exp_ids, exp_embs))
            for doc_id, e_vec in exp_map.items():
                a_vec = act_map.get(doc_id)
                if a_vec is None or len(a_vec) != len(e_vec):
                    errors.append(f"missing/mismatched embedding for {doc_id}")
                    break
                arr_diff = float(
                    np.max(
                        np.abs(
                            np.asarray(a_vec, dtype=np.float32)
                            - np.asarray(e_vec, dtype=np.float32)
                        )
                    )
                )
                if arr_diff > max_emb_diff:
                    max_emb_diff = arr_diff
            if max_emb_diff > 0.0:
                errors.append(f"embedding max abs diff {max_emb_diff:.2e} != 0")

    return {
        "mode": mode,
        "passed": len(errors) == 0,
        "hits": len(act_ids),
        "ids_exact": ids_exact,
        "max_distance_abs_diff": round(max_dist_diff, 9),
        **({"max_embedding_abs_diff": round(max_emb_diff, 9)} if check_embeddings else {}),
        "errors": errors,
    }


def _compare_lexical_results(mode: str, actual, expected) -> dict[str, Any]:
    act_hits = list(actual.hits or [])
    exp_hits = list(expected.hits or [])
    errors: list[str] = []
    if len(act_hits) != len(exp_hits):
        errors.append(f"lexical length mismatch: {len(act_hits)} vs {len(exp_hits)}")
    max_score_diff = 0.0
    for a, b in zip(act_hits, exp_hits):
        if a.id != b.id:
            errors.append(f"lexical id mismatch: {a.id} vs {b.id}")
            break
        if a.document != b.document:
            errors.append(f"lexical document mismatch for {a.id}")
            break
        if a.metadata != b.metadata:
            errors.append(f"lexical metadata mismatch for {a.id}")
            break
        diff = abs(float(a.score) - float(b.score))
        max_score_diff = max(max_score_diff, diff)
    if max_score_diff > 1e-6:
        errors.append(f"lexical score diff {max_score_diff:.2e} > 1e-6")
    return {
        "mode": mode,
        "passed": len(errors) == 0,
        "hits": len(act_hits),
        "max_score_abs_diff": round(max_score_diff, 9),
        "errors": errors,
    }


def _compare_search_envelopes(mode: str, actual: dict, expected: dict) -> dict[str, Any]:
    errors: list[str] = []
    if actual.get("error") or expected.get("error"):
        errors.append(
            f"error field present: actual={actual.get('error')} expected={expected.get('error')}"
        )
    act_res = actual.get("results") or []
    exp_res = expected.get("results") or []
    act_ids = [r.get("drawer_id") for r in act_res]
    exp_ids = [r.get("drawer_id") for r in exp_res]
    if act_ids != exp_ids:
        errors.append(f"drawer_ids mismatch: actual={act_ids[:5]} expected={exp_ids[:5]}")
    for a, b in zip(act_res, exp_res):
        for field in ("text", "wing", "room"):
            if a.get(field) != b.get(field):
                errors.append(f"field {field!r} mismatch for {a.get('drawer_id')}")
                break
        if a.get("similarity") is not None and b.get("similarity") is not None:
            if abs(float(a["similarity"]) - float(b["similarity"])) > 1e-3:
                errors.append(
                    f"similarity mismatch for {a.get('drawer_id')}: "
                    f"{a['similarity']} vs {b['similarity']}"
                )
    return {
        "mode": mode,
        "passed": len(errors) == 0,
        "hits": len(act_ids),
        "errors": errors,
    }


def _build_query_specs(
    col, profile: DatasetProfile, probe: list[float], k: int
) -> list[tuple[str, dict[str, Any], bool]]:
    from mempalace.search_util import build_where_filter, palace_wing_aliases

    wing_alias_where = build_where_filter(profile.alias_wing, col=col)
    wing_alias_list = palace_wing_aliases(profile.alias_wing, col=col)
    room_alias_where = {"room": {"$in": list(profile.alias_rooms)}}
    wing_room_alias_where = {
        "$and": [{"wing": {"$in": wing_alias_list}}, {"room": {"$in": list(profile.alias_rooms)}}]
    }
    base_inc = ["documents", "metadatas", "distances"]
    emb_inc = ["documents", "metadatas", "distances", "embeddings"]
    specs: list[tuple[str, dict[str, Any], bool]] = [
        (
            "global_vector",
            {"query_embeddings": [probe], "n_results": k, "include": base_inc},
            False,
        ),
        (
            "wing_filter",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": {"wing": profile.target_wing},
                "include": base_inc,
            },
            False,
        ),
        (
            "room_filter",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": {"room": profile.target_room},
                "include": base_inc,
            },
            False,
        ),
        (
            "combined_filter_equality",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": profile.combined_equality_where,
                "include": base_inc,
            },
            False,
        ),
        (
            "combined_filter_predicate",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": profile.combined_where,
                "include": base_inc,
            },
            False,
        ),
        (
            "wing_aliases",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": wing_alias_where,
                "include": base_inc,
            },
            False,
        ),
        (
            "room_aliases",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": room_alias_where,
                "include": base_inc,
            },
            False,
        ),
        (
            "wing_room_aliases",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": wing_room_alias_where,
                "include": base_inc,
            },
            False,
        ),
        (
            "returned_embeddings_global",
            {"query_embeddings": [probe], "n_results": k, "include": emb_inc},
            True,
        ),
        (
            "returned_embeddings_filtered",
            {
                "query_embeddings": [probe],
                "n_results": k,
                "where": wing_alias_where,
                "include": emb_inc,
            },
            True,
        ),
    ]
    if profile.tie_probe is not None:
        specs.append(
            (
                "exact_tie_ordering",
                {
                    "query_embeddings": [profile.tie_probe],
                    "n_results": k,
                    "include": base_inc,
                },
                False,
            )
        )
    return specs


def verify_exact_parity(
    palace_dir: Path,
    subject_col,
    profile: DatasetProfile,
    probe: list[float],
    k: int,
    *,
    backend_name: str = "rust_exact",
    include_python_ref: bool = True,
    include_hybrid_and_light: bool = True,
    extra_probes: Optional[list[tuple[str, list[float], Optional[dict]]]] = None,
) -> dict[str, Any]:
    """Verify warm ``subject_col`` against freshly rebuilt exact references."""
    from mempalace.backends import get_backend_class, reset_backends
    from mempalace.backends.rust_exact import RustExactBackend
    from mempalace.backends.sqlite_exact import SQLiteExactBackend
    from mempalace.search_util import _known_wings_cache, build_where_filter

    _known_wings_cache.clear()
    specs = _build_query_specs(subject_col, profile, probe, k)
    if extra_probes:
        for label, vec, where in extra_probes:
            specs.append(
                (
                    label,
                    {
                        "query_embeddings": [vec],
                        "n_results": k,
                        "where": where,
                        "include": ["documents", "metadatas", "distances", "embeddings"],
                    },
                    True,
                )
            )

    # 1. Fresh cold-loaded same-engine exact reference (bit-exact).
    fresh_same_backend = get_backend_class(backend_name)()
    native_checks: list[dict[str, Any]] = []
    try:
        ref_same = fresh_same_backend.get_collection(
            str(palace_dir), profile.collection_name, options={"read_only": True}
        )
        for mode, kwargs, check_emb in specs:
            actual = subject_col.query(**kwargs)
            expected = ref_same.query(**kwargs)
            native_checks.append(
                _compare_query_results(
                    mode,
                    actual,
                    expected,
                    dist_tol=1e-6,
                    check_embeddings=check_emb,
                    allow_near_tie_swap=False,
                )
            )

        # Lexical FTS5 checks (global + scoped).
        lex_where = build_where_filter(profile.alias_wing, profile.target_room, col=subject_col)
        for lex_mode, where in (("lexical_fts5_global", None), ("lexical_fts5_scoped", lex_where)):
            actual_lex = subject_col.lexical_search(
                query=profile.lexical_query, n_results=k, where=where
            )
            expected_lex = ref_same.lexical_search(
                query=profile.lexical_query, n_results=k, where=where
            )
            native_checks.append(_compare_lexical_results(lex_mode, actual_lex, expected_lex))
    finally:
        fresh_same_backend.close()

    # 2. Independent cross-engine exact reference (SQLiteExactBackend vs RustExactBackend).
    python_checks: list[dict[str, Any]] = []
    if include_python_ref:
        cross_cls = SQLiteExactBackend if backend_name == "rust_exact" else RustExactBackend
        cross_prefix = "py_ref" if cross_cls is SQLiteExactBackend else "rust_ref"
        fresh_cross_backend = cross_cls()
        try:
            ref_cross = fresh_cross_backend.get_collection(
                str(palace_dir), profile.collection_name, options={"read_only": True}
            )
            for mode, kwargs, check_emb in specs:
                actual = subject_col.query(**kwargs)
                expected = ref_cross.query(**kwargs)
                python_checks.append(
                    _compare_query_results(
                        f"{cross_prefix}:{mode}",
                        actual,
                        expected,
                        dist_tol=1e-5,
                        check_embeddings=check_emb,
                        allow_near_tie_swap=True,
                    )
                )
        finally:
            fresh_cross_backend.close()

    # 3. Hybrid (search_memories) & Light MCP (handle_light_request) parity.
    hybrid_checks: list[dict[str, Any]] = []
    if include_hybrid_and_light:
        from mempalace.searcher import search_memories

        def _run_hybrid_and_light(backend_name: str) -> dict[str, dict]:
            reset_backends()
            with _patched_search_runtime(palace_dir, backend_name, profile.dim) as (_, light_mod):
                out_vec = search_memories(
                    profile.hybrid_query,
                    str(palace_dir),
                    wing=profile.alias_wing,
                    n_results=k,
                    candidate_strategy="vector",
                    collection_name=profile.collection_name,
                )
                out_union = search_memories(
                    profile.hybrid_query,
                    str(palace_dir),
                    wing=profile.alias_wing,
                    room=profile.target_room,
                    n_results=k,
                    candidate_strategy="union",
                    collection_name=profile.collection_name,
                )
                pql = f'FIND "{profile.hybrid_query}" IN {profile.fuzzy_wing_query} LIMIT {k}'
                with contextlib.redirect_stdout(io.StringIO()):
                    resp_pql = light_mod.handle_light_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "palace_query", "arguments": pql},
                        }
                    )
                    out_light_pql = json.loads(resp_pql["result"]["content"][0]["text"])
                    resp_struct = light_mod.handle_light_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "palace_query",
                                "arguments": {
                                    "target": "search",
                                    "query": profile.hybrid_query,
                                    "wing": profile.alias_wing,
                                    "room": profile.target_room,
                                    "candidate_strategy": "union",
                                    "limit": k,
                                },
                            },
                        }
                    )
                    out_light_struct = json.loads(resp_struct["result"]["content"][0]["text"])
            reset_backends()
            return {
                "hybrid_vector": out_vec,
                "hybrid_union": out_union,
                "light_mcp_pql_fuzzy_wing": out_light_pql,
                "light_mcp_structured_union": out_light_struct,
            }

        rust_h = _run_hybrid_and_light("rust_exact")
        py_h = _run_hybrid_and_light("sqlite_exact")
        for key in rust_h:
            hybrid_checks.append(_compare_search_envelopes(key, rust_h[key], py_h[key]))

    all_checks = native_checks + python_checks + hybrid_checks
    failures = [c for c in all_checks if not c["passed"]]
    return {
        "passed": len(failures) == 0,
        "total_checks": len(all_checks),
        "failed_checks": len(failures),
        "failures": failures,
        "checks": all_checks,
    }


# ---------------------------------------------------------------------------
# Phase A: Cold startup, initial load & warm query latencies across all modes
# ---------------------------------------------------------------------------


def run_baseline_query_phase(
    seed_palace: Path,
    work_root: Path,
    *,
    backend_name: str,
    collection_name: str,
    k: int,
    warm_repeats: int,
    seed: int,
    is_synthetic: bool,
    tracker: ReloadTracker,
) -> tuple[dict[str, Any], DatasetProfile]:
    from mempalace.backends import get_backend_class, reset_backends
    from mempalace.search_util import build_where_filter, palace_wing_aliases
    from mempalace.searcher import search_memories

    scenario_dir = work_root / "phase_a_baseline"
    backup_sqlite_palace(seed_palace, scenario_dir)
    profile = inspect_dataset_profile(scenario_dir, collection_name, is_synthetic=is_synthetic)

    rng = np.random.default_rng(seed + 101)
    probes = _normalize_rows(
        rng.standard_normal((warm_repeats + 2, profile.dim), dtype=np.float32)
    ).tolist()

    gc.collect()
    mem_before = memory_snapshot()
    reloads_before = tracker.snapshot()

    backend = get_backend_class(backend_name)()
    try:
        col, startup_wall_ms, startup_cpu_ms = timed_call(
            lambda: backend.get_collection(
                str(scenario_dir), collection_name, options={"read_only": False}
            )
        )
        mem_after_open = memory_snapshot()
        cache_after_open = cache_status_with_mib(backend, str(scenario_dir))

        # Cold initial vector loading (first query populates the exact matrix).
        _, cold_load_wall_ms, cold_load_cpu_ms = timed_call(
            lambda: col.query(
                query_embeddings=[probes[0]],
                n_results=k,
                include=["documents", "metadatas", "distances"],
            )
        )
        reloads_after_cold = tracker.snapshot()
        mem_after_cold = memory_snapshot()
        cache_after_cold = cache_status_with_mib(backend, str(scenario_dir))

        wing_alias_where = build_where_filter(profile.alias_wing, col=col)
        wing_alias_list = palace_wing_aliases(profile.alias_wing, col=col)
        wing_room_alias_where = {
            "$and": [
                {"wing": {"$in": wing_alias_list}},
                {"room": {"$in": list(profile.alias_rooms)}},
            ]
        }
        lex_scoped_where = build_where_filter(profile.alias_wing, profile.target_room, col=col)

        def _measure_mode(fn: Callable[[int], Any], repeats: int) -> dict[str, Any]:
            r0 = tracker.snapshot()
            w_times: list[float] = []
            c_times: list[float] = []
            last_hits = 0
            batch_c0 = time.process_time()
            for idx in range(repeats):
                res, w_ms, c_ms = timed_call(lambda i=idx: fn(i))
                w_times.append(w_ms)
                c_times.append(c_ms)
                if hasattr(res, "ids"):
                    last_hits = len(res.ids[0]) if res.ids else 0
                elif hasattr(res, "hits"):
                    last_hits = len(res.hits)
                elif isinstance(res, dict):
                    last_hits = len(res.get("results") or [])
            batch_cpu_ms = (time.process_time() - batch_c0) * 1000.0
            r1 = tracker.snapshot()
            return {
                **summarize_timings(w_times, c_times, batch_cpu_ms=batch_cpu_ms),
                "hits_sample": last_hits,
                "reloads": r1.diff(r0),
                "cache": cache_status_with_mib(backend, str(scenario_dir)),
            }

        pred_repeats = min(warm_repeats, 10) if profile.num_rows > 25_000 else warm_repeats
        warm_modes: dict[str, Any] = {}
        warm_modes["global_vector"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                include=["documents", "metadatas", "distances"],
            ),
            warm_repeats,
        )
        warm_modes["wing_filter"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where={"wing": profile.target_wing},
                include=["documents", "metadatas", "distances"],
            ),
            warm_repeats,
        )
        warm_modes["room_filter"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where={"room": profile.target_room},
                include=["documents", "metadatas", "distances"],
            ),
            warm_repeats,
        )
        warm_modes["combined_filter_equality"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where=profile.combined_equality_where,
                include=["documents", "metadatas", "distances"],
            ),
            warm_repeats,
        )
        warm_modes["combined_filter_predicate"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where=profile.combined_where,
                include=["documents", "metadatas", "distances"],
            ),
            pred_repeats,
        )
        warm_modes["wing_aliases"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where=wing_alias_where,
                include=["documents", "metadatas", "distances"],
            ),
            warm_repeats,
        )
        warm_modes["wing_room_aliases"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where=wing_room_alias_where,
                include=["documents", "metadatas", "distances"],
            ),
            warm_repeats,
        )
        warm_modes["returned_embeddings"] = _measure_mode(
            lambda i: col.query(
                query_embeddings=[probes[i + 1]],
                n_results=k,
                where=wing_alias_where,
                include=["documents", "metadatas", "distances", "embeddings"],
            ),
            warm_repeats,
        )
        warm_modes["lexical_fts5_global"] = _measure_mode(
            lambda _i: col.lexical_search(query=profile.lexical_query, n_results=k, where=None),
            warm_repeats,
        )
        warm_modes["lexical_fts5_scoped"] = _measure_mode(
            lambda _i: col.lexical_search(
                query=profile.lexical_query, n_results=k, where=lex_scoped_where
            ),
            warm_repeats,
        )

        parity = verify_exact_parity(
            scenario_dir,
            col,
            profile,
            probes[0],
            k,
            backend_name=backend_name,
            include_python_ref=True,
            include_hybrid_and_light=True,
        )
        mem_after_warm = memory_snapshot()
        stats_after_warm = snapshot_cache_stats(backend, str(scenario_dir))
    finally:
        backend.close()

    # Measure warm hybrid & Light MCP search latencies using isolated singleton backend.
    hybrid_repeats = min(warm_repeats, 15)
    reset_backends()
    try:
        with _patched_search_runtime(scenario_dir, backend_name, profile.dim) as (_, light_mod):
            # Warm once so cold-load is excluded from warm hybrid latency.
            search_memories(
                profile.hybrid_query,
                str(scenario_dir),
                wing=profile.alias_wing,
                n_results=k,
                candidate_strategy="vector",
                collection_name=collection_name,
            )
            r0 = tracker.snapshot()
            h_wall, h_cpu = [], []
            hb_c0 = time.process_time()
            for _ in range(hybrid_repeats):
                _, w_ms, c_ms = timed_call(
                    lambda: search_memories(
                        profile.hybrid_query,
                        str(scenario_dir),
                        wing=profile.alias_wing,
                        n_results=k,
                        candidate_strategy="union",
                        collection_name=collection_name,
                    )
                )
                h_wall.append(w_ms)
                h_cpu.append(c_ms)
            hb_cpu_ms = (time.process_time() - hb_c0) * 1000.0
            warm_modes["hybrid_search_union"] = {
                **summarize_timings(h_wall, h_cpu, batch_cpu_ms=hb_cpu_ms),
                "reloads": tracker.snapshot().diff(r0),
            }

            r0 = tracker.snapshot()
            l_wall, l_cpu = [], []
            pql_req = {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "palace_query",
                    "arguments": (
                        f'FIND "{profile.hybrid_query}" IN {profile.fuzzy_wing_query} LIMIT {k}'
                    ),
                },
            }
            lb_c0 = time.process_time()
            with contextlib.redirect_stdout(io.StringIO()):
                for _ in range(hybrid_repeats):
                    _, w_ms, c_ms = timed_call(lambda: light_mod.handle_light_request(pql_req))
                    l_wall.append(w_ms)
                    l_cpu.append(c_ms)
            lb_cpu_ms = (time.process_time() - lb_c0) * 1000.0
            warm_modes["light_mcp_search"] = {
                **summarize_timings(l_wall, l_cpu, batch_cpu_ms=lb_cpu_ms),
                "reloads": tracker.snapshot().diff(r0),
            }
    finally:
        reset_backends()
        shutil.rmtree(scenario_dir, ignore_errors=True)

    result = {
        "memory_before_open": mem_before,
        "cold_startup": {
            "wall_ms": startup_wall_ms,
            "cpu_ms": startup_cpu_ms,
            "memory_after": mem_after_open,
            "cache_after": cache_after_open,
        },
        "initial_vector_load": {
            "wall_ms": cold_load_wall_ms,
            "cpu_ms": cold_load_cpu_ms,
            "reloads": reloads_after_cold.diff(reloads_before),
            "memory_after": mem_after_cold,
            "cache_after": cache_after_cold,
        },
        "warm_search": warm_modes,
        "memory_after_warm": mem_after_warm,
        "cache_stats_end": stats_after_warm,
        "parity": {
            "passed": parity["passed"],
            "total_checks": parity["total_checks"],
            "failed_checks": parity["failed_checks"],
            "failures": parity["failures"],
        },
    }
    return result, profile


# ---------------------------------------------------------------------------
# Phase B: Write workloads (isolated SQLite backup per workload)
# ---------------------------------------------------------------------------


def _external_commit_subprocess(palace_dir: Path, collection_name: str, dim: int) -> dict[str, Any]:
    """Perform an independent cross-process SQLite commit against ``palace_dir``."""
    script = """
import json, sys, time
import numpy as np
from mempalace.backends.sqlite_exact import SQLiteExactBackend

palace_dir, col_name, dim_s = sys.argv[1], sys.argv[2], int(sys.argv[3])
rng = np.random.default_rng(77777)
v_ins = rng.standard_normal(dim_s).astype(np.float32)
v_ins /= np.linalg.norm(v_ins)
v_upd = rng.standard_normal(dim_s).astype(np.float32)
v_upd /= np.linalg.norm(v_upd)

backend = SQLiteExactBackend()
try:
    col = backend.get_collection(palace_dir, col_name, create=False)
    sample = col.get(limit=5, include=["metadatas"])
    upd_id = sample.ids[0]
    del_id = sample.ids[1]
    t0 = time.perf_counter()
    c0 = time.process_time()
    col.add(
        ids=["ext_commit_insert_001"],
        documents=["External subprocess commit oauth_rotation zephyr_canary_token verification."],
        metadatas=[{
            "wing": "my_app",
            "room": "auth",
            "hall": "hall_facts",
            "source_file": "/workspace/my_app/auth/external_commit.md",
            "filed_at": "2026-12-30T12:00:00Z",
            "authored_at": "2026-12-30T12:00:00Z",
            "importance": 5,
        }],
        embeddings=[v_ins.astype(float).tolist()],
    )
    col.update(
        ids=[upd_id],
        documents=["External subprocess updated record quasar_exact_needle."],
        metadatas=[{"wing": "wing_security", "room": "incidents", "importance": 5}],
        embeddings=[v_upd.astype(float).tolist()],
    )
    col.delete(ids=[del_id])
    cpu_ms = (time.process_time() - c0) * 1000.0
    wall_ms = (time.perf_counter() - t0) * 1000.0
finally:
    backend.close()

print(json.dumps({
    "write_wall_ms": round(wall_ms, 3),
    "write_cpu_ms": round(cpu_ms, 3),
    "inserted_id": "ext_commit_insert_001",
    "updated_id": upd_id,
    "deleted_id": del_id,
    "insert_vec": v_ins.astype(float).tolist(),
    "update_vec": v_upd.astype(float).tolist(),
}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(palace_dir), collection_name, str(dim)],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _make_unit_vector(rng: np.random.Generator, dim: int) -> list[float]:
    vec = rng.standard_normal(dim).astype(np.float32)
    norm = float(np.linalg.norm(vec)) or 1.0
    return (vec / norm).astype(float).tolist()


def run_single_write_workload(
    workload_name: str,
    seed_palace: Path,
    work_root: Path,
    profile: DatasetProfile,
    *,
    backend_name: str,
    k: int,
    post_write_warm_repeats: int,
    batch_size: int,
    seed: int,
    python_ref_every_write: bool,
    tracker: ReloadTracker,
) -> dict[str, Any]:
    """Run one isolated write workload on a fresh SQLite backup copy."""
    from mempalace.backends import get_backend_class

    scenario_dir = work_root / f"phase_b_{workload_name}"
    backup_sqlite_palace(seed_palace, scenario_dir)
    if workload_name == "external_commit_ro_steady_state":
        _preupgrade_palace_schema_clean(scenario_dir, profile.collection_name)

    rng = np.random.default_rng(seed + abs(hash(workload_name)) % 100_000)
    warm_probes = _normalize_rows(
        rng.standard_normal((post_write_warm_repeats + 3, profile.dim), dtype=np.float32)
    ).tolist()
    read_only_reader = workload_name in (
        "external_commit_ro_reader",
        "external_commit_ro_steady_state",
    )

    gc.collect()
    backend = get_backend_class(backend_name)()
    peer_backend = None
    try:
        col = backend.get_collection(
            str(scenario_dir),
            profile.collection_name,
            options={"read_only": read_only_reader},
        )
        # Warm the exact matrix before mutating.
        col.query(
            query_embeddings=[warm_probes[0]],
            n_results=k,
            include=["documents", "metadatas", "distances"],
        )
        reader_immutable_before = bool(getattr(col._handle, "immutable", False))
        changelog_ready_before = _db_has_vector_changelog(scenario_dir)
        # Also open unrelated collection when needed so it shares the same handle.
        other_col = None
        if workload_name == "unrelated_collection_write":
            other_col = backend.get_collection(
                str(scenario_dir), profile.unrelated_collection, create=True
            )

        mem_pre = memory_snapshot()
        cache_pre = cache_status_with_mib(backend, str(scenario_dir))
        stats_pre = snapshot_cache_stats(backend, str(scenario_dir))
        reloads_pre = tracker.snapshot()

        target_probe = warm_probes[1]
        first_query_where: Optional[dict] = None
        assertions: list[str] = []
        extra_parity_probes: list[tuple[str, list[float], Optional[dict]]] = []

        if workload_name == "single_insert":
            ins_vec = _make_unit_vector(rng, profile.dim)
            target_probe = ins_vec
            _, write_wall_ms, write_cpu_ms = timed_call(
                lambda: col.add(
                    ids=["bench_single_insert_001"],
                    documents=["Single insert oauth_rotation quasar_exact_needle fresh record."],
                    metadatas=[
                        {
                            "wing": profile.alias_wing,
                            "room": "auth",
                            "hall": "hall_facts",
                            "source_file": "/workspace/my_app/auth/single_insert.md",
                            "filed_at": "2026-12-30T10:00:00Z",
                            "authored_at": "2026-12-30T10:00:00Z",
                            "importance": 5,
                        }
                    ],
                    embeddings=[ins_vec],
                )
            )
            extra_parity_probes.append(("post_insert_target", ins_vec, None))

        elif workload_name == "batch_insert":
            b_vecs = _normalize_rows(
                rng.standard_normal((batch_size, profile.dim), dtype=np.float32)
            ).tolist()
            target_probe = b_vecs[0]
            b_ids = [f"bench_batch_insert_{i:04d}" for i in range(batch_size)]
            b_docs = [
                f"Batch insert item {i} covering wal_checkpoint and oauth_rotation."
                for i in range(batch_size)
            ]
            b_metas = [
                {
                    "wing": ("wing_my_app" if i % 2 == 0 else "my-app"),
                    "room": ("auth" if i % 2 == 0 else "auth-flow"),
                    "hall": "hall_facts",
                    "source_file": f"/workspace/my_app/batch_{i % 5}.md",
                    "filed_at": "2026-12-30T10:05:00Z",
                    "authored_at": "2026-12-30T10:05:00Z",
                    "importance": 5,
                }
                for i in range(batch_size)
            ]
            _, write_wall_ms, write_cpu_ms = timed_call(
                lambda: col.add(ids=b_ids, documents=b_docs, metadatas=b_metas, embeddings=b_vecs)
            )
            extra_parity_probes.append(("post_batch_first", b_vecs[0], None))
            extra_parity_probes.append(("post_batch_last", b_vecs[-1], None))

        elif workload_name == "update_full":
            target_id = profile.sample_ids[0]
            upd_vec = _make_unit_vector(rng, profile.dim)
            target_probe = upd_vec
            _, write_wall_ms, write_cpu_ms = timed_call(
                lambda: col.update(
                    ids=[target_id],
                    documents=["Updated full record with zephyr_canary_token and new semantics."],
                    metadatas=[
                        {
                            "wing": "wing_security",
                            "room": "incidents",
                            "hall": "hall_events",
                            "importance": 5,
                            "updated_marker": "full_update_v2",
                        }
                    ],
                    embeddings=[upd_vec],
                )
            )
            extra_parity_probes.append(("post_update_target", upd_vec, {"wing": "wing_security"}))

        elif workload_name == "delete":
            # Pick a concrete row, read its exact vector BEFORE deleting so we query it after.
            del_id = profile.sample_ids[2]
            existing = col.get(ids=[del_id], include=["embeddings", "metadatas"])
            del_vec = existing.embeddings[0]
            target_probe = del_vec
            _, write_wall_ms, write_cpu_ms = timed_call(lambda: col.delete(ids=[del_id]))
            extra_parity_probes.append(("post_delete_former_top1", del_vec, None))

        elif workload_name == "metadata_only_update":
            meta_id = profile.sample_ids[3]
            existing = col.get(ids=[meta_id], include=["embeddings", "metadatas"])
            meta_vec = existing.embeddings[0]
            old_wing = (existing.metadatas[0] or {}).get("wing")
            new_wing = "wing_security" if old_wing != "wing_security" else "wing_ops"
            target_probe = meta_vec
            first_query_where = {"wing": new_wing}
            _, write_wall_ms, write_cpu_ms = timed_call(
                lambda: col.update(
                    ids=[meta_id],
                    metadatas=[
                        {
                            "wing": new_wing,
                            "room": "incidents",
                            "importance": 5,
                            "meta_only_tag": "moved_v2",
                        }
                    ],
                )
            )
            extra_parity_probes.append(("post_meta_new_wing", meta_vec, {"wing": new_wing}))
            if old_wing:
                extra_parity_probes.append(("post_meta_old_wing", meta_vec, {"wing": old_wing}))

        elif workload_name == "unrelated_collection_write":
            assert other_col is not None
            other_vec = _make_unit_vector(rng, profile.dim)
            _, write_wall_ms, write_cpu_ms = timed_call(
                lambda: other_col.add(
                    ids=["unrelated_write_001"],
                    documents=["Unrelated collection entry should not reload drawers."],
                    metadatas=[{"wing": "wing_ops", "room": "notes"}],
                    embeddings=[other_vec],
                )
            )

        elif workload_name in (
            "external_commit_rw_reader",
            "external_commit_ro_reader",
            "external_commit_ro_steady_state",
        ):
            ext_info = _external_commit_subprocess(
                scenario_dir, profile.collection_name, profile.dim
            )
            write_wall_ms = ext_info["write_wall_ms"]
            write_cpu_ms = ext_info["write_cpu_ms"]
            target_probe = ext_info["insert_vec"]
            extra_parity_probes.append(("post_ext_insert", ext_info["insert_vec"], None))
            extra_parity_probes.append(
                ("post_ext_update", ext_info["update_vec"], {"wing": "wing_security"})
            )

        elif workload_name == "external_commit_active_wal":
            from mempalace.backends.sqlite_exact import SQLiteExactBackend

            peer_backend = SQLiteExactBackend()
            peer_col = peer_backend.get_collection(
                str(scenario_dir), profile.collection_name, create=False
            )
            wal_vec = _make_unit_vector(rng, profile.dim)
            target_probe = wal_vec
            _, write_wall_ms, write_cpu_ms = timed_call(
                lambda: peer_col.add(
                    ids=["ext_wal_insert_001"],
                    documents=["External independent connection WAL insert oauth_rotation."],
                    metadatas=[{"wing": profile.alias_wing, "room": "auth", "importance": 5}],
                    embeddings=[wal_vec],
                )
            )
            extra_parity_probes.append(("post_ext_wal_insert", wal_vec, None))
        else:
            raise ValueError(f"Unknown workload {workload_name!r}")

        mem_after_write = memory_snapshot()
        cache_after_write = cache_status_with_mib(backend, str(scenario_dir))
        reloads_after_write = tracker.snapshot()

        # First query after write (measures reload / incremental update latency).
        first_res, first_q_wall_ms, first_q_cpu_ms = timed_call(
            lambda: col.query(
                query_embeddings=[target_probe],
                n_results=k,
                where=first_query_where,
                include=["documents", "metadatas", "distances"],
            )
        )
        reloads_after_first_q = tracker.snapshot()
        stats_after_first_q = snapshot_cache_stats(backend, str(scenario_dir))
        mem_after_first_q = memory_snapshot()
        cache_after_first_q = cache_status_with_mib(backend, str(scenario_dir))

        # Verify immediate write visibility / disappearance semantics.
        top_ids = first_res.ids[0] if first_res.ids else []
        if workload_name == "single_insert" and (
            not top_ids or top_ids[0] != "bench_single_insert_001"
        ):
            assertions.append(f"single_insert not at rank 1: {top_ids[:3]}")
        elif workload_name == "batch_insert" and (
            not top_ids or top_ids[0] != "bench_batch_insert_0000"
        ):
            assertions.append(f"batch_insert first item not at rank 1: {top_ids[:3]}")
        elif workload_name == "update_full" and (
            not top_ids or top_ids[0] != profile.sample_ids[0]
        ):
            assertions.append(f"update_full target not at rank 1: {top_ids[:3]}")
        elif workload_name == "delete" and profile.sample_ids[2] in top_ids:
            assertions.append(f"deleted id still returned: {profile.sample_ids[2]}")
        elif workload_name == "metadata_only_update" and (
            not top_ids or top_ids[0] != profile.sample_ids[3]
        ):
            assertions.append(f"metadata_only_update target missing in new wing: {top_ids[:3]}")
        elif workload_name in (
            "external_commit_rw_reader",
            "external_commit_ro_reader",
            "external_commit_ro_steady_state",
        ) and (not top_ids or top_ids[0] != "ext_commit_insert_001"):
            assertions.append(f"external commit insert not at rank 1: {top_ids[:3]}")
        elif workload_name == "external_commit_active_wal" and (
            not top_ids or top_ids[0] != "ext_wal_insert_001"
        ):
            assertions.append(f"external active-WAL insert not at rank 1: {top_ids[:3]}")

        reader_immutable_after = bool(getattr(col._handle, "immutable", False))

        # Subsequent warm queries after first post-write query.
        reloads_before_warm = tracker.snapshot()
        stats_before_warm = snapshot_cache_stats(backend, str(scenario_dir))
        warm_w: list[float] = []
        warm_c: list[float] = []
        warm_batch_c0 = time.process_time()
        for idx in range(post_write_warm_repeats):
            _, w_ms, c_ms = timed_call(
                lambda i=idx: col.query(
                    query_embeddings=[warm_probes[i + 2]],
                    n_results=k,
                    include=["documents", "metadatas", "distances"],
                )
            )
            warm_w.append(w_ms)
            warm_c.append(c_ms)
        warm_batch_cpu_ms = (time.process_time() - warm_batch_c0) * 1000.0
        reloads_after_warm = tracker.snapshot()
        stats_after_warm = snapshot_cache_stats(backend, str(scenario_dir))
        mem_after_warm = memory_snapshot()
        cache_after_warm = cache_status_with_mib(backend, str(scenario_dir))

        # Exact-reference parity check at this exact committed DB state.
        parity = verify_exact_parity(
            scenario_dir,
            col,
            profile,
            warm_probes[1],
            k,
            backend_name=backend_name,
            include_python_ref=python_ref_every_write,
            include_hybrid_and_light=(
                workload_name in ("single_insert", "update_full", "delete", "metadata_only_update")
            ),
            extra_probes=extra_parity_probes,
        )
    finally:
        if peer_backend is not None:
            peer_backend.close()
        backend.close()
        shutil.rmtree(scenario_dir, ignore_errors=True)

    return {
        "workload": workload_name,
        "changelog_ready_before_write": changelog_ready_before,
        "reader_immutable_before": reader_immutable_before,
        "reader_immutable_after": reader_immutable_after,
        "write_wall_ms": write_wall_ms,
        "write_cpu_ms": write_cpu_ms,
        "first_query_after_write": {
            "wall_ms": first_q_wall_ms,
            "cpu_ms": first_q_cpu_ms,
            "reloads": reloads_after_first_q.diff(reloads_pre),
            "reloads_during_write": reloads_after_write.diff(reloads_pre),
            "reloads_during_first_query": reloads_after_first_q.diff(reloads_after_write),
            "cache_stats_delta": diff_cache_stats(stats_pre, stats_after_first_q),
        },
        "subsequent_warm_queries": {
            **summarize_timings(warm_w, warm_c, batch_cpu_ms=warm_batch_cpu_ms),
            "reloads": reloads_after_warm.diff(reloads_before_warm),
            "cache_stats_delta": diff_cache_stats(stats_before_warm, stats_after_warm),
        },
        "memory": {
            "pre_write": mem_pre,
            "post_write": mem_after_write,
            "post_first_query": mem_after_first_q,
            "post_warm": mem_after_warm,
        },
        "cache": {
            "pre_write": cache_pre,
            "post_write": cache_after_write,
            "post_first_query": cache_after_first_q,
            "post_warm": cache_after_warm,
        },
        "visibility_assertions_passed": len(assertions) == 0,
        "visibility_errors": assertions,
        "parity": {
            "passed": parity["passed"],
            "total_checks": parity["total_checks"],
            "failed_checks": parity["failed_checks"],
            "failures": parity["failures"],
        },
    }


# ---------------------------------------------------------------------------
# Phase B (cont.): Concurrent readers during writes
# ---------------------------------------------------------------------------


def run_concurrent_readers_workload(
    seed_palace: Path,
    work_root: Path,
    profile: DatasetProfile,
    *,
    backend_name: str,
    k: int,
    num_readers: int,
    num_writes: int,
    seed: int,
    tracker: ReloadTracker,
) -> dict[str, Any]:
    """Run concurrent reader threads while a writer commits mixed mutations."""
    from mempalace.backends import get_backend_class
    from mempalace.backends.base import BackendError
    from mempalace.search_util import build_where_filter

    scenario_dir = work_root / "phase_b_concurrent"
    backup_sqlite_palace(seed_palace, scenario_dir)

    rng = np.random.default_rng(seed + 909)
    probes = _normalize_rows(rng.standard_normal((64, profile.dim), dtype=np.float32)).tolist()
    write_vecs = _normalize_rows(
        rng.standard_normal((num_writes + 4, profile.dim), dtype=np.float32)
    ).tolist()

    gc.collect()
    backend = get_backend_class(backend_name)()
    stop_event = threading.Event()
    try:
        writer_col = backend.get_collection(str(scenario_dir), profile.collection_name)
        unrelated_col = backend.get_collection(
            str(scenario_dir), profile.unrelated_collection, create=True
        )
        # Warm reader/writer handle first.
        writer_col.query(query_embeddings=[probes[0]], n_results=k)
        wing_alias_where = build_where_filter(profile.alias_wing, col=writer_col)

        mem_before = memory_snapshot()
        stats_before = snapshot_cache_stats(backend, str(scenario_dir))
        reloads_before = tracker.snapshot()
        peak_rss_observed = mem_before.get("rss_mib", 0.0)
        mem_lock = threading.Lock()

        def _reader_loop(reader_id: int) -> dict[str, Any]:
            nonlocal peak_rss_observed
            r_col = backend.get_collection(
                str(scenario_dir),
                profile.collection_name,
                options={"read_only": (reader_id % 2 == 1)},
            )
            w_times: list[float] = []
            c_times: list[float] = []
            snapshot_retries_exhausted = 0
            unexpected_errors: list[str] = []
            i = 0
            while not stop_event.is_set() or i < 4:
                probe = probes[(reader_id * 13 + i) % len(probes)]
                mode = i % 5
                try:
                    t0 = time.perf_counter()
                    c0 = time.process_time()
                    if mode == 0:
                        res = r_col.query(
                            query_embeddings=[probe],
                            n_results=k,
                            include=["documents", "metadatas", "distances"],
                        )
                        assert len(res.ids[0]) == len(res.documents[0]) == len(res.metadatas[0])
                    elif mode == 1:
                        res = r_col.query(
                            query_embeddings=[probe],
                            n_results=k,
                            where=wing_alias_where,
                            include=["documents", "metadatas", "distances"],
                        )
                        assert len(res.ids[0]) == len(res.documents[0])
                    elif mode == 2:
                        res = r_col.query(
                            query_embeddings=[probe],
                            n_results=k,
                            where={"room": profile.target_room},
                            include=["documents", "metadatas", "distances"],
                        )
                        assert len(res.ids[0]) == len(res.metadatas[0])
                    elif mode == 3:
                        res = r_col.query(
                            query_embeddings=[probe],
                            n_results=k,
                            include=["documents", "metadatas", "distances", "embeddings"],
                        )
                        assert res.embeddings is not None
                        assert len(res.embeddings[0]) == len(res.ids[0])
                    else:
                        lex = r_col.lexical_search(query=profile.lexical_query, n_results=k)
                        assert lex.hits is not None
                    c_times.append((time.process_time() - c0) * 1000.0)
                    w_times.append((time.perf_counter() - t0) * 1000.0)
                except BackendError as exc:
                    if "changed repeatedly" in str(exc):
                        snapshot_retries_exhausted += 1
                    else:
                        unexpected_errors.append(f"BackendError: {exc}")
                except Exception as exc:
                    unexpected_errors.append(f"{type(exc).__name__}: {exc}")
                if i % 8 == 0:
                    snap = memory_snapshot()
                    with mem_lock:
                        peak_rss_observed = max(peak_rss_observed, snap.get("rss_mib", 0.0))
                i += 1
            return {
                "queries": len(w_times),
                "wall_ms": w_times,
                "cpu_ms": c_times,
                "snapshot_retries_exhausted": snapshot_retries_exhausted,
                "unexpected_errors": unexpected_errors,
            }

        write_wall: list[float] = []
        write_cpu: list[float] = []
        write_errors: list[str] = []
        inserted_ids: list[str] = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_readers) as pool:
            futures = [pool.submit(_reader_loop, rid) for rid in range(num_readers)]
            # Let readers get actively in-flight before mutating.
            time.sleep(0.05)
            for step in range(num_writes):
                kind = step % 5
                try:
                    t0 = time.perf_counter()
                    c0 = time.process_time()
                    if kind == 0:
                        doc_id = f"conc_ins_{step:04d}"
                        writer_col.add(
                            ids=[doc_id],
                            documents=[f"Concurrent insert {step} oauth_rotation."],
                            metadatas=[
                                {"wing": profile.alias_wing, "room": "auth", "importance": 5}
                            ],
                            embeddings=[write_vecs[step]],
                        )
                        inserted_ids.append(doc_id)
                    elif kind == 1:
                        upd_id = inserted_ids[0] if inserted_ids else profile.sample_ids[0]
                        writer_col.update(
                            ids=[upd_id],
                            documents=[f"Concurrent full update {step} wal_checkpoint."],
                            metadatas=[{"wing": "wing_security", "room": "incidents"}],
                            embeddings=[write_vecs[step]],
                        )
                    elif kind == 2:
                        meta_id = profile.sample_ids[min(step + 5, len(profile.sample_ids) - 1)]
                        writer_col.update(
                            ids=[meta_id],
                            metadatas=[{"room": "deploy", "conc_step": step}],
                        )
                    elif kind == 3 and inserted_ids:
                        del_id = inserted_ids.pop()
                        writer_col.delete(ids=[del_id])
                    else:
                        unrelated_col.add(
                            ids=[f"conc_other_{step:04d}"],
                            documents=[f"Concurrent unrelated write {step}."],
                            metadatas=[{"wing": "wing_ops", "room": "notes"}],
                            embeddings=[write_vecs[step]],
                        )
                    write_cpu.append((time.process_time() - c0) * 1000.0)
                    write_wall.append((time.perf_counter() - t0) * 1000.0)
                except Exception as exc:
                    write_errors.append(f"step {step} ({kind}): {type(exc).__name__}: {exc}")
                # Brief yield so reader threads overlap every write boundary.
                time.sleep(0.02)

            stop_event.set()
            reader_results = [f.result(timeout=120) for f in futures]

        reloads_after = tracker.snapshot()
        stats_after = snapshot_cache_stats(backend, str(scenario_dir))
        mem_after = memory_snapshot()
        cache_after = cache_status_with_mib(backend, str(scenario_dir))

        all_r_wall = [x for r in reader_results for x in r["wall_ms"]]
        all_r_cpu = [x for r in reader_results for x in r["cpu_ms"]]
        all_r_errors = [e for r in reader_results for e in r["unexpected_errors"]]
        retries_exhausted = sum(r["snapshot_retries_exhausted"] for r in reader_results)

        # Final exact-reference parity check after concurrency burst settles.
        parity = verify_exact_parity(
            scenario_dir,
            writer_col,
            profile,
            probes[1],
            k,
            backend_name=backend_name,
            include_python_ref=True,
            include_hybrid_and_light=False,
        )
    finally:
        backend.close()
        shutil.rmtree(scenario_dir, ignore_errors=True)

    return {
        "num_readers": num_readers,
        "num_writes": num_writes,
        "reader_queries_completed": len(all_r_wall),
        "reader_timings": summarize_timings(all_r_wall, all_r_cpu),
        "writer_timings": summarize_timings(write_wall, write_cpu),
        "snapshot_retries_exhausted": retries_exhausted,
        "reader_unexpected_errors": all_r_errors,
        "writer_errors": write_errors,
        "reloads": reloads_after.diff(reloads_before),
        "cache_stats_delta": diff_cache_stats(stats_before, stats_after),
        "memory_before": mem_before,
        "memory_after": mem_after,
        "peak_rss_observed_mib": round(max(peak_rss_observed, mem_after.get("rss_mib", 0.0)), 2),
        "cache_after": cache_after,
        "parity": {
            "passed": parity["passed"],
            "total_checks": parity["total_checks"],
            "failed_checks": parity["failed_checks"],
            "failures": parity["failures"],
        },
    }


# ---------------------------------------------------------------------------
# Phase C: Memory growth across >= 64 consecutive writes
# ---------------------------------------------------------------------------


def run_consecutive_writes_memory_growth(
    seed_palace: Path,
    work_root: Path,
    profile: DatasetProfile,
    *,
    backend_name: str,
    k: int,
    num_writes: int,
    seed: int,
    tracker: ReloadTracker,
) -> dict[str, Any]:
    """Measure RSS/private memory growth and reloads across N consecutive writes."""
    from mempalace.backends import get_backend_class

    scenario_dir = work_root / "phase_c_consecutive_writes"
    backup_sqlite_palace(seed_palace, scenario_dir)

    rng = np.random.default_rng(seed + 2026)
    write_vecs = _normalize_rows(
        rng.standard_normal((num_writes + 16, profile.dim), dtype=np.float32)
    ).tolist()
    query_probes = _normalize_rows(
        rng.standard_normal((num_writes + 4, profile.dim), dtype=np.float32)
    ).tolist()

    # Deterministic mixed mutation schedule across 64+ consecutive writes.
    pattern = (
        "single_insert",
        "single_insert",
        "update_full",
        "single_insert",
        "metadata_only_update",
        "delete",
        "single_insert",
        "update_full",
        "single_insert",
        "metadata_only_update",
        "single_insert",
        "delete",
        "single_insert",
        "update_full",
        "single_insert",
        "unrelated_collection_write",
    )

    gc.collect()
    backend = get_backend_class(backend_name)()
    steps: list[dict[str, Any]] = []
    live_inserted: list[str] = []
    try:
        col = backend.get_collection(str(scenario_dir), profile.collection_name)
        unrelated_col = backend.get_collection(
            str(scenario_dir), profile.unrelated_collection, create=True
        )
        # Warm initial index before measuring write-driven growth.
        col.query(query_embeddings=[query_probes[0]], n_results=k)
        gc.collect()

        start_mem = memory_snapshot()
        start_cache = cache_status_with_mib(backend, str(scenario_dir))
        stats_start = snapshot_cache_stats(backend, str(scenario_dir))
        reloads_start = tracker.snapshot()
        max_vector_bytes = start_cache.get("vector_bytes", 0)
        max_rss_mib = start_mem.get("rss_mib", 0.0)
        max_private_mib = start_mem.get("private_mib", 0.0)

        for step in range(num_writes):
            op = pattern[step % len(pattern)]
            if op == "delete" and not live_inserted:
                op = "single_insert"
            r0 = tracker.snapshot()

            if op == "single_insert":
                doc_id = f"seq64_ins_{step:04d}"
                _, w_wall, w_cpu = timed_call(
                    lambda d=doc_id, s=step: col.add(
                        ids=[d],
                        documents=[f"Sequential write {s} oauth_rotation wal_checkpoint."],
                        metadatas=[
                            {
                                "wing": profile.alias_wing if s % 2 == 0 else "wing_my_app",
                                "room": "auth" if s % 2 == 0 else "search-perf",
                                "hall": "hall_facts",
                                "filed_at": "2026-12-30T14:00:00Z",
                                "importance": (s % 5) + 1,
                            }
                        ],
                        embeddings=[write_vecs[s]],
                    )
                )
                live_inserted.append(doc_id)
                probe = write_vecs[step]
            elif op == "update_full":
                target_id = live_inserted[0] if live_inserted else profile.sample_ids[0]
                _, w_wall, w_cpu = timed_call(
                    lambda t=target_id, s=step: col.update(
                        ids=[t],
                        documents=[f"Sequential full update {s} vector_cosine."],
                        metadatas=[{"wing": "wing_security", "room": "incidents", "seq": s}],
                        embeddings=[write_vecs[s]],
                    )
                )
                probe = write_vecs[step]
            elif op == "metadata_only_update":
                target_id = (
                    live_inserted[-1]
                    if live_inserted
                    else profile.sample_ids[step % len(profile.sample_ids)]
                )
                _, w_wall, w_cpu = timed_call(
                    lambda t=target_id, s=step: col.update(
                        ids=[t],
                        metadatas=[{"room": "deploy" if s % 2 == 0 else "notes", "seq": s}],
                    )
                )
                probe = query_probes[step + 1]
            elif op == "delete":
                del_id = live_inserted.pop()
                _, w_wall, w_cpu = timed_call(lambda d=del_id: col.delete(ids=[d]))
                probe = query_probes[step + 1]
            else:
                _, w_wall, w_cpu = timed_call(
                    lambda s=step: unrelated_col.add(
                        ids=[f"seq64_other_{s:04d}"],
                        documents=[f"Sequential unrelated write {s}."],
                        metadatas=[{"wing": "wing_ops", "room": "notes"}],
                        embeddings=[write_vecs[s]],
                    )
                )
                probe = query_probes[step + 1]

            _, q_wall, q_cpu = timed_call(
                lambda p=probe: col.query(
                    query_embeddings=[p],
                    n_results=k,
                    include=["documents", "metadatas", "distances"],
                )
            )
            r1 = tracker.snapshot()
            mem = memory_snapshot()
            cache = cache_status_with_mib(backend, str(scenario_dir))

            max_vector_bytes = max(max_vector_bytes, cache.get("vector_bytes", 0))
            max_rss_mib = max(max_rss_mib, mem.get("rss_mib", 0.0))
            max_private_mib = max(max_private_mib, mem.get("private_mib", 0.0))
            steps.append(
                {
                    "step": step + 1,
                    "write_type": op,
                    "write_wall_ms": w_wall,
                    "write_cpu_ms": w_cpu,
                    "first_query_wall_ms": q_wall,
                    "first_query_cpu_ms": q_cpu,
                    "reloads_delta": r1.diff(r0)["total_full_reloads"],
                    "rss_mib": mem.get("rss_mib", 0.0),
                    "peak_rss_mib": mem.get("peak_rss_mib", 0.0),
                    "private_mib": mem.get("private_mib", 0.0),
                    "vector_bytes": cache.get("vector_bytes", 0),
                }
            )

        gc.collect()
        end_mem = memory_snapshot()
        end_cache = cache_status_with_mib(backend, str(scenario_dir))
        stats_end = snapshot_cache_stats(backend, str(scenario_dir))
        reloads_end = tracker.snapshot()

        # Verify exact-reference parity after all 64 consecutive writes.
        parity = verify_exact_parity(
            scenario_dir,
            col,
            profile,
            query_probes[-1],
            k,
            backend_name=backend_name,
            include_python_ref=True,
            include_hybrid_and_light=True,
        )
    finally:
        backend.close()
        shutil.rmtree(scenario_dir, ignore_errors=True)

    w_walls = [s["write_wall_ms"] for s in steps]
    w_cpus = [s["write_cpu_ms"] for s in steps]
    q_walls = [s["first_query_wall_ms"] for s in steps]
    q_cpus = [s["first_query_cpu_ms"] for s in steps]

    # Breakdown of first-query latency by write type across the 64 writes.
    by_type: dict[str, dict[str, Any]] = {}
    for op in sorted({s["write_type"] for s in steps}):
        subset = [s for s in steps if s["write_type"] == op]
        by_type[op] = {
            "count": len(subset),
            "total_full_reloads": sum(s["reloads_delta"] for s in subset),
            "write": summarize_timings(
                [s["write_wall_ms"] for s in subset], [s["write_cpu_ms"] for s in subset]
            ),
            "first_query": summarize_timings(
                [s["first_query_wall_ms"] for s in subset],
                [s["first_query_cpu_ms"] for s in subset],
            ),
        }

    return {
        "num_writes": num_writes,
        "start_memory": start_mem,
        "end_memory": end_mem,
        "net_rss_growth_mib": round(end_mem.get("rss_mib", 0.0) - start_mem.get("rss_mib", 0.0), 2),
        "net_private_growth_mib": round(
            end_mem.get("private_mib", 0.0) - start_mem.get("private_mib", 0.0), 2
        ),
        "max_rss_mib": round(max_rss_mib, 2),
        "max_private_mib": round(max_private_mib, 2),
        "start_vector_bytes": start_cache.get("vector_bytes", 0),
        "end_vector_bytes": end_cache.get("vector_bytes", 0),
        "max_vector_bytes": max_vector_bytes,
        "max_vector_mib": round(max_vector_bytes / float(2**20), 2),
        "total_reloads": reloads_end.diff(reloads_start),
        "cache_stats_delta": diff_cache_stats(stats_start, stats_end),
        "write_timings": summarize_timings(w_walls, w_cpus),
        "first_query_timings": summarize_timings(q_walls, q_cpus),
        "by_write_type": by_type,
        "checkpoints": [s for s in steps if s["step"] in (1, 8, 16, 24, 32, 48, 64, num_writes)],
        "steps": steps,
        "parity": {
            "passed": parity["passed"],
            "total_checks": parity["total_checks"],
            "failed_checks": parity["failed_checks"],
            "failures": parity["failures"],
        },
    }


# ---------------------------------------------------------------------------
# Native execution & environment verification
# ---------------------------------------------------------------------------


def collect_environment_info(backend_name: str, require_native: bool) -> dict[str, Any]:
    from mempalace.backends import rust_exact

    native_cls = rust_exact._NativeVectorIndex
    native_active = native_cls is not None
    native_mod_name = getattr(native_cls, "__module__", None) if native_active else None
    native_mod = sys.modules.get(native_mod_name) if native_mod_name else None
    parent_mod = sys.modules.get("mempalace_core_rs")
    if parent_mod is None and native_active:
        with contextlib.suppress(ImportError):
            import mempalace_core_rs as parent_mod  # type: ignore[no-redef]
    inner_ext = getattr(parent_mod, "mempalace_core_rs", None) if parent_mod else None
    native_mod_file = (
        getattr(inner_ext, "__file__", None)
        or getattr(native_mod, "__file__", None)
        or getattr(parent_mod, "__file__", None)
    )
    parent_mod_file = getattr(parent_mod, "__file__", None) if parent_mod else None

    if require_native and backend_name == "rust_exact" and not native_active:
        raise RuntimeError(
            "MEMPALACE_REQUIRE_NATIVE=1 / --require-native set, but "
            "mempalace.backends.rust_exact._NativeVectorIndex is None (Python fallback active)"
        )

    git_head: Optional[str] = None
    with contextlib.suppress(Exception):
        git_head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()

    return {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_head": git_head,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python_version": sys.version.split()[0],
        "sqlite_version": sqlite3.sqlite_version,
        "numpy_version": np.__version__,
        "cpu_count": os.cpu_count(),
        "backend": backend_name,
        "mempalace_require_native_env": os.environ.get("MEMPALACE_REQUIRE_NATIVE"),
        "require_native_enforced": require_native,
        "native_verification": {
            "native_active": native_active,
            "execution_mode": (
                "native_rust"
                if (backend_name == "rust_exact" and native_active)
                else "python_fallback"
            ),
            "native_class": repr(native_cls) if native_active else None,
            "native_module": native_mod_name,
            "native_module_file": native_mod_file,
            "package_file": parent_mod_file,
            "has_array_interface": hasattr(native_cls, "__array_interface__")
            if native_active
            else False,
            "methods": sorted(
                m for m in dir(native_cls) if not m.startswith("_") or m == "__array_interface__"
            )
            if native_active
            else [],
        },
    }


# ---------------------------------------------------------------------------
# Human-readable stdout summary
# ---------------------------------------------------------------------------


def print_summary(report: dict[str, Any]) -> None:
    env = report["environment"]
    nv = env["native_verification"]
    ds = report["dataset"]
    pa = report["phase_a_baseline"]
    pb = report["phase_b_write_workloads"]
    pc = report["phase_c_consecutive_writes"]

    print("=" * 78)
    print("MemPalace Post-Write Vector Reload Benchmark & Exact Parity Report")
    print("=" * 78)
    print(f"Git HEAD:      {env.get('git_head')}")
    print(f"Platform:      {env['platform']} (CPUs: {env['cpu_count']})")
    print(
        f"Runtime:       Python {env['python_version']} | SQLite {env['sqlite_version']} "
        f"| NumPy {env['numpy_version']}"
    )
    print(
        f"Backend:       {env['backend']} | Mode: {nv['execution_mode']} "
        f"| Native active: {nv['native_active']} | Shared view: {nv['has_array_interface']}"
    )
    print(f"Native module: {nv['native_module_file']}")
    print(
        f"Dataset:       {ds['source']} | collection={ds['collection']} "
        f"| rows={ds['rows']:,} | dim={ds['dim']} "
        f"| matrix={ds['expected_matrix_mib']} MiB | db={ds.get('db_size_mib')} MiB"
    )
    print("-" * 78)
    print("Phase A — Cold Startup, Initial Load & Warm Search:")
    cs = pa["cold_startup"]
    il = pa["initial_vector_load"]
    print(f"  Cold startup:        wall={cs['wall_ms']:8.3f} ms | cpu={cs['cpu_ms']:8.3f} ms")
    print(
        f"  Initial vector load: wall={il['wall_ms']:8.3f} ms | cpu={il['cpu_ms']:8.3f} ms "
        f"| reloads={il['reloads']['total_full_reloads']} "
        f"| rss={il['memory_after'].get('rss_mib')} MiB "
        f"| matrix={il['cache_after']['vector_mib']} MiB"
    )
    print("  Warm search latency (ms):")
    for mode, stats in pa["warm_search"].items():
        print(
            f"    {mode:<26} wall p50={stats['wall_p50_ms']:7.3f} "
            f"p95={stats['wall_p95_ms']:7.3f} p99={stats['wall_p99_ms']:7.3f} | "
            f"cpu p50={stats['cpu_p50_ms']:7.3f} mean={stats['cpu_mean_ms']:6.3f} "
            f"| reloads={stats['reloads']['total_full_reloads']}"
        )
    print(
        f"  Baseline Parity:     {'PASS' if pa['parity']['passed'] else 'FAIL'} "
        f"({pa['parity']['total_checks'] - pa['parity']['failed_checks']}"
        f"/{pa['parity']['total_checks']} checks)"
    )

    print("-" * 78)
    print("Phase B — Write Workloads (isolated SQLite backup per workload):")
    for name, w in pb.items():
        if name == "concurrent_readers_during_writes":
            continue
        fq = w["first_query_after_write"]
        sw = w["subsequent_warm_queries"]
        par = w["parity"]
        vis = "OK" if w["visibility_assertions_passed"] else "FAIL"
        csd = fq.get("cache_stats_delta")
        sync_info = ""
        if isinstance(csd, dict):
            sync_info = (
                f" | sync(inc={csd['incremental_syncs']},meta={csd['metadata_only_syncs']},"
                f"noop={csd['noop_syncs']},comp={csd['compactions']},"
                f"d={csd['delta_rows']},t={csd['tombstone_rows']})"
            )
        print(
            f"  {name:<31} write={w['write_wall_ms']:7.3f}ms (cpu {w['write_cpu_ms']:6.3f}ms) | "
            f"1st_q={fq['wall_ms']:8.3f}ms (cpu {fq['cpu_ms']:7.3f}ms) | "
            f"warm_p50={sw['wall_p50_ms']:6.3f}ms | "
            f"reloads={fq['reloads']['total_full_reloads']}{sync_info} | "
            f"vis={vis} | parity={'PASS' if par['passed'] else 'FAIL'}"
        )

    conc = pb.get("concurrent_readers_during_writes")
    if conc:
        rt = conc["reader_timings"]
        wt = conc["writer_timings"]
        ccsd = conc.get("cache_stats_delta")
        c_sync = ""
        if isinstance(ccsd, dict):
            c_sync = (
                f" | sync(full={ccsd['full_reloads']},inc={ccsd['incremental_syncs']},"
                f"meta={ccsd['metadata_only_syncs']},noop={ccsd['noop_syncs']},"
                f"comp={ccsd['compactions']})"
            )
        print(
            f"  concurrent_readers({conc['num_readers']}r/{conc['num_writes']}w): "
            f"queries={conc['reader_queries_completed']} "
            f"r_p50={rt['wall_p50_ms']:.3f}ms r_p95={rt['wall_p95_ms']:.3f}ms "
            f"r_p99={rt['wall_p99_ms']:.3f}ms | w_p50={wt['wall_p50_ms']:.3f}ms | "
            f"reloads={conc['reloads']['total_full_reloads']}{c_sync} | "
            f"retries_exhausted={conc['snapshot_retries_exhausted']} | "
            f"errors={len(conc['reader_unexpected_errors']) + len(conc['writer_errors'])} | "
            f"parity={'PASS' if conc['parity']['passed'] else 'FAIL'}"
        )

    print("-" * 78)
    print(f"Phase C — {pc['num_writes']} Consecutive Writes Memory Growth:")
    print(
        f"  RSS:          start={pc['start_memory'].get('rss_mib')} MiB -> "
        f"end={pc['end_memory'].get('rss_mib')} MiB "
        f"(net {pc['net_rss_growth_mib']:+.2f} MiB, max {pc['max_rss_mib']} MiB, "
        f"process_peak {pc['end_memory'].get('peak_rss_mib')} MiB)"
    )
    if "private_mib" in pc["start_memory"]:
        print(
            f"  Private mem:  start={pc['start_memory']['private_mib']} MiB -> "
            f"end={pc['end_memory']['private_mib']} MiB "
            f"(net {pc['net_private_growth_mib']:+.2f} MiB, max {pc['max_private_mib']} MiB)"
        )
    pcsd = pc.get("cache_stats_delta")
    pc_sync = ""
    if isinstance(pcsd, dict):
        pc_sync = (
            f" | sync(full={pcsd['full_reloads']},inc={pcsd['incremental_syncs']},"
            f"meta={pcsd['metadata_only_syncs']},noop={pcsd['noop_syncs']},"
            f"comp={pcsd['compactions']},d={pcsd['delta_rows']},t={pcsd['tombstone_rows']})"
        )
    print(
        f"  Matrix bytes: start={round(pc['start_vector_bytes'] / 2**20, 2)} MiB -> "
        f"end={round(pc['end_vector_bytes'] / 2**20, 2)} MiB "
        f"(max {pc['max_vector_mib']} MiB) | "
        f"total_full_reloads={pc['total_reloads']['total_full_reloads']}{pc_sync}"
    )
    print(
        f"  1st query:    wall p50={pc['first_query_timings']['wall_p50_ms']:.3f}ms "
        f"p95={pc['first_query_timings']['wall_p95_ms']:.3f}ms "
        f"max={pc['first_query_timings']['wall_max_ms']:.3f}ms"
    )
    print(
        f"  Final Parity: {'PASS' if pc['parity']['passed'] else 'FAIL'} "
        f"({pc['parity']['total_checks'] - pc['parity']['failed_checks']}"
        f"/{pc['parity']['total_checks']} checks)"
    )
    print("=" * 78)
    print(f"OVERALL PARITY & VISIBILITY: {'PASS' if report['all_parity_passed'] else 'FAIL'}")
    print("=" * 78)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preset",
        choices=["smoke", "full"],
        help="Preset scale: smoke (4k drawers, fast CI) or full (251,270 x 384 baseline)",
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument(
        "--palace",
        type=Path,
        help="Existing sqlite_exact palace directory (backed up read-only via SQLite backup API)",
    )
    src.add_argument(
        "--synthetic-drawers",
        type=int,
        help="Generate a synthetic multi-wing/room/collection SQLite exact palace of N drawers",
    )
    parser.add_argument("--dim", type=int, default=384, help="Synthetic embedding dimension")
    parser.add_argument(
        "--seed-cache",
        type=Path,
        help="New directory or matching existing synthetic seed cache (never overwritten)",
    )
    parser.add_argument(
        "--backend",
        choices=["rust_exact", "sqlite_exact"],
        default="rust_exact",
        help="Backend to benchmark (default: rust_exact)",
    )
    parser.add_argument("--collection", default="mempalace_drawers")
    parser.add_argument("-k", type=int, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--warm-repeats", type=int, default=None)
    parser.add_argument("--post-write-warm-repeats", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--consecutive-writes", type=int, default=None)
    parser.add_argument("--concurrent-readers", type=int, default=4)
    parser.add_argument("--concurrent-writes", type=int, default=None)
    parser.add_argument(
        "--require-native",
        action="store_true",
        help="Fail unless mempalace_core_rs native index is active (auto-on if MEMPALACE_REQUIRE_NATIVE=1)",
    )
    parser.add_argument(
        "--python-ref-every-write",
        action="store_true",
        help="Run pure-Python SQLiteExactBackend reference after every single write workload too",
    )
    parser.add_argument("--json-out", type=Path, help="Optional path to write full JSON report")
    return parser


def resolve_args(args: argparse.Namespace) -> argparse.Namespace:
    if args.preset == "smoke":
        if args.palace is None and args.synthetic_drawers is None:
            args.synthetic_drawers = 4000
        if args.warm_repeats is None:
            args.warm_repeats = 20
        if args.post_write_warm_repeats is None:
            args.post_write_warm_repeats = 10
        if args.consecutive_writes is None:
            args.consecutive_writes = 64
        if args.concurrent_writes is None:
            args.concurrent_writes = 8
    elif args.preset == "full":
        if args.palace is None and args.synthetic_drawers is None:
            args.synthetic_drawers = 251_270
        if args.warm_repeats is None:
            args.warm_repeats = 50
        if args.post_write_warm_repeats is None:
            args.post_write_warm_repeats = 20
        if args.consecutive_writes is None:
            args.consecutive_writes = 64
        if args.concurrent_writes is None:
            args.concurrent_writes = 12
    else:
        if args.palace is None and args.synthetic_drawers is None:
            args.synthetic_drawers = 4000
        if args.warm_repeats is None:
            args.warm_repeats = 30
        if args.post_write_warm_repeats is None:
            args.post_write_warm_repeats = 15
        if args.consecutive_writes is None:
            args.consecutive_writes = 64
        if args.concurrent_writes is None:
            args.concurrent_writes = 10

    if args.synthetic_drawers is not None and args.synthetic_drawers < 20:
        raise ValueError("--synthetic-drawers must be at least 20")
    if args.dim < 4:
        raise ValueError("--dim must be at least 4")
    if args.k < 1 or args.warm_repeats < 1 or args.post_write_warm_repeats < 1:
        raise ValueError("-k, --warm-repeats, and --post-write-warm-repeats must be positive")
    if args.consecutive_writes < 1:
        raise ValueError("--consecutive-writes must be positive")
    return args


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    args = resolve_args(args)
    require_native = bool(args.require_native or os.environ.get("MEMPALACE_REQUIRE_NATIVE") == "1")
    src_palace_arg = args.palace.resolve() if args.palace is not None else None
    seed_cache_arg = args.seed_cache.resolve() if args.seed_cache is not None else None

    with tempfile.TemporaryDirectory(prefix="mempalace_post_write_bench_") as tmp_str:
        work_root = Path(tmp_str)
        with _isolated_mempalace_env(work_root):
            env_info = collect_environment_info(args.backend, require_native)

            is_synthetic = src_palace_arg is None
            if is_synthetic:
                seed_dir = (
                    seed_cache_arg
                    if seed_cache_arg is not None
                    else (work_root / f"seed_{args.synthetic_drawers}x{args.dim}")
                )
                manifest = generate_synthetic_palace(
                    seed_dir,
                    num_drawers=args.synthetic_drawers,
                    dim=args.dim,
                    seed=args.seed,
                )
                seed_palace = seed_dir
                dataset_info = {
                    "source": "synthetic",
                    "seed_dir": str(seed_dir),
                    "collection": args.collection,
                    "rows": manifest["num_drawers"],
                    "dim": manifest["dim"],
                    "num_closets": manifest["num_closets"],
                    "num_aaak": manifest["num_aaak"],
                    "expected_matrix_bytes": manifest["expected_matrix_bytes"],
                    "expected_matrix_mib": manifest["expected_matrix_mib"],
                    "db_size_mib": manifest["db_size_mib"],
                    "seed_build_seconds": manifest["build_seconds"],
                    "seed": manifest["seed"],
                }
            else:
                seed_palace = src_palace_arg
                db_file = seed_palace / "sqlite_exact.sqlite3"
                if not db_file.is_file():
                    raise FileNotFoundError(f"sqlite_exact.sqlite3 not found in {seed_palace}")
                dataset_info = {
                    "source": "palace_backup",
                    "source_palace": str(seed_palace),
                    "collection": args.collection,
                    "db_size_mib": round(db_file.stat().st_size / float(2**20), 2),
                }

            with ReloadTracker() as tracker:
                phase_a, profile = run_baseline_query_phase(
                    seed_palace,
                    work_root,
                    backend_name=args.backend,
                    collection_name=args.collection,
                    k=args.k,
                    warm_repeats=args.warm_repeats,
                    seed=args.seed,
                    is_synthetic=is_synthetic,
                    tracker=tracker,
                )
                if not is_synthetic:
                    dataset_info["rows"] = profile.num_rows
                    dataset_info["dim"] = profile.dim
                    dataset_info["expected_matrix_bytes"] = profile.num_rows * profile.dim * 4
                    dataset_info["expected_matrix_mib"] = round(
                        dataset_info["expected_matrix_bytes"] / float(2**20), 2
                    )

                py_ref_each = bool(args.python_ref_every_write or profile.num_rows <= 25_000)
                workloads = (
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
                )
                phase_b: dict[str, Any] = {}
                for wl in workloads:
                    phase_b[wl] = run_single_write_workload(
                        wl,
                        seed_palace,
                        work_root,
                        profile,
                        backend_name=args.backend,
                        k=args.k,
                        post_write_warm_repeats=args.post_write_warm_repeats,
                        batch_size=args.batch_size,
                        seed=args.seed,
                        python_ref_every_write=py_ref_each,
                        tracker=tracker,
                    )

                phase_b["concurrent_readers_during_writes"] = run_concurrent_readers_workload(
                    seed_palace,
                    work_root,
                    profile,
                    backend_name=args.backend,
                    k=args.k,
                    num_readers=args.concurrent_readers,
                    num_writes=args.concurrent_writes,
                    seed=args.seed,
                    tracker=tracker,
                )

                phase_c = run_consecutive_writes_memory_growth(
                    seed_palace,
                    work_root,
                    profile,
                    backend_name=args.backend,
                    k=args.k,
                    num_writes=args.consecutive_writes,
                    seed=args.seed,
                    tracker=tracker,
                )

    all_passed = (
        phase_a["parity"]["passed"]
        and phase_c["parity"]["passed"]
        and all(
            w["parity"]["passed"]
            and w.get("visibility_assertions_passed", True)
            and not w.get("reader_unexpected_errors")
            and not w.get("writer_errors")
            for w in phase_b.values()
        )
    )

    return {
        "benchmark": "post_write_reload",
        "environment": env_info,
        "dataset": dataset_info,
        "config": {
            "k": args.k,
            "seed": args.seed,
            "warm_repeats": args.warm_repeats,
            "post_write_warm_repeats": args.post_write_warm_repeats,
            "batch_size": args.batch_size,
            "consecutive_writes": args.consecutive_writes,
            "concurrent_readers": args.concurrent_readers,
            "concurrent_writes": args.concurrent_writes,
            "python_ref_every_write": py_ref_each,
        },
        "phase_a_baseline": phase_a,
        "phase_b_write_workloads": phase_b,
        "phase_c_consecutive_writes": phase_c,
        "process_memory_end": memory_snapshot(),
        "all_parity_passed": all_passed,
    }


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    report = run_benchmark(args)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print_summary(report)
    if not report["all_parity_passed"]:
        print("ERROR: one or more parity or visibility checks failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
