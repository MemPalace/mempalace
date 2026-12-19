"""chromadb's ``NotFoundError`` without importing chromadb.

chromadb costs ~20 MB of private memory (more with its grpc/httpx stack) and a sqlite_exact-only hub never
touches it. Code that catches that error asks here instead of importing it at module load: if chromadb has not
been imported nothing can have raised its error, so the answer is an empty tuple, which ``except`` accepts.
"""

import sys


def not_found_errors() -> tuple:
    module = sys.modules.get("chromadb.errors")
    error = getattr(module, "NotFoundError", None)
    return (error,) if error is not None else ()
