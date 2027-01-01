# Loaded into mempalace.palace via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.palace":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.palace")


class MineAlreadyRunning(RuntimeError):
    """Raised when another `mempalace mine` already holds the per-palace lock.

    ``holder_pid`` is the PID the holder recorded in the lock file, or None
    when it recorded none. It is a diagnostic read at refusal time, not proof
    the process is still alive or still holds the lock.
    """

    def __init__(self, *args, holder_pid: Optional[int] = None) -> None:
        super().__init__(*args)
        self.holder_pid = holder_pid


class MineFileErrors(RuntimeError):
    """Raised at the end of a mine when one or more files could not be filed.

    The mine finished its loop and printed its summary. Each failed file kept
    whatever drawers it had and is retried by the next mine, but the run is
    not a success, and no caller may report it as one.
    """

    def __init__(self, failed_files: list[str], total_files: int) -> None:
        if not failed_files:
            raise ValueError("MineFileErrors requires at least one failed file")
        super().__init__(
            f"{len(failed_files)} of {total_files} file(s) failed to mine; "
            "per-file errors went to stderr (the server's stderr over MCP, the "
            "terminal on the CLI), and the next mine retries them"
        )
        self.failed_files: tuple[str, ...] = tuple(failed_files)
        self.total_files = total_files


def print_files_failed(failed_files: list) -> None:
    """Add the failed-file count to a mine summary; nothing when none failed."""
    if failed_files:
        print(
            f"  Files failed: {len(failed_files)} (not mined; per-file errors went to "
            "stderr, retried on the next mine)"
        )


def raise_if_files_failed(failed_files: list, total_files: int) -> None:
    """End a mine that could not file every file with :class:`MineFileErrors`."""
    if failed_files:
        raise MineFileErrors(failed_files, total_files)


class MineValidationError(RuntimeError):
    """Raised at end of mine when PRAGMA quick_check on the palace reports errors."""

    def __init__(self, palace_path: str, errors: list[str]) -> None:
        if not errors:
            raise ValueError("MineValidationError requires at least one error string")
        if not palace_path:
            raise ValueError("MineValidationError requires a non-empty palace_path")
        # Name the SQLite that produced the verdict: a build that cannot detect a given FTS5
        # fault reports the same "clean" as one that can. The CLI handler
        # renders the abort banner, which carries the version; the MCP `mine`
        # tool and the daemon's job runner render this message instead, so it
        # belongs in the message.
        from ..integrity_check import all_unverified

        # True when the check never produced a verdict (its child process
        # could not run or answer): not evidence of damage.
        self.unverified = all_unverified(errors)
        if self.unverified:
            message = (
                f"post-mine integrity check could not run, palace not verified: {errors[0]}; "
                "re-run `mempalace integrity-check`"
            )
        else:
            message = (
                f"FTS5/SQLite quick_check failed: {len(errors)} issue(s) "
                f"(SQLite {sqlite3.sqlite_version})"
            )
        super().__init__(message)
        self.palace_path = palace_path
        # Freeze the forensic snapshot so handlers cannot mutate it.
        self.errors: tuple[str, ...] = tuple(errors)


def _validate_palace_fts5_after_mine(
    palace_path: str, *, writes_since: Optional[int] = None
) -> None:
    """Raise MineValidationError if the post-mine integrity check fails.

    ``writes_since`` is :func:`palace_write_serial` read before the mine's
    first write. A no-op mine skips validation unless a crash marker
    requires recovery. ``None`` always checks, and always runs the full check, since there is
    no journal baseline to scope it to.

    The check itself (:func:`mempalace.integrity_check.check_after_mine`) runs
    in a child process. By default it scans only the rows this mine wrote and
    quick_checks ``embeddings`` / ``embedding_metadata``; the whole-database
    ``PRAGMA quick_check`` runs when it is due (unclean exit, interval,
    config, or a failed scoped check). That module's docstring says exactly
    what the scoped check catches and what it leaves to the full one.

    An isolated FTS5 inverted-index corruption (the common case after a
    killed-mid-write mine) is auto-healed in place first via the same
    `maybe_autoheal_fts5_index` rebuild `cmd_repair` already runs as its own
    preflight step — so a normal `mine` self-heals the recoverable case
    instead of forcing the operator to run `mempalace repair` by hand for a
    derived index. Nothing re-files afterwards on this path, so the heal is the
    last word here: it checks the content table against `embedding_metadata`
    before rebuilding from it, and declines when it cannot.
    """
    from ..integrity_check import check_after_mine, unclean_exit_seen

    if (
        writes_since is not None
        and palace_write_serial() == writes_since
        and not unclean_exit_seen(palace_path)
    ):
        return
    if resolve_backend_name(palace_path) != "chroma":
        return

    from ..backends.chroma import chroma_written_ids_since

    ids = None if writes_since is None else chroma_written_ids_since(writes_since)
    errors = check_after_mine(
        palace_path, ids, heal=lambda found: _heal_after_mine(palace_path, found)
    )
    if errors:
        raise MineValidationError(palace_path, errors)


