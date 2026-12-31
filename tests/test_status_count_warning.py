"""CLI count observations use only isolated, synthetic SQLite palaces."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    home = tmp_path / "home"
    config = tmp_path / "config"
    home.mkdir()
    config.mkdir()
    for key, value in {
        "HOME": home,
        "USERPROFILE": home,
        "MEMPALACE_CONFIG_DIR": config,
        "MEMPALACE_PALACE_PATH": tmp_path / "palace",
        "MEMPALACE_HUB_FORWARD": "0",
        "HF_HUB_OFFLINE": "1",
        "ANONYMIZED_TELEMETRY": "False",
    }.items():
        monkeypatch.setenv(key, str(value))


def seed(palace, drawers=1202, closets=1, drawer_name="mempalace_drawers"):
    palace.mkdir(exist_ok=True)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn, conn:
        conn.executescript("""
            CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE segments (id TEXT PRIMARY KEY, collection TEXT, scope TEXT);
            CREATE TABLE embeddings (id INTEGER PRIMARY KEY, segment_id TEXT);
            CREATE TABLE max_seq_id (segment_id TEXT PRIMARY KEY, seq_id INTEGER);
            CREATE TABLE embeddings_queue (seq_id INTEGER, topic TEXT);
        """)
        for cid, name, count in (
            ("drawers", drawer_name, drawers),
            ("closets", "mempalace_closets", closets),
        ):
            conn.execute("INSERT INTO collections VALUES (?, ?)", (cid, name))
            conn.execute("INSERT INTO segments VALUES (?, ?, 'METADATA')", (cid, cid))
            conn.execute("INSERT INTO max_seq_id VALUES (?, 0)", (cid,))
            conn.executemany("INSERT INTO embeddings(segment_id) VALUES (?)", [(cid,)] * count)
    return palace


def set_count(palace, count, segment="drawers"):
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn, conn:
        conn.execute("DELETE FROM embeddings WHERE segment_id = ?", (segment,))
        conn.executemany("INSERT INTO embeddings(segment_id) VALUES (?)", [(segment,)] * count)


def observe(palace):
    from mempalace.cli.status_counts import warn_on_count_drop

    return warn_on_count_drop(str(palace))


def state_file(palace):
    return palace / ".mempalace" / "status_counts.json"


def test_seed_and_set_count_close_connections(tmp_path, monkeypatch):
    connections = []
    connect = sqlite3.connect

    def track_connection(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", track_connection)
    palace = seed(tmp_path / "palace")
    set_count(palace, 1)
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_first_observation_quiet_then_closet_zero_warns(tmp_path, capsys):
    palace = seed(tmp_path / "palace")
    assert observe(palace) is None
    assert capsys.readouterr().err == ""
    set_count(palace, 0, "closets")
    observe(palace)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "count drop" in captured.err
    assert "mempalace_closets: 1 -> 0" in captured.err
    assert "does not establish corruption" in captured.err
    assert "repair --" not in captured.err
    assert json.loads(state_file(palace).read_text())["collections"] == {
        "mempalace_drawers": 1202,
        "mempalace_closets": 0,
    }
    observe(palace)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "before,after,warns",
    [
        (1202, 101, True),
        (1, 0, True),
        (1001, 1, False),
        (200000, 198999, False),
        (110100, 108999, False),
        (110000, 108899, True),
        (1202, 1201, False),
        (1202, 1300, False),
        (0, 0, False),
        (0, 1, False),
    ],
)
def test_strict_thresholds_and_growth(tmp_path, capsys, before, after, warns):
    palace = seed(tmp_path / "palace", drawers=before)
    observe(palace)
    capsys.readouterr()
    set_count(palace, after)
    observe(palace)
    assert ("count drop" in capsys.readouterr().err) is warns


@pytest.mark.parametrize("unavailable", ["missing_db", "bad_db", "missing_collection", "pending"])
def test_unknown_preserves_known_baseline(tmp_path, capsys, unavailable):
    palace = seed(tmp_path / "palace")
    observe(palace)
    baseline = state_file(palace).read_bytes()
    db = palace / "chroma.sqlite3"
    if unavailable == "missing_db":
        db.rename(palace / "saved.sqlite3")
    elif unavailable == "bad_db":
        db.write_bytes(b"not a database")
    else:
        with closing(sqlite3.connect(db)) as conn, conn:
            if unavailable == "missing_collection":
                conn.execute("DELETE FROM collections WHERE id = 'drawers'")
            else:
                conn.execute("INSERT INTO embeddings_queue VALUES (1, 'persistent/x/y/drawers')")
        set_count(palace, 0)
    observe(palace)
    assert capsys.readouterr().err == ""
    assert state_file(palace).read_bytes() == baseline


def test_unknown_one_collection_does_not_discard_other_success(tmp_path, capsys):
    palace = seed(tmp_path / "palace")
    observe(palace)
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn, conn:
        conn.execute("DELETE FROM collections WHERE id = 'drawers'")
    set_count(palace, 0, "closets")
    observe(palace)
    assert "mempalace_closets: 1 -> 0" in capsys.readouterr().err
    assert json.loads(state_file(palace).read_text())["collections"]["mempalace_drawers"] == 1202


def test_palace_and_configured_collection_scopes(tmp_path, monkeypatch, capsys):
    from mempalace.config import get_configured_collection_name

    first = seed(tmp_path / "first")
    second = seed(tmp_path / "second", drawers=1)
    observe(first)
    observe(second)
    config = os.path.join(os.environ["MEMPALACE_CONFIG_DIR"], "config.json")
    with open(config, "w") as handle:
        json.dump({"collection_name": "custom_drawers"}, handle)
    # A new CLI invocation starts with an empty configuration cache.
    get_configured_collection_name.cache_clear()
    with closing(sqlite3.connect(first / "chroma.sqlite3")) as conn, conn:
        conn.execute("INSERT INTO collections VALUES ('custom', 'custom_drawers')")
        conn.execute("INSERT INTO segments VALUES ('custom', 'custom', 'METADATA')")
        conn.execute("INSERT INTO max_seq_id VALUES ('custom', 0)")
        conn.execute("INSERT INTO embeddings(segment_id) VALUES ('custom')")
    observe(first)
    assert capsys.readouterr().err == ""
    set_count(first, 0, "custom")
    observe(first)
    assert "custom_drawers: 1 -> 0" in capsys.readouterr().err
    assert json.loads(state_file(second).read_text())["collections"]["mempalace_drawers"] == 1
    get_configured_collection_name.cache_clear()


@pytest.mark.parametrize(
    "bad",
    [
        "{",
        "[]",
        '{"version":2,"collections":{}}',
        '{"version":1,"collections":{"x":-1}}',
        '{"version":1,"collections":{"x":true}}',
        '{"version":1,"collections":{"x":null}}',
    ],
)
def test_malformed_metadata_is_rejected_without_replacement(tmp_path, capsys, bad):
    palace = seed(tmp_path / "palace")
    state_file(palace).parent.mkdir()
    state_file(palace).write_text(bad)
    observe(palace)
    assert capsys.readouterr().err == ""
    assert state_file(palace).read_text() == bad


@pytest.mark.parametrize("target", ["directory", "state", "lock"])
def test_symlink_metadata_is_not_followed(tmp_path, capsys, target):
    palace = seed(tmp_path / "palace")
    sentinel = tmp_path / "sentinel"
    if target == "directory":
        sentinel.mkdir()
        (palace / ".mempalace").symlink_to(sentinel, target_is_directory=True)
    else:
        state_file(palace).parent.mkdir()
        sentinel.write_text("untouched")
        name = "status_counts.json" if target == "state" else "status_counts.lock"
        (state_file(palace).parent / name).symlink_to(sentinel)
    observe(palace)
    assert capsys.readouterr().err == ""
    if target == "directory":
        assert list(sentinel.iterdir()) == []
    else:
        assert sentinel.read_text() == "untouched"


def test_read_and_atomic_publish_failures_preserve_baseline(tmp_path, monkeypatch, capsys):
    from mempalace.cli import status_counts

    palace = seed(tmp_path / "palace")
    observe(palace)
    before = state_file(palace).read_bytes()
    set_count(palace, 101)
    with monkeypatch.context() as patch:
        patch.setattr(
            status_counts, "open_source_file", lambda *_: (_ for _ in ()).throw(PermissionError())
        )
        observe(palace)
    assert capsys.readouterr().err == ""
    assert state_file(palace).read_bytes() == before
    with monkeypatch.context() as patch:
        patch.setattr(
            "mempalace.fsio.replace_with_retry", lambda *_: (_ for _ in ()).throw(PermissionError())
        )
        observe(palace)
    assert state_file(palace).read_bytes() == before
    assert not list(state_file(palace).parent.glob("*.tmp"))
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_sidecar_is_private_and_database_bytes_unchanged(tmp_path):
    palace = seed(tmp_path / "palace")
    before = (palace / "chroma.sqlite3").read_bytes()
    observe(palace)
    assert (palace / "chroma.sqlite3").read_bytes() == before
    assert stat.S_IMODE(state_file(palace).stat().st_mode) == 0o600
    assert stat.S_IMODE(state_file(palace).parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((state_file(palace).parent / "status_counts.lock").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_readonly_metadata_directory_fails_open(tmp_path, capsys):
    palace = seed(tmp_path / "palace")
    observe(palace)
    path = state_file(palace)
    before = path.read_bytes()
    set_count(palace, 101)
    path.parent.chmod(0o500)
    try:
        observe(palace)
        assert path.read_bytes() == before
        assert capsys.readouterr().err == ""
    finally:
        path.parent.chmod(0o700)


def test_contending_process_skips_probe_and_cannot_publish_stale_counts(tmp_path, monkeypatch):
    from mempalace.cli import status_counts

    palace = seed(tmp_path / "palace")
    observe(palace)
    entered, release = threading.Event(), threading.Event()
    original = status_counts._read_counts

    def delayed(*args):
        counts = original(*args)
        entered.set()
        assert release.wait(10)
        return counts

    monkeypatch.setattr(status_counts, "_read_counts", delayed)
    thread = threading.Thread(target=observe, args=(palace,))
    thread.start()
    try:
        assert entered.wait(10)
        set_count(palace, 101)
        code = """
