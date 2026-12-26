"""
Hook logic for MemPalace — Python implementation of session-start, stop, session-end, and precompact hooks.

Reads JSON from stdin, outputs JSON to stdout.
Supported hooks: session-start, stop, session-end, precompact
Supported harnesses: claude-code, codex, dsh (extensible to cursor, gemini, etc.)

``dsh`` (the DeepSeek Harness) cannot hand a hook its own transcript: DSH stores
sessions zstd-compressed, and its hook bridge passes an empty
``transcript_path``. The MemPalace DSH plugin (``.dsh-plugin/``) therefore keeps
an append-only JSONL transcript per session, in the Claude Code record shape
with ``cwd`` on every record, and passes that file's path here.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from mempalace import paths, transcript_cursor
from mempalace._env import env_float, env_str, parse_bool
from mempalace._proc import pid_alive as _pid_alive
from mempalace.config import MempalaceConfig, normalize_wing_name
from mempalace.fsio import decode_source
from mempalace.normalize import codex_response_message
from mempalace.timeutil import utc_now_iso
from mempalace.write_routing import (
    ResolvedWriteRoutingPolicy,
    WriteRoutingDecision,
    WriteRoutingError,
    WriteRoutingPolicy,
    choose_write_route,
)

SAVE_INTERVAL = 15
# Stop used to block on diary_write for the full daemon wait (30s). A queued
# palace write made that the Stop latency (P95 about 31s). Stop now waits a
# short budget and, if the daemon does not confirm, fsyncs the whole entry to
# pending_diary.jsonl before returning. SessionEnd and PreCompact keep 30s.
_DIARY_WAIT_SECS = 30
_STOP_DIARY_WAIT_DEFAULT_SECS = 2.0
_STOP_DIARY_WAIT_ENV = "MEMPALACE_HOOK_DIARY_WAIT_SECS"
_PENDING_DIARY_NAME = "pending_diary.jsonl"
_PENDING_DIARY_GUARD = threading.Lock()
STATE_DIR = paths.state_path("hook_state")
PALACE_ROOT = paths.state_home()


def _detached_popen_kwargs() -> dict:
    """Kwargs that give a Popen child a hidden console so the hook can exit.

    Without these, Windows holds the parent open until the child closes the
    inherited stdout/stderr handles — manifesting as "Stop hook hangs" at
    session end. On POSIX the parent can already exit (orphan
    reparents to init), but ``start_new_session`` makes the boundary
    explicit so signals to the hook don't propagate to the background mine.
    """
    kwargs: dict = {"stdin": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        flags = 0
        for name in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP", "CREATE_BREAKAWAY_FROM_JOB"):
            flags |= getattr(subprocess, name, 0)
        if flags:
            kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _config_root() -> Path:
    """The directory this install keeps its config in (XDG-aware)."""
    return paths.config_dir()


def _palace_root_exists() -> bool:
    """User-removable kill-switch.

    If neither ~/.mempalace/ nor the install's config directory exists, the
    user has explicitly cleared it. All hook side effects (logging, state dir
    creation, mining, ingestion) must respect this and short-circuit BEFORE
    touching disk — including before logging the short-circuit itself.

    A fresh install keeps its config and palace in the XDG config
    directory (``~/.config/mempalace`` by default) and never creates
    ``~/.mempalace``, so checking only the legacy path silently disabled every
    hook on new installs. The legacy directory still passes on its own, which
    leaves every existing install exactly as it was. On an XDG install
    ``~/.mempalace`` can appear later (hook state, mine locks), so removing
    only the config directory is not enough to disable hooks there.

    Uses ``is_dir()`` rather than ``exists()`` so a stray regular file at
    either path (or a broken symlink) is treated as absent — otherwise the
    kill-switch would be bypassed and ``STATE_DIR.mkdir()`` would later crash
    on ``NotADirectoryError``.
    """
    if PALACE_ROOT.is_dir():
        return True
    try:
        return _config_root().is_dir()
    except (OSError, ValueError):
        return False


def _mempalace_python() -> str:
    """Return the python interpreter that has mempalace installed.

    When hooks are invoked by Claude Code, sys.executable may be the system
    python which lacks chromadb and other deps.  Resolution order:
    1. MEMPALACE_PYTHON env var (explicit override)
    2. Venv python from package install path
    3. Editable install: venv/ sibling to mempalace/
    4. sys.executable fallback
    """
    # Honor explicit override (used by shell hook wrappers)
    env_python = os.environ.get("MEMPALACE_PYTHON", "")
    if env_python and os.path.isfile(env_python) and os.access(env_python, os.X_OK):
        return env_python
    # This file lives at <venv>/lib/pythonX.Y/site-packages/mempalace/hooks_cli.py
    # or <project>/mempalace/hooks_cli.py (editable install).
    #
    # ``parents[3]`` / ``parents[1]`` would raise IndexError when the package
    # lives at a shallow filesystem path — Docker containers mounting at
    # ``/work``, ``/opt/app``, or other minimal-prefix installs don't have 4
    # (or sometimes even 2) parent directories. Use ``len(parents)`` to
    # check the depth before indexing; LBYL is the standard Python idiom
    # for bounded-integer lookups.
    parents = Path(__file__).resolve().parents
    if len(parents) > 3:
        venv_bin = parents[3] / "bin" / "python"
        if venv_bin.is_file():
            return str(venv_bin)
    # Editable install: assumes project root has a venv/ sibling to mempalace/
    if len(parents) > 1:
        project_venv = parents[1] / "venv" / "bin" / "python"
        if project_venv.is_file():
            return str(project_venv)
    return sys.executable


# The children start in the user's project directory, which may be untrusted.
# ``python -m`` would put that directory first on sys.path, so a project holding
# mempalace/ or mempalace.py would run instead of the installed package. This
# launcher drops the empty sys.path entry ``-c`` adds, leaving the working
# directory itself (and every relative path) unchanged. Python 3.11+ honours
# PYTHONSAFEPATH, which the hook wrappers export, and adds no entry at all.
_SAFE_MAIN = (
    "import sys\n"
    "if sys.path and sys.path[0] == '': del sys.path[0]\n"
    "import runpy\n"
    "runpy.run_module('mempalace', run_name='__main__', alter_sys=True)\n"
)


def _mempalace_command(*args: str) -> list:
    """Command line that runs ``mempalace <args>`` without importing from the cwd."""
    return [_mempalace_python(), "-c", _SAFE_MAIN, *args]


_RECENT_MSG_COUNT = 30  # how many recent user messages to summarize

STOP_BLOCK_REASON = (
    "MemPalace auto-save checkpoint. "
    "Use mempalace_diary_write (session summary) and mempalace_add_drawer "
    "(quotes, decisions, code) to save session content. "
    "Do NOT use native auto-memory files."
)


def _sanitize_session_id(session_id: str) -> str:
    """Only allow alnum, dash, underscore to prevent path traversal."""
    sanitized = re.sub(r"[^a-zA-Z0-9_-]", "", session_id)
    return sanitized or "unknown"


def _validate_transcript_path(transcript_path: str) -> Path:
    """Validate and resolve a transcript path, rejecting paths outside expected roots.

    Returns a resolved Path if valid, or None if the path should be rejected.
    Accepted paths must:
    - Have a .jsonl or .json extension
    - Not contain '..' after resolution (path traversal prevention)
    """
    if not transcript_path:
        return None
    path = Path(transcript_path).expanduser().resolve()
    if path.suffix not in (".jsonl", ".json"):
        return None
    # Reject if the original input contained '..' traversal components
    if ".." in Path(transcript_path).parts:
        return None
    return path


# Bump when the counting rules below change, so stored cursors are recounted.
_COUNT_RECIPE = "human-messages/1"
_CURSOR_SUBDIR = "transcript_cursors"

# A counted line always holds the exact string "user" (a role) or
# "user_message" (a Codex event type). JSON can spell those only literally or
# with \u005f / \u006X / \u007X escapes, so a line with none of the three is
# provably not counted and is never parsed.
_USER_ESCAPE = re.compile(rb"\\u00[5-7]")


def _may_count(line: bytes) -> bool:
    return b'"user"' in line or b'"user_message"' in line or _USER_ESCAPE.search(line) is not None


def _new_count_state() -> dict:
    return {"count": 0, "codex_events": 0, "codex_items": 0}


def _count_entry(state: dict, entry) -> None:
    """Fold one parsed transcript record into the human-message counters."""
    try:
        msg = entry.get("message", {})
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, str):
                if "<command-message>" in content:
                    return
            elif isinstance(content, list):
                text = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
                if "<command-message>" in text:
                    return
            state["count"] += 1
        # Codex CLI transcripts nest a user turn as an event_msg
        # whose payload has type user_message and a message field.
        elif entry.get("type") == "event_msg":
            payload = entry.get("payload", {})
            if isinstance(payload, dict) and payload.get("type") == "user_message":
                msg_text = payload.get("message", "")
                if isinstance(msg_text, str) and "<command-message>" not in msg_text:
                    state["codex_events"] += 1
        # Newer Codex rollouts may only record the turn as a
        # response_item message.
        elif entry.get("type") == "response_item":
            payload = entry.get("payload", {})
            if isinstance(payload, dict):
                turn = codex_response_message(payload)
                if turn and turn[0] == "user":
                    state["codex_items"] += 1
    except (AttributeError, TypeError):
        # Non-dict records, or a list block whose "text" is not a string.
        pass


def _feed_count(state: dict, chunk: bytes) -> None:
    for entry in transcript_cursor.iter_records(chunk, keep=_may_count):
        _count_entry(state, entry)


def _count_total(state: dict) -> int:
    return state["count"] + (state["codex_events"] or state["codex_items"])


def _cursor_sidecar(path: Path) -> Path:
    return STATE_DIR / _CURSOR_SUBDIR / transcript_cursor.sidecar_name(path)


def _valid_count_state(state: dict) -> bool:
    keys = _new_count_state().keys()
    return state.keys() == keys and all(type(state[k]) is int and state[k] >= 0 for k in keys)


def _ensure_cursor_dir() -> None:
    for d in (STATE_DIR, STATE_DIR / _CURSOR_SUBDIR):
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o700)
        except (OSError, NotImplementedError):
            pass


def _count_with_cursor(path: Path) -> int:
    """Count via the stored cursor, parsing only what was appended since."""
    sidecar = _cursor_sidecar(path)
    previous = transcript_cursor.load_cursor(sidecar)
    if previous is not None and not _valid_count_state(previous.state):
        previous = None
    scan = transcript_cursor.advance(
        path,
        previous,
        recipe=_COUNT_RECIPE,
        initial_state=_new_count_state,
        feed=_feed_count,
    )
    if scan is None:
        return 0
    if previous is not None and not scan.resumed:
        _log(f"transcript cursor {scan.reason}; recounted {path.name}")
    if scan.cursor != previous and _palace_root_exists():
        try:
            _ensure_cursor_dir()
            transcript_cursor.save_cursor(sidecar, scan.cursor)
        except OSError as exc:
            _log(f"WARNING: could not save transcript cursor: {exc}")
    state = dict(scan.cursor.state)
    if scan.tail:
        # An unterminated last line still counts, but is not committed: the
        # writer may be mid-line.
        _feed_count(state, scan.tail)
    return _count_total(state)


def _count_human_messages(transcript_path: str) -> int:
    """Count human messages in a JSONL transcript, skipping command-messages.

    Keeps a verified append cursor per transcript under ``hook_state/`` so a
    Stop only parses the lines appended since the previous one.
    """
    path = _validate_transcript_path(transcript_path)
    if path is None:
        if transcript_path:
            _log(f"WARNING: transcript_path rejected by validator: {transcript_path!r}")
        return 0
    if not path.is_file():
        return 0
    try:
        return _count_with_cursor(path)
    except OSError:
        return 0
    except Exception as exc:  # never let cursor bookkeeping break the hook
        _log(f"WARNING: transcript cursor failed ({exc!r}); counting without it")
        try:
            _cursor_sidecar(path).unlink()
        except OSError:
            pass
    try:
        scan = transcript_cursor.advance(
            path, None, recipe=_COUNT_RECIPE, initial_state=_new_count_state, feed=_feed_count
        )
    except Exception as exc:
        _log(f"WARNING: could not count transcript messages ({exc!r})")
        return 0
    if scan is None:
        return 0
    state = dict(scan.cursor.state)
    _feed_count(state, scan.tail)
    return _count_total(state)


def _clear_transcript_cursor(transcript_path: str) -> None:
    """Drop the stored count cursor for a transcript whose session ended."""
    try:
        path = _validate_transcript_path(transcript_path) if transcript_path else None
        if path is not None:
            _cursor_sidecar(path).unlink()
    except Exception:  # best-effort cleanup inside a finally; never raise
        pass


_state_dir_initialized = False


def _log(message: str):
    """Append to hook state log file."""
    if not _palace_root_exists():
        return  # User removed the palace; do not recreate by logging
    global _state_dir_initialized
    try:
        if not _state_dir_initialized:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            try:
                STATE_DIR.chmod(0o700)
            except (OSError, NotImplementedError):
                pass
            _state_dir_initialized = True
        log_path = STATE_DIR / "hook.log"
        is_new = not log_path.exists()
        timestamp = datetime.now().strftime("%H:%M:%S")
        with open(log_path, "a") as f:
            f.write(f"[{timestamp}] {message}\n")
        if is_new:
            try:
                log_path.chmod(0o600)
            except (OSError, NotImplementedError):
                pass
    except OSError:
        pass


def _output(data: dict):
    """Print JSON to stdout without importing modules that may redirect streams.

    If mempalace.mcp_server is already loaded, reuse its saved real stdout fd.
    Otherwise, write directly to fd 1 so hook responses still go to stdout even
    if sys.stdout has been redirected elsewhere.
    """
    payload = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    real_stdout_fd: int | None = None
    mcp_mod = sys.modules.get("mempalace.mcp_server") or sys.modules.get(
        f"{__package__}.mcp_server" if __package__ else "mcp_server"
    )
    if mcp_mod is not None:
        real_stdout_fd = getattr(mcp_mod, "_REAL_STDOUT_FD", None)

    fd = real_stdout_fd if real_stdout_fd is not None else 1
    offset = 0
    try:
        while offset < len(payload):
            try:
                offset += os.write(fd, payload[offset:])
            except InterruptedError:
                continue
        return
    except OSError:
        pass

    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def _get_mine_targets() -> list[tuple[str, str]]:
    """Return the list of ``(dir, mode)`` targets for auto-ingest.

    MEMPAL_DIR (when set and resolvable) contributes a ``"projects"``
    target. Transcript ingestion is handled separately by
    ``_ingest_transcript`` — emitting it here too would double-mine the
    same JSONL into a different wing on every hook fire.

    An empty list means no MEMPAL_DIR ingest should run.
    """
    targets: list[tuple[str, str]] = []
    mempal_dir = os.environ.get("MEMPAL_DIR", "")
    if mempal_dir:
        resolved = Path(mempal_dir).expanduser().resolve()
        if resolved.is_dir():
            targets.append((str(resolved), "projects"))
    return targets


# Per-target PID guard.
#
# Hook fires ingest mines in the background. If a previous fire's child is
# still running for the *same* target (same source dir, mode, wing), the new
# fire should skip rather than pile up — multiple concurrent mines against the
# same source corrupt the HNSW index and exhaust disk via duplicate upserts.
# But mines targeting *different* sources / modes must remain
# independent so the user can have e.g. project-mining and transcript-ingest
# running in parallel.
#
# The single ``mine.pid`` global file used previously failed both ways: the
# guard was rebuilt every spawn (so two near-simultaneous fires both passed
# the check before either wrote), and the file was unconditionally overwritten
# (so the second spawn lost the first PID, orphaning it). The replacement is
# a directory of per-target slots, claimed via ``O_CREAT | O_EXCL`` so the
# claim is atomic and per-target.
_MINE_PID_DIR = STATE_DIR / "mine_pids"

# The per-process PID file path is communicated to the mine subprocess via
# this env var so the child's cleanup hook (in miner.py) can remove its
# own slot on exit without scanning the whole directory.
_MINE_PID_FILE_ENV = "MEMPALACE_MINE_PID_FILE"

# Maximum wall-clock hours a mine subprocess is allowed to run before its
# PID slot is treated as stale (even if the process is still alive).  A
# wedged mine — e.g. one that is blocking indefinitely on ChromaDB
# cold-init under concurrent Windows load — would otherwise hold
# its slot forever.  Set MEMPALACE_MINE_TIMEOUT_HOURS=0 to disable the
# timeout (slots are reclaimed only when the PID is dead).
_MINE_TIMEOUT_HOURS_ENV = "MEMPALACE_MINE_TIMEOUT_HOURS"
_MINE_TIMEOUT_HOURS_DEFAULT = 2.0


def _mine_slot_timeout_secs() -> float:
    """Return the configured mine-slot timeout in seconds.

    Reads ``MEMPALACE_MINE_TIMEOUT_HOURS`` from the environment (float).
    Returns 0 if the env var is set to 0 or is not parseable.
    """
    if env_str(_MINE_TIMEOUT_HOURS_ENV) is None:
        return _MINE_TIMEOUT_HOURS_DEFAULT * 3600
    return max(0.0, env_float(_MINE_TIMEOUT_HOURS_ENV, 0.0)) * 3600


def _pid_file_for_cmd(cmd: list[str]) -> Path:
    """Return the per-target PID file path for a mine subcommand.

    The key is derived from the mine arguments (everything after ``mine``)
    so different (dir, mode, wing) combinations get independent slots.
    Two fires with the same arguments collapse to the same slot — which is
    exactly the dedup we want.
    """
    try:
        idx = cmd.index("mine")
        key = " ".join(cmd[idx:])
    except ValueError:
        key = " ".join(cmd)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return _MINE_PID_DIR / f"mine_{digest}.pid"


def _mine_already_running(cmd: list[str]) -> bool:
    """Return True if a previous mine for ``cmd``'s target is still alive.

    The PID file format is ``{pid} {unix_timestamp}`` (the timestamp detects
    wedged subprocesses).  Old-format files (bare ``{pid}``)
    use the PID file's mtime as the approximate start time so a still-running
    pre-upgrade mine is not immediately misclassified as stale.

    A process is considered stale (and this function returns False) when:
    - the PID is dead, OR
    - the configured mine timeout is > 0 AND the process has been running
      longer than the timeout.
    """
    pid_file = _pid_file_for_cmd(cmd)
    try:
        recorded = pid_file.read_text().strip()
    except OSError:
        return False
    if not recorded:
        return False
    parts = recorded.split(None, 1)
    if not parts[0].isdigit():
        return False
    pid = int(parts[0])
    if not _pid_alive(pid):
        return False
    timeout_secs = _mine_slot_timeout_secs()
    if timeout_secs > 0:
        if len(parts) > 1 and parts[1]:
            try:
                start_ts = float(parts[1])
            except ValueError:
                return False
        else:
            try:
                start_ts = pid_file.stat().st_mtime
            except OSError:
                return True
        if time.time() - start_ts > timeout_secs:
            return False
    return True


def _create_mine_slot_with_placeholder(pid_file: Path) -> Path:
    """Atomically create a mine PID slot and write this hook PID into it.

    The slot body is ``{pid} {unix_timestamp}`` so that stale-by-age
    detection in ``_mine_already_running`` can determine how long the
    recorded process has been running.
    """
    fd = os.open(str(pid_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(f"{os.getpid()} {int(time.time())}")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            pid_file.unlink()
        except OSError:
            pass
        raise
    return pid_file


def _claim_mine_slot(cmd: list[str]) -> Optional[Path]:
    """Atomically reserve the per-target PID slot for ``cmd``.

    Returns the slot path on success, or ``None`` if the target is
    already being mined by a live process. The reservation is done via
    ``O_CREAT | O_EXCL`` so two simultaneous hook fires can never both
    pass the check; one wins, the other returns None.

    A stale slot (file exists but the recorded PID is dead) is reclaimed
    transparently — orphan miners that crashed without cleanup do not
    block future hook fires forever.
    """
    pid_file = _pid_file_for_cmd(cmd)
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _create_mine_slot_with_placeholder(pid_file)
    except FileExistsError:
        pass

    # Slot exists. If the holder is alive, defer.
    if _mine_already_running(cmd):
        return None

    # Stale entry; reclaim. The unlink+create is racy against another hook
    # firing right now, but the second create's O_EXCL will fail and that
    # caller will see the live PID via the next round.
    try:
        pid_file.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return None

    try:
        return _create_mine_slot_with_placeholder(pid_file)
    except FileExistsError:
        return None


def _spawn_mine(cmd: list) -> bool:
    """Spawn a mine subprocess if no live mine is already targeting it.

    Returns whether a process was started.

    The PID slot is claimed atomically *before* the spawn, so two near-
    simultaneous hook fires can't both proceed — the second sees the
    claimed slot and silently skips. The spawned process inherits a
    ``MEMPALACE_MINE_PID_FILE`` env var so its cleanup hook can remove
    the slot on exit without scanning the directory.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / "hook.log"
    pid_file = _claim_mine_slot(cmd)
    if pid_file is None:
        _log(f"Skipping mine: target already running ({' '.join(cmd[-3:])})")
        return False
    child_env = os.environ.copy()
    child_env[_MINE_PID_FILE_ENV] = str(pid_file)
    with open(log_path, "a") as log_f:
        popen_kwargs = _detached_popen_kwargs()
        try:
            try:
                proc = subprocess.Popen(
                    cmd, stdout=log_f, stderr=log_f, env=child_env, **popen_kwargs
                )
            except OSError as exc:
                # A hook child can run inside a Windows job object that does
                # not allow breakaway; CreateProcess then fails with
                # WinError 5. Retry once without CREATE_BREAKAWAY_FROM_JOB.
                breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
                flags = popen_kwargs.get("creationflags", 0)
                if not (breakaway and flags & breakaway):
                    raise
                _log(f"Detached spawn refused ({exc}); retrying without CREATE_BREAKAWAY_FROM_JOB")
                popen_kwargs["creationflags"] = flags & ~breakaway
                proc = subprocess.Popen(
                    cmd, stdout=log_f, stderr=log_f, env=child_env, **popen_kwargs
                )
        except OSError:
            # Spawn failed; release the slot we just claimed so the next
            # hook fire can try again rather than skipping forever.
            try:
                pid_file.unlink()
            except OSError:
                pass
            raise
    try:
        pid_file.write_text(f"{proc.pid} {int(time.time())}")
    except OSError:
        pass
    return True