def _heal_after_mine(palace_path: str, errors: list[str]) -> list[str]:
    """Try the FTS5 auto-heal on a failed full check; return what remains."""
    # Defer-import: keeps the repair module graph out of mine's hot import path.
    from ..integrity_check import run_locked_heal
    from ..repair import _close_chroma_handles, _errors_are_isolated_fts5, maybe_autoheal_fts5_index

    # Drop cached Chroma handles before the child modifies the index.
    # Only when the heal will act: a declined heal writes nothing, and closing
    # throws away the writer's loaded index for no gain.
    if _errors_are_isolated_fts5(errors):
        _close_chroma_handles(palace_path, backend=_DEFAULT_BACKEND)
    # Not the default print: this runs inside the MCP server process too
    # (mcp_server.tool_mine -> miner.mine), where stdout is the JSON-RPC
    # transport -- a stray print() here would corrupt the protocol stream
    # and crash the connection.
    #
    # warning, not info: this module logs through the `mempalace.palace`
    # logger, which sets no level of its own, and nothing configures logging
    # on the `mempalace mine` path -- so root keeps its default and info
    # records are dropped. Every message this call can emit describes a palace whose
    # quick_check already failed -- a rebuild being attempted, refused, or
    # completed against the operator's data -- so warning is both the level
    # that survives and the level that fits.
    return maybe_autoheal_fts5_index(
        palace_path, errors, progress=logger.warning, run_locked=run_locked_heal
    )


def palace_write_serial() -> int:
    """A counter that moves whenever this process writes to a Chroma palace.

    A miner reads it before its first write and hands it to
    :func:`_validate_palace_fts5_after_mine` as ``writes_since``.
    """
    from ..backends.chroma import chroma_write_serial

    return chroma_write_serial()


# Process-wide record of palaces this PROCESS already holds the lock for. Used
# by `mine_palace_lock` to short-circuit re-entrant acquisition from the same
# process (e.g. miner.mine() acquires the outer lock then calls
# ChromaCollection.upsert which now also tries to acquire). Without this guard
# the inner call would block on its own outer flock (Linux fcntl locks are per
# open file description, so a second open of the lock file from the same process
# is a distinct lock and self-conflicts / EWOULDBLOCKs).
#
# This MUST be process-wide, not thread-local: the MCP HTTP transport
# (ThreadingHTTPServer) acquires the long-lived writer-lease on one thread
# (`mcp_server._acquire_mcp_writer_lock`) but dispatches each write request on a
# different worker thread. A thread-local guard makes those handlers fail to see
# the process-held lease, re-acquire the flock, and self-conflict
# ("palace ... is held by PID <self>"). flock is per-process and HTTP writes are
# serialized by ``_HTTP_REQUEST_LOCK``'s exclusive side, so the process is the
# correct re-entrancy boundary even though palace reads may overlap.
#
# The holder set is tagged with ``pid`` so that a forked child does NOT inherit
# re-entrant credit from its parent: the OS-level flock IS NOT inherited as a
# "we hold it" semantically — the child must reacquire. The pid check clears
# stale state so a forked child correctly hits the fcntl path. Access is guarded
# by ``_palace_lock_guard`` because the set is now shared across threads.
#
# Fork safety: ``_palace_lock_guard`` is a real ``threading.Lock``, so a child
# forked while another thread held it would inherit it locked (the holder thread
# does not exist in the child) and deadlock on the next acquire. An at-fork
# handler (registered below) replaces the guard with a fresh unlocked lock and
# clears state in the child, which must reacquire the flock anyway.
_palace_lock_guard = threading.Lock()
_palace_lock_pid = None
_palace_lock_keys = set()