import sys
from pathlib import Path
from mempalace.cli import status_counts
def forbidden(*args):
    Path(sys.argv[2]).write_text('unexpected count read outside lock')
    return None
status_counts._read_counts = forbidden
status_counts.warn_on_count_drop(sys.argv[1])
"""
        probe_marker = tmp_path / "unexpected-probe"
        child = subprocess.run(
            [sys.executable, "-c", code, str(palace), str(probe_marker)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert child.returncode == 0, child.stderr
        assert child.stderr == ""
        assert not probe_marker.exists()
        assert (
            json.loads(state_file(palace).read_text())["collections"]["mempalace_drawers"] == 1202
        )
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    monkeypatch.setattr(status_counts, "_read_counts", original)
    observe(palace)
    assert json.loads(state_file(palace).read_text())["collections"]["mempalace_drawers"] == 101


@pytest.mark.parametrize(
    "commands", [("cmd_status", "cmd_repair_status"), ("cmd_repair_status", "cmd_status")]
)
def test_cli_commands_share_baseline_without_changing_stdout(
    tmp_path, monkeypatch, capsys, commands
):
    import mempalace.cli as cli

    palace = seed(tmp_path / "palace")
    monkeypatch.setattr("mempalace.miner.status", lambda **_: print("existing status"))
    monkeypatch.setattr("mempalace.repair.status", lambda **_: print("existing repair-status"))
    monkeypatch.setattr("mempalace.knowledge_graph.knowledge_graph_notice", lambda *_, **__: None)
    args = SimpleNamespace(palace=str(palace))
    assert getattr(cli, commands[0])(args) is None
    assert capsys.readouterr().err == ""
    set_count(palace, 0, "closets")
    assert getattr(cli, commands[1])(args) is None
    captured = capsys.readouterr()
    assert captured.out in ("existing status\n", "existing repair-status\n")
    assert "mempalace_closets: 1 -> 0" in captured.err


def test_non_chroma_backend_skips_observer(tmp_path, monkeypatch):
    palace = seed(tmp_path / "palace")
    monkeypatch.setattr("mempalace.palace.resolve_backend_name", lambda *_: "sqlite_exact")
    observe(palace)
    assert not state_file(palace).parent.exists()
