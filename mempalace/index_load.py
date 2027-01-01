"""Load a Chroma vector index and search it, in a child process.

Row counts, segment metadata and ``PRAGMA quick_check`` all look right for an
index that Chroma cannot use. A damaged graph can end the process that
searches it (an access violation, or ``SIGSEGV``), which no ``except`` can
catch, so the only way to find out is to let another process try.

The child opens the palace as a search does and asks for every row, nearest
first. That walks all of the bottom graph layer a search can reach.
``Collection.count()`` is not enough: it succeeds on an index whose neighbour
links are damaged, and so does a query for the ten nearest rows when the damage
is not on its path. The full walk is cheap beside opening the index (0.4 s for
45,000 rows). Damage it does not pass, for example in an upper layer away from
the descent, can still go unnoticed. The query uses a constant vector, so no
embedding model is loaded.

``ok`` does not mean that every row can be found. HNSW may return fewer rows
than asked for on a healthy index with many near-identical vectors, so the
number returned proves nothing; callers compare the stored ids with
:func:`mempalace.backends.chroma.searchable_coverage` for that.

The child does whatever the first search after it would do, including Chroma's
own replay of pending writes and MemPalace's quarantine of a segment it knows
to be corrupt. That is why ``repair-status`` only runs it on request.
"""

import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass

from ._proc import safe_child_env, safe_module_argv

#: Generous on purpose. A healthy index of several GB on a slow disk must not
#: be reported as a problem, and a damaged graph can also make a search loop.
_TIMEOUT_SECONDS = 300

OK = "ok"  # opened, and a search answered; not a claim that no row is missing
CRASHED = "crashed"  # the process was killed by a native fault
ERROR = "error"  # Chroma or MemPalace raised an ordinary error
UNVERIFIED = "unverified"  # no verdict: timed out, could not start, or was killed
ABSENT = "absent"  # the palace has no such collection

_WINDOWS_FAULTS = {
    0xC0000005: "access violation",
    0xC00000FD: "stack overflow",
    0xC0000374: "heap corruption",
    0xC0000409: "fail-fast abort",
}


@dataclass(frozen=True)
class IndexLoad:
    """Verdict for one collection. ``detail`` is empty for ``ok``."""

    status: str
    detail: str = ""


def check_index_load(
    palace_path: str, collection_name: str, *, timeout: float = _TIMEOUT_SECONDS
) -> IndexLoad:
    """Open and search ``collection_name`` in a child process. Never raises.

    Close this process's own Chroma handles on the palace first.
    """
    try:
        proc = subprocess.run(
            safe_module_argv("mempalace.index_load", palace_path, collection_name),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=safe_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return IndexLoad(
            UNVERIFIED,
            f"no answer within {timeout:g} s; the index may be damaged, "
            "or the machine slow or busy",
        )
    except OSError as exc:
        return IndexLoad(UNVERIFIED, f"the check could not start: {exc}")
    return _verdict(proc.returncode, proc.stdout, proc.stderr)


def _verdict(returncode: int, stdout: str, stderr: str) -> IndexLoad:
    if returncode < 0:  # POSIX: killed by a signal
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"signal {-returncode}"
        if name in ("SIGKILL", "SIGTERM", "SIGINT", "SIGHUP"):
            return IndexLoad(
                UNVERIFIED, f"the check was stopped from outside ({name}), or ran out of memory"
            )
        return IndexLoad(CRASHED, f"Chroma crashed while searching it ({name})")
    if returncode >= 0xC0000000:  # Windows: an NTSTATUS error, reported as a positive number
        name = _WINDOWS_FAULTS.get(returncode, "native fault")
        return IndexLoad(CRASHED, f"Chroma crashed while searching it ({name}, 0x{returncode:08X})")
    try:
        # The answer is the last line, whatever a library printed before it.
        answer = json.loads(stdout.strip().splitlines()[-1])
        return IndexLoad(answer["status"], answer["detail"])
    except (IndexError, ValueError, KeyError, TypeError):
        tail = (stderr.strip().splitlines() or ["no output"])[-1]
        return IndexLoad(
            UNVERIFIED, f"the check ended without an answer (exit status {returncode}): {tail}"
        )


def _load_and_search(palace_path: str, collection_name: str) -> IndexLoad:
    """The child's work: raise, crash, or say what a search over all rows did."""
    from chromadb.errors import NotFoundError

    from .backends.chroma import ChromaBackend

    backend = ChromaBackend()
    try:
        # Not ``get_collection``: that binds the configured embedding model,
        # and a model mismatch says nothing about the index.
        try:
            collection = backend._client(palace_path).get_collection(
                collection_name, embedding_function=None
            )
        except NotFoundError:
            return IndexLoad(ABSENT, "the palace has no such collection")
        total = collection.count()
        if total:
            dimension = collection.get_model().dimension
            found = collection.query(
                query_embeddings=[[1.0] * dimension], n_results=total, include=[]
            )["ids"][0]
            if not found:
                return IndexLoad(ERROR, f"a search over {total:,} rows returned nothing")
        return IndexLoad(OK)
    finally:
        backend.close()


def _child_main(palace_path: str, collection_name: str) -> None:
    if os.name == "nt":
        import msvcrt

        # Without this a crash can wait behind an error dialog until the timeout.
        msvcrt.SetErrorMode(msvcrt.SEM_FAILCRITICALERRORS | msvcrt.SEM_NOGPFAULTERRORBOX)
    # A broken installation is not a broken index: let a failed import end the
    # child without an answer, which the parent reports as unverified.
    from .backends import chroma  # noqa: F401

    try:
        result = _load_and_search(palace_path, collection_name)
    except BaseException as exc:  # a Rust panic reaches Python as a BaseException
        result = IndexLoad(ERROR, f"{type(exc).__name__}: {' '.join(str(exc).split())}")
    print(json.dumps({"status": result.status, "detail": result.detail}), flush=True)


if __name__ == "__main__":
    _child_main(*sys.argv[1:])
