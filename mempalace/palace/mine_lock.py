# Loaded into mempalace.palace via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.palace":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.palace")


@contextlib.contextmanager
def mine_lock(source_file: str):
    """Cross-platform file lock for mine operations.

    Prevents multiple agents from mining the same file simultaneously,
    which causes duplicate drawers when the delete+insert cycle interleaves.
    """
    _maybe_reap_stale_mine_locks()
    lock_path = _mine_lock_path(source_file)
    lf = _acquire_mine_lock_file(lock_path)
    try:
        yield
    finally:
        try:
            _unlock_mine_lock_file(lf)
        except Exception:
            logger.debug("Mine-lock release failed", exc_info=True)
        try:
            lf.close()
        except Exception:
            logger.debug("Mine-lock close failed", exc_info=True)
        _cleanup_mine_lock_file(lock_path)


def _mine_lock_path(source_file: str) -> str:
    lock_dir = paths.lock_dir()
    os.makedirs(lock_dir, exist_ok=True)
    return os.path.join(lock_dir, hashlib.sha256(source_file.encode()).hexdigest()[:16] + ".lock")


# Windows refuses to open a file whose delete is still pending (another
# process's cleanup removed it while a handle was open), for a moment.
_WINDOWS_OPEN_RETRY_SECONDS = 1.0
# What msvcrt.locking raises while another process holds the byte.
_WINDOWS_LOCK_BUSY_ERRNOS = (13, 36)  # EACCES, EDEADLOCK


def _open_mine_lock_file(lock_path: str, *, create: bool):
    flags = os.O_RDWR
    if create:
        flags |= os.O_CREAT
    deadline = time.monotonic() + _WINDOWS_OPEN_RETRY_SECONDS
    while True:
        try:
            fd = os.open(lock_path, flags, 0o600)
            break
        except PermissionError:
            if (
                os.name != "nt"
                or time.monotonic() >= deadline
                or _permission_error_is_lasting(lock_path)
            ):
                raise
            time.sleep(0.01)
    return os.fdopen(fd, "r+b")


def _permission_error_is_lasting(lock_path: str) -> bool:
    # A directory or a read-only file at the lock path will not settle; a file
    # another process is opening or deleting will, so it is worth waiting out.
    # Judge from one stat: while a delete is under way, exists() can still see
    # the name while access() fails, which read as "read-only" and gave up on
    # an error that cleared a few milliseconds later.
    try:
        st = os.stat(lock_path)
    except OSError:
        return False
    if stat.S_ISDIR(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY)


def _lock_mine_lock_file(lock_file, *, blocking: bool) -> bool:
    lock_file.seek(0)
    if os.name == "nt":
        import msvcrt

        if not blocking:
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            return True
        # LK_LOCK gives up after ten one-second tries; a blocking lock must wait.
        while True:
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError as exc:
                if exc.errno not in _WINDOWS_LOCK_BUSY_ERRNOS:
                    raise
                time.sleep(0.05)

    import fcntl

    flags = fcntl.LOCK_EX
    if not blocking:
        flags |= fcntl.LOCK_NB
    try:
        fcntl.flock(lock_file, flags)
    except BlockingIOError:
        if not blocking:
            return False
        raise
    return True


def _unlock_mine_lock_file(lock_file) -> None:
    lock_file.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(lock_file, fcntl.LOCK_UN)


def _mine_lock_file_is_current(lock_file, lock_path: str) -> bool:
    """Return whether ``lock_file`` is still the inode reached by ``lock_path``.

    POSIX advisory locks attach to the opened inode, not the pathname. If a
    lock file is unlinked while a contender is waiting, that contender can later
    acquire a lock on an inode no new process will use. We reject that stale
    handle and retry on the current pathname.
    """
    if os.name == "nt":
        return True
    try:
        path_stat = os.stat(lock_path)
        file_stat = os.fstat(lock_file.fileno())
    except OSError:
        return False
    return (path_stat.st_dev, path_stat.st_ino) == (file_stat.st_dev, file_stat.st_ino)


