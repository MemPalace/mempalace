"""A conversation file the miner cannot open is reported, not silently dropped.

``stat`` needs no read permission, so a transcript that is mode ``000`` or
owned by another user passes the scanner's size and type checks and only
fails at ``open``. That failure used to be swallowed in two places:

* ``scan_convos`` dropped the file with no ``SKIP:`` line, so a mine over a
  directory of N transcripts reported ``Files: N-1`` and exited 0;
* the mine loop, for a file that became unreadable after the scan, counted
  it under ``Files skipped (already filed)``.

Both now follow the contract the miner already applies to a failed read:
say so, keep the file eligible for retry, never count it as filed.
"""

import errno
import json
import logging
import os
from pathlib import Path

import pytest

from mempalace import convo_miner
from mempalace.convo_miner import mine_convos, scan_convos
from mempalace.palace import file_already_mined, get_collection

# Root holds CAP_DAC_OVERRIDE and reads a mode-000 file anyway, so the real
# permission test cannot build its state there (the same root check as
# ``tests/test_non_regular_file_guards.py``). Off POSIX, ``chmod`` cannot make
# a file unreadable at all. The monkeypatched tests below cover the same paths
# on every platform and as root.
needs_unprivileged_posix = pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs a non-root POSIX user: permission bits do not gate root",
)


def _write_transcript(directory: Path, name: str, topic: str) -> Path:
    path = directory / name
    records = [
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content": f"What did we decide about {topic}?"},
        },
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "assistant", "content": f"We settled {topic} last week."},
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _deny_open(monkeypatch, name: str, *, after: int = 0) -> None:
    """Make ``convo_miner``'s ``open_source_file`` fail with EACCES for ``name``.

    The first ``after`` opens of that file succeed, which stands in for a
    file whose permissions change between the scan and the mine loop.
    """
    real_open = convo_miner.open_source_file
    calls = {"n": 0}

    def fake_open(path):
        if Path(path).name == name:
            calls["n"] += 1
            if calls["n"] > after:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real_open(path)

    monkeypatch.setattr(convo_miner, "open_source_file", fake_open)


def test_scan_convos_reports_a_file_it_cannot_open(tmp_path, monkeypatch, capsys):
    _write_transcript(tmp_path, "readable.jsonl", "the database")
    _write_transcript(tmp_path, "locked.jsonl", "the deploy")
    _deny_open(monkeypatch, "locked.jsonl")

    found = scan_convos(str(tmp_path))

    assert [p.name for p in found] == ["readable.jsonl"]
    assert "SKIP: locked.jsonl (open error: Permission denied)" in capsys.readouterr().err


def test_mine_does_not_count_a_file_unreadable_since_the_scan_as_filed(
    tmp_path, monkeypatch, capsys, caplog
):
    convos = tmp_path / "convos"
    convos.mkdir()
    _write_transcript(convos, "readable.jsonl", "the database")
    locked = _write_transcript(convos, "locked.jsonl", "the deploy")
    palace_path = str(tmp_path / "palace")
    # The scan opens it fine; the mine loop's open is refused.
    with monkeypatch.context() as failure_patch:
        _deny_open(failure_patch, "locked.jsonl", after=1)

        with caplog.at_level(logging.WARNING, logger=convo_miner.logger.name):
            mine_convos(str(convos), palace_path, wing="test")

        out = capsys.readouterr().out
        assert "Files skipped (already filed): 0" in out
        assert any(
            "locked.jsonl" in r.getMessage() and "eligible for retry" in r.getMessage()
            for r in caplog.records
        )
        collection = get_collection(palace_path)
        locked_source = str(locked.resolve())
        assert not file_already_mined(collection, locked_source)
        assert not collection.get(where={"source_file": locked_source})["ids"]

    # Once it can be read again, the next mine files it.
    mine_convos(str(convos), palace_path, wing="test")
    collection = get_collection(palace_path)
    assert collection.get(where={"source_file": locked_source})["ids"]


@needs_unprivileged_posix
def test_scan_convos_reports_a_mode_000_file(tmp_path, capsys):
    _write_transcript(tmp_path, "readable.jsonl", "the database")
    locked = _write_transcript(tmp_path, "locked.jsonl", "the deploy")
    locked.chmod(0)
    try:
        found = scan_convos(str(tmp_path))
    finally:
        locked.chmod(0o600)

    assert [p.name for p in found] == ["readable.jsonl"]
    assert "SKIP: locked.jsonl (open error: Permission denied)" in capsys.readouterr().err