def _reset_palace_lock_state_after_fork() -> None:
    """Reset lock state in a forked child to avoid an inherited-locked deadlock."""
    global _palace_lock_guard, _palace_lock_pid, _palace_lock_keys
    _palace_lock_guard = threading.Lock()
    _palace_lock_keys = set()
    _palace_lock_pid = os.getpid()


# Availability: Unix (no-op elsewhere — Windows has no fork()).
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_palace_lock_state_after_fork)


def _holder_keys_locked():
    """Return the process-wide held-key set, refreshing after fork.

    Caller MUST hold ``_palace_lock_guard``.
    """
    global _palace_lock_pid, _palace_lock_keys
    current_pid = os.getpid()
    if _palace_lock_pid != current_pid:
        _palace_lock_keys = set()
        _palace_lock_pid = current_pid
    return _palace_lock_keys


def _held_by_this_process(lock_key: str) -> bool:
    """Return True if this process already holds ``mine_palace_lock`` for ``lock_key``."""
    with _palace_lock_guard:
        return lock_key in _holder_keys_locked()


def _mark_held(lock_key: str) -> None:
    with _palace_lock_guard:
        _holder_keys_locked().add(lock_key)


def _mark_released(lock_key: str) -> None:
    with _palace_lock_guard:
        _holder_keys_locked().discard(lock_key)


def _format_lock_holder(content: str) -> str:
    """Render a lock-file body as 'PID N (cmdline)' for diagnostic messages."""
    parts = content.split(maxsplit=1)
    if not parts or not parts[0].isdigit():
        return "another writer (identity not recorded)"
    pid = parts[0]
    if len(parts) > 1 and parts[1].strip():
        return f"PID {pid} ({parts[1].strip()})"
    return f"PID {pid}"


# Byte 0 of the lock file is reserved as the OS lock sentinel.
# Holder identity is written from byte 1 onward so contenders can read
# the identity without colliding with byte 0 (Windows msvcrt.locking
# blocks both reads and writes on the locked byte).
_LOCK_SENTINEL_BYTES = 1
# A holder record is a PID and a short command line. The read is capped
# because the lock beside the palace can be any file someone left there.
_LOCK_HOLDER_MAX_BYTES = 4096
_LOCK_HOLDER_PID_RE = re.compile(r"\APID (\d+)\b")


def _lock_holder_pid(holder: str) -> Optional[int]:
    """The PID inside a ``_format_lock_holder`` rendering, or None."""
    match = _LOCK_HOLDER_PID_RE.match(holder)
    return int(match.group(1)) if match else None


def _read_lock_holder(lock_file) -> str:
    """Read the prior holder's identity from the lock-file body, best-effort."""
    try:
        lock_file.seek(_LOCK_SENTINEL_BYTES)
        content = lock_file.read(_LOCK_HOLDER_MAX_BYTES)
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        content = content.strip()
    except OSError:
        return "another writer (identity not recorded)"
    if not content:
        return "another writer (identity not recorded)"
    return _format_lock_holder(content)


def _write_lock_holder(lock_file) -> None:
    """Record this process's identity in the lock-file body. Best-effort.

    Writes from byte 1 onward; byte 0 is the lock sentinel and must not
    be touched after acquire (truncating it on Windows can interact
    badly with the active byte-range lock).
    """
    try:
        ident = f"{os.getpid()} {' '.join(sys.argv[:3])}".strip()
        ident_bytes = ident.encode("utf-8")
        lock_file.seek(_LOCK_SENTINEL_BYTES)
        lock_file.truncate(_LOCK_SENTINEL_BYTES + len(ident_bytes))
        # The lock file is unbuffered, so write until every byte is out.
        view = memoryview(ident_bytes)
        while view:
            written = lock_file.write(view)
            if not written:
                break
            view = view[written:]
        lock_file.flush()
    except (OSError, UnicodeError):
        pass


def _palace_side_lock_path(palace_path: str) -> Optional[str]:
    """Path of the writer lock kept beside the palace, or None if it has none.

    The lock sits next to the palace directory, not inside it. ``migrate``
    swaps the palace directory and ``repair --mode rebuild --in-place``
    renames it, both while holding this lock. A lock file inside would leave
    with the old directory on POSIX, so the new palace at the same path would
    be unguarded, and on Windows its open handle would make the rename fail.
    """
    resolved = paths.canonical_palace_path(palace_path)
    parent, name = os.path.split(resolved)
    if not name:
        return None
    return os.path.join(parent, f".{name}.mempalace.lock")


