"""Profile exact search on an explicit local snapshot, without embedding or writes.

Run once per backend in a fresh process. Use --room-first to invert the order
of the native and filtered queries. --require-shared rejects a silent fallback.
Use --lexical-only to measure text search without warming the vector cache.
Only counts, timings, sizes and result fingerprints leave this script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import sys
import time
from pathlib import Path

from mempalace._blas_threads import cap_server_blas_threads


def memory_mib():
    """Current process memory, including compressed pages in macOS footprint."""
    if sys.platform == "darwin":
        import ctypes
        import resource

        # Darwin sys/resource.h rusage_info_v0: 16-byte UUID then ten uint64s.
        usage = (ctypes.c_uint64 * 12)()
        if ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 0, ctypes.byref(usage)):
            raise OSError("proc_pid_rusage failed")
        sizes = {
            "rss": usage[8],
            "footprint": usage[9],
            "peak_rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        }
    else:
        import psutil

        sizes = {"rss": psutil.Process().memory_info().rss}
    return {key: round(size / 2**20, 2) for key, size in sizes.items()}


def measure(run, repeat, *, lexical=False):
    fingerprint = hashlib.sha256()
    records = hashlib.sha256() if lexical else None
    times = []
    hits = 0
    for i in range(repeat + 1):
        start = time.perf_counter()
        result = run(i)
        times.append((time.perf_counter() - start) * 1000)
        if records is not None:
            # Keep verification outside the latency measurement. Hash each
            # ordered response including the exact stored text and BM25 score.
            values = [(h.id, h.document, h.metadata, h.score) for h in result]
            records.update(json.dumps(values, sort_keys=True).encode())
            del values
            ids = [h.id for h in result]
        else:
            ids = result
        fingerprint.update(json.dumps(ids).encode())
        hits += len(ids)
        del ids, result
    warm = sorted(times[1:])
    return {
        "first_ms": round(times[0], 3),
        "p50_ms": round(statistics.median(warm), 3),
        "p95_ms": round(warm[math.ceil(0.95 * repeat) - 1], 3),
        "hits": hits,
        "ranked_ids_sha256": fingerprint.hexdigest(),
        **({"records_sha256": records.hexdigest()} if records is not None else {}),
    }


def profile(args):
    from mempalace.backends import get_backend_class
    from mempalace.search_util import build_where_filter

    backend = get_backend_class(args.backend)()
    path = str(args.palace.resolve())
    try:
        col = backend.get_collection(path, args.collection, options={"read_only": True})
        with col._cursor() as cur:
            dim = col._collection_dimension(cur, col._collection_id(cur))
            if not dim:
                raise ValueError("Profile a nonempty collection with a known dimension")
        lexical_only = getattr(args, "lexical_only", False)
        queries = [args.lexical] if args.lexical else []
        if getattr(args, "lexical_file", None):
            queries = [
                s for s in args.lexical_file.read_text(encoding="utf-8").splitlines() if s.strip()
            ]
            if not queries:
                raise ValueError("The lexical query file has no nonempty lines")
        if not lexical_only:
            rng = random.Random(args.seed)
            probes = [[rng.gauss(0, 1) for _ in range(dim)] for _ in range(args.repeat + 1)]
        report = {
            "backend": backend.name,
            "rows": col.count(),
            "dimension": dim,
            "seed": args.seed,
            "repeat": args.repeat,
            "k": args.k,
            "before_mib": memory_mib(),
            "stages": {},
        }

        def stage(label, run, *, lexical=False):
            report["stages"][label] = {
                **measure(run, args.repeat, lexical=lexical),
                "cache": backend.exact_cache_status(path),
                "after_mib": memory_mib(),
            }
            if args.require_shared:
                cache = report["stages"][label]["cache"]
                if (
                    cache.get("partial")
                    or cache.get("shared_matrices") != 1
                    or cache["native_indexes"] != 1
                    or cache["numpy_matrices"] != 1
                    or cache["vector_bytes"] != report["rows"] * dim * 4
                ):
                    raise RuntimeError(f"{label} did not use one shared float32 matrix: {cache}")

        def lexical_stage(label, scope):
            def lexical(i):
                return col.lexical_search(
                    query=queries[i % len(queries)], n_results=args.k, where=scope
                ).hits

            stage(label, lexical, lexical=True)

        filters = {"all": None}
        if args.wing:
            filters["wing"] = build_where_filter(args.wing)
        if args.room:
            filters["room"] = build_where_filter(args.wing, args.room)
        if args.room_first:
            filters = {"room": filters.pop("room"), **filters}
        if args.return_embeddings:
            filters["embeddings"] = None
        for label, where in filters.items():
            if lexical_only:
                lexical_stage(label, where)
                continue

            def vector(i, where=where, embeddings=label == "embeddings"):
                kwargs = {"include": ["embeddings"]} if embeddings else {}
                result = col.query(
                    query_embeddings=[probes[i]], n_results=args.k, where=where, **kwargs
                )
                if embeddings and (
                    result.embeddings is None or len(result.embeddings[0]) != len(result.ids[0])
                ):
                    raise RuntimeError("missing requested embeddings")
                return result.ids[0]

            stage(label, vector)
        if queries and not lexical_only:
            lexical_stage("lexical", build_where_filter(args.wing, args.room))
        return report
    finally:
        backend.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--palace", required=True, type=Path, help="Directory with sqlite_exact.sqlite3"
    )
    parser.add_argument("--backend", choices=["sqlite_exact", "rust_exact"], required=True)
    parser.add_argument("--collection", default="mempalace_drawers")
    parser.add_argument("--wing")
    parser.add_argument("--room")
    parser.add_argument("--room-first", action="store_true", help="Load via the room filter first")
    parser.add_argument(
        "--return-embeddings", action="store_true", help="Also query with embeddings returned"
    )
    parser.add_argument(
        "--require-shared", action="store_true", help="Fail unless both engines use one buffer"
    )
    text = parser.add_mutually_exclusive_group()
    text.add_argument("--lexical", help="Optional public keyword probe, scoped by wing and room")
    text.add_argument(
        "--lexical-file", type=Path, help="Cycle through local UTF-8 queries, one per line"
    )
    parser.add_argument(
        "--lexical-only",
        action="store_true",
        help="Run text probes in every scope without loading vectors",
    )
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("-k", type=int, default=10)
    args = parser.parse_args()
    if args.repeat < 1 or args.k < 1:
        parser.error("--repeat and -k must be positive")
    if args.room_first and not args.room:
        parser.error("--room-first needs --room")
    if args.lexical_only:
        if not (args.lexical or args.lexical_file):
            parser.error("--lexical-only needs --lexical or --lexical-file")
        if args.return_embeddings or args.require_shared:
            parser.error("--lexical-only is incompatible with vector checks")
    if args.require_shared and (
        args.backend != "rust_exact" or not (args.room or args.return_embeddings)
    ):
        parser.error("--require-shared needs rust_exact and --room or --return-embeddings")
    cap_server_blas_threads()
    print(json.dumps(profile(args), indent=2))


if __name__ == "__main__":
    main()
