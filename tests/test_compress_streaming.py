"""``mempalace compress`` reads, compresses and stores one batch at a time."""

import argparse
import weakref
from unittest.mock import patch

import pytest

from mempalace.cli import cmd_compress
from mempalace.dialect import Dialect
from mempalace.palace import get_aaak_collection, get_collection

_DRAWERS = 1200  # three batches of 500


class _Text(str):
    """A str that can be weakly referenced, to count the documents still alive."""


class _RecordingDrawers:
    """A drawers collection that records reads and tracks the text it handed out."""

    def __init__(self, count, events, fail_on_read=None):
        self.ids = [f"d{i:05d}" for i in range(count)]
        self.events = events
        self.alive = weakref.WeakSet()
        self.peak = 0
        self.reads = 0
        self.fail_on_read = fail_on_read

    def get(self, *, ids=None, include=None, limit=None, offset=0, where=None):
        picked = list(ids) if ids is not None else self.ids[offset : offset + limit]
        docs = []
        if "documents" in include:
            self.reads += 1
            if self.reads == self.fail_on_read:
                raise RuntimeError("disk went away")
            docs = [_Text(f"We decided to ship build {i} on Friday.") for i in picked]
            for doc in docs:
                self.alive.add(doc)
            self.peak = max(self.peak, len(self.alive))
            self.events.append("read")
        metas = [{"wing": "w", "room": "r", "source_file": "n.md"} for _ in picked]
        return {"ids": picked, "documents": docs, "metadatas": metas}


class _RecordingSummaries:
    def __init__(self, events):
        self.events = events
        self.ids = []

    def upsert(self, *, ids, documents, metadatas):
        self.events.append("upsert")
        self.ids.extend(ids)


def _run(palace_path, dry_run=False):
    args = argparse.Namespace(palace=palace_path, wing=None, dry_run=dry_run, config=None)
    with patch("mempalace.cli.MempalaceConfig") as config:
        config.return_value.palace_path = palace_path
        cmd_compress(args)


def _run_recorded(drawers, summaries):
    with (
        patch("mempalace.palace._open_collection_or_explain", return_value=drawers),
        patch("mempalace.palace.get_aaak_collection", return_value=summaries),
        patch("mempalace.palace.move_aaak_out_of_closets", return_value=0),
    ):
        _run("/fake/palace")


def test_compress_stores_each_batch_before_reading_the_next():
    events = []
    drawers = _RecordingDrawers(_DRAWERS, events)
    summaries = _RecordingSummaries(events)

    _run_recorded(drawers, summaries)

    assert events == ["read", "upsert"] * 3
    assert summaries.ids == drawers.ids
    # The batch being read plus the one just stored, never the whole palace.
    assert drawers.peak <= 1000


def test_compress_read_failure_part_way_exits_nonzero(capsys):
    events = []
    drawers = _RecordingDrawers(_DRAWERS, events, fail_on_read=2)

    with pytest.raises(SystemExit) as exit_info:
        _run_recorded(drawers, _RecordingSummaries(events))

    assert exit_info.value.code == 1
    out = capsys.readouterr().out
    assert "Error reading drawers: disk went away" in out
    assert "500 compressed drawers were stored before the error." in out
    assert "Total:" not in out


def test_compress_stores_the_same_rows_and_totals_across_batches(tmp_path, capsys):
    palace = str(tmp_path / "palace")
    drawers = get_collection(palace, "mempalace_drawers", create=True)
    docs = {f"d{i:05d}": f"We decided to ship build {i} on Friday." for i in range(_DRAWERS)}
    drawers.upsert(
        ids=list(docs),
        documents=list(docs.values()),
        metadatas=[{"wing": "w", "room": "r", "source_file": "n.md"} for _ in docs],
    )

    _run(palace)

    out = capsys.readouterr().out
    dialect = Dialect()
    expected = {
        i: dialect.compress(d, metadata={"wing": "w", "room": "r", "source_file": "n.md"})
        for i, d in docs.items()
    }
    stored = get_aaak_collection(palace, create=False).get(include=["documents"])
    assert dict(zip(stored["ids"], stored["documents"])) == expected
    original = int(sum(map(len, docs.values())) / 3.8)
    compressed = int(sum(map(len, expected.values())) / 3.8)
    assert f"Compressing {_DRAWERS} drawers" in out
    assert f"Stored {_DRAWERS} compressed drawers" in out
    assert f"Total: {original:,}t -> {compressed:,}t" in out