def _open_lock_file(lock_path: str, mode: int, *, refuse_links: bool = False):
    """Open ``lock_path`` for locking, creating it with ``mode`` if missing.

    The file is opened r+ so the prior holder's identity can be read for
    failure diagnostics and our own written. "w" truncates and erases the
    prior holder. "a+" puts the position at EOF, which on Windows breaks
    ``msvcrt.locking`` (it locks 1 byte at the *current* position, so two
    contenders end up locking different bytes and silently both acquire —
    observed as Windows-CI lock test failures).

    On POSIX a lock beside the palace that this process cannot write (one
    created by another user) is opened read-only instead: ``flock`` locks any open file, so that
    process still contends for the lock, it just records no identity.

    ``refuse_links`` is for the lock beside the palace, which sits in a
    directory MemPalace does not own: the open never follows a symlink and
    refuses anything but a regular file with one link. Otherwise the holder
    record written after locking would overwrite whatever file the name
    pointed at.
    """
    import io
    import stat

    flags = getattr(os, "O_BINARY", 0)
    if refuse_links:
        if os.path.islink(lock_path):
            # Windows has no O_NOFOLLOW; on POSIX the flag below is the guard.
            raise OSError(f"lock file {lock_path} is a symlink")
        # O_NONBLOCK so a FIFO at the name cannot hang the open before the
        # regular-file check below rejects it.
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    # Each os.open is the last statement before the try that closes its fd.
    file_mode = "r+"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | flags, mode)
    except PermissionError:
        # Only the lock beside the palace can belong to another user.
        if os.name == "nt" or not refuse_links:
            raise
        file_mode = "r"
        fd = os.open(lock_path, os.O_RDONLY | flags)
    try:
        if refuse_links:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError(f"lock file {lock_path} is not a regular file with one link")
        # Unbuffered FileIO: it never closes a descriptor it was handed when
        # it fails, so the close below cannot hit a reused descriptor.
        return io.FileIO(fd, file_mode)
    except BaseException:
        os.close(fd)
        raise


def _lock_or_raise(lock_file, resolved: str) -> None:
    """Take the non-blocking lock on byte 0, or raise MineAlreadyRunning."""
    # Lock byte 0 explicitly. msvcrt.locking is byte-position dependent;
    # fcntl.flock is whole-file but the seek is harmless there.
    lock_file.seek(0)
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            holder = _read_lock_holder(lock_file)
            raise MineAlreadyRunning(
                f"palace {resolved} is held by {holder}; "
                "wait for it to finish or stop the holder before retrying",
                holder_pid=_lock_holder_pid(holder),
            ) from exc
    import fcntl

    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        holder = _read_lock_holder(lock_file)
        raise MineAlreadyRunning(
            f"palace {resolved} is held by {holder}; "
            "wait for it to finish or stop the holder before retrying",
            holder_pid=_lock_holder_pid(holder),
        ) from exc


def _unlock(lock_file) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            # Match the lock region: byte 0.
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file, fcntl.LOCK_UN)
    except Exception:
        pass


def _hold_lock_file(
    stack, lock_path: str, resolved: str, mode: int, *, refuse_links: bool = False
) -> None:
    """Open, lock and record ourselves in ``lock_path``; release via ``stack``."""
    lock_file = _open_lock_file(lock_path, mode, refuse_links=refuse_links)
    stack.callback(lock_file.close)
    _lock_or_raise(lock_file, resolved)
    stack.callback(_unlock, lock_file)
    # Record our own identity for any later contender's diagnostic message.
    _write_lock_holder(lock_file)