# How long a hook-spawned mine waits for a palace lock another writer holds
# before it gives up. The wait happens only in the detached child, never in
# the hook process. ``MEMPALACE_HOOK_MINE_LOCK_WAIT_SECONDS=0`` restores the
# fail-fast behaviour.
_MINE_LOCK_WAIT_ENV = "MEMPALACE_HOOK_MINE_LOCK_WAIT_SECONDS"
_MINE_LOCK_WAIT_DEFAULT = 300.0
_MINE_LOCK_POLL_MAX_SECONDS = 15.0


def _mine_lock_wait_secs() -> float:
    """Return the configured lock wait for a hook-spawned mine, in seconds."""
    return max(0.0, env_float(_MINE_LOCK_WAIT_ENV, _MINE_LOCK_WAIT_DEFAULT))


def hold_palace_lock_for_hook_mine(stack, palace_path: str, source: str, mode: str) -> None:
    """Take the palace lock for a hook-spawned mine, waiting a bounded time.

    A manual mine (no ``MEMPALACE_MINE_PID_FILE``) is left alone: it takes the
    lock itself and fails fast. A hook-spawned mine has nobody to retry it, so
    it polls here until the holder exits. The lock is entered on ``stack`` and
    is re-entrant, so the miner's own acquisition passes through. The per-target
    PID slot stays claimed during the wait, so later hook fires for the same
    source skip instead of queueing more waiters; the source is read only
    after the lock is held, so the waiter mines whatever those fires added.

    When the wait runs out, the refusal is written to ``hook.log`` with a
    timestamp and the source file name, and ``MineAlreadyRunning`` propagates.
    """
    if not os.environ.get(_MINE_PID_FILE_ENV):
        return
    from .palace import MineAlreadyRunning, mine_palace_lock

    label = "Transcript ingest" if mode == "convos" else "Mine"
    name = Path(source).name
    started = time.monotonic()
    deadline = started + _mine_lock_wait_secs()
    delay = 1.0
    waited = False
    while True:
        try:
            stack.enter_context(mine_palace_lock(palace_path))
        except MineAlreadyRunning as exc:
            pid = getattr(exc, "holder_pid", None)
            holder = f"lock held by PID {pid}" if pid is not None else "lock held"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                elapsed = int(time.monotonic() - started)
                _log(f"{label} refused ({holder}, waited {elapsed}s): {name}")
                raise
            if not waited:
                _log(f"{label} waiting for the palace lock ({holder}): {name}")
                waited = True
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _MINE_LOCK_POLL_MAX_SECONDS)
            continue
        if waited:
            elapsed = int(time.monotonic() - started)
            _log(f"{label} got the palace lock after {elapsed}s: {name}")
        return


