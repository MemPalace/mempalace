from __future__ import annotations

import multiprocessing
import os
import time
from pathlib import Path

import pytest

import mempalace.palace as palace_module
from mempalace.palace import (
    _lock_mine_lock_file,
    _mine_lock_path,
    _open_mine_lock_file,
    _unlock_mine_lock_file,
    mine_lock,
)


def _set_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


def _wait_for_path(path: Path, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.01)
    return path.exists()


def _assert_path_absent_for(path: Path, duration: float = 0.5) -> None:
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        assert not path.exists(), "waiter entered while replacement lock was held"
        time.sleep(0.01)
    assert not path.exists(), "waiter entered while replacement lock was held"


def _stale_waiter_target(
    lock_path: str,
    source_file: str,
    opened_flag: str,
    entered_flag: str,
    release_flag: str,
    result_q,
) -> None:
    try:
        from mempalace.palace import (
            _acquire_open_mine_lock_file as acquire_open,
            _open_mine_lock_file as open_lock,
            _unlock_mine_lock_file as unlock_file,
            mine_lock as public_mine_lock,
        )

        lf = open_lock(lock_path, create=True)
        Path(opened_flag).touch()
        current = acquire_open(lf, lock_path)
        result_q.put(("first-acquire-current", current))
        if current:
            Path(entered_flag).touch()
            _wait_for_path(Path(release_flag))
            unlock_file(lf)
            lf.close()
            result_q.put(("done", True))
            return

        lf.close()
        result_q.put(("retrying", True))
        with public_mine_lock(source_file):
            Path(entered_flag).touch()
            _wait_for_path(Path(release_flag))
        result_q.put(("done", True))
    except BaseException as exc:  # pragma: no cover - surfaced through queue
        result_q.put(("error", repr(exc)))


def test_mine_lock_removes_uncontended_lock_file(tmp_path, monkeypatch):
    _set_home(monkeypatch, tmp_path)
    source_file = str(tmp_path / "source.txt")
    lock_path = Path(_mine_lock_path(source_file))

    with mine_lock(source_file):
        assert lock_path.exists()

    assert not lock_path.exists()

    with mine_lock(source_file):
        assert lock_path.exists()

    assert not lock_path.exists()


def test_mine_lock_close_failure_still_runs_cleanup(monkeypatch):
    events = []

    class FakeLock:
        def close(self):
            events.append("close")
            raise OSError("close failed")

    fake_lock = FakeLock()
    monkeypatch.setattr(palace_module, "_mine_lock_path", lambda source_file: "source.lock")
    monkeypatch.setattr(palace_module, "_acquire_mine_lock_file", lambda lock_path: fake_lock)
    monkeypatch.setattr(
        palace_module, "_unlock_mine_lock_file", lambda lock_file: events.append("unlock")
    )
    monkeypatch.setattr(
        palace_module,
        "_cleanup_mine_lock_file",
        lambda lock_path: events.append(("cleanup", lock_path)),
    )

    with palace_module.mine_lock("source.txt"):
        events.append("body")

    assert events == ["body", "unlock", "close", ("cleanup", "source.lock")]


def test_windows_cleanup_release_failure_does_not_retry_unlock(monkeypatch):
    events = []

    class FakeLock:
        def close(self):
            events.append("close")

    fake_lock = FakeLock()

    monkeypatch.setattr(palace_module.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        palace_module, "_open_mine_lock_file", lambda lock_path, *, create: fake_lock
    )
    monkeypatch.setattr(palace_module, "_lock_mine_lock_file", lambda lock_file, *, blocking: True)
    monkeypatch.setattr(
        palace_module, "_mine_lock_file_is_current", lambda lock_file, lock_path: True
    )

    def fail_unlock(lock_file):
        events.append("unlock")
        raise OSError("unlock failed")

    monkeypatch.setattr(palace_module, "_unlock_mine_lock_file", fail_unlock)

    palace_module._cleanup_mine_lock_file("source.lock")

    assert events == ["unlock", "close"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX inode replacement regression")
def test_mine_lock_retries_when_waiter_wakes_on_unlinked_inode(tmp_path, monkeypatch):
    """A waiter on an unlinked lock inode must not enter the critical section.

    This models the race from issue #1800: process A removes the path after
    release while process B was already waiting on the old inode and process C
    has locked a replacement path. B must reject the stale inode and retry.
    """
    _set_home(monkeypatch, tmp_path)
    source_file = str(tmp_path / "source.txt")
    lock_path = Path(_mine_lock_path(source_file))

    old_lf = _open_mine_lock_file(str(lock_path), create=True)
    replacement_lf = None
    child = None
    try:
        assert _lock_mine_lock_file(old_lf, blocking=False)

        opened_flag = tmp_path / "opened"
        entered_flag = tmp_path / "entered"
        release_flag = tmp_path / "release"
        ctx = multiprocessing.get_context("spawn")
        result_q = ctx.Queue()
        child = ctx.Process(
            target=_stale_waiter_target,
            args=(
                str(lock_path),
                source_file,
                str(opened_flag),
                str(entered_flag),
                str(release_flag),
                result_q,
            ),
        )
        child.start()
        assert _wait_for_path(opened_flag), "waiter did not open the original lock file"

        os.remove(lock_path)
        replacement_lf = _open_mine_lock_file(str(lock_path), create=True)
        assert _lock_mine_lock_file(replacement_lf, blocking=False)

        _unlock_mine_lock_file(old_lf)
        old_lf.close()
        old_lf = None

        assert result_q.get(timeout=10) == ("first-acquire-current", False)
        assert result_q.get(timeout=10) == ("retrying", True)
        _assert_path_absent_for(entered_flag)

        _unlock_mine_lock_file(replacement_lf)
        replacement_lf.close()
        replacement_lf = None

        assert _wait_for_path(entered_flag), "waiter did not retry on the replacement path"
        release_flag.touch()
        assert result_q.get(timeout=10) == ("done", True)
        child.join(timeout=10)
        assert child.exitcode == 0
        assert not lock_path.exists()
    finally:
        if child is not None and child.is_alive():
            child.terminate()
            child.join(timeout=5)
        if replacement_lf is not None:
            try:
                _unlock_mine_lock_file(replacement_lf)
            except Exception:
                pass
            replacement_lf.close()
        if old_lf is not None:
            try:
                _unlock_mine_lock_file(old_lf)
            except Exception:
                pass
            old_lf.close()


windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows lock semantics")


@windows_only
def test_windows_open_retries_a_lock_file_whose_delete_is_pending(tmp_path, monkeypatch):
    # Another process's cleanup can remove the lock file while a handle is still
    # open; Windows then refuses opens with PermissionError until it settles.
    lock_path = str(tmp_path / "pending.lock")
    real_open = os.open
    refusals = {"left": 3}

    def pending_delete_open(path, flags, mode=0o777):
        if path == lock_path and refusals["left"]:
            refusals["left"] -= 1
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", pending_delete_open)
    lf = _open_mine_lock_file(lock_path, create=True)
    try:
        assert refusals["left"] == 0
    finally:
        lf.close()


@windows_only
def test_windows_open_retries_while_a_delete_makes_access_fail(tmp_path, monkeypatch):
    # While another process deletes the lock file, the name can still exist
    # and os.access can fail on it for a moment. That is not a read-only file:
    # the open must keep retrying instead of raising.
    lock_path = tmp_path / "deleting.lock"
    lock_path.write_bytes(b"")
    real_open = os.open
    refusals = {"left": 3}

    def open_during_delete(path, flags, mode=0o777):
        if path == str(lock_path) and refusals["left"]:
            refusals["left"] -= 1
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", open_during_delete)
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: False)
    lf = _open_mine_lock_file(str(lock_path), create=True)
    try:
        assert refusals["left"] == 0
    finally:
        lf.close()


