"""chromadb's ``NotFoundError`` without importing chromadb, and its guarded import.

chromadb costs ~20 MB of private memory (more with its grpc/httpx stack), and a hub needs it only for the chroma
backend or the default minilm embedder. Code that catches that error asks here instead of importing it at module load: if chromadb has not
been imported nothing can have raised its error, so the answer is an empty tuple, which ``except`` accepts.
"""

import contextlib
import importlib
import os
import sys


def not_found_errors() -> tuple:
    module = sys.modules.get("chromadb.errors")
    error = getattr(module, "NotFoundError", None)
    return (error,) if error is not None else ()


def import_chromadb_off_stdout() -> None:
    """Import chromadb while everything it prints goes to stderr.

    chromadb and its dependencies can write to stdout, some of it from C, and
    on a stdio server stdout is the JSON-RPC channel. Moving ``sys.stdout``
    alone would miss the C writes, so fd 1 is moved too and then put back. Call
    it before the first request: the redirect covers the whole process.
    """
    if "chromadb" in sys.modules:
        return
    sys.stdout.flush()
    try:
        saved_fd = os.dup(1)
    except OSError:
        saved_fd = None
    try:
        if saved_fd is not None:
            os.dup2(2, 1)
        with contextlib.redirect_stdout(sys.stderr):
            importlib.import_module("chromadb")
    finally:
        if saved_fd is not None:
            os.dup2(saved_fd, 1)
            os.close(saved_fd)
