"""Real SQLite lifecycle checks for the backlog cache."""

import sqlite3

import pytest

from tools.pipeline.core import backlog_sync


@pytest.fixture
def connections(monkeypatch):
    opened = []
    connect = sqlite3.connect

    def tracked(*args, **kwargs):
        conn = connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(backlog_sync.sqlite3, "connect", tracked)
    yield opened
    for conn in opened:
        conn.close()


@pytest.mark.parametrize(
    "method,args",
    [
        ("set_meta", ("key", "value")),
        ("get_meta", ("key",)),
        ("replace_prs", ([],)),
        ("replace_issues", ([],)),
        ("load_prs", ()),
        ("load_issues", ()),
        ("save_static_analyses", ([],)),
        ("load_static_analyses", ()),
        ("save_triage_links", ([],)),
        ("load_triage_links", ()),
    ],
)
def test_backlog_operations_release_real_connections(tmp_path, connections, method, args):
    store = backlog_sync.BacklogStore(tmp_path / "backlog.sqlite")
    getattr(store, method)(*args)
    assert len(connections) == 2
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_backlog_rolls_back_and_closes_on_error(tmp_path, connections):
    store = backlog_sync.BacklogStore(tmp_path / "backlog.sqlite")
    with pytest.raises(RuntimeError, match="abort"):
        with store._connect() as conn:
            conn.execute("INSERT INTO meta VALUES ('uncommitted', 'value')")
            raise RuntimeError("abort")
    assert store.get_meta("uncommitted") == ""
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_backlog_closes_when_connection_setup_fails(tmp_path, monkeypatch):
    connect = sqlite3.connect
    opened = []

    class BrokenSetup(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA journal_mode=WAL":
                raise sqlite3.OperationalError("setup refused")
            return super().execute(sql, *args)

    def tracked(*args, **kwargs):
        conn = connect(*args, **kwargs, factory=BrokenSetup)
        opened.append(conn)
        return conn

    monkeypatch.setattr(backlog_sync.sqlite3, "connect", tracked)
    try:
        with pytest.raises(sqlite3.OperationalError, match="setup refused"):
            backlog_sync.BacklogStore(tmp_path / "backlog.sqlite")
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened[0].execute("SELECT 1")
    finally:
        for conn in opened:
            conn.close()


def test_backlog_commits_and_releases_wal_before_file_move(tmp_path):
    path = tmp_path / "backlog.sqlite"
    store = backlog_sync.BacklogStore(path)
    store.set_meta("key", "persisted")
    assert not path.with_name(path.name + "-wal").exists()
    moved = tmp_path / "moved.sqlite"
    path.rename(moved)
    assert backlog_sync.BacklogStore(moved).get_meta("key") == "persisted"
