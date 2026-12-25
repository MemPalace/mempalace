"""Kernel ownership across live ageing, owner death and competing successors.

Exercise the OS lock on both POSIX and Windows, not native HNSW recovery.
All children and lock files belong to this disposable fixture.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mempalace import paths
from mempalace.palace import _palace_side_lock_path

_WORKER = r"""
import os
import sys
import time
from pathlib import Path
from mempalace.palace import MineAlreadyRunning, mine_palace_lock

palace, gate, result = map(Path, sys.argv[1:])
abort = result.with_suffix('.abort')
def report(value):
    temporary = result.with_suffix('.tmp')
    temporary.write_text(value)
    temporary.replace(result)
deadline = time.monotonic() + 10
while not gate.exists():
    if abort.exists():
        os._exit(23)
    if time.monotonic() > deadline:
        raise RuntimeError('fixture gate did not open')
    time.sleep(0.01)
try:
    with mine_palace_lock(str(palace)):
        report('held:' + str(os.getpid()))
        # select() on pipes is not portable to Windows.
        release = result.with_suffix('.release')
        deadline = time.monotonic() + 30
        while not release.exists():
            if abort.exists():
                # Deliberately bypass Python/context cleanup in the actual owner,
                # including when a Windows venv launcher is its parent.
                os._exit(23)
            if time.monotonic() > deadline:
                raise RuntimeError('fixture release did not arrive')
            time.sleep(0.01)
except MineAlreadyRunning as exc:
    report('busy:' + str(exc.holder_pid))
"""


def test_live_old_holder_is_not_stolen_and_dead_holder_has_one_successor(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    palace = tmp_path / "palace"
    gate = tmp_path / "gate"
    gate.touch()
    processes = []

    def start(name, start_gate=gate):
        result = tmp_path / name
        process = subprocess.Popen(
            [sys.executable, "-c", _WORKER, str(palace), str(start_gate), str(result)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        processes.append((process, result))
        return process, result

    def published(result):
        try:
            return result.read_text()
        except (FileNotFoundError, PermissionError):
            # Not there yet. Windows refuses to open a file that is being renamed.
            return ""

    def outcome(process, result):
        deadline = time.monotonic() + 10
        while True:
            value = published(result)
            if value:
                return value
            if process.poll() is not None:
                # A result can be published between the first check and exit.
                value = published(result)
                if value:
                    return value
                pytest.fail(process.stderr.read().decode() or "worker exited without result")
            assert time.monotonic() < deadline, "worker did not report lock outcome"
            time.sleep(0.01)

    try:
        holder, held = start("first")
        first_outcome = outcome(holder, held)
        assert first_outcome.startswith("held:"), first_outcome
        owner_pid = int(first_outcome.split(":", 1)[1])
        assert owner_pid > 0
        lock_path = Path(_palace_side_lock_path(str(palace)))
        original = lock_path.stat()
        # An arbitrarily old filename is not evidence that its live owner is dead.
        old = time.time() - 30 * 24 * 3600
        os.utime(lock_path, (old, old))
        for legacy in Path(paths.lock_dir()).glob("mine_palace_*.lock"):
            os.utime(legacy, (old, old))
        contender, refused = start("live-contender")
        assert outcome(contender, refused) == f"busy:{owner_pid}"
        assert contender.wait(timeout=5) == 0
        assert holder.poll() is None

        # The actual interpreter exits abruptly while still holding the lock.
        # No unlink/replacement or context-manager cleanup grants ownership.
        held.with_suffix(".abort").touch()
        assert holder.wait(timeout=5) == 23
        race_gate = tmp_path / "successor-gate"
        successors = [start("successor-a", race_gate), start("successor-b", race_gate)]
        race_gate.touch()
        results = [outcome(process, result) for process, result in successors]
        held_indices = [i for i, value in enumerate(results) if value.startswith("held:")]
        assert len(held_indices) == 1, results
        winner, result = successors[held_indices[0]]
        # Refusal proves kernel contention. The best-effort diagnostic PID
        # can still name the dead predecessor before the winner rewrites it.
        assert sum(value.startswith("busy:") for value in results) == 1, results
        current = lock_path.stat()
        assert (current.st_dev, current.st_ino) == (original.st_dev, original.st_ino)
        assert winner.poll() is None
        result.with_suffix(".release").touch()
        for process, _ in successors:
            assert process.wait(timeout=5) == 0
    finally:
        cleanup_errors = []
        # Ask every owned interpreter to stop before waiting for any launcher.
        for process, result in processes:
            try:
                if process.poll() is None:
                    result.with_suffix(".abort").touch()
            except OSError as exc:
                cleanup_errors.append(str(exc))
        for process, _ in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    cleanup_errors.append(str(exc))
            except OSError as exc:
                cleanup_errors.append(str(exc))
            finally:
                try:
                    process.stderr.close()
                except OSError as exc:
                    cleanup_errors.append(str(exc))
        if cleanup_errors:
            pytest.fail("owned worker cleanup failed: " + "; ".join(cleanup_errors))