def _acquire_open_mine_lock_file(lock_file, lock_path: str) -> bool:
    """Acquire ``lock_file`` and return False if cleanup made it stale."""
    _lock_mine_lock_file(lock_file, blocking=True)
    if _mine_lock_file_is_current(lock_file, lock_path):
        return True
    try:
        _unlock_mine_lock_file(lock_file)
    except Exception:
        logger.debug("Mine-lock stale-handle release failed", exc_info=True)
    return False


def _acquire_mine_lock_file(lock_path: str):
    while True:
        lf = _open_mine_lock_file(lock_path, create=True)
        try:
            if _acquire_open_mine_lock_file(lf, lock_path):
                return lf
        except Exception:
            lf.close()
            raise
        lf.close()


def _cleanup_mine_lock_file(lock_path: str) -> None:
    """Best-effort removal that preserves flock rendezvous semantics.

    A plain ``os.remove(lock_path)`` after closing the critical-section lock is
    unsafe on POSIX: a waiter may already be blocked on the old inode while a
    later process creates and locks a new inode at the same pathname. Instead,
    cleanup briefly re-acquires the current file nonblocking. If it wins, it can
    unlink that inode as cleanup-only work; waiters on the old inode will detect
    the stale handle after waking and retry on the current path.
    """
    try:
        lf = _open_mine_lock_file(lock_path, create=False)
    except FileNotFoundError:
        return
    except OSError:
        logger.debug("Mine-lock cleanup open failed for %s", lock_path, exc_info=True)
        return

    acquired = False
    closed = False
    try:
        try:
            acquired = _lock_mine_lock_file(lf, blocking=False)
        except OSError:
            logger.debug("Mine-lock cleanup acquire failed for %s", lock_path, exc_info=True)
            return
        if not acquired:
            return
        if not _mine_lock_file_is_current(lf, lock_path):
            return

        if os.name == "nt":
            # Windows generally cannot unlink an open locked file. Release and
            # close first; if another process opens the file in the gap,
            # os.remove should fail and we leave the rendezvous file in place.
            try:
                _unlock_mine_lock_file(lf)
            except Exception:
                logger.debug("Mine-lock cleanup release failed", exc_info=True)
                acquired = False
                return
            acquired = False
            lf.close()
            closed = True
            try:
                os.remove(lock_path)
            except OSError:
                pass
            return

        try:
            os.remove(lock_path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug("Mine-lock cleanup remove failed for %s", lock_path, exc_info=True)
    finally:
        if not closed:
            if acquired:
                try:
                    _unlock_mine_lock_file(lf)
                except Exception:
                    logger.debug("Mine-lock cleanup release failed", exc_info=True)
            lf.close()


def reap_stale_mine_locks(*, min_age_seconds: int = 3600) -> tuple[int, int]:
    """Best-effort garbage collection for orphaned per-source-file mine locks.

    ``_cleanup_mine_lock_file`` reclaims a lock file correctly on the happy
    path (see its docstring) — but only for the *specific* lock a
    :func:`mine_lock` context manager just released. A process that dies
    before reaching its own ``finally`` block (killed, crashed, force-quit,
    host reboot) never runs that cleanup, and nothing else in this codebase
    later revisits that lock file. Locks in ``~/.mempalace/locks/`` can
    accumulate unboundedly over time as a result — one long-lived
    installation was found with 5,636 stale entries, the oldest several
    months old, none held by any live process (confirmed via ``lsof``).

    This reuses :func:`_cleanup_mine_lock_file` itself for the actual
    removal — same nonblocking-flock-reacquire safety mechanism, same
    Windows/POSIX handling, no duplicated locking logic. A lock is only
    ever removed after *this* process re-acquires it, so anything
    genuinely held by a live process is left untouched regardless of
    ``min_age_seconds``. ``min_age_seconds`` is a courtesy throttle only —
    it avoids racing a lock that was *just* released and may still be
    mid-rendezvous with a waiter on the same pathname; it is not a
    substitute for the flock check, which is what actually makes removal
    safe.

    Skips ``mine_palace_*.lock`` files — those belong to the newer
    palace-level :func:`mine_palace_lock` and have their own
    lifecycle/holder tracking; this targets only the per-source-file locks
    :func:`mine_lock` creates via :func:`_mine_lock_path`.

    Returns ``(reaped, skipped)`` counts, for logging/testing — callers
    don't need to act on them.
    """
    lock_dir = paths.lock_dir()
    try:
        entries = os.listdir(lock_dir)
    except OSError:
        return 0, 0

    now = time.time()
    reaped = 0
    skipped = 0
    for name in entries:
        if not name.endswith(".lock") or name.startswith("mine_palace_"):
            continue
        lock_path = os.path.join(lock_dir, name)
        try:
            if now - os.path.getmtime(lock_path) < min_age_seconds:
                continue
        except OSError:
            continue
        _cleanup_mine_lock_file(lock_path)
        if os.path.exists(lock_path):
            skipped += 1
        else:
            reaped += 1
    return reaped, skipped


_LOCK_REAP_INTERVAL_SECONDS = 900  # 15 minutes between opportunistic sweeps


def _maybe_reap_stale_mine_locks() -> None:
    """Throttled, opportunistic call site for :func:`reap_stale_mine_locks`.

    Runs at most once per ``_LOCK_REAP_INTERVAL_SECONDS``, piggybacking on
    the natural cadence of mine operations rather than requiring a
    background thread, a scheduled task, or any new CLI surface. Failures
    are swallowed — lock maintenance must never be allowed to break an
    actual mine.
    """
    lock_dir = paths.lock_dir()
    marker = os.path.join(lock_dir, ".last_reap")
    try:
        if (
            os.path.exists(marker)
            and time.time() - os.path.getmtime(marker) < _LOCK_REAP_INTERVAL_SECONDS
        ):
            return
        os.makedirs(lock_dir, exist_ok=True)
        open(marker, "a").close()
        os.utime(marker, None)
        reap_stale_mine_locks()
    except Exception:
        logger.debug("Opportunistic mine-lock reap failed", exc_info=True)


# Set per thread by a host that runs a whole mine behind its own lock (the HTTP
# hub holds its exclusive request lock) and can let other requests through
# between files instead of making them wait for the entire mine.
_MINE_YIELD = threading.local()

# Process-wide, unlike the hooks above: the thread that reads it is not mining.
_last_mine_progress = float("-inf")


@contextlib.contextmanager
def mine_yield_hook(fn, *, readers_fn=None):
    """Install file-boundary and optional CPU-only reader handoff hooks."""
    previous = getattr(_MINE_YIELD, "fn", None)
    previous_readers = getattr(_MINE_YIELD, "readers_fn", None)
    _MINE_YIELD.fn = fn
    _MINE_YIELD.readers_fn = readers_fn
    try:
        yield
    finally:
        _MINE_YIELD.fn = previous
        _MINE_YIELD.readers_fn = previous_readers


def mine_yield_point() -> bool:
    """Mark a file boundary in a mine.

    No file is half-written and no per-file lock is held here, so a host that
    serializes the mine may briefly hand its lock to waiting requests. Without
    :func:`mine_yield_hook` active in this thread it only records the progress
    :func:`last_mine_progress` reports.

    Returns True when the hook let other requests run. A request in that
    window may have closed the palace backend (the hub's search retry after a
    transient index error resets the Chroma caches), so the miner must reopen
    the collections it holds before writing again.
    """
    global _last_mine_progress
    _last_mine_progress = time.monotonic()
    fn = getattr(_MINE_YIELD, "fn", None)
    if fn is None:
        return False
    return bool(fn())


def last_mine_progress() -> float:
    """When a mine in this process last passed a file boundary, in monotonic seconds.

    Minus infinity when none has. The MCP server's idle watchdog reads it, because
    a mine can run for hours without another request arriving.
    """
    return _last_mine_progress


def mine_yield_readers_point() -> bool:
    """Let queued Hub readers run during CPU work after a backend snapshot.

    Unlike a file-boundary handoff, no other mutation may enter. This is a
    no-op for CLI mines and outside an HTTP mine_yield_hook context.
    """
    fn = getattr(_MINE_YIELD, "readers_fn", None)
    return bool(fn()) if fn is not None else False
