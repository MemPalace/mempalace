"""A leading ``~`` in a path option means the home directory.

A shell expands it before the program starts. MCP client configs, service files
and other launchers do not, so the program receives the literal character and
used to take it as the name of a folder in the working directory.
"""

import argparse
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

MEGA = "Claude Code v1.0\n" + "first\n" * 12 + "Claude Code v1.0\n" + "second\n" * 12


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home of our own, and an empty working directory beside it."""
    home = tmp_path / "home"
    cwd = tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(cwd)
    return home


def test_server_palace_flag(home, monkeypatch):
    from _mcp_server_helpers import _keep_server_command_line_state

    from mempalace import mcp_server

    _keep_server_command_line_state(monkeypatch)
    mcp_server._apply_server_flags(palace="~/mypal")

    assert Path(os.environ["MEMPALACE_PALACE_PATH"]) == home / "mypal"
    assert Path(mcp_server._config.palace_path) == home / "mypal"


def test_server_tls_files(home, monkeypatch):
    from mempalace import mcp_server

    (home / "cert.pem").write_text("cert")
    (home / "key.pem").write_text("key")
    monkeypatch.setattr(
        mcp_server, "_args", argparse.Namespace(tls_cert="~/cert.pem", tls_key=None)
    )
    monkeypatch.setenv("MEMPALACE_MCP_TLS_KEY", "~/key.pem")

    cert, key = mcp_server._resolve_tls_paths()

    assert (Path(cert), Path(key)) == (home / "cert.pem", home / "key.pem")


def test_secret_file(home, monkeypatch):
    from mempalace.secret_env import read_secret_env

    (home / "token").write_text("s3cret\n", encoding="utf-8")
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", "~/token")

    assert read_secret_env("MEMPALACE_MCP_HTTP_TOKEN") == "s3cret"


@pytest.mark.parametrize("server", ["http://localhost:19530", "https://example.com/~team"])
def test_milvus_uri(home, monkeypatch, server):
    from mempalace.backends.milvus import _MilvusConfig

    monkeypatch.setenv("MEMPALACE_MILVUS_URI", "~/shared.db")
    assert Path(_MilvusConfig.from_options().uri) == home / "shared.db"

    monkeypatch.setenv("MEMPALACE_MILVUS_URI", server)
    assert _MilvusConfig.from_options().uri == server


def test_server_log_file(home):
    # Logging is configured once, when the package is imported.
    result = subprocess.run(
        [sys.executable, "-c", "import mempalace.mcp_server"],
        env={**os.environ, "MEMPALACE_LOG_FILE": "~/mcp.log"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert (home / "mcp.log").is_file(), result.stderr


def test_split_output_dir(home):
    from mempalace.cli import cmd_split

    source = home / "chats"
    source.mkdir()
    (source / "mega.txt").write_text(MEGA, encoding="utf-8")
    (home / "out").mkdir()

    cmd_split(argparse.Namespace(dir="~/chats", output_dir="~/out", dry_run=False, min_sessions=2))

    assert len(list((home / "out").iterdir())) == 2


@pytest.mark.parametrize(
    "argv, env",
    [(["--file", "~/chats/mega.txt"], {}), ([], {"MEMPALACE_SOURCE_DIR": "~/chats"})],
    ids=["--file", "MEMPALACE_SOURCE_DIR"],
)
def test_split_source(home, argv, env):
    # MEMPALACE_SOURCE_DIR is read once, when the module is imported.
    source = home / "chats"
    source.mkdir()
    (source / "mega.txt").write_text(MEGA, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "mempalace.split_mega_files", *argv],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert len(list(source.glob("mega_part*.txt"))) == 2, result.stdout


def test_logstream_watch_state_file(home):
    from mempalace.logstream import resolve_watch_state_file

    assert Path(resolve_watch_state_file("~/cursor.json", "agent")) == home / "cursor.json"


def test_compress_config(home, capsys):
    from mempalace.cli import cmd_compress

    (home / "entities.json").write_text('{"entities": {}}', encoding="utf-8")

    with pytest.raises(SystemExit):  # there is no palace to compress
        cmd_compress(
            argparse.Namespace(
                palace="~/missing", config="~/entities.json", wing=None, dry_run=True
            )
        )

    assert "Loaded entity config" in capsys.readouterr().out


class _Opened(Exception):
    pass


@pytest.mark.parametrize(
    "module, argv, opens",
    [
        (
            "mempalace.closet_llm",
            ["--dry-run", "--endpoint", "http://localhost:1/v1", "--model", "m"],
            "mempalace.palace.get_collection",
        ),
        ("mempalace.diary_ingest", ["--dir", "~/diary"], "mempalace.palace.get_collection"),
        ("mempalace.fact_checker", ["Ana is Bo's sister"], "mempalace.paths.knowledge_graph_path"),
    ],
)
def test_module_palace_flag(home, monkeypatch, module, argv, opens):
    """``python -m <module> --palace ~/mypal`` opens the palace in the home directory."""
    (home / "diary").mkdir()
    (home / "diary" / "2026-01-02.md").write_text("## Notes\n\nA day.\n" * 20, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [module, *argv, "--palace", "~/mypal"])
    monkeypatch.delitem(sys.modules, module, raising=False)

    with patch(opens, side_effect=_Opened) as opened, pytest.raises(_Opened):
        runpy.run_module(module, run_name="__main__")

    assert Path(opened.call_args.args[0]) == home / "mypal"
