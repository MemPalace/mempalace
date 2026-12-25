"""Long-lived local daemon for queued MemPalace writes.

Daemon mode is strictly opt-in. The default CLI, hooks, and MCP paths still use
their direct execution behavior unless callers explicitly request daemon-backed
execution.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import logging
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import paths, server_registry
from ._env import env_float, env_int
from ._net import bind_without_reverse_dns
from ._proc import (
    kernel32 as _kernel32,
    pid_alive as _pid_alive,
    safe_child_env as _safe_child_env,
    safe_module_argv as _safe_module_argv,
)
from .config import MempalaceConfig
from .fsio import atomic_write_text, read_published_bytes
from .palace import (
    MineAlreadyRunning,
    backend_requires_single_writer,
    mine_palace_lock,
    resolve_backend_name,
)
from .stored_text import dumps_internal
from .timeutil import utc_now, utc_now_iso

HOST = "127.0.0.1"
STATE_ROOT_ENV = "MEMPALACE_DAEMON_STATE_ROOT"
DEFAULT_WAIT_TIMEOUT = 60.0 * 60.0
# Liveness-probe timeout for the hook "is a daemon already running?" precheck.
# 0.15s stays well under the 500ms hook budget: a wedged daemon must not
# consume the whole budget before the hook falls back. A healthy local daemon
# answers /health in single-digit ms, so this rarely false-negatives.
HOOK_PROBE_TIMEOUT = 0.15
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}
MAX_ATTEMPTS = 3
# ``error_class`` marking a job refused the per-palace write lock. The lock
# wraps the palace write itself, so a refusal means no drawer was filed and
# re-running cannot duplicate palace content. Distinct from a crash
# mid-execution, whose outcome is unknown -- see ``QueueStore.defer``.
LOCK_REFUSAL_ERROR_CLASS = "LockHeldByOtherProcess"
_DEFAULT_LOCK_BACKOFF_SECONDS = 60.0


def _lock_defer_backoff_seconds() -> float:
    """Seconds a job refused the lock cools off before the worker re-claims it.

    The holder keeps the lock for as long as its write runs, which can be a long
    mine, so re-claiming at once would spin without progress. Anything that is
    not a positive, finite number yields the default: a typo must not crash the
    daemon at import; ``0`` or a negative value would make the cooldown expire
    instantly and spin the worker against a lock it cannot take; and ``inf``
    would park the job until the daemon restarts, silently dropping its work.
    """
    value = env_float("MEMPALACE_DAEMON_LOCK_BACKOFF_SECONDS", _DEFAULT_LOCK_BACKOFF_SECONDS)
    return value if value > 0 else _DEFAULT_LOCK_BACKOFF_SECONDS


# Override via env for operators; tests patch the module attribute directly.
LOCK_DEFER_BACKOFF_SECONDS = _lock_defer_backoff_seconds()
MAX_BODY_BYTES = 1 << 20  # 1 MiB cap on request bodies (auth-gated DoS guard)
SHUTDOWN_DRAIN_SECONDS = 10.0
# Terminal jobs are kept for diagnostics then pruned so the queue DB (which
# holds verbatim payloads) doesn't grow without bound across a long-lived
# daemon. Override via env for operators who want a longer/shorter window.
JOB_RETENTION_DAYS = env_int("MEMPALACE_DAEMON_RETENTION_DAYS", 7)
try:
    import fcntl as _fcntl  # POSIX only; absent on Windows
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass


def _chmod_dir_private(path: Path) -> None:
    try:
        os.chmod(str(path), 0o700)
    except OSError:
        pass


class DaemonError(RuntimeError):
    """Raised when daemon client operations fail."""


class DaemonNotAccepted(DaemonError):
    """The daemon provably did not act on the request.

    Raised when the listener could not be reached or verified, when sending
    the request failed (the daemon reads the whole body before it acts), or
    when the daemon answered with an error status (``/jobs`` answers 202 only
    after the job is queued). ``status`` is that error status, if any.
    """

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class DaemonWaitTimeout(DaemonError):
    """Raised when a wait runs out before the job it waits on ends.

    The daemon keeps the job and still runs it in turn, so a caller that only
    waited to report the outcome must not count this as a failure. ``state`` is
    the job's last seen state, ``queued`` or ``running``.
    """

    def __init__(self, job_id: str, state: str):
        super().__init__(f"timed out waiting for job {job_id}")
        self.job_id = job_id
        self.state = state


def _now() -> str:
    return utc_now_iso()


def canonical_palace_path(path: str | None = None) -> str:
    return paths.canonical_palace_path(path or MempalaceConfig().palace_path)


def palace_key(palace_path: str) -> str:
    return paths.palace_key(canonical_palace_path(palace_path))


def state_root() -> Path:
    raw = os.environ.get(STATE_ROOT_ENV)
    if raw:
        return Path(raw).expanduser()
    return paths.state_path("daemon")


def state_dir(palace_path: str) -> Path:
    return state_root() / palace_key(palace_path)


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text)


def ensure_token(palace_path: str) -> str:
    token_path = state_dir(palace_path) / "token"
    if token_path.exists():
        token = token_path.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    _write_private(token_path, token + "\n")
    return token


def read_token(palace_path: str) -> str:
    token_path = state_dir(palace_path) / "token"
    try:
        return read_published_bytes(token_path).decode("utf-8").strip()
    except OSError as exc:
        raise DaemonError(f"daemon token not found for {palace_path}") from exc


def endpoint_path(palace_path: str) -> Path:
    return state_dir(palace_path) / "endpoint.json"


def pid_path(palace_path: str) -> Path:
    return state_dir(palace_path) / "pid"


def queue_path(palace_path: str) -> Path:
    return state_dir(palace_path) / "queue.sqlite3"


def _read_endpoint(palace_path: str) -> dict[str, Any]:
    try:
        return json.loads(read_published_bytes(endpoint_path(palace_path)).decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise DaemonError("daemon endpoint not found") from exc


@dataclass
class Job:
    id: str
    kind: str
    payload: dict[str, Any]
    state: str
    priority: int
    dedupe_key: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    result: dict[str, Any] | None
    error: dict[str, Any] | None
    attempts: int


class QueueStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextlib.contextmanager
    def _connect(self):
        """Open a short-lived sqlite3 connection and close it on exit.

        The bare ``with sqlite3.connect(...)`` context manager only manages the
        transaction (commit/rollback) — it does NOT close the connection, so every
        QueueStore call in this long-lived daemon process leaked a connection FD.
        In a daemon that runs thousands of jobs that is an unbounded FD leak. This
        wrapper closes the connection on exit so each call is self-contained.
        """
        conn = sqlite3.connect(str(self.path), timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    dedupe_key TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    result_json TEXT,
                    error_json TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state, priority)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dedupe ON jobs(dedupe_key, state)")
            # Unique partial index: at most one queued/running job per dedupe_key.
            # Enforces the dedupe invariant across processes (TOCTOU-safe); finished
            # jobs drop out of the index so a later identical enqueue is allowed.
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_dedupe_active "
                "ON jobs(dedupe_key) WHERE state IN ('queued', 'running')"
            )
        # The queue DB holds verbatim payloads (diary text, source paths) — lock it
        # down to owner-only regardless of the invoking user's umask. The WAL/SHM
        # sidecars carry the same un-checkpointed payloads, so harden them too when
        # present (the daemon also runs under a 0o077 umask; this covers any
        # QueueStore opened outside that scope, e.g. the CLI `daemon jobs` path).
        _chmod_private(self.path)
        for sidecar_suffix in ("-wal", "-shm"):
            sidecar = self.path.with_name(self.path.name + sidecar_suffix)
            if sidecar.exists():
                _chmod_private(sidecar)

    def prune_terminal(self, older_than_days: int = JOB_RETENTION_DAYS) -> int:
        """Delete terminal (succeeded/failed/cancelled) jobs older than the
        retention window.

        Bounded growth for the queue DB, which holds verbatim payloads. Only
        terminal jobs are eligible — queued/running jobs are never touched, so
        a crash mid-prune cannot drop in-flight work (incremental-only). The
        cutoff uses ``finished_at``; a terminal job is never re-examined by
        recover_running, so deleting it is safe.
        """
        if older_than_days <= 0:
            return 0
        cutoff = (utc_now() - timedelta(days=older_than_days)).isoformat(timespec="microseconds")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM jobs
                WHERE state IN ('succeeded', 'failed', 'cancelled')
                  AND finished_at IS NOT NULL
                  AND finished_at < ?
                """,
                (cutoff,),
            )
            return int(cur.rowcount or 0)

    def recover_running(self) -> int:
        """Re-queue jobs left ``running`` by a crashed/killed daemon.

        Jobs that have already exhausted ``MAX_ATTEMPTS`` claims are dead-lettered
        to ``failed`` instead of being retried — non-idempotent kinds (diary_write
        derives its entry_id from wall-clock time) would otherwise duplicate
        verbatim palace content on every restart, violating the incremental-only
        principle. The last error_json is preserved for diagnostics.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET state = 'failed', finished_at = ?,
                    error_json = COALESCE(error_json, ?)
                WHERE state = 'running' AND attempts >= ?
                """,
                (
                    _now(),
                    json.dumps(
                        {"error_class": "MaxAttemptsExceeded", "message": "max attempts exceeded"},
                        ensure_ascii=False,
                    ),
                    MAX_ATTEMPTS,
                ),
            )
            cur = conn.execute(
                """
                UPDATE jobs
                SET state = 'queued', started_at = NULL
                WHERE state = 'running' AND attempts < ?
                """,
                (MAX_ATTEMPTS,),
            )
            return int(cur.rowcount or 0)

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        dedupe_key: str | None = None,
        priority: int = 0,
    ) -> Job:
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self._lock, self._connect() as conn:
            if dedupe_key:
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE dedupe_key = ? AND state IN ('queued', 'running')
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (dedupe_key,),
                ).fetchone()
                if row is not None:
                    return self._row_to_job(row)

            job_id = uuid.uuid4().hex
            try:
                conn.execute(
                    """
                    INSERT INTO jobs (
                        id, kind, payload_json, state, priority, dedupe_key, created_at, attempts
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?, 0)
                    """,
                    (job_id, kind, payload_json, int(priority), dedupe_key, _now()),
                )
            except sqlite3.IntegrityError:
                # Unique partial index beat us in a cross-process race — return the
                # job that won. SELECT-then-INSERT is not atomic across processes; the
                # index is the source of truth.
                if not dedupe_key:
                    raise
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE dedupe_key = ? AND state IN ('queued', 'running')
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (dedupe_key,),
                ).fetchone()
                if row is None:
                    # Index guard fired but the row is already gone — retry the INSERT.
                    conn.execute(
                        """
                        INSERT INTO jobs (
                            id, kind, payload_json, state, priority, dedupe_key, created_at, attempts
                        ) VALUES (?, ?, ?, 'queued', ?, ?, ?, 0)
                        """,
                        (job_id, kind, payload_json, int(priority), dedupe_key, _now()),
                    )
                    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return self._row_to_job(row)
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row)

    def claim_next(self, *, exclude: set[str] | None = None) -> Job | None:
        # Atomic across processes: the UPDATE only fires if the row is still
        # 'queued'. If two daemon processes SELECT the same row, the first to
        # UPDATE it flips state to 'running' (rowcount=1); the second's UPDATE
        # matches 0 rows (WHERE state='queued' is now false) and we re-loop
        # instead of double-executing the job. The in-process RLock does not
        # protect against a second OS process — this guard does.
        #
        # ``exclude`` skips jobs still cooling off after a lock refusal, so the
        # ordering below cannot hand back the same refused job forever while
        # newer work waits behind it. The cooldown is the worker's, held in
        # memory rather than the schema (which has no migrations): a restart
        # just retries such a job at once, costing one refusal, never the work.
        #
        # The filter runs in Python rather than as ``id NOT IN (?, ?, ...)``:
        # that binds one host parameter per cooling job, and
        # SQLITE_MAX_VARIABLE_NUMBER defaults to 999 below SQLite 3.32 (we
        # support Python 3.9, whose bundled SQLite can predate it). Over the cap
        # the query raises into the worker's catch-all, which retries a second
        # later against a set that only ages out on the cooldown, so the queue
        # would stall in cooldown-long fits rather than drain. Fetching
        # ``len(exclude) + 1`` rows costs one parameter and is enough by
        # pigeonhole: at most ``len(exclude)`` of those rows can be excluded, so
        # the first one that survives the filter is the row a plain LIMIT 1 would
        # have returned.
        #
        # ``error_json`` is cleared because it describes the claim that just
        # ended: ``defer`` parks the refusal reason on a queued job, and a stale
        # one would outlive its cause -- reporting a lock refusal for a job that
        # later crashed, and leaking into recover_running's dead-letter (which
        # COALESCEs it) in place of ``MaxAttemptsExceeded``.
        exclude = exclude or set()
        with self._lock, self._connect() as conn:
            # Only the ids: the rows being skipped are here to be discarded, and
            # jobs carry verbatim payloads, so selecting * would materialise a
            # cooling job's user content just to read its id past it.
            candidates = conn.execute(
                """
                SELECT id FROM jobs
                WHERE state = 'queued'
                ORDER BY priority DESC, created_at ASC
                LIMIT ?
                """,
                (len(exclude) + 1,),
            ).fetchall()
            job_id = next((r["id"] for r in candidates if r["id"] not in exclude), None)
            if job_id is None:
                return None
            cur = conn.execute(
                """
                UPDATE jobs
                SET state = 'running', started_at = ?, attempts = attempts + 1,
                    error_json = NULL
                WHERE id = ? AND state = 'queued'
                """,
                (_now(), job_id),
            )
            if cur.rowcount != 1:
                # Lost the race to another process — nothing to run this iteration.
                return None
            claimed = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(claimed)

    def finish(
        self,
        job_id: str,
        *,
        state: str,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        only_if_running: bool = False,
    ) -> Job:
        # ``only_if_running`` guards the worker's finish against a lost race with
        # shutdown's cancel: if the active job was already flipped to 'cancelled'
        # by _drain_and_cleanup, a late worker finish must NOT overwrite it back to
        # 'succeeded'/'failed' (which would un-cancel a job recover_running must
        # not re-run). The conditional UPDATE makes the worker's finish a no-op in
        # that window instead of relying on process-exit timing.
        where = "WHERE id = ?" + (" AND state = 'running'" if only_if_running else "")
        with self._lock, self._connect() as conn:
            conn.execute(
                f"""
                UPDATE jobs
                SET state = ?, finished_at = ?, result_json = ?, error_json = ?
                {where}
                """,
                (
                    state,
                    _now(),
                    json.dumps(result or {}, ensure_ascii=False),
                    json.dumps(error or {}, ensure_ascii=False) if error else None,
                    job_id,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row)

    def defer(
        self,
        job_id: str,
        *,
        claimed_started_at: str | None = None,
        error: dict[str, Any] | None = None,
    ) -> Job:
        """Return a job refused the palace write lock to ``queued``, unspent.

        ``mine_palace_lock`` wraps the palace write itself, so a refusal means
        no drawer was filed and re-running cannot duplicate palace content.
        That is what separates it from the failure ``MAX_ATTEMPTS`` guards -- a
        daemon that died mid-execution, whose outcome is unknown and whose blind
        retry would re-file verbatim content. Undoing ``claim_next``'s increment
        keeps a palace that stays locked from spending the retry budget of work
        that never landed.

        ``error`` records why the job went back to the queue, so a job parked
        behind a lock is distinguishable from one merely awaiting its turn.
        ``claim_next`` clears it on the next claim, so the reason never outlives
        the claim it describes.

        The ``state = 'running'`` guard mirrors ``finish(only_if_running=True)``:
        if shutdown already cancelled this job, deferring must not resurrect it.
        ``claimed_started_at`` narrows the update further, to the claim that was
        actually refused: if the row was re-queued and re-claimed in the window
        (recover_running on another daemon start), a late defer must not throw
        away that newer claim by re-queuing -- and refunding -- work it does not
        own. ``None`` skips the check.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET state = 'queued', started_at = NULL,
                    attempts = MAX(attempts - 1, 0),
                    error_json = ?
                WHERE id = ? AND state = 'running'
                  AND (? IS NULL OR started_at = ?)
                """,
                (
                    json.dumps(error or {}, ensure_ascii=False) if error else None,
                    job_id,
                    claimed_started_at,
                    claimed_started_at,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row)

    def get(self, job_id: str) -> Job:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise DaemonError(f"unknown job id: {job_id}")
            return self._row_to_job(row)

    def list(self, limit: int = 20) -> list[Job]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state").fetchall()
            return {str(row["state"]): int(row["n"]) for row in rows}

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        def _loads(value):
            if not value:
                return None
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return None

        return Job(
            id=str(row["id"]),
            kind=str(row["kind"]),
            payload=_loads(row["payload_json"]) or {},
            state=str(row["state"]),
            priority=int(row["priority"]),
            dedupe_key=row["dedupe_key"],
            created_at=str(row["created_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            result=_loads(row["result_json"]),
            error=_loads(row["error_json"]),
            attempts=int(row["attempts"]),
        )


def job_deferred_by_lock(job: dict[str, Any]) -> bool:
    """True when a job's last claim was refused the palace lock.

    Such a job is deferred, not failed: it went back to the queue and
    runs once the lock frees. That makes it non-terminal, so a caller blocking
    until ``TERMINAL_STATES`` would wait out the holder -- which can be a
    long-lived session. Interactive callers use this to report the parked job
    instead of stranding the terminal.

    Keyed on the reason ``defer`` records, which ``claim_next`` clears on the
    next claim: the answer is about the claim that just ended, not a live probe
    of the lock (the holder may already have exited during the backoff).
    """
    if job.get("state") != "queued":
        return False
    return (job.get("error") or {}).get("error_class") == LOCK_REFUSAL_ERROR_CLASS


def job_to_dict(job: Job, *, include_payload: bool = True) -> dict[str, Any]:
    out = {
        "id": job.id,
        "kind": job.kind,
        "state": job.state,
        "priority": job.priority,
        "dedupe_key": job.dedupe_key,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "result": job.result,
        "error": job.error,
        "attempts": job.attempts,
    }
    if include_payload:
        out["payload"] = job.payload
    return out


class DaemonRuntime:
    def __init__(self, palace_path: str, backend: str | None = None):
        self.palace_path = canonical_palace_path(palace_path)
        self.backend = backend
        self.store = QueueStore(queue_path(self.palace_path))
        self.shutdown_event = threading.Event()
        self.worker_wake = threading.Event()
        self.active_job_id: str | None = None
        self.worker_thread: threading.Thread | None = None
        # job_id -> monotonic deadline before which a lock-refused job is not
        # re-claimed. Worker-owned; only _worker_loop touches it.
        self._deferred_until: dict[str, float] = {}

    def start_worker(self) -> threading.Thread:
        self.store.recover_running()
        # Bounded growth: drop terminal jobs older than the retention window
        # before bringing the worker up. Best-effort — a prune failure must not
        # block startup.
        try:
            self.store.prune_terminal()
        except Exception:  # noqa: BLE001 - retention is best-effort, never fatal
            pass
        thread = threading.Thread(
            target=self._worker_loop, name="mempalace-daemon-worker", daemon=True
        )
        self.worker_thread = thread
        thread.start()
        return thread

    def worker_alive(self) -> bool:
        return self.worker_thread is not None and self.worker_thread.is_alive()

    def _safe_finish(self, job_id: str, *, state: str, result: dict, error: dict | None) -> None:
        try:
            # only_if_running: if shutdown already cancelled this job, don't
            # resurrect it. A finish failure must not kill the worker regardless.
            self.store.finish(job_id, state=state, result=result, error=error, only_if_running=True)
        except Exception:  # noqa: BLE001 - a finish failure must not kill the worker
            pass

    def _safe_defer(
        self, job_id: str, *, claimed_started_at: str | None = None, error: dict | None = None
    ) -> None:
        try:
            self.store.defer(job_id, claimed_started_at=claimed_started_at, error=error)
        except Exception:  # noqa: BLE001 - a defer failure must not kill the worker
            # The job stays 'running', so recover_running normally re-queues it
            # on the next start and the work is still held -- mirroring
            # _safe_finish's swallow. (recover_running does not refund the
            # attempt, so repeated defer failures across MAX_ATTEMPTS restarts
            # would eventually dead-letter it.)
            pass

    def _cooling_job_ids(self) -> set[str]:
        """Ids of jobs still inside their post-refusal cooldown.

        Pruned on every read, so the map tracks only jobs the worker is actually
        holding back and cannot grow without bound.
        """
        now = time.monotonic()
        self._deferred_until = {
            job_id: until for job_id, until in self._deferred_until.items() if until > now
        }
        return set(self._deferred_until)

    def _worker_loop(self) -> None:
        from .service import execute_job

        while not self.shutdown_event.is_set():
            try:
                job = self.store.claim_next(exclude=self._cooling_job_ids())
            except Exception:  # noqa: BLE001 - sqlite/disk errors must not kill the worker
                self.shutdown_event.wait(1.0)
                continue
            if job is None:
                self.worker_wake.wait(0.5)
                self.worker_wake.clear()
                continue
            self.active_job_id = job.id
            try:
                payload = dict(job.payload)
                # Override, never trust the client: an authenticated request for
                # palace A must not be able to retarget the daemon at palace B.
                payload["palace_path"] = self.palace_path
                if self.backend:
                    payload["backend"] = self.backend
                result = execute_job(job.kind, payload)
                ok = bool(result.get("success", True))
                if not ok and result.get("error_class") == LOCK_REFUSAL_ERROR_CLASS:
                    # Refused the palace write lock: no drawer was filed, so this
                    # is a deferral, not a failure. Dead-lettering it
                    # here would silently drop the work -- only hook-submitted
                    # kinds get re-emitted, and the hook is not a retry
                    # mechanism.
                    self._safe_defer(
                        job.id,
                        claimed_started_at=job.started_at,
                        error={
                            "error_class": LOCK_REFUSAL_ERROR_CLASS,
                            "message": result.get(
                                "error", "palace write lock held by another process"
                            ),
                        },
                    )
                    # Cool the job off in the map instead of sleeping here. This
                    # is the only worker, and the holder may outlive any wait we
                    # could pick -- it keeps the lock until its write finishes,
                    # and that write can be a long mine. Blocking would stall
                    # every unrelated job behind a lock that has nothing to do
                    # with them, and a job merely queued behind this one would
                    # never be claimed, so it would never get the refusal marker
                    # its caller waits on, and that caller would hang.
                    self._deferred_until[job.id] = time.monotonic() + LOCK_DEFER_BACKOFF_SECONDS
                    continue
                state = "succeeded" if ok else "failed"
                error = None if ok else {"message": result.get("error", "job failed")}
                self._safe_finish(job.id, state=state, result=result, error=error)
            except (Exception, SystemExit) as exc:
                # SystemExit is BaseException, not Exception — catching it here is
                # deliberate. Without it, a sys.exit() in a dependency would slip
                # past `except Exception`, kill this worker thread, leave the job
                # stuck in 'running' forever, and stall every later job while
                # /health keeps reporting ok.
                self._safe_finish(
                    job.id,
                    state="failed",
                    result={"success": False, "exit_code": 1},
                    error={"error_class": type(exc).__name__, "message": str(exc)},
                )
            finally:
                self.active_job_id = None


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = dumps_internal(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)
    handler.close_connection = True


def _restore_server_process_state(previous_env: dict[str, str | None], previous_umask: int) -> None:
    for key, value in previous_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    os.umask(previous_umask)


def _close_writer_lease_after_worker(
    writer_lease: contextlib.ExitStack,
    worker: threading.Thread,
) -> None:
    """Retain writer ownership until a timed-out daemon worker really exits.

    The normal daemon process may terminate first, in which case the operating
    system releases the file lock. When ``run_server`` is embedded in a larger
    process, this reaper prevents the server thread from exposing the palace to
    another writer while the old worker is still finishing a mutation.
    """

    def _wait_and_close() -> None:
        worker.join()
        writer_lease.close()

    threading.Thread(
        target=_wait_and_close,
        name="mempalace-daemon-writer-lease-reaper",
        daemon=True,
    ).start()


def _close_or_defer_writer_lease(
    writer_lease: contextlib.ExitStack,
    runtime: "DaemonRuntime | None",
) -> None:
    worker = runtime.worker_thread if runtime is not None else None
    if worker is not None and worker.is_alive():
        _close_writer_lease_after_worker(writer_lease, worker)
    else:
        writer_lease.close()


# --- Foreground/lifecycle logging -------------------------------------------
#
# run_server (both the foreground in-process path and the detached ``serve``
# child) emitted no structured output of its own: the HTTP handler's
# ``log_message`` was a deliberate no-op, so a supervisor capturing the daemon
# via stdout/stderr (launchd StandardOutPath/StandardErrorPath) saw an empty
# file for the life of a healthy run.
#
# Stream contract for the daemon's own records:
#   INFO  -> stdout   lifecycle lines (startup/shutdown) + HTTP access lines
#   ERROR -> stderr   HTTP error lines (http.server.log_error)
# The background path is unaffected: its stdout/stderr already go to the
# per-daemon ``daemon.log`` via ``_detached_kwargs`` — this only adds the lines
# that were previously missing, not a change of destination.
_LIFECYCLE_LOGGER = logging.getLogger("mempalace.daemon")
_LIFECYCLE_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_lifecycle_logging_ready = False


class _BelowLevel(logging.Filter):
    """Reject records whose level is at or above ``max_level``.

    ``Handler.setLevel`` is a *floor*, not a range, so it cannot express
    "INFO+WARNING only" on the stdout handler: an ERROR record (levelno 40)
    would pass the INFO (20) floor and be emitted by both handlers.
    ``StreamHandler.emit`` consults ``self.filters`` after the level check,
    so a handler-level filter is the minimal way to bound the stream from
    above and keep ERROR/CRITICAL exclusively on stderr.
    """

    def __init__(self, max_level: int) -> None:
        super().__init__()
        self.max_level = max_level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.max_level


def _ensure_lifecycle_logging() -> None:
    """Attach stdout/stderr handlers so daemon lifecycle + HTTP lines are emitted.

    run_server has no logging configuration of its own, so without this the
    daemon's INFO/ERROR records would fall through to Python's default
    ``lastResort`` handler (WARNING+ to stderr only) and the INFO access and
    lifecycle lines a ``StandardOutPath`` capture needs would be dropped.

    ``propagate`` is disabled so the records are not re-emitted by an ancestor
    logger the embedding application may also configure. Idempotent and
    thread-safe enough for the single-threaded call sites (foreground
    start_daemon and the detached child), and reset-able from tests via
    clearing ``handlers`` and flipping ``_lifecycle_logging_ready``.
    """
    global _lifecycle_logging_ready
    if _lifecycle_logging_ready:
        return

    formatter = logging.Formatter(_LIFECYCLE_FORMAT)

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(logging.INFO)
    # ``StreamHandler.emit`` consults ``self.filters`` after the level check,
    # so a handler-level filter (not a logger filter) bounds the stream from
    # above: ERROR/CRITICAL pass the INFO *floor* setLevel above but are
    # rejected here — the stated contract is ERROR+ → stderr ONLY (the
    # background path merges both fds into one daemon.log, where a
    # level-floor alone would write every ERROR twice).
    stdout_handler.addFilter(_BelowLevel(logging.ERROR))
    stdout_handler.setFormatter(formatter)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.ERROR)
    stderr_handler.setFormatter(formatter)

    # Replace (rather than append) so a re-init after a test reset doesn't
    # stack duplicate handlers.
    _LIFECYCLE_LOGGER.handlers = [stdout_handler, stderr_handler]
    _LIFECYCLE_LOGGER.setLevel(logging.INFO)
    _LIFECYCLE_LOGGER.propagate = False
    _lifecycle_logging_ready = True


def run_server(palace_path: str, *, backend: str | None = None, port: int = 0) -> None:  # noqa: C901
    palace_path = canonical_palace_path(palace_path)
    previous_env = {
        "MEMPALACE_PALACE_PATH": os.environ.get("MEMPALACE_PALACE_PATH"),
        "MEMPALACE_BACKEND_EXPLICIT": os.environ.get("MEMPALACE_BACKEND_EXPLICIT"),
        "MEMPALACE_BACKEND": os.environ.get("MEMPALACE_BACKEND"),
    }
    os.environ["MEMPALACE_PALACE_PATH"] = palace_path
    if backend:
        os.environ["MEMPALACE_BACKEND_EXPLICIT"] = backend
        os.environ["MEMPALACE_BACKEND"] = backend
    # Privacy by architecture: tighten the umask to owner-only BEFORE the queue
    # DB is created. SQLite's WAL/SHM sidecars hold un-checkpointed verbatim
    # payloads and are (re)created with the process umask on every open/close
    # cycle, so the umask must already be tight when DaemonRuntime builds the
    # QueueStore (its _init_db opens the DB in WAL mode) — not only once the HTTP
    # server starts. Restored in the finally at the end of run_server.
    prev_umask = os.umask(0o077)
    runtime = None
    writer_lease = contextlib.ExitStack()
    try:
        resolved_backend = resolve_backend_name(palace_path, explicit=backend)
        if backend_requires_single_writer(resolved_backend):
            try:
                writer_lease.enter_context(mine_palace_lock(palace_path))
            except MineAlreadyRunning as exc:
                raise DaemonError(
                    "writable daemon startup refused: another writer owns "
                    f"local backend {resolved_backend!r} for {palace_path!r}; "
                    "stop the existing writable MCP/direct/daemon owner, or "
                    "route all writes through that owner"
                ) from exc

        token = ensure_token(palace_path)
        # A fresh key for this run, written beside the token in the private
        # endpoint file: clients make the listener prove it holds this key
        # before they send it the token.
        listener_key = server_registry.new_listener_key()
        # Backend resolution above is only the ownership decision. Preserve
        # the caller's explicit/implicit distinction in queued payloads:
        # DaemonRuntime historically injects a backend only when one was
        # explicitly selected.
        runtime = DaemonRuntime(palace_path, backend=backend)
    except BaseException:
        writer_lease.close()
        _restore_server_process_state(previous_env, prev_umask)
        raise

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10

        def log_message(self, fmt, *args):
            # Route access lines to the daemon's stdout handler (INFO); the
            # previous no-op made a foreground/serve daemon completely silent.
            _LIFECYCLE_LOGGER.info(fmt, *args)

        def log_error(self, fmt, *args):
            # Same routing but at ERROR level, so these are the "error lines"
            # that land in launchd's StandardErrorPath.
            _LIFECYCLE_LOGGER.error(fmt, *args)

        def _discard_body(self) -> None:
            # A reply sent before the body is read leaves it unread, and closing
            # a socket with unread data resets the connection on Windows; the
            # reset can reach the client before the reply does.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                return
            if 0 < length <= MAX_BODY_BYTES:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass

        def _authorized(self) -> bool:
            auth = self.headers.get("Authorization")
            if auth and secrets.compare_digest(auth, f"Bearer {token}"):
                return True
            if self.command == "POST":
                self._discard_body()
            _json_response(self, 401, {"error": "unauthorized"})
            return False

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            # Reject a negative Content-Length explicitly: self.rfile.read(-1)
            # would read until the client closes the connection, blocking the
            # worker and bypassing the MAX_BODY_BYTES cap (an auth-gated DoS).
            if length < 0:
                raise ValueError("invalid Content-Length")
            if length > MAX_BODY_BYTES:
                raise ValueError("request body too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8")) if raw else {}

        def _send_proof(self, query: str) -> None:
            nonce = (parse_qs(query).get("nonce") or [""])[0]
            if not server_registry.valid_listener_nonce(nonce):
                _json_response(self, 400, {"error": "invalid nonce"})
                return
            proof = server_registry.listener_proof(
                listener_key,
                nonce,
                self.connection.getsockname(),
                context=server_registry.DAEMON_PROOF_CONTEXT,
            )
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header(server_registry.LISTENER_PROOF_HEADER, proof)
            self.end_headers()
            self.wfile.write(body)
            # Kept open: the client sends its authorized request on this
            # same connection.

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/proof":
                # Credential-free: it reveals nothing but proof of the key.
                self._send_proof(parsed.query)
                return
            if not self._authorized():
                return
            try:
                self._handle_get()
            except Exception as exc:  # noqa: BLE001 - malformed query/DB error → 400
                _json_response(self, 400, {"error": str(exc)})

        def _handle_get(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                _json_response(
                    self,
                    200,
                    {
                        "ok": True,
                        "worker_alive": runtime.worker_alive(),
                        "pid": os.getpid(),
                        "palace_path": runtime.palace_path,
                        "backend": runtime.backend,
                        "active_job_id": runtime.active_job_id,
                        "counts": runtime.store.counts(),
                    },
                )
                return
            if parsed.path == "/jobs":
                qs = parse_qs(parsed.query)
                limit = int((qs.get("limit") or ["20"])[0])
                jobs = [
                    job_to_dict(job, include_payload=False) for job in runtime.store.list(limit)
                ]
                _json_response(self, 200, {"jobs": jobs})
                return
            if parsed.path.startswith("/jobs/"):
                job_id = parsed.path.rsplit("/", 1)[-1]
                try:
                    job = runtime.store.get(job_id)
                except DaemonError as exc:
                    _json_response(self, 404, {"error": str(exc)})
                    return
                # Payloads carry verbatim user content (diary text) — do not return
                # them over HTTP unless the caller explicitly opts in.
                qs = parse_qs(parsed.query)
                include_payload = qs.get("include_payload", ["false"])[0].lower() in (
                    "1",
                    "true",
                    "yes",
                    "on",
                )
                _json_response(
                    self, 200, {"job": job_to_dict(job, include_payload=include_payload)}
                )
                return
            _json_response(self, 404, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return
            parsed = urlparse(self.path)
            if parsed.path == "/jobs":
                try:
                    body = self._read_json()
                    job = runtime.store.enqueue(
                        str(body.get("kind") or ""),
                        body.get("payload") or {},
                        dedupe_key=body.get("dedupe_key"),
                        priority=int(body.get("priority") or 0),
                    )
                    runtime.worker_wake.set()
                except Exception as exc:  # noqa: BLE001 - client gets structured failure
                    _json_response(self, 400, {"error": str(exc)})
                    return
                _json_response(self, 202, {"job": job_to_dict(job)})
                return
            if parsed.path == "/shutdown":
                self._discard_body()
                _json_response(self, 200, {"ok": True})
                runtime.shutdown_event.set()
                threading.Thread(target=httpd.shutdown, daemon=True).start()
                return
            self._discard_body()
            _json_response(self, 404, {"error": "not found"})

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        # Windows SO_REUSEADDR lets a second socket bind a port that is already
        # listening, and that socket then takes connections meant for this one.
        # Windows gets SO_EXCLUSIVEADDRUSE instead (see server_bind); POSIX keeps
        # SO_REUSEADDR, which there only allows a rebind past TIME_WAIT.
        allow_reuse_address = sys.platform != "win32"
        allow_reuse_port = False

        def server_bind(self):
            if sys.platform == "win32":
                import socket

                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            # Not HTTPServer's bind: that one resolves 127.0.0.1 back to a name,
            # and on a host with slow or absent reverse DNS it blocked daemon
            # startup for ~30s, which looked exactly like the daemon never
            # coming up.
            bind_without_reverse_dns(self)

    # The owner-only umask set above (before DaemonRuntime built the queue DB)
    # covers every file this process creates — queue.sqlite3, its WAL/SHM
    # sidecars, and any future artifact — and is restored in the finally below.
    # Ensure the daemon's own lifecycle lines actually reach stdout/stderr:
    # without this a foreground or ``serve`` daemon was silent to any
    # supervisor that captures those streams.
    _ensure_lifecycle_logging()
    try:
        with _Server((HOST, port), _Handler) as httpd:
            actual_port = int(httpd.server_address[1])
            sd = state_dir(palace_path)
            sd.mkdir(parents=True, exist_ok=True)
            _chmod_dir_private(sd)
            endpoint = {
                "host": HOST,
                "port": actual_port,
                "pid": os.getpid(),
                "palace_path": palace_path,
                "started_at": _now(),
                "listener_key": listener_key,
            }
            _write_private(endpoint_path(palace_path), json.dumps(endpoint, indent=2) + "\n")
            _write_private(pid_path(palace_path), f"{os.getpid()}\n")
            _LIFECYCLE_LOGGER.info(
                "daemon listening on %s:%s (pid=%s palace=%s)",
                HOST,
                actual_port,
                os.getpid(),
                palace_path,
            )
            runtime.start_worker()
            try:
                httpd.serve_forever(poll_interval=0.5)
            finally:
                _LIFECYCLE_LOGGER.info("daemon shutting down")
                _drain_and_cleanup(runtime, palace_path, previous_env)
    finally:
        _close_or_defer_writer_lease(writer_lease, runtime)
        _restore_server_process_state(previous_env, prev_umask)


def _drain_and_cleanup(
    runtime: "DaemonRuntime", palace_path: str, previous_env: dict[str, str | None]
) -> None:
    """Drain the active job, then tear down server-side state.

    Killing a daemon thread mid-write (mid mine upsert, mid irreversible sync
    DELETE) violates incremental-only. Give the worker a bounded window to
    finish, then mark whatever is still running as cancelled so recover_running
    won't blindly re-run it on the next start (which would duplicate verbatim
    content). Finally restore the env vars run_server mutated.
    """
    runtime.shutdown_event.set()
    worker = runtime.worker_thread
    if worker is not None:
        worker.join(timeout=SHUTDOWN_DRAIN_SECONDS)
    active = runtime.active_job_id
    if active:
        runtime._safe_finish(
            active,
            state="cancelled",
            result={"success": False, "exit_code": 1},
            error={"message": "cancelled by daemon shutdown"},
        )
    for stale in (endpoint_path(palace_path), pid_path(palace_path)):
        try:
            stale.unlink()
        except OSError:
            pass
    for key, value in previous_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


class DaemonClient:
    def __init__(self, palace_path: str):
        self.palace_path = canonical_palace_path(palace_path)
        endpoint = _read_endpoint(self.palace_path)
        port = endpoint.get("port")
        if port is None:
            raise DaemonError("daemon endpoint missing port")
        # Don't read the token until we trust the endpoint points at a live
        # process we started: a stale endpoint whose pid is dead may have its
        # port reused by an unrelated process, and we must not send our bearer
        # token there.
        pid = endpoint.get("pid")
        if pid is not None and not _pid_alive(int(pid)):
            raise DaemonError("daemon endpoint pid is not alive")
        # A live pid is not enough: a reused pid is alive too, and any process
        # can take the port of a daemon that died. Every request first makes
        # the listener prove it holds this run's key (see _verified_connection).
        key = endpoint.get("listener_key")
        if not isinstance(key, str) or not key:
            raise DaemonError(
                "the daemon endpoint has no listener key (an older MemPalace "
                "started it); stop that daemon and start it again"
            )
        self.listener_key = key
        self.token = read_token(self.palace_path)
        self.host = endpoint.get("host") or HOST
        self.port = int(port)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        data = None if body is None else dumps_internal(body).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        # http.client, not urllib: no proxy discovery (on macOS urllib's runs
        # unbounded by the timeout), no redirects, and the request goes on the
        # connection whose listener just proved it is this daemon.
        transport_errors = (OSError, ValueError, http.client.HTTPException)
        try:
            conn = self._verified_connection(timeout)
        except DaemonError:
            raise
        except transport_errors as exc:
            raise DaemonNotAccepted(str(exc) or type(exc).__name__) from exc
        try:
            try:
                conn.request(method, path, body=data, headers=headers)
            except transport_errors as exc:
                # The daemon reads the whole body before it acts on it.
                raise DaemonNotAccepted(str(exc) or type(exc).__name__) from exc
            try:
                resp = conn.getresponse()
                status = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
            except transport_errors as exc:
                # The request was sent: the daemon may have acted on it.
                raise DaemonError(str(exc) or type(exc).__name__) from exc
        finally:
            conn.close()
        if not 200 <= status < 300:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = None
            error = payload.get("error") if isinstance(payload, dict) else None
            raise DaemonNotAccepted(str(error or raw or f"HTTP {status}"), status=status)
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            # A 2xx response with a non-JSON body (empty 200, truncated write,
            # proxy HTML) shouldn't surface as a bare JSONDecodeError to callers
            # that only know how to handle DaemonError.
            raise DaemonError(f"daemon returned non-JSON response: {raw[:200]!r}") from exc

    def _verified_connection(self, timeout: float) -> http.client.HTTPConnection:
        """An open connection to the daemon, after it proved it holds this run's key."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            server_registry.prove_listener(
                conn, self.listener_key, "/proof", context=server_registry.DAEMON_PROOF_CONTEXT
            )
            return conn
        except server_registry.ListenerIdentityError as exc:
            conn.close()
            raise DaemonNotAccepted(
                f"the process at {self.base_url} did not prove it is this palace's daemon "
                f"({exc}); sending it nothing"
            ) from exc
        except BaseException:
            conn.close()
            raise

    def health(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return self.request("GET", "/health", timeout=timeout)

    def submit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        dedupe_key: str | None = None,
        priority: int = 0,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/jobs",
            {"kind": kind, "payload": payload, "dedupe_key": dedupe_key, "priority": priority},
        )["job"]

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self.request("GET", f"/jobs/{job_id}")["job"]

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.request("GET", f"/jobs?limit={int(limit)}")["jobs"]

    def wait(
        self,
        job_id: str,
        *,
        timeout: float = DEFAULT_WAIT_TIMEOUT,
        stop_on_lock_deferral: bool = False,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            job = self.get_job(job_id)
            if job["state"] in TERMINAL_STATES:
                return job
            # A job parked behind the palace lock never becomes terminal on its
            # own, so an interactive caller must be able to stop here instead of
            # waiting out the holder. Background callers keep the old
            # behaviour and simply wait.
            if stop_on_lock_deferral and job_deferred_by_lock(job):
                return job
            if time.monotonic() >= deadline:
                raise DaemonWaitTimeout(job_id, job["state"])
            time.sleep(0.2)

    def shutdown(self) -> dict[str, Any]:
        return self.request("POST", "/shutdown", {})


def get_client_if_running(palace_path: str, *, health_timeout: float = 5.0) -> DaemonClient | None:
    # health_timeout bounds the liveness probe. Hook callers (subject to the
    # ~500ms hook budget) pass a short value via HOOK_PROBE_TIMEOUT so a wedged
    # daemon — endpoint present, HTTP server not answering — can't stall the
    # hook for the default 5s before it falls back to the direct path.
    try:
        client = DaemonClient(palace_path)
        client.health(timeout=health_timeout)
        return client
    except DaemonError:
        return None


def _detached_kwargs(log_path: Path) -> dict[str, Any]:
    """Kwargs that spawn the daemon with a hidden console, detached from the CLI.

    Shares the Windows flag logic with ``hooks_cli._detached_popen_kwargs``
    (which takes no args and opens no log file). On Windows we use
    ``CREATE_NO_WINDOW`` rather than ``DETACHED_PROCESS``: the latter gives the
    child no console, so a console-subsystem grandchild later allocates a fresh
    *visible* window; ``CREATE_NO_WINDOW`` gives a hidden console that
    descendants inherit instead. Surviving the launching terminal is carried by
    ``CREATE_BREAKAWAY_FROM_JOB`` (escapes the parent Job Object's kill-on-close)
    plus the daemon never being attached to that console -- not by the console
    flag -- while ``CREATE_NEW_PROCESS_GROUP`` isolates Ctrl-C/Ctrl-Break routing.
    ``CREATE_NO_WINDOW`` is ignored when OR'd with ``DETACHED_PROCESS``, so this
    replaces that flag rather than adding it. ``stdin=DEVNULL`` and stdout/stderr
    redirected to the log keep the parent from hanging on inherited pipes.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "a", encoding="utf-8")
    # The daemon log may capture verbatim content in tracebacks — owner-only.
    _chmod_private(log_path)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": log_fh,
        "stderr": log_fh,
        "close_fds": True,
    }
    if os.name == "nt":
        flags = 0
        for name in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP", "CREATE_BREAKAWAY_FROM_JOB"):
            flags |= getattr(subprocess, name, 0)
        if flags:
            kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _process_start_time_windows(pid: int) -> float | None:
    """Creation time of ``pid`` as a Unix timestamp via ``GetProcessTimes``."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = _kernel32()
    filetime_p = ctypes.POINTER(wintypes.FILETIME)
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE,
        filetime_p,
        filetime_p,
        filetime_p,
        filetime_p,
    )

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        # FILETIME counts 100 ns intervals since 1601-01-01.
        return ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


def _process_start_time_linux(pid: int) -> float | None:
    """Start time of ``pid`` from ``/proc`` (boot time plus clock ticks)."""
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        # The command name can contain spaces and parentheses; fields resume
        # after the last ")". starttime is field 22, index 19 from "state".
        fields = stat[stat.rindex(")") + 2 :].split()
        start_ticks = int(fields[19])
        boot = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines()
            if line.startswith("btime ")
        )
        return boot + start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _process_start_time_ps(pid: int) -> float | None:
    """Start time of ``pid`` from ``ps -o lstart=`` (macOS and other POSIX)."""
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=2,
            env={**os.environ, "LC_ALL": "C"},
            check=False,
        ).stdout.strip()
        if not out:
            return None
        return time.mktime(time.strptime(out, "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _process_start_time(pid: int) -> float | None:
    """When ``pid`` started, as a Unix timestamp, or None when it cannot be read.

    Used to tell a live registered daemon from an unrelated process that has
    since been given the same pid. ``psutil`` is only a development
    dependency, so it is used when present and the platform source otherwise.
    """
    if pid <= 0:
        return None
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            return float(psutil.Process(int(pid)).create_time())
        except Exception:
            return None
    if os.name == "nt":
        try:
            return _process_start_time_windows(pid)
        except OSError:
            return None
    if Path("/proc/self/stat").exists():
        return _process_start_time_linux(pid)
    return _process_start_time_ps(pid)


# A process that started after the registration was written cannot be the
# daemon that wrote it. The slack absorbs timestamp granularity between the
# process start clock and file modification times.
_REGISTRATION_START_SLACK_SECONDS = 2.0


def _registration_state(palace_path: str) -> tuple[str, int | None]:
    """Classify the daemon registration for ``palace_path``.

    Returns ``("none", None)`` when nothing is registered, ``("stale", pid)``
    when the registered pid is dead or now belongs to a process that started
    after the registration was written (pid reuse after a crash), and
    ``("live", pid)`` when the pid is alive and is, or may be, the daemon that
    registered. An unreadable start time counts as live: refusing is
    recoverable, discarding a live owner's registration is not.
    """
    pid = _registered_pid(palace_path)
    if pid is None:
        return "none", None
    if not _pid_alive(pid):
        return "stale", pid
    started = _process_start_time(pid)
    if started is None:
        return "live", pid
    written = []
    for path in (endpoint_path(palace_path), pid_path(palace_path)):
        try:
            written.append(path.stat().st_mtime)
        except OSError:
            pass
    if written and started > max(written) + _REGISTRATION_START_SLACK_SECONDS:
        return "stale", pid
    return "live", pid


def _registered_by_older_version(palace_path: str) -> bool:
    """Whether the registration predates listener keys, so no client can verify it."""
    try:
        endpoint = _read_endpoint(palace_path)
    except (DaemonError, ValueError):
        return False
    return isinstance(endpoint, dict) and not endpoint.get("listener_key")


def _live_but_unreachable(palace_path: str, pid: int, what: str) -> str:
    if _registered_by_older_version(palace_path):
        return (
            f"daemon pid {pid} was started by an older MemPalace, which clients can no "
            "longer verify, so it is sent nothing. Stop that process "
            f"({_stop_hint(pid)}) and start the daemon again."
        )
    return what


def unreachable_daemon_message(palace_path: str) -> str | None:
    """Why a registered daemon that is still running cannot be used, or None.

    For callers whose probe failed: None when no live daemon is registered.
    """
    state, pid = _registration_state(canonical_palace_path(palace_path))
    if state != "live" or pid is None:
        return None
    return _live_but_unreachable(
        palace_path,
        pid,
        f"daemon pid {pid} is running but did not answer the health probe (busy or wedged)",
    )


def _refuse_live_registration(palace_path: str) -> None:
    """Raise when a registered daemon is alive but did not answer the probe.

    Its process may still own the palace (the lock, or for backends without a
    single-writer lease, the endpoint), so a second server must not start and
    the registration must stay for when it answers again.
    """
    state, registered_pid = _registration_state(palace_path)
    if state == "live":
        raise DaemonError(
            _live_but_unreachable(
                palace_path,
                registered_pid,
                f"daemon pid {registered_pid} is running but did not answer the "
                "health probe (busy or wedged); not starting a second one. "
                f"Retry later, or stop that process ({_stop_hint(registered_pid)}) "
                "and start again.",
            )
        )


@contextlib.contextmanager
def _no_start_in_flight(palace_path: str):
    """Yield True unless a ``daemon start`` holds the spawn lock right now.

    ``start_daemon`` holds ``start.lock`` from its check until the new daemon
    answers, and the new daemon writes its registration inside that window.
    Taking the lock without waiting keeps ``stop_daemon`` from removing a
    registration a concurrent start has just published. Windows has no spawn
    lock; there ``_remove_registration(expected_pid=...)`` narrows the race.
    """
    if _fcntl is None:
        yield True
        return
    try:
        lock_fh = open(state_dir(palace_path) / "start.lock", "a")
    except OSError:
        # No state directory: nothing can be registered or starting.
        yield True
        return
    with lock_fh:
        try:
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)


def _remove_registration(palace_path: str, *, expected_pid: int | None = None) -> None:
    """Remove the endpoint and pid files.

    With ``expected_pid``, only when they still name that pid, so a
    registration published after the caller classified the old one survives.
    """
    if expected_pid is not None and _registered_pid(palace_path) != expected_pid:
        return
    for stale in (endpoint_path(palace_path), pid_path(palace_path)):
        try:
            stale.unlink()
        except OSError:
            pass


def _stop_hint(pid: int) -> str:
    return f"taskkill /PID {pid} /F" if os.name == "nt" else f"kill {pid}"


def _registered_pid(palace_path: str) -> int | None:
    """Pid recorded by the last daemon that registered for ``palace_path``.

    Reads ``endpoint.json`` first (written together with the pid file by
    ``run_server``), then the bare pid file, so a partially written
    registration still yields the pid. Returns None when nothing is registered
    or the value is not an int.
    """
    try:
        pid = _read_endpoint(palace_path).get("pid")
    except DaemonError:
        pid = None
    if pid is None:
        try:
            pid = pid_path(palace_path).read_text(encoding="utf-8").strip()
        except OSError:
            return None
    try:
        return int(pid)
    except (TypeError, ValueError):
        return None


def start_daemon(
    palace_path: str,
    *,
    backend: str | None = None,
    foreground: bool = False,
    timeout: float = 15.0,
) -> DaemonClient:
    palace_path = canonical_palace_path(palace_path)
    ensure_token(palace_path)
    existing = get_client_if_running(palace_path)
    if existing is not None:
        return existing
    if foreground:
        # The same guard as the spawn path below: a foreground server must not
        # start beside a registered daemon that is alive but not answering.
        _refuse_live_registration(palace_path)
        # Blocks until the daemon stops. A clean stop is a normal exit, not an
        # error — return None so the caller (cmd_daemon) exits 0.
        run_server(palace_path, backend=backend, port=0)
        return None  # type: ignore[return-value]

    sd = state_dir(palace_path)
    sd.mkdir(parents=True, exist_ok=True)
    _chmod_dir_private(sd)

    # Spawn mutual exclusion: two concurrent `daemon start` callers would both
    # observe no running daemon and both spawn a child, double-claiming jobs.
    # A non-blocking flock serializes the check-then-spawn; the loser waits for
    # the winner to finish coming up, then re-checks and reuses that daemon.
    lock_fh = open(sd / "start.lock", "w") if _fcntl is not None else None
    if _fcntl is not None and lock_fh is not None:
        _chmod_private(sd / "start.lock")
        try:
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError:
            # Another start is in flight — wait for it, then reuse its daemon.
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX)
            existing = get_client_if_running(palace_path)
            if existing is not None:
                return existing
            # The other starter failed without bringing the daemon up; fall
            # through and spawn ourselves (we now hold the lock).

    # The health probe above can fail while the registered daemon is alive but
    # busy (a long mine) or wedged. Its process still owns the palace lock, so
    # a replacement would die at startup -- and unlinking the registration
    # first would leave the live owner unreachable. Refuse instead of
    # spawning; ``daemon stop`` is the explicit way to replace it.
    # A pid that is dead, or that now belongs to a process started after the
    # registration was written (pid reuse after a crash), is stale and is
    # replaced below.
    _refuse_live_registration(palace_path)

    _remove_registration(palace_path)
    # Started from the caller's cwd, which may be an untrusted checkout: run
    # the installed module, never one planted in the working directory.
    cmd = _safe_module_argv("mempalace.daemon", "serve", "--palace", palace_path)
    if backend:
        cmd.extend(["--backend", backend])
    env = _safe_child_env()
    if STATE_ROOT_ENV in os.environ:
        env[STATE_ROOT_ENV] = os.environ[STATE_ROOT_ENV]
    kwargs = _detached_kwargs(sd / "daemon.log")
    proc = None
    try:
        proc = subprocess.Popen(cmd, env=env, **kwargs)
    finally:
        log_fh = kwargs.get("stdout")
        if hasattr(log_fh, "close"):
            log_fh.close()
    try:
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise DaemonError(f"daemon exited during startup with code {proc.returncode}")
            try:
                client = DaemonClient(palace_path)
                client.health()
                return client
            except DaemonError as exc:
                last_error = exc
                time.sleep(0.1)
        raise DaemonError(f"daemon did not become ready: {last_error}")
    except BaseException:
        # Readiness failed — don't leak an orphaned detached child holding the
        # port, token, queue, and log handle. Kill and reap it before raising.
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait()
            except Exception:  # noqa: BLE001 - cleanup best-effort
                pass
        raise
    finally:
        if lock_fh is not None:
            try:
                lock_fh.close()
            except Exception:  # noqa: BLE001 - cleanup best-effort
                pass


def ensure_client(
    palace_path: str, *, backend: str | None = None, auto_start: bool = True
) -> DaemonClient:
    palace_path = canonical_palace_path(palace_path)
    client = get_client_if_running(palace_path)
    if client is not None:
        return client
    if not auto_start:
        raise DaemonError("daemon is not running")
    return start_daemon(palace_path, backend=backend)


def submit_job(
    kind: str,
    payload: dict[str, Any],
    *,
    palace_path: str | None = None,
    backend: str | None = None,
    dedupe_key: str | None = None,
    priority: int = 0,
    wait: bool = True,
    auto_start: bool = False,
    timeout: float = DEFAULT_WAIT_TIMEOUT,
    stop_on_lock_deferral: bool = False,
) -> dict[str, Any]:
    # Strictly opt-in: callers that want the daemon auto-started must say so
    # explicitly (the CLI --daemon path passes auto_start=True). The default
    # refuses to spawn a long-lived process on a background code path.
    resolved_palace = canonical_palace_path(palace_path or payload.get("palace_path"))
    payload = dict(payload)
    payload["palace_path"] = resolved_palace  # override, never trust client input
    if backend:
        payload["backend"] = backend
    client = ensure_client(resolved_palace, backend=backend, auto_start=auto_start)
    job = client.submit(kind, payload, dedupe_key=dedupe_key, priority=priority)
    if not wait:
        return job
    return client.wait(job["id"], timeout=timeout, stop_on_lock_deferral=stop_on_lock_deferral)


def stop_daemon(palace_path: str) -> bool:
    """Ask the registered daemon to stop. True when a running daemon was asked.

    When the health probe fails, the registration decides what happens: a dead
    pid, or a pid reused by an unrelated process, is a stale registration and
    is removed so the next ``daemon start`` works. A live daemon that does not
    answer cannot be asked to stop over HTTP, so its registration is left in
    place and the error names the process to stop instead.
    """
    client = get_client_if_running(palace_path)
    if client is not None:
        client.shutdown()
        return True
    state, pid = _registration_state(palace_path)
    if state == "live":
        raise DaemonError(
            _live_but_unreachable(
                palace_path,
                pid,
                f"daemon pid {pid} is registered and running but did not answer the "
                "health probe (busy or wedged), so it cannot be asked to stop. Wait "
                f"for it, or stop that process ({_stop_hint(pid)}); its registration "
                "is kept until it exits.",
            )
        )
    if state == "stale":
        # A start in flight replaces the stale files itself; removing them now
        # could delete the registration it is about to publish.
        with _no_start_in_flight(palace_path) as free:
            if free:
                _remove_registration(palace_path, expected_pid=pid)
    return False


def _cmd_serve(args) -> None:
    run_server(args.palace, backend=args.backend, port=args.port)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="MemPalace daemon internals")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--palace", required=True)
    serve.add_argument("--backend", default=None)
    serve.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    if args.command == "serve":
        _cmd_serve(args)


if __name__ == "__main__":
    main()
