"""Benchmark newest-first selective Logstream pages on deterministic synthetic events."""

import argparse
import json
import math
import sqlite3
import statistics
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mempalace.logstream import Logstream

QUERIES = {
    "type": {"type": "task.request"},
    "topic": {"topic": "coordination"},
    "recipient": {"to_agent": "kimi"},
}


def seed_events(db_path: Path, count: int, body_bytes: int) -> None:
    """Insert a repeatable distribution without measuring append validation overhead."""
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    body = "x" * body_bytes
    rows = []
    with sqlite3.connect(db_path) as conn:
        for index in range(count):
            created_at = (started + timedelta(seconds=count - index)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows.append(
                (
                    f"evt_{index:08d}",
                    "task.request" if index % 4 else "patch.ready",
                    "project/mempalace",
                    "implementation",
                    "coordination" if index % 5 else "release",
                    "author",
                    "*" if index % 20 == 0 else "kimi" if index % 4 else "reviewer",
                    "benchmark",
                    "ready",
                    body,
                    created_at,
                )
            )
            if len(rows) == 1000:
                conn.executemany(
                    """
                    INSERT INTO events (
                        id, type, stream, room, topic, from_agent, to_agent,
                        correlation_id, status, body, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                rows.clear()
        if rows:
            conn.executemany(
                """
                INSERT INTO events (
                    id, type, stream, room, topic, from_agent, to_agent,
                    correlation_id, status, body, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )


def query_plan(logstream: Logstream, filters: dict) -> list[str]:
    """Explain the exact event-page statement emitted by list_events."""
    conn = logstream._conn()
    statements = []

    def capture(statement: str) -> None:
        if statement.startswith("SELECT rowid, * FROM events"):
            statements.append(statement)

    conn.set_trace_callback(capture)
    try:
        logstream.list_events(order="desc", limit=50, **filters)
    finally:
        conn.set_trace_callback(None)
    return [
        row[3]
        for statement in statements
        for row in conn.execute(
            "EXPLAIN QUERY PLAN " + statement, [None] * statement.count("?")
        ).fetchall()
    ]


def percentile(samples: list[float], quantile: float) -> float:
    """Return the nearest-rank percentile."""
    return sorted(samples)[math.ceil(quantile * len(samples)) - 1]


def run_benchmark(events: int, runs: int, body_bytes: int, warmup: int) -> dict:
    """Build the fixture and measure each public newest-50 query."""
    with tempfile.TemporaryDirectory(prefix="mempalace-logstream-benchmark-") as directory:
        db_path = Path(directory) / "logstream.sqlite3"
        Logstream(str(db_path)).close()
        seed_events(db_path, events, body_bytes)
        logstream = Logstream(str(db_path))
        try:
            results = {}
            for name, filters in QUERIES.items():
                for _ in range(warmup):
                    logstream.list_events(order="desc", limit=50, **filters)
                samples = []
                for _ in range(runs):
                    started = time.perf_counter()
                    page = logstream.list_events(order="desc", limit=50, **filters)
                    samples.append((time.perf_counter() - started) * 1000)
                assert len(page) <= 50
                assert [event["seq"] for event in page] == sorted(
                    (event["seq"] for event in page), reverse=True
                )
                results[name] = {
                    "mean_ms": statistics.fmean(samples),
                    "p50_ms": statistics.median(samples),
                    "p95_ms": percentile(samples, 0.95),
                    "min_ms": min(samples),
                    "max_ms": max(samples),
                    "plan": query_plan(logstream, filters),
                }
            return {
                "events": events,
                "runs": runs,
                "warmup_runs": warmup,
                "body_bytes": body_bytes,
                "page_size": 50,
                "sqlite_version": sqlite3.sqlite_version,
                "results": results,
            }
        finally:
            logstream.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=100_000)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--body-bytes", type=int, default=512)
    parser.add_argument("--output", type=Path, help="Also write the JSON report to this path")
    args = parser.parse_args()
    if args.events < 1 or args.runs < 1 or args.warmup < 0 or args.body_bytes < 0:
        parser.error("events/runs must be positive; warmup/body-bytes must be non-negative")

    report = run_benchmark(args.events, args.runs, args.body_bytes, args.warmup)
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