def _daemon_mine_dedupe_key(source: str, mode: str, wing: Optional[str] = None) -> str:
    try:
        source_key = str(Path(source).expanduser().resolve())
    except OSError:
        source_key = str(Path(source).expanduser())
    if wing:
        return "hook:mine:v2:" + json.dumps([source_key, mode, wing], separators=(",", ":"))
    return f"hook:mine:{mode}:{source_key}"


def _daemon_available() -> bool:
    """True iff a daemon is already running for the configured palace.

    This is a fast localhost health check, not a spawn: the hook time budget
    forbids cold-starting a long-lived daemon. ``prefer`` may fall back to the
    direct path when this returns false; ``require`` must block the write.
    """
    from .daemon import HOOK_PROBE_TIMEOUT, get_client_if_running

    try:
        return (
            get_client_if_running(MempalaceConfig().palace_path, health_timeout=HOOK_PROBE_TIMEOUT)
            is not None
        )
    except Exception:
        return False


@dataclass(frozen=True)
class HookWriteRouting:
    """One hook invocation's resolved routing state."""

    decision: Optional[WriteRoutingDecision]
    source: str
    error: Optional[str] = None

    @property
    def use_daemon(self) -> bool:
        return self.decision is not None and self.decision.use_daemon

    @property
    def blocked(self) -> bool:
        return self.error is not None or (self.decision is not None and self.decision.blocked)

    @property
    def notice(self) -> str:
        if self.error is not None:
            return (
                "MemPalace hook writes were skipped because write-routing "
                f"configuration is invalid: {self.error}. No direct ChromaDB "
                "fallback was attempted."
            )
        if self.blocked:
            return (
                "MemPalace hook writes were skipped because routing is set to "
                "'require' but the local daemon is unavailable. Start it with "
                "`mempalace daemon start`; no direct ChromaDB fallback was attempted."
            )
        return ""


_HOOK_WRITE_ROUTING_CONTEXT = ContextVar(
    "mempalace_hook_write_routing",
    default=None,
)


def _resolve_configured_hook_policy() -> ResolvedWriteRoutingPolicy:
    """Resolve the new policy, with legacy-object compatibility."""

    config = MempalaceConfig()
    resolver = getattr(config, "resolve_write_routing", None)
    if callable(resolver):
        resolved = resolver("hooks")
        if isinstance(resolved, ResolvedWriteRoutingPolicy):
            return resolved

    # Compatibility for older/custom config objects and existing tests that
    # expose only the pre-policy ``hook_use_daemon`` property.
    policy = (
        WriteRoutingPolicy.PREFER
        if getattr(config, "hook_use_daemon", False) is True
        else WriteRoutingPolicy.DIRECT
    )
    return ResolvedWriteRoutingPolicy(
        policy=policy,
        source="legacy hook_use_daemon",
    )


def _compute_hook_write_routing() -> HookWriteRouting:
    """Resolve hook policy and probe daemon liveness at most once."""

    try:
        resolved = _resolve_configured_hook_policy()
    except WriteRoutingError as exc:
        routing = HookWriteRouting(
            decision=None,
            source="configuration-error",
            error=str(exc),
        )
        _log(routing.notice)
        return routing
    except Exception as exc:
        # Preserve the historical save-on-config-read-failure behavior. An
        # explicitly invalid routing value raises WriteRoutingError above and
        # fails closed; an unrelated config I/O/runtime failure falls back to
        # direct so a final checkpoint is not silently lost.
        _log(f"WARNING: could not resolve hook write routing: {exc}; defaulting to direct")
        resolved = ResolvedWriteRoutingPolicy(
            policy=WriteRoutingPolicy.DIRECT,
            source="config-unavailable fallback",
        )

    daemon_available = False
    if resolved.policy is not WriteRoutingPolicy.DIRECT:
        daemon_available = _daemon_available()

    decision = choose_write_route(
        resolved.policy,
        daemon_available=daemon_available,
        daemon_can_start=False,
    )
    routing = HookWriteRouting(
        decision=decision,
        source=resolved.source,
    )

    if decision.policy is not WriteRoutingPolicy.DIRECT:
        _log(
            "Hook write routing: "
            f"policy={decision.policy.value} source={resolved.source} "
            f"target={decision.target.value} reason={decision.reason}"
        )

    return routing


def _current_hook_write_routing() -> HookWriteRouting:
    routing = _HOOK_WRITE_ROUTING_CONTEXT.get()
    if routing is not None:
        return routing
    return _compute_hook_write_routing()


@contextmanager
def _hook_write_routing_context():
    """Share one policy resolution and one daemon probe across a hook fire."""

    routing = _compute_hook_write_routing()
    token = _HOOK_WRITE_ROUTING_CONTEXT.set(routing)
    try:
        yield routing
    finally:
        _HOOK_WRITE_ROUTING_CONTEXT.reset(token)


def _log_hook_write_blocked(routing: HookWriteRouting, operation: str) -> None:
    _log(f"{routing.notice} Operation skipped: {operation}.")


def _blocked_hook_output(routing: HookWriteRouting) -> dict:
    return {"systemMessage": routing.notice}


def _submit_daemon_job(
    kind: str,
    payload: dict,
    *,
    dedupe_key: str = None,
    priority: int = 0,
    wait: bool = False,
    timeout: float = 60.0,
):
    """Submit to an already-running daemon. Never auto-starts (see _daemon_available).

    Raises DaemonError on a real failure (job rejected, timeout, daemon died
    mid-submit). Callers must NOT fall back to the direct path on such errors —
    the daemon may already have accepted the job, and re-running it would
    duplicate verbatim content. Only an absent daemon (handled by the caller's
    _daemon_available() precheck) should fall back.
    """
    from .daemon import submit_job

    palace_path = MempalaceConfig().palace_path
    return submit_job(
        kind,
        payload,
        palace_path=palace_path,
        dedupe_key=dedupe_key,
        priority=priority,
        wait=wait,
        auto_start=False,
        timeout=timeout,
        # A job refused the palace lock is deferred, not failed, so it
        # is never terminal while the holder lives. The waiting callers below
        # wait on purpose, but a parked job cannot reach the state they wait
        # for: they would burn the whole timeout and then report a failure that
        # did not happen. Take the parked job back instead; the daemon still
        # runs it once the lock frees.
        stop_on_lock_deferral=True,
    )


def _job_deferred_by_lock(job: dict) -> bool:
    """True when the daemon parked this job behind the palace write lock.

    Imported lazily like ``submit_job`` above: only callers that actually reach
    the daemon pay for the module, and by this point it is already loaded.
    """
    from .daemon import job_deferred_by_lock

    return job_deferred_by_lock(job)


def _lock_deferral_reason(job: dict) -> str:
    """Operator-facing reason a job is parked, for the hook log."""
    reason = (job.get("error") or {}).get("message") or "the palace write lock is held"
    return f"{reason} (job {job.get('id')} stays queued and runs when the holder exits)"


def _maybe_auto_ingest():
    """Background-mine MEMPAL_DIR (project files) if set.

    Transcript convos are ingested separately via ``_ingest_transcript``
    in the hook handlers — this function does not handle them, to avoid
    asymmetric interpreter handling and PID-file overwrite when both
    targets fire from a single hook call.

    Per-target dedup is done by ``_spawn_mine`` itself: each (dir, mode)
    target gets its own PID slot, so distinct targets never block each
    other but a re-fire of the same target while the previous one is
    still running is silently skipped.
    """
    targets = _get_mine_targets()
    if not targets:
        return

    routing = _current_hook_write_routing()
    if routing.blocked:
        _log_hook_write_blocked(routing, "project auto-ingest")
        return

    for mine_dir, mode in targets:
        try:
            if routing.use_daemon:
                try:
                    _submit_daemon_job(
                        "mine",
                        {"source": mine_dir, "mode": mode, "agent": "mempalace"},
                        dedupe_key=_daemon_mine_dedupe_key(mine_dir, mode),
                        wait=False,
                    )
                except Exception as exc:
                    # Daemon accepted context — don't fall back (would double-mine).
                    _log(f"Daemon mine submission failed: {exc}")
                continue
            _spawn_mine(_mempalace_command("mine", mine_dir, "--mode", mode))
        except OSError:
            pass
        except Exception as exc:
            # Non-daemon spawn path failed. Hooks must never crash the user's
            # shell — log and continue. Do not label this a daemon failure: the
            # daemon block above handles its own errors with its own message.
            _log(f"mine hook failed: {exc}")


