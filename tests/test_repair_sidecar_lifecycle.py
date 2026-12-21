"""Repair reads release the SQLite sidecar on success and failure."""

import sqlite3
from contextlib import closing

import pytest

from mempalace import repair


@pytest.mark.parametrize("malformed", [False, True])
def test_sidecar_read_releases_real_connection(tmp_path, monkeypatch, malformed):
    path = tmp_path / "chroma.sqlite3.sidecar"
    with closing(sqlite3.connect(path)) as conn, conn:
        if not malformed:
            conn.execute("CREATE TABLE max_seq_id (segment_id TEXT, seq_id INTEGER)")
            conn.execute("INSERT INTO max_seq_id VALUES ('segment', 42)")
    connect = sqlite3.connect
    opened = []

    def tracked(*args, **kwargs):
        conn = connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracked)
    try:
        if malformed:
            with pytest.raises(sqlite3.OperationalError, match="no such table"):
                repair._read_sidecar_seq_ids(str(path))
        else:
            assert repair._read_sidecar_seq_ids(str(path)) == {"segment": 42}
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened[0].execute("SELECT 1")
        path.rename(tmp_path / "released.sidecar")
    finally:
        for conn in opened:
            conn.close()
