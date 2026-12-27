"""Observe Windows file-sharing release after an explicit final Chroma close.

Deleting the Python Rust binding is not an OS-handle completion notification.
This probe never deletes, renames, truncates, or opens a SQLite connection.
It is deliberately not used by cold opens or process-global cache resets.
"""

import errno
import logging
import os
import time

logger = logging.getLogger(__name__)
_IS_WINDOWS = os.name == "nt"
_CLOSE_WAIT_SECONDS = 5.0


class WindowsClosePendingError(OSError):
    """Windows still denies delete sharing; the owning handle is unknown."""

    def __init__(self, path, first_error, last_error):
        super().__init__(
            errno.EBUSY,
            "Database delete sharing remains unavailable; handle owner is unknown "
            f"(first Windows error {first_error}, last {last_error})",
            os.fspath(path),
        )
        self.first_winerror = first_error
        self.last_winerror = last_error


def _probe_delete_share(path):
    """Return a known Win32 result; raise unexpected API/handle-close errors."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # DELETE access, all sharing, OPEN_EXISTING, ordinary attributes. Neither
    # DELETE_ON_CLOSE nor any file-disposition operation is requested.
    handle = create(os.fspath(path), 0x00010000, 0x7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        code = ctypes.get_last_error()
        if code in (2, 3, 5, 32):
            return code
        raise ctypes.WinError(code)
    if not close(handle):
        raise ctypes.WinError(ctypes.get_last_error())
    return 0


def wait_for_delete_share(path, *, timeout=None):
    """Wait only for sharing violation 32, never retry a close or mutation.

    False means delete access was denied, so this observation is unavailable:
    ordinary client shutdown must not require permission to delete the file.
    A missing file is already released. Success is a point-in-time observation,
    not protection against another process opening the path afterwards.
    """
    deadline = time.monotonic() + (_CLOSE_WAIT_SECONDS if timeout is None else timeout)
    first_error = None
    while True:
        code = _probe_delete_share(path)
        if code in (0, 2, 3):
            return True
        if code == 5:
            logger.debug("Delete-share observation unavailable: access denied for %s", path)
            return False
        if code != 32:
            raise OSError(f"Unexpected Windows file-sharing result: {code}")
        if first_error is None:
            first_error = code
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WindowsClosePendingError(path, first_error, code)
        time.sleep(min(0.01, remaining))


def close_explicit_client(client, palace_path):
    """Close once; observe file release only when this stopped the last System.

    Keep the existing compatibility policy for unavailable/failed close().
    This is not the separate policy for uncertain close exceptions or leases.
    A second live Client must remain usable and must never be waited on here.
    Other SQLite connections or processes can also keep the file open. A
    sharing timeout therefore cannot be treated as failure of this client to
    close, nor as proof that the file is safe to delete. The strict observation
    API above remains available to callers that actually require delete access.
    """
    if client is None:
        return
    server = getattr(client, "_server", None) if _IS_WINDOWS else None
    identifier = getattr(client, "_identifier", None) if _IS_WINDOWS else None
    had_bindings = server is not None and "bindings" in getattr(server, "__dict__", {})
    was_open = getattr(client, "_closed", None) is False
    try:
        client.close()
    except Exception:
        logger.debug("client.close() unavailable or failed", exc_info=True)
        return
    if not (
        _IS_WINDOWS
        and had_bindings
        and was_open
        and getattr(client, "_server", None) is server
        and getattr(client, "_closed", None) is True
        and "bindings" not in getattr(server, "__dict__", {})
        and identifier == os.fspath(palace_path)
    ):
        return
    from chromadb.api.shared_system_client import SharedSystemClient

    if identifier in SharedSystemClient._identifier_to_system:
        return
    try:
        wait_for_delete_share(os.path.join(palace_path, "chroma.sqlite3"))
    except WindowsClosePendingError as error:
        # Only an observed sharing timeout is inconclusive. Do not swallow
        # unexpected probe errors or retry/close another owner's handle.
        logger.debug(
            "Client closed; delete sharing remains unavailable for %s "
            "(first Windows error %s, last %s; handle owner unknown)",
            error.filename,
            error.first_winerror,
            error.last_winerror,
        )