def _mine_sync():
    """Synchronously mine MEMPAL_DIR (precompact path).

    Transcript convos are ingested separately via ``_ingest_transcript``
    in ``hook_precompact`` — keeping them out of this function avoids
    timeout stacking against the harness 30s ceiling.
    """
    targets = _get_mine_targets()
    if not targets:
        return

    routing = _current_hook_write_routing()
    if routing.blocked:
        _log_hook_write_blocked(routing, "synchronous project mine")
        return

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / "hook.log"
    for mine_dir, mode in targets:
        try:
            if routing.use_daemon:
                from .daemon import DaemonWaitTimeout

                try:
                    job = _submit_daemon_job(
                        "mine",
                        {"source": mine_dir, "mode": mode, "agent": "mempalace"},
                        dedupe_key=_daemon_mine_dedupe_key(mine_dir, mode),
                        wait=True,
                        timeout=60,
                    )
                    result = job.get("result")
                    if _job_deferred_by_lock(job):
                        # Parked behind the palace lock, not failed: the daemon
                        # runs it once the holder exits. Saying "failed" here
                        # would be a false report.
                        _log(f"Daemon sync mine deferred: {_lock_deferral_reason(job)}")
                    elif (
                        job.get("state") != "succeeded"
                        or not isinstance(result, dict)
                        or result.get("success") is not True
                    ):
                        error = result.get("error") if isinstance(result, dict) else None
                        _log(
                            f"Daemon sync mine failed: {error or job.get('error') or 'invalid result'}"
                        )
                except DaemonWaitTimeout as exc:
                    # Accepted, and the daemon still runs it: not a failure.
                    _log(f"Daemon sync mine still {exc.state}: job {exc.job_id}")
                except Exception as exc:
                    # Daemon accepted context — don't fall back (would double-mine).
                    _log(f"Daemon sync mine submission failed: {exc}")
                continue
            with open(log_path, "a") as log_f:
                subprocess.run(
                    _mempalace_command("mine", mine_dir, "--mode", mode),
                    stdout=log_f,
                    stderr=log_f,
                    timeout=60,
                    # Windows: hide the conhost window this sync mine would
                    # otherwise flash on every fire. Mirrors the async paths
                    # (_spawn_mine / _desktop_toast) via _detached_popen_kwargs().
                    # 0 is a no-op off-Windows.
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        except (OSError, subprocess.TimeoutExpired):
            pass
        except Exception as exc:
            # Non-daemon sync spawn path failed. Hooks must never crash the
            # user's shell — log and continue (not a daemon failure; the daemon
            # block above handles its own errors).
            _log(f"mine hook failed: {exc}")


def _desktop_toast(body: str, title: str = "MemPalace"):
    """Send a desktop notification via notify-send. Fails silently."""
    try:
        subprocess.Popen(
            ["notify-send", "--app-name=MemPalace", "--icon=brain", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_detached_popen_kwargs(),
        )
    except OSError:
        pass


#: Markers of harness-injected text that lands in the transcript with
#: ``role: "user"`` but was never typed by the user. A message opening with
#: any of them is skipped when composing the checkpoint's ``recent:`` line,
#: which otherwise fills with the same boilerplate in every session instead of
#: what the session was about. Literal substrings, deliberately: the wrappers
#: are fixed strings and a regex would cost more for no gain in the hook budget.
_HARNESS_BOILERPLATE_MARKERS = (
    "<command-message>",  # slash-command expansion
    "<command-name>",  # slash-command name, when it leads
    "<command-args>",  # slash-command arguments
    "<system-reminder>",  # injected reminders
    "<local-command-caveat>",  # local command output caveat block
    "<local-command-stdout>",  # local command output body
    "<task-notification>",  # background task completion notices
    "[SYSTEM NOTIFICATION",  # unbracketed notification banner
    "[Request interrupted by user",  # interruption record, carries no topic
    "[Image:",  # pasted-image placeholder, no words to summarize
    "Base directory for this skill:",  # skill preamble
    "Another Claude session sent a message:",  # subagent hand-back
    "The app was quit while you were working.",  # resume notice
)


def _is_harness_boilerplate(text: str) -> bool:
    """True when a ``role: user`` message is harness injection, not user words.

    Anchored at the opening of the message, after leading whitespace. Position
    is the whole discriminator: the harness emits a wrapper *as* the message,
    so an injection always opens one, while a wrapper appearing later is a
    human quoting the tooling. Matching anywhere in the body discarded real
    messages over text further in than the checkpoint ever keeps: someone
    writing "its events arrive as ``<task-notification>`` messages and wake the
    loop" thousands of characters into a design note lost the whole note, even
    though the leading 200 characters :func:`_extract_recent_messages` stores
    were pure prose.

    A bounded leading *window* was tried before the anchor and is not enough. A
    quote inside the first 200 characters is still a quote, and a window turns
    the rule into a tunable with a false-positive rate attached to its size.
    ``startswith`` has no such knob. Measured over 4,778 real ``role: "user"``
    text messages, the two agree on every message, so the anchor gives up no
    recall for the knob it removes.
    """
    return text.lstrip().startswith(_HARNESS_BOILERPLATE_MARKERS)


def _extract_recent_messages(transcript_path: str, count: int = _RECENT_MSG_COUNT) -> list[str]:
    """Extract the last N user messages from a JSONL transcript.

    Harness-injected messages are skipped (see
    :data:`_HARNESS_BOILERPLATE_MARKERS`) so the checkpoint summarizes the
    conversation rather than the tooling around it.

    Like the normalizer, prefer Codex's canonical event_msg turns and fall
    back to response_item user text only when no canonical turn exists.
    Subagent response items contain the parent agent's prompts, not the
    user's words, and are never used as that fallback.
    """
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return []
    messages = []
    codex_items = []
    has_codex_events = False
    is_subagent = False
    try:
        with open(path, "rb") as f:
            for raw_line in f:
                try:
                    entry = json.loads(decode_source(raw_line)[0])
                    if entry.get("type") == "session_meta":
                        meta = entry.get("payload")
                        source = meta.get("source") if isinstance(meta, dict) else None
                        if isinstance(source, dict) and "subagent" in source:
                            is_subagent = True
                    # Claude Code format
                    msg = entry.get("message") or entry.get("event_message") or {}
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        content = msg.get("content", "")
                        if isinstance(content, list):
                            blocks = [b.get("text", "") for b in content if isinstance(b, dict)]
                            # Match the counter's rejection of malformed text
                            # records without aborting later transcript turns.
                            if any(not isinstance(text, str) for text in blocks):
                                continue
                            content = " ".join(blocks)
                        if not isinstance(content, str) or not content.strip():
                            continue
                        if _is_harness_boilerplate(content):
                            continue
                        messages.append(content.strip()[:200])
                    # Codex CLI format
                    elif entry.get("type") == "event_msg":
                        payload = entry.get("payload", {})
                        if isinstance(payload, dict):
                            text = payload.get("message", "")
                            role = payload.get("type")
                            if (
                                role in ("user_message", "agent_message")
                                and isinstance(text, str)
                                and text.strip()
                            ):
                                has_codex_events = True
                                if role == "user_message" and not _is_harness_boilerplate(text):
                                    messages.append(text.strip()[:200])
                    elif entry.get("type") == "response_item":
                        payload = entry.get("payload", {})
                        if isinstance(payload, dict):
                            turn = codex_response_message(payload)
                            if turn and turn[0] == "user" and not _is_harness_boilerplate(turn[1]):
                                codex_items.append(turn[1][:200])
                except (json.JSONDecodeError, AttributeError):
                    pass
    except OSError:
        return []
    if not has_codex_events and not is_subagent:
        messages.extend(codex_items)
    return messages[-count:]


_THEME_STOPWORDS = frozenset(
    "the a an and or but in on at to for of is it i me my you your we our "
    "this that with from by was were be been are not no yes can do did dont "
    "will would should could have has had lets let just also like so if then "
    "ok okay sure yeah hey hi here there what when where how why which some "
    "all any each every about into out up down over after before between "
    "get got make made need want use used using check look see run try "
    "know think right now still already really very much more most too "
    "file files code one two new first last next thing things way well".split()
)


def _extract_themes(messages: list[str], max_themes: int = 3) -> list[str]:
    """Pull 2-3 distinctive topic words from recent messages.

    Note: stopword list is English-only; non-English corpora will produce noisy themes.
    """
    from collections import Counter

    words: Counter[str] = Counter()
    for msg in messages:
        for word in msg.lower().split():
            # Strip punctuation, keep words 4+ chars
            clean = word.strip(".,;:!?\"'`()[]{}#<>/\\-_=+@$%^&*~")
            if len(clean) >= 4 and clean not in _THEME_STOPWORDS and clean.isalpha():
                words[clean] += 1
    return [w for w, _ in words.most_common(max_themes)]


def _diary_checkpoint_path(session_id: str) -> Path:
    return STATE_DIR / f"diary_checkpoint_{_sanitize_session_id(session_id)}.json"


def _diary_checkpoint_argv(payload_path: Path) -> list[str]:
    # The entry stays in the payload file. It must not appear on argv.
    return [
        _mempalace_python(),
        "-c",
        "import sys; from mempalace.hooks_cli import run_detached_diary_checkpoint; "
        "run_detached_diary_checkpoint(sys.argv[1])",
        str(payload_path),
    ]


def _queue_diary_checkpoint(payload: dict) -> bool:
    """Detach the diary write. The foreground must not import mcp_server."""
    from .fsio import atomic_write_json

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload_path = _diary_checkpoint_path(str(payload.get("session_id") or "unknown"))
    cmd = _diary_checkpoint_argv(payload_path)
    # Checked before the write so a running child's payload is not replaced.
    if _mine_already_running(cmd):
        _log("Skipping diary checkpoint: already running")
        return False
    atomic_write_json(payload_path, payload)
    return _spawn_mine(cmd)


# Waits for a palace lock held by another writer: about 30s in all.
_DIARY_LOCK_RETRY_DELAYS = (1, 2, 4, 8, 16)


def run_detached_diary_checkpoint(payload_path: str) -> None:
    """Child entry: file the checkpoint, then start the mines the hook deferred.

    The mines start only after the diary write, so they never hold the palace
    lock that write needs.
    """
    from .miner import _arm_hook_mine_exit_watchdog, _cleanup_mine_pid_file

    exit_code = 0
    try:
        path = Path(payload_path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _log(f"Diary checkpoint payload unreadable: {type(exc).__name__}")
            payload = None
        try:
            if payload is not None:
                _apply_diary_checkpoint(payload)
        finally:
            try:
                path.unlink()
            except OSError:
                pass
            _cleanup_mine_pid_file()
        if payload is None:
            return
        with _hook_write_routing_context():
            transcript = payload.get("ingest_transcript")
            if isinstance(transcript, str) and transcript:
                _ingest_transcript(transcript)
            _maybe_auto_ingest()
    except SystemExit as exc:
        exit_code = (
            exc.code
            if isinstance(exc.code, int) and not isinstance(exc.code, bool)
            else (0 if exc.code is None else 1)
        )
        raise
    except BaseException:
        exit_code = 1
        raise
    finally:
        _arm_hook_mine_exit_watchdog(exit_code=exit_code)


def _diary_write_locked(tool_diary_write, **kwargs) -> dict:
    """File a diary entry while holding the MCP writer lease.

    ``_apply_diary_checkpoint`` calls ``tool_diary_write`` in-process, not
    through an MCP round trip, so nothing has promoted this process to writer.
    On ``sqlite_exact``/``rust_exact`` ``_get_collection`` then opens the
    palace read-only and the write fails with "attempt to write a readonly
    database". Taking the same per-palace writer lease a real stdio MCP
    server takes before mutating lets the collection open read/write.
    """
    from . import mcp_server as mcp
    from .daemon import LOCK_REFUSAL_ERROR_CLASS

    already_owned = mcp._MCP_WRITER_LOCK_CM is not None
    acquired, reason = mcp._acquire_mcp_writer_lock()
    if not acquired:
        if not mcp._MCP_WRITER_LOCK_FAILED:
            return {
                "success": False,
                "error": reason,
                "error_class": LOCK_REFUSAL_ERROR_CLASS,
            }
        return {"success": False, "error": reason}
    try:
        result = tool_diary_write(**kwargs)
    finally:
        if not already_owned:
            mcp._release_mcp_writer_lock()
    return result if isinstance(result, dict) else {}


def _diary_write_in_process(arguments: dict) -> dict:
    """File a diary entry in this process, waiting out a briefly held lock."""
    from .daemon import LOCK_REFUSAL_ERROR_CLASS
    from .mcp_server import tool_diary_write

    for delay in _DIARY_LOCK_RETRY_DELAYS + (None,):
        result = _diary_write_locked(tool_diary_write, **arguments)
        if (
            result.get("success") is not False
            or result.get("error_class") != LOCK_REFUSAL_ERROR_CLASS
        ):
            break
        if delay is not None:
            time.sleep(delay)
    return result


def _apply_diary_checkpoint(payload: dict) -> bool:
    """File the checkpoint and write its ack.

    A running ``mempalace serve`` hub holds the palace writer lease for its
    whole lifetime, so an in-process write would be refused for as long as it
    runs. The entry therefore goes to the hub when a writable one is serving
    this palace, the same way the hook's transcript mine is forwarded, and is
    written here only when none answers. Only that fallback imports mcp_server.
    """
    from .hub_client import forward_tool_call

    entry = payload.get("entry")
    if not isinstance(entry, str) or not entry:
        return False
    arguments = {
        "agent_name": str(payload.get("agent_name") or "claude"),
        "entry": entry,
        "topic": str(payload.get("topic") or "checkpoint"),
        "wing": str(payload.get("wing") or ""),
    }
    handled, result = forward_tool_call(
        MempalaceConfig().palace_path, "mempalace_diary_write", arguments
    )
    if handled and result is None:
        # The hub took the request but gave no readable answer. The entry may
        # already be filed, so it is not written again here; the save marker
        # stays put and the next Stop files a fresh checkpoint.
        _log("Diary checkpoint sent to the palace hub, which did not report back")
        return False
    if handled:
        _log("Diary checkpoint forwarded to the palace hub")
    else:
        result = _diary_write_in_process(arguments)
    if not isinstance(result, dict) or result.get("success") is not True:
        # The save marker stays put, so the next Stop files a fresh checkpoint.
        error = result.get("error", "unknown") if isinstance(result, dict) else "invalid result"
        _log(f"Diary checkpoint failed: {error}")
        return False
    _log(f"Diary checkpoint saved: {result.get('entry_id', '?')}")
    messages_folded = int(payload.get("messages_folded") or 0)
    try:
        (STATE_DIR / "last_checkpoint").write_text(
            json.dumps({"msgs": messages_folded, "ts": payload.get("ack_ts") or ""}),
            encoding="utf-8",
        )
    except OSError:
        pass
    exchange_count = payload.get("exchange_count")
    if isinstance(exchange_count, int) and not isinstance(exchange_count, bool):
        session_id = _sanitize_session_id(str(payload.get("session_id") or "unknown"))
        try:
            (STATE_DIR / f"{session_id}_last_save").write_text(
                str(exchange_count), encoding="utf-8"
            )
        except OSError:
            pass
    if payload.get("toast"):
        _desktop_toast(f"Checkpoint saved \u2014 {messages_folded} messages archived")
    return True


def _stop_diary_wait_secs() -> float:
    """Short Stop budget. Unset, blank, or non-positive values stay at 2s."""

    raw = os.environ.get(_STOP_DIARY_WAIT_ENV)
    if raw is None or str(raw).strip() == "":
        return _STOP_DIARY_WAIT_DEFAULT_SECS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return _STOP_DIARY_WAIT_DEFAULT_SECS
    if not (value > 0) or value == float("inf"):
        return _STOP_DIARY_WAIT_DEFAULT_SECS
    return value


def _pending_diary_path() -> Path:
    return STATE_DIR / _PENDING_DIARY_NAME


def _diary_idempotency_key(session_id: str, entry: str) -> str:
    """session_id plus the sha256 of the diary entry. Same text, same key."""

    digest = hashlib.sha256(entry.encode("utf-8")).hexdigest()
    return f"{session_id}:{digest}"


def _pending_diary_record(session_id: str, payload: dict) -> dict:
    entry = str(payload.get("entry") or "")
    return {
        "session_id": session_id,
        "idempotency_key": _diary_idempotency_key(session_id, entry),
        "payload": {
            "agent_name": payload.get("agent_name", ""),
            "entry": entry,
            "topic": payload.get("topic", "checkpoint"),
            "wing": payload.get("wing", ""),
        },
    }


def _payload_from_pending(record: dict) -> dict | None:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        payload = record
    entry = payload.get("entry")
    if not isinstance(entry, str) or entry == "":
        return None
    return {
        "agent_name": payload.get("agent_name", ""),
        "entry": entry,
        "topic": payload.get("topic") or "checkpoint",
        "wing": payload.get("wing") or "",
    }


def _pending_diary_line(record: dict) -> str:
    raw = record.get("_raw")
    if isinstance(raw, str) and set(record) == {"_raw"}:
        return raw + "\n"
    return json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"


def _read_pending_diary() -> tuple[list[dict], bool]:
    """Return (records, readable). Unreadable must not be rewritten."""

    path = _pending_diary_path()
    if not path.exists():
        return [], True
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return [], False
    records: list[dict] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            records.append({"_raw": stripped})
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
        else:
            records.append({"_raw": stripped})
    return records, True


def _write_pending_diary(records: list[dict]) -> None:
    """Atomically replace the queue and fsync before the caller returns."""

    path = _pending_diary_path()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    body = "".join(_pending_diary_line(record) for record in records).encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _append_pending_diary(record: dict) -> None:
    """Durably queue one diary payload. An existing idempotency key is kept once."""

    key = record.get("idempotency_key")
    path = _pending_diary_path()
    try:
        with _PENDING_DIARY_GUARD:
            current, readable = _read_pending_diary()
            if not readable:
                STATE_DIR.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(_pending_diary_line(record))
                    handle.flush()
                    os.fsync(handle.fileno())
                return
            if isinstance(key, str) and any(item.get("idempotency_key") == key for item in current):
                return
            current.append(record)
            _write_pending_diary(current)
    except Exception as exc:
        _log(f"Pending diary persist failed: {exc}")


def _drop_confirmed_pending(confirmed: set[str]) -> None:
    """Remove landed keys and collapse duplicate keys. Leave the file if unsure."""

    path = _pending_diary_path()
    if not path.is_file():
        return
    try:
        with _PENDING_DIARY_GUARD:
            current, readable = _read_pending_diary()
            if not readable:
                _log("Pending diary rewrite skipped: queue could not be read")
                return
            kept: list[dict] = []
            seen: set[str] = set()
            changed = False
            for record in current:
                key = record.get("idempotency_key")
                if isinstance(key, str) and key in confirmed:
                    changed = True
                    continue
                if isinstance(key, str):
                    if key in seen:
                        changed = True
                        continue
                    seen.add(key)
                kept.append(record)
            if not changed:
                return
            _write_pending_diary(kept)
    except Exception as exc:
        _log(f"Pending diary rewrite failed: {exc}")


def _diary_job_written(job: dict) -> bool:
    """True only when the daemon finished the diary write.

    A lock deferral is not a write: the job is queued, so it must not be acked.
    It is also not a failure, so the caller must not file a second copy.
    """

    result = job.get("result") or {}
    if not isinstance(result, dict):
        return False
    return job.get("state") == "succeeded" and result.get("success") is True


def _flush_pending_diary(budget_secs: float) -> set[str]:
    """Replay queued diary writes inside one short budget.

    Written keys are removed and returned. A key the daemon parked behind the
    palace lock is removed too (the queue owns it) but not returned, so the
    caller does not ack it. Failures and lines that do not fit stay. Each
    idempotency key is submitted at most once per flush.
    """

    confirmed: set[str] = set()
    parked: set[str] = set()
    try:
        budget = float(budget_secs)
    except (TypeError, ValueError):
        budget = 0.0
    if not (budget > 0) or budget == float("inf"):
        budget = 0.0
    deadline = time.monotonic() + budget
    with _PENDING_DIARY_GUARD:
        records, readable = _read_pending_diary()
    if not readable or not records:
        return confirmed

    seen: set[str] = set()
    for record in records:
        key = record.get("idempotency_key")
        if not isinstance(key, str) or key == "":
            continue
        if key in seen:
            continue
        seen.add(key)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        payload = _payload_from_pending(record)
        if payload is None:
            continue
        try:
            job = _submit_daemon_job(
                "diary_write",
                payload,
                dedupe_key=key,
                priority=10,
                wait=True,
                timeout=remaining,
            )
        except Exception as exc:
            _log(f"Pending diary flush failed: {exc}")
            continue
        if _job_deferred_by_lock(job):
            parked.add(key)
            continue
        if _diary_job_written(job):
            confirmed.add(key)
            continue
        result = job.get("result") or {}
        if not isinstance(result, dict):
            result = {}
        _log(f"Pending diary flush failed: {result.get('error', job.get('error'))}")
    _drop_confirmed_pending(confirmed | parked)
    return confirmed


def _ack_diary_checkpoint(
    messages: list,
    themes: list,
    toast: bool,
    now: datetime,
    entry_id: str,
    punctuation: str,
) -> dict:
    _log(f"Diary checkpoint saved: {entry_id}")
    try:
        ack_file = STATE_DIR / "last_checkpoint"
        ack_file.write_text(
            json.dumps({"msgs": len(messages), "ts": utc_now_iso()}),
            encoding="utf-8",
        )
    except OSError:
        pass
    if toast:
        try:
            _desktop_toast(f"Checkpoint saved {punctuation} {len(messages)} messages archived")
        except Exception as exc:
            _log(f"Diary checkpoint toast failed: {exc}")
    return {"drawers_filed": 1, "messages_folded": len(messages), "themes": themes}


def _file_diary_via_daemon(
    *,
    hook_event: str,
    payload: dict,
    pending_record: dict,
    messages: list,
    themes: list,
    toast: bool,
    now: datetime,
) -> dict:
    """File one checkpoint through the daemon, or leave it queued on disk.

    Only Stop uses the short wait. Every other caller, including SessionEnd and
    PreCompact, keeps the original 30s wait. Replaying the queue is always
    capped by the short budget so a backed-up daemon cannot add another 30s.
    """

    idem_key = str(pending_record.get("idempotency_key") or "")
    if hook_event == "stop":
        budget = _stop_diary_wait_secs()
        started = time.monotonic()
        confirmed = _flush_pending_diary(budget)
        current_timeout = max(0.0, budget - (time.monotonic() - started))
    else:
        confirmed = _flush_pending_diary(_stop_diary_wait_secs())
        current_timeout = _DIARY_WAIT_SECS

    if idem_key in confirmed:
        return _ack_diary_checkpoint(messages, themes, toast, now, "flushed", "-")

    failed = {"drawers_filed": 0, "messages_folded": 0}
    if hook_event == "stop" and current_timeout <= 0.0:
        # The budget was spent replaying older lines. Keep this entry on disk
        # instead of opening another daemon wait.
        _append_pending_diary(pending_record)
        _log("Daemon diary checkpoint deferred to pending: stop wait budget exhausted")
        return failed

    from .daemon import DaemonWaitTimeout

    try:
        job = _submit_daemon_job(
            "diary_write",
            payload,
            dedupe_key=idem_key,
            priority=10,
            wait=True,
            timeout=current_timeout,
        )
    except DaemonWaitTimeout as exc:
        # Queued or running behind an earlier job (often a Stop-hook mine): the
        # daemon files it once that job ends, so it is not a failure (#2757).
        # The line still goes on disk; a replay reuses the same dedupe key and
        # gets the queued job back instead of a second copy.
        _append_pending_diary(pending_record)
        _log(f"Daemon diary checkpoint still {exc.state}: job {exc.job_id}")
        return failed
    except Exception as exc:
        # The daemon may already have the job. Never fall back to a direct
        # write. The payload is on disk before we return so a later flush can
        # confirm the same idempotency key.
        _append_pending_diary(pending_record)
        _log(f"Daemon diary checkpoint failed: {exc}")
        return failed

    result = job.get("result") or {}
    if not isinstance(result, dict):
        result = {}
    if job.get("state") == "succeeded" and result.get("success") is True:
        _drop_confirmed_pending({idem_key})
        return _ack_diary_checkpoint(
            messages,
            themes,
            toast,
            now,
            str(result.get("entry_id", "?")),
            "-",
        )
    if _job_deferred_by_lock(job):
        # Queued behind the palace lock: the daemon files it when the holder
        # exits. Not a failure, and not a second copy in the pending file.
        _log(f"Daemon diary checkpoint deferred: {_lock_deferral_reason(job)}")
        _drop_confirmed_pending({idem_key})
        return failed
    _append_pending_diary(pending_record)
    _log(f"Daemon diary checkpoint failed: {result.get('error', job.get('error'))}")
    return failed

def _save_diary_direct(
    transcript_path: str,
    session_id: str,
    wing: str = "",
    toast: bool = False,
    *,
    agent_name: str,
    exchange_count: Optional[int] = None,
    hook_event: str = "",
) -> dict:
    """Queue a diary checkpoint without importing ``mempalace.mcp_server``.

    The daemon path still waits on a job. The direct path spawns a detached
    child (``run_detached_diary_checkpoint``) and returns immediately with
    ``checkpoint_queued`` and ``drawers_filed`` 0. The child files the drawer,
    writes the ack and the save marker, and then runs the transcript and
    project mines, so the caller must not start them itself.

    The entry is filed under `agent_name` so the agent that later calls
    `mempalace_diary_read(agent_name=...)` discovers it. If `wing` is
    set, the entry lands in that wing (typically the project wing derived from
    the transcript path); a `diary_read` with an empty wing spans every wing
    the agent wrote to, so project-derived wings stay discoverable.

    Returns (success):  {"drawers_filed": 1, "messages_folded": N, "themes": [...]}
    Returns (failure / no messages / routing blocked / daemon deferral):
        {"drawers_filed": 0, "messages_folded": 0}
        (+ "routing_blocked" / "routing_message" when blocked).

    drawers_filed is the number of palace drawers (memory entries) filed by this
    call. One checkpoint write files exactly ONE drawer -- never N. That is the
    distinction that matters: the legacy return conflated "memories stored"
    (drawers) with the transcript-message count compressed into that single
    drawer, which is now reported separately as messages_folded. The render path
    must label each unit correctly.
    """
    messages = _extract_recent_messages(transcript_path)
    if not messages:
        _log("No recent messages to save")
        return {"drawers_filed": 0, "messages_folded": 0}

    routing = _current_hook_write_routing()
    if routing.blocked:
        _log_hook_write_blocked(routing, "diary checkpoint")
        return {
            "drawers_filed": 0,
            "messages_folded": 0,
            "routing_blocked": True,
            "routing_message": routing.notice,
        }

    themes = _extract_themes(messages)

    # Build a compressed diary entry from recent conversation
    now = datetime.now()
    topics = "|".join(m[:80] for m in messages[-10:])
    entry = (
        f"CHECKPOINT:{now.strftime('%Y-%m-%d')}|session:{session_id}"
        f"|msgs:{len(messages)}|recent:{topics}"
    )
    payload = {
        "agent_name": agent_name,
        "entry": entry,
        "topic": "checkpoint",
        "wing": wing,
    }
    pending_record = _pending_diary_record(session_id, payload)

    try:
        if routing.use_daemon:
            return _file_diary_via_daemon(
                hook_event=hook_event,
                payload=payload,
                pending_record=pending_record,
                messages=messages,
                themes=themes,
                toast=toast,
                now=now,
            )

        queued = _queue_diary_checkpoint(
            {
                "agent_name": agent_name,
                "entry": entry,
                "topic": "checkpoint",
                "wing": wing,
                "toast": bool(toast),
                "messages_folded": len(messages),
                "themes": themes,
                "session_id": session_id,
                "exchange_count": exchange_count,
                "ack_ts": utc_now_iso(),
                "ingest_transcript": transcript_path,
            }
        )
        if queued:
            _log("Diary checkpoint queued")
            return {
                "drawers_filed": 0,
                "messages_folded": len(messages),
                "themes": themes,
                "checkpoint_queued": True,
            }
        # Not queued and no error: an earlier checkpoint child for this
        # session is still running. It mines the transcript after its diary
        # write, so the caller need not start a second ingest.
        return {"drawers_filed": 0, "messages_folded": 0, "checkpoint_in_flight": True}
    except Exception as e:
        _log(f"Diary checkpoint error: {type(e).__name__}")
    return {"drawers_filed": 0, "messages_folded": 0}


def _ingest_transcript(transcript_path: str):
    """Mine a Claude Code session transcript into the palace as a conversation."""
    path = _validate_transcript_path(transcript_path)
    if path is None:
        return
    try:
        if not path.is_file() or path.stat().st_size < 100:
            return
    except OSError:
        return

    try:
        MempalaceConfig()  # validate config loads
    except Exception:
        return

    routing = _current_hook_write_routing()
    if routing.blocked:
        _log_hook_write_blocked(routing, "transcript ingest")
        return

    # Derived from the project, not chosen by a person: ``keep_wing`` makes it
    # the wing for a new session only. One a backfill or ``wings split`` already
    # filed elsewhere grows there instead of getting a second copy here.
    wing = _project_wing(str(path))
    try:
        if routing.use_daemon:
            try:
                _submit_daemon_job(
                    "mine",
                    {
                        "source": str(path),
                        "mode": "convos",
                        "wing": wing,
                        "keep_wing": True,
                        "agent": "mempalace",
                    },
                    dedupe_key=_daemon_mine_dedupe_key(str(path), "convos", wing),
                    wait=False,
                )
                _log(f"Transcript ingest submitted to daemon: {path.name}")
            except Exception as exc:
                # Daemon accepted context — don't fall back (would double-mine).
                _log(f"Daemon transcript ingest failed: {exc}")
            return

        # Route through ``_spawn_mine`` so the per-target PID guard kicks
        # in here too — repeated Stop/PreCompact fires for the same
        # transcript should not stack up parallel ingest mines.
        # ``_spawn_mine`` logs its own line when it skips a target that is
        # already being mined, so "started" is only claimed for a real spawn.
        cmd = _mempalace_command(
            "mine", str(path), "--mode", "convos", "--keep-wing", "--wing", wing
        )
        if _spawn_mine(cmd):
            _log(f"Transcript ingest started: {path.name} -> {wing}")
    except OSError as exc:
        _log(f"Transcript ingest spawn failed: {path.name}: {exc}")
    except Exception as exc:
        # Non-daemon ingest spawn path failed. Hooks must never crash the
        # user's shell — log and continue (not a daemon failure; the daemon
        # block above handles its own errors).
        _log(f"transcript ingest hook failed: {exc}")


SUPPORTED_HARNESSES = {"claude-code", "codex", "dsh"}


def _diary_agent_for_harness(harness: str) -> str:
    """Return the diary ``agent_name`` a session in ``harness`` reads under.

    Stop-hook checkpoints must be filed beside the agent's own entries so
    ``mempalace_diary_read(agent_name=...)`` surfaces them. The old code filed
    them under a fixed ``"session-hook"`` identity that no reader ever queried,
    hiding every checkpoint. A ``claude-code`` session reads its diary
    as ``"claude"``; every other harness already reads under its own name, so
    returning the harness name keeps a newly supported harness discoverable
    instead of silently invisible again.
    """
    return "claude" if harness == "claude-code" else harness


def _parse_harness_input(data: dict, harness: str) -> dict:
    """Parse stdin JSON according to the harness type."""
    if harness not in SUPPORTED_HARNESSES:
        print(f"Unknown harness: {harness}", file=sys.stderr)
        sys.exit(1)
    raw_transcript_path = data.get("transcript_path", "")
    transcript_path = "" if raw_transcript_path is None else str(raw_transcript_path)
    raw_session_id = data.get("session_id", "unknown")
    session_id = "unknown" if raw_session_id is None else str(raw_session_id)
    return {
        "session_id": _sanitize_session_id(session_id),
        "stop_hook_active": data.get("stop_hook_active", False),
        "transcript_path": transcript_path,
    }


# Common parent-dir tokens stripped from the encoded folder when no
# explicit ``-Projects-`` segment is present. Order matters: only the
# first match strips. These cover the bulk of Unix layouts; cwd-from-JSONL
# (the primary path) handles the long tail correctly without heuristics.
_ENCODED_PARENT_PREFIXES = (
    "git-",
    "dev-",
    "projects-",
    "Projects-",
    "src-",
    "code-",
    "work-",
    "Documents-",
)

# Git worktree parents that belong to the enclosing project, not to the
# ephemeral worktree: Claude Code's own ``.claude/worktrees/`` plus the common
# hand-rolled ``<project>/.worktrees/`` layout. Encoded forms are how the same
# paths look once Claude Code flattens ``/`` and ``.`` to ``-``.
_WORKTREE_CWD_MARKERS = ("/.claude/worktrees/", "/.worktrees/")
_WORKTREE_ENCODED_MARKERS = ("-claude-worktrees-", "--worktrees-")


def _wing_slug(name: str) -> str:
    """The project wing for a directory name; ``sessions`` when nothing is left."""
    return normalize_wing_name(name) or "sessions"


# Bounds for the linked-worktree lookup: how far up from the cwd to look for
# ``.git``, and how much of each pointer file to read. Both keep the Stop hook
# to a handful of small reads, with no ``git`` subprocess.
_WORKTREE_MAX_DEPTH = 64
_WORKTREE_POINTER_MAX_BYTES = 4096


def _read_git_pointer(path: str) -> Optional[str]:
    """The first line of a small git pointer file, stripped, or ``None``."""
    with open(path, "r", encoding="utf-8", errors="strict") as f:
        line = f.read(_WORKTREE_POINTER_MAX_BYTES).splitlines()
    return line[0].strip() if line and line[0].strip() else None


def _linked_worktree_project(cwd_norm: str) -> Optional[str]:
    """The main checkout's directory when ``cwd_norm`` is in a linked git worktree.

    Walks up from ``cwd_norm`` to the nearest ``.git``. A ``.git`` *file* marks
    a linked worktree: its ``gitdir:`` line names ``<common>/worktrees/<name>``,
    whose ``commondir`` file points back at the main repository's git dir. The
    project is that dir's parent when it is a dot folder (``<project>/.git``,
    or a bare ``<project>/.bare``), or else the dir itself minus a trailing
    ``.git`` (a bare ``<project>.git``). Returns ``None`` (keep today's
    derivation) for a normal checkout (``.git`` is a directory), a non-git or
    deleted folder, a submodule (no ``commondir``), the home directory, or any
    read error -- so the hook never fails because of this.
    """
    try:
        if not os.path.isdir(cwd_norm):
            return None
        home = os.path.normcase(os.path.normpath(str(Path.home())))
        current = os.path.normpath(cwd_norm)
        for _ in range(_WORKTREE_MAX_DEPTH):
            if os.path.normcase(current) == home:
                return None
            dot_git = os.path.join(current, ".git")
            if os.path.isdir(dot_git):
                return None
            if os.path.isfile(dot_git):
                pointer = _read_git_pointer(dot_git)
                if not pointer or not pointer.startswith("gitdir:"):
                    return None
                gitdir = pointer[len("gitdir:") :].strip().replace("\\", "/")
                gitdir = os.path.normpath(os.path.join(current, gitdir))
                commondir = _read_git_pointer(os.path.join(gitdir, "commondir"))
                if not commondir:
                    return None
                common = os.path.normpath(os.path.join(gitdir, commondir.replace("\\", "/")))
                if not os.path.isdir(common):
                    return None
                name = os.path.basename(common)
                if name.startswith("."):
                    # "<project>/.git", or a bare repo kept in a dot folder
                    # such as "<project>/.bare".
                    project = os.path.dirname(common)
                elif name.lower().endswith(".git"):
                    project = os.path.join(os.path.dirname(common), name[: -len(".git")])
                else:
                    project = common
                return project.replace("\\", "/").rstrip("/") or None
            parent = os.path.dirname(current)
            if parent == current:
                return None
            current = parent
    except (OSError, ValueError):
        pass
    return None


def _cwd_from_jsonl(transcript_path: str) -> Optional[str]:
    """The session's working directory, from the first JSONL line that has one.

    Claude Code stores the absolute working directory on most message
    types (tool_use, tool_result, user/assistant turns), but not all
    (e.g. queue-operation lines lack it). Codex rollouts store it as
    ``payload.cwd`` on their ``session_meta`` line. Scans up to 200 lines. Returns
    the path with forward slashes and no trailing slash, with a linked git
    worktree resolved to its main checkout (or, when the worktree folder is
    gone, one under ``<project>/.claude/worktrees/`` or
    ``<project>/.worktrees/`` collapsed to ``<project>``), or ``None`` if
    the file is unreadable, empty, or records no cwd.
    """
    try:
        path = Path(transcript_path).expanduser()
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= 200:
                    break
                line = line.strip()
                if not line or '"cwd"' not in line:
                    continue
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                cwd = data.get("cwd")
                # Codex rollouts record it one level down, on the
                # session_meta / turn_context payload.
                if not cwd and isinstance(data.get("payload"), dict):
                    cwd = data["payload"].get("cwd")
                if not cwd or not isinstance(cwd, str):
                    continue
                cwd_norm = cwd.replace("\\", "/").rstrip("/")
                if not cwd_norm:
                    continue
                # A cwd inside a linked git worktree belongs to the main
                # checkout's project, wherever the worktree lives (T3 Code,
                # Herdr, Conductor, `git worktree add ../repo-branch`), not
                # to the ephemeral worktree directory -- otherwise every
                # worktree spawns its own wing.
                main_project = _linked_worktree_project(cwd_norm)
                if main_project:
                    return main_project
                # Once the worktree folder is gone, fall back to collapsing
                # "<project>/.claude/worktrees/<wt>" and
                # "<project>/.worktrees/<wt>" by name.
                for _wt_marker in _WORKTREE_CWD_MARKERS:
                    if _wt_marker in cwd_norm:
                        cwd_norm = cwd_norm.split(_wt_marker, 1)[0]
                        break
                return cwd_norm
    except OSError:
        pass
    return None


def _wing_from_jsonl_cwd(transcript_path: str) -> Optional[str]:
    """The project wing from the transcript's cwd leaf, or ``None``."""
    cwd_norm = _cwd_from_jsonl(transcript_path)
    if not cwd_norm:
        return None
    project = cwd_norm.rsplit("/", 1)[-1]
    if project:
        return _wing_slug(project)
    return None


def _workstation_wing() -> str:
    """Wing for sessions started in the home directory, per machine."""
    if sys.platform == "darwin":
        return "mac_workstation"
    if sys.platform.startswith("win"):
        return "windows_workstation"
    return "linux_workstation"


def _project_wing(transcript_path: str) -> str:
    """The one wing a session files into: its diary and its transcript both.

    The project the session ran in (cwd first, encoded project folder
    second), so a session in ``~/dev/mempalace`` files into ``mempalace``
    next to everything else about that project instead of a flat
    ``sessions`` wing that ``mempalace audit`` then flags. A session started
    in the home directory belongs to no project and goes to the machine's
    workstation wing.
    """
    cwd_norm = _cwd_from_jsonl(transcript_path)
    if cwd_norm:
        home = str(Path.home()).replace("\\", "/").rstrip("/")
        if cwd_norm.lower() == home.lower():
            return _workstation_wing()
    return _wing_from_transcript_path(transcript_path)


def _wing_from_transcript_path(transcript_path: str) -> str:
    """Derive a project wing name from a Claude Code transcript path.

    Strategy (in priority order):

    1. PRIMARY — Read ``cwd`` from the JSONL transcript. Claude Code records
       the absolute working directory on most message types, so the project
       name is whatever the leaf path segment of cwd is. This is the
       canonical answer when present.

    2. FALLBACK — Decode the encoded folder under ``.claude/projects/``.
       Claude Code flattens path separators to dashes (``/Users/me/code/foo``
       → ``-Users-me-code-foo``), so the original directory boundaries are
       lost. We strip the platform user-home prefix (``Users-<user>-`` or
       ``home-<user>-``) and one common parent-dir token (``git-``, ``dev-``,
       ``projects-``, etc.), then convert the remaining dashes to
       underscores. Unlike the previous "last token only" heuristic, this
       never silently truncates a hyphenated project folder name like
       ``claude-code``, ``react-native``, or ``customer-portal``.

    3. LEGACY — Match an explicit ``-Projects-<name>`` segment for
       transcripts not under the standard Claude Code projects dir.

    4. DEFAULT — ``sessions``.
    """
    # 1. Primary — cwd from JSONL is the canonical source of truth
    cwd_wing = _wing_from_jsonl_cwd(transcript_path)
    if cwd_wing:
        return cwd_wing

    # Normalize path separators for cross-platform (Windows backslashes)
    normalized = transcript_path.replace("\\", "/")

    # 2. Fallback — encoded project folder under .claude/projects/
    match = re.search(r"/\.claude/projects/-([^/]+)", normalized)
    if match:
        encoded = match.group(1)
        # "<project>/.claude/worktrees/<wt>" flattens to "-<project>--claude-worktrees-<wt>"
        # and "<project>/.worktrees/<wt>" to "-<project>--worktrees-<wt>" here; collapse
        # both to <project> like _wing_from_jsonl_cwd already does for cwd, or every
        # worktree spawns its own wing.
        for _wt_marker in _WORKTREE_ENCODED_MARKERS:
            if _wt_marker in encoded:
                encoded = encoded.split(_wt_marker, 1)[0]
                break
        # Strip platform user-home prefix so the wing isn't dominated by
        # /Users/<user>/ or /home/<user>/.
        m = re.match(r"(?:Users|home)-[^-]+-(.+)", encoded)
        if m:
            encoded = m.group(1)
        # Strip one common parent-dir token if present, keeping the rest as
        # the project path. Hyphens become underscores to preserve
        # uniqueness for hyphenated project folder names.
        for prefix in _ENCODED_PARENT_PREFIXES:
            if encoded.startswith(prefix):
                encoded = encoded[len(prefix) :]
                break
        return _wing_slug(encoded)

    # 3. Legacy — explicit -Projects-<name> segment
    match = re.search(r"-Projects-([^/]+?)(?:/|$)", normalized)
    if match:
        return _wing_slug(match.group(1))

    # 4. Default
    return "sessions"


def hook_stop(data: dict, harness: str):
    """Stop hook: block every N messages for auto-save."""
    if not _palace_root_exists():
        _output({})
        return
    parsed = _parse_harness_input(data, harness)
    session_id = parsed["session_id"]
    stop_hook_active = parsed["stop_hook_active"]
    transcript_path = parsed["transcript_path"]

    # Respect auto_save config toggle (clean opt-out)
    if not MempalaceConfig().hooks_auto_save:
        _output({})
        return

    # If already in a block-mode save cycle, let through (infinite-loop prevention).
    # Silent mode saves directly without returning {"decision":"block"}, so there's
    # no loop to prevent — and Claude Code's plugin dispatch sets this flag on every
    # fire after the first, which would otherwise suppress all subsequent auto-saves.
    if parse_bool(stop_hook_active):
        # Safe default: assume silent mode on any config-read failure so saves
        # proceed rather than being silently dropped. Silent mode is the default
        # (v3.3.0+), so if we can't read config, behave as if it's still on.
        silent_guard = True
        try:
            silent_guard = MempalaceConfig().hook_silent_save
        except AttributeError as exc:
            _log(f"WARNING: could not read hook_silent_save: {exc}; defaulting to silent mode")
        if not silent_guard:
            _output({})
            return

    # Count human messages
    exchange_count = _count_human_messages(transcript_path)

    # Track last save point
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    last_save_file = STATE_DIR / f"{session_id}_last_save"
    last_save = 0
    if last_save_file.is_file():
        try:
            last_save = int(last_save_file.read_text().strip())
        except (ValueError, OSError):
            last_save = 0

    since_last = exchange_count - last_save

    _log(f"Session {session_id}: {exchange_count} exchanges, {since_last} since last save")

    if since_last >= SAVE_INTERVAL and exchange_count > 0:
        with _hook_write_routing_context() as routing:
            if routing.blocked:
                _log_hook_write_blocked(routing, "stop-hook checkpoint")
                _output(_blocked_hook_output(routing))
                return

            _log(f"TRIGGERING SAVE at exchange {exchange_count}")

            # Read hook settings from config
            try:
                config = MempalaceConfig()
                silent = config.hook_silent_save
                toast = config.hook_desktop_toast
            except Exception:
                silent = True
                toast = False

            project_wing = _project_wing(transcript_path)

            if silent:
                # Save directly via Python API — systemMessage renders in terminal
                result = {"drawers_filed": 0, "messages_folded": 0}
                if transcript_path:
                    result = _save_diary_direct(
                        transcript_path,
                        session_id,
                        wing=project_wing,
                        toast=toast,
                        agent_name=_diary_agent_for_harness(harness),
                        exchange_count=exchange_count,
                        hook_event="stop",
                    )
                queued = result.get("checkpoint_queued", False)
                if result.get("checkpoint_in_flight"):
                    # That child runs the transcript and project mines itself
                    # once its diary write is done. A second ingest spawned
                    # here would only contend with it for the palace lock.
                    _log(
                        "Transcript ingest left to the in-flight checkpoint: "
                        f"{Path(transcript_path).name}"
                    )
                elif not queued:
                    if transcript_path:
                        _ingest_transcript(transcript_path)
                    _maybe_auto_ingest()
                # Only advance the save marker after a genuine drawer was filed
                #: the legacy "count" was the compressed-message count and
                # was misread as a storage count. Report each unit truthfully. A
                # queued checkpoint's child advances the marker once it has filed.
                drawers_filed = result.get("drawers_filed", 0)
                messages_folded = result.get("messages_folded", 0)
                themes = result.get("themes", [])
                tag = " \u2014 " + ", ".join(themes) if themes else ""
                if drawers_filed > 0:
                    try:
                        last_save_file.write_text(str(exchange_count), encoding="utf-8")
                    except OSError:
                        pass
                    _output(
                        {
                            "systemMessage": f"\u2726 {drawers_filed} checkpoint saved \u2014 {messages_folded} messages woven into the palace{tag}",
                        }
                    )
                elif queued:
                    _output(
                        {
                            "systemMessage": f"\u2726 checkpoint queued \u2014 {messages_folded} messages being woven into the palace{tag}",
                        }
                    )
                else:
                    _output({})
            else:
                # Legacy: block and ask Claude to save via MCP tools.
                # Marker advances before confirmed save — best-effort; if Claude
                # fails to save, the checkpoint is lost but won't retry endlessly.
                try:
                    last_save_file.write_text(str(exchange_count), encoding="utf-8")
                except OSError:
                    pass
                if transcript_path:
                    _ingest_transcript(transcript_path)
                _maybe_auto_ingest()
                reason = STOP_BLOCK_REASON + f" Write diary entry to wing={project_wing}."
                _output({"decision": "block", "reason": reason})
    else:
        _output({})


def hook_session_start(data: dict, harness: str):
    """Session start hook: initialize session tracking state."""
    if not _palace_root_exists():
        _output({})
        return
    parsed = _parse_harness_input(data, harness)
    session_id = parsed["session_id"]

    _log(f"SESSION START for session {session_id}")

    # Initialize session state directory
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    # Surface a required-daemon problem at session start instead of waiting
    # until the first save is due. Hooks still never cold-start the daemon.
    with _hook_write_routing_context() as routing:
        if routing.blocked:
            _log_hook_write_blocked(routing, "session-start readiness check")
            _output(_blocked_hook_output(routing))
            return

    # Pass through — no blocking on session start
    _output({})


def _clear_session_last_save(session_id: str) -> None:
    """Drop the per-session save marker once a session has ended.

    ``hook_stop`` writes ``{session_id}_last_save`` but never had a clean-exit
    cleanup path, so the marker lingered. The session is over by the time
    ``hook_session_end`` runs, so removing it here keeps ``hook_state/`` from
    accumulating dead markers. OS errors (including a missing marker, since
    ``FileNotFoundError`` is an ``OSError``) are swallowed — this is best-effort
    cleanup, never a reason to fail the hook.
    """
    try:
        (STATE_DIR / f"{session_id}_last_save").unlink()
    except OSError:
        pass


def hook_session_end(data: dict, harness: str):
    """Session end hook: one final flush when a session exits cleanly.

    Closes the gap where a session that never crosses ``SAVE_INTERVAL``
    on ``Stop`` and never triggers ``PreCompact`` exits with nothing saved —
    the common case for short, useful sessions.

    Why background instead of mine inline: Claude Code's hooks reference
    documents a default SessionEnd timeout of 1.5 seconds, and "timeouts set on
    plugin-provided hooks do not raise the budget"
    (https://code.claude.com/docs/en/hooks). A cold ``mempalace`` start alone
    exceeds 1.5s, so this handler must never mine in the hook foreground. The
    shell wrapper backgrounds it and returns immediately; the diary write and
    the heavy capture are spawned *detached* (all through ``_spawn_mine`` /
    ``_detached_popen_kwargs``), so they outlive the session on POSIX and are
    designed to break away from it on Windows. This
    honors the "background everything / hooks under 500ms" budget. SessionEnd
    has no decision control, so this only ever saves; it never emits a block
    payload.
    """
    if not _palace_root_exists():
        _output({})
        return

    # Parse inside the try so a malformed payload (e.g. non-dict stdin that
    # makes _parse_harness_input raise) still runs the finally cleanup below.
    session_id = "unknown"
    transcript_path = ""
    try:
        parsed = _parse_harness_input(data, harness)
        session_id = parsed["session_id"]
        transcript_path = parsed["transcript_path"]

        # Read config defensively (mirror hook_stop): a corrupt or unreadable
        # config must not lose the final save, so default to auto-save on and
        # toasts off rather than crashing the hook.
        try:
            config = MempalaceConfig()
            auto_save = config.hooks_auto_save
            toast = config.hook_desktop_toast
        except Exception:
            auto_save = True
            toast = False

        # Respect auto_save config toggle (clean opt-out)
        if not auto_save:
            _output({})
            return

        _log(f"SESSION END for session {session_id}")

        # Validate the harness-provided transcript path before touching it
        # (extension + ".." traversal check), mirroring the read path that
        # already runs through _validate_transcript_path. A rejected path skips
        # the transcript captures but still lets the independent MEMPAL_DIR mine
        # run.
        valid_transcript = ""
        if transcript_path:
            try:
                validated = _validate_transcript_path(transcript_path)
            except OSError:
                validated = None
            if validated is None:
                _log(f"WARNING: transcript_path rejected by validator: {transcript_path!r}")
            else:
                valid_transcript = str(validated)

        # Flush. The diary checkpoint is filed before any mine starts, so the
        # mines never hold the palace lock it needs: a queued checkpoint's
        # detached child runs the mines itself after its write, and the daemon
        # serializes its own jobs. Re-mining a transcript ``Stop`` already
        # captured is a near no-op (deterministic convo IDs + ``file_already_mined``
        # short-circuit + upsert). ``reason`` is intentionally not branched on:
        # every clean-exit reason (incl. ``/clear`` / ``resume``) warrants the
        # flush. Order matches ``hook_stop``.
        with _hook_write_routing_context() as routing:
            if routing.blocked:
                _log_hook_write_blocked(routing, "session-end flush")
                _output(_blocked_hook_output(routing))
                return

            result = {}
            if valid_transcript:
                result = _save_diary_direct(
                    valid_transcript,
                    session_id,
                    wing=_project_wing(valid_transcript),
                    toast=toast,
                    agent_name=_diary_agent_for_harness(harness),
                    hook_event="session-end",
                )
            if not result.get("checkpoint_queued"):
                if valid_transcript:
                    _ingest_transcript(valid_transcript)
                _maybe_auto_ingest()

        _output({})
    finally:
        _clear_session_last_save(session_id)
        _clear_transcript_cursor(transcript_path)


def hook_precompact(data: dict, harness: str):
    """Precompact hook: mine transcript synchronously, then allow compaction.

    Respects the ``hooks.auto_save`` config toggle — when disabled, returns
    immediately without mining.
    """
    if not _palace_root_exists():
        _output({})
        return
    parsed = _parse_harness_input(data, harness)
    session_id = parsed["session_id"]
    transcript_path = parsed["transcript_path"]

    # Respect auto_save config toggle (clean opt-out)
    if not MempalaceConfig().hooks_auto_save:
        _output({})
        return

    _log(f"PRE-COMPACT triggered for session {session_id}")

    with _hook_write_routing_context() as routing:
        if routing.blocked:
            _log_hook_write_blocked(routing, "precompact flush")
            _output(_blocked_hook_output(routing))
            return

        # Capture tool output via our normalize path before compaction loses it
        if transcript_path:
            _ingest_transcript(transcript_path)

        # Mine MEMPAL_DIR synchronously so project data lands before
        # compaction proceeds. Transcript convos were already kicked off
        # above via _ingest_transcript.
        _mine_sync()

    _output({})


def run_hook(hook_name: str, harness: str):
    """Main entry point: read stdin JSON, dispatch to hook handler."""
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        _log("WARNING: Failed to parse stdin JSON, proceeding with empty data")
        data = {}

    hooks = {
        "session-start": hook_session_start,
        "stop": hook_stop,
        "session-end": hook_session_end,
        "precompact": hook_precompact,
    }

    handler = hooks.get(hook_name)
    if handler is None:
        print(f"Unknown hook: {hook_name}", file=sys.stderr)
        sys.exit(1)

    handler(data, harness)