def _hold_palace_side_lock(stack, palace_path: str, resolved: str) -> None:
    """Hold the lock beside the palace, or raise OSError if it cannot be used.

    Raises MineAlreadyRunning when another writer holds it, and OSError when
    the shared lock cannot be created or opened (a read-only parent, a palace
    at a filesystem root, or a symlink/hardlink/FIFO at the lock name).
    Failing closed rather than falling back to the per-HOME lock guarantees
    that writers with different HOME values never bypass mutual exclusion.
    """
    lock_path = _palace_side_lock_path(palace_path)
    if lock_path is None:
        raise OSError(
            f"cannot establish shared writer lock beside palace {resolved}: "
            "palace has no parent directory"
        )
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        # 0644, not 0600: another user that can write this palace must be
        # able to open the lock to contend for it.
        _hold_lock_file(stack, lock_path, resolved, 0o644, refuse_links=True)
    except MineAlreadyRunning:
        raise
    except OSError as exc:
        if exc.errno is not None:
            raise OSError(
                exc.errno,
                f"cannot establish shared writer lock beside palace {resolved}: "
                f"{exc.strerror or exc}",
                exc.filename or lock_path,
            ) from exc
        raise OSError(
            f"cannot establish shared writer lock beside palace {resolved}: {exc}"
        ) from exc


@contextlib.contextmanager
def mine_palace_lock(palace_path: str):
    """Per-palace non-blocking lock around the full `mine` pipeline.

    The per-file `mine_lock` only protects delete+insert interleave for a
    single source; it does not prevent N copies of `mempalace mine <dir>`
    from being spawned concurrently by hooks. When that happens, each copy
    drives ChromaDB HNSW inserts in parallel against the same palace,
    which (combined with chromadb's multi-threaded ParallelFor) can
    corrupt the HNSW graph and produce sparse link_lists.bin blowups.

    Two lock files are held, in this order:

    1. ``<parent>/.<name>.mempalace.lock``, beside the palace directory.
       Every process that writes the palace contends for it, whatever its
       ``HOME``, so a writer with a different ``HOME`` is refused instead of
       becoming a second writer. If it cannot be created or opened, an
       ``OSError`` is raised rather than falling back to the per-HOME lock,
       so no writer can enter without cross-HOME protection.
    2. ``~/.mempalace/locks/mine_palace_<key>.lock``, which is all that
       versions before the palace-side lock take. Holding it as well keeps
       old and new versions on one machine excluding each other.

    The ``~`` lock file is keyed by sha256(palace_path) so mines against
    *different* palaces can still run in parallel — we only serialize
    writes into the same palace, which is the correctness boundary.

    The key is derived from a fully normalized form of the path:
    `realpath` resolves symlinks and `..` segments, and `normcase` folds
    case on Windows (which has a case-insensitive filesystem). Without
    normcase, `C:\\Palace` and `c:\\palace` would hash to different keys
    on Windows and let two concurrent mines touch the same on-disk palace.

    Non-blocking: if another `mine` is already writing to this palace,
    raise MineAlreadyRunning so the caller can exit cleanly instead of
    piling up as a waiting worker.

    Re-entrant: if the current process already holds the lock for the same
    palace, the context manager passes through without re-acquiring. This
    lets ChromaCollection write methods (which acquire the lock themselves
    to protect MCP/direct callers) compose with miner.mine() (which holds
    the outer lock for the entire mine pipeline) without self-deadlock, and
    lets the threaded MCP HTTP transport write from a worker thread while the
    long-lived writer-lease is held on another thread of the same process.
    """
    lock_dir = paths.lock_dir()
    resolved = os.path.realpath(os.path.expanduser(palace_path))
    palace_key = paths.palace_key(palace_path, length=16)
    lock_path = os.path.join(lock_dir, f"mine_palace_{palace_key}.lock")

    if _held_by_this_process(palace_key):
        # This process already holds the lock for this palace — pass through.
        yield
        return

    # The stack unlocks and closes both files on every exit, including a
    # refusal of the second lock after the first was taken.
    with contextlib.ExitStack() as stack:
        _hold_palace_side_lock(stack, palace_path, resolved)
        os.makedirs(lock_dir, exist_ok=True)
        _hold_lock_file(stack, lock_path, resolved, 0o600)
        # Mark the hold from inside the try so it always pairs with
        # _mark_released. If it sat before the try, an async exception
        # (a SIGINT/KeyboardInterrupt) landing in the gap would orphan
        # palace_key in the holder set while the stack frees the
        # flocks, so the in-memory hold would outlive the OS locks and a later
        # re-entrant acquire would pass through and write without the flocks.
        try:
            _mark_held(palace_key)
            yield
        finally:
            _mark_released(palace_key)


# Backward-compatible alias (previous patch iteration used a single global
# lock). Kept so third-party callers that imported it continue to work; new
# code should use `mine_palace_lock(palace_path)` for per-palace scoping.
mine_global_lock = mine_palace_lock