@windows_only
def test_windows_open_retries_while_the_lock_file_cannot_be_statted(tmp_path, monkeypatch):
    lock_path = str(tmp_path / "vanishing.lock")
    real_open = os.open
    real_stat = os.stat
    refusals = {"left": 2}

    def refused(path, flags, mode=0o777):
        if path == lock_path and refusals["left"]:
            refusals["left"] -= 1
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, flags, mode)

    def stat_mid_delete(path, *args, **kwargs):
        if os.fspath(path) == lock_path and refusals["left"]:
            raise PermissionError(13, "Access is denied", path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refused)
    monkeypatch.setattr(os, "stat", stat_mid_delete)
    lf = _open_mine_lock_file(lock_path, create=True)
    try:
        assert refusals["left"] == 0
    finally:
        lf.close()


@windows_only
def test_windows_open_gives_up_on_a_lasting_permission_error(tmp_path, monkeypatch):
    lock_path = str(tmp_path / "denied.lock")

    def always_denied(path, flags, mode=0o777):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(os, "open", always_denied)
    monkeypatch.setattr(palace_module, "_WINDOWS_OPEN_RETRY_SECONDS", 0.05)
    with pytest.raises(PermissionError):
        _open_mine_lock_file(lock_path, create=True)


@windows_only
def test_windows_blocking_lock_waits_past_lk_locks_ten_tries(tmp_path, monkeypatch):
    import msvcrt

    calls = {"n": 0}

    def busy_then_free(fd, mode, nbytes):
        calls["n"] += 1
        if calls["n"] <= 12:
            raise OSError(13, "Permission denied")

    monkeypatch.setattr(msvcrt, "locking", busy_then_free)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    with open(tmp_path / "busy.lock", "w+b") as lf:
        assert _lock_mine_lock_file(lf, blocking=True) is True
    assert calls["n"] == 13


@windows_only
def test_windows_blocking_lock_raises_on_a_non_contention_error(tmp_path, monkeypatch):
    import errno
    import msvcrt

    def bad_descriptor(fd, mode, nbytes):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(msvcrt, "locking", bad_descriptor)
    with open(tmp_path / "bad.lock", "w+b") as lf:
        with pytest.raises(OSError):
            _lock_mine_lock_file(lf, blocking=True)


@windows_only
def test_windows_open_fails_fast_on_a_directory_at_the_lock_path(tmp_path):
    lock_path = tmp_path / "dir.lock"
    lock_path.mkdir()
    started = time.monotonic()
    with pytest.raises(PermissionError):
        _open_mine_lock_file(str(lock_path), create=True)
    assert time.monotonic() - started < 0.5


@windows_only
def test_windows_open_fails_fast_on_a_read_only_lock_file(tmp_path):
    import stat

    lock_path = tmp_path / "ro.lock"
    lock_path.write_bytes(b"")
    os.chmod(lock_path, stat.S_IREAD)
    try:
        started = time.monotonic()
        with pytest.raises(PermissionError):
            _open_mine_lock_file(str(lock_path), create=True)
        assert time.monotonic() - started < 0.5
    finally:
        os.chmod(lock_path, stat.S_IREAD | stat.S_IWRITE)
