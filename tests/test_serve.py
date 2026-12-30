"""Tests for the turnkey `mempalace serve` command (#1877).

These exercise the wrapper's security-relevant behavior — token autogeneration
and 0600 persistence, the secure-by-default non-loopback gate, and that the
bearer token reaches the server by env or file path (never argv, where ``ps``
would show it) — without binding a real socket. ``cmd_serve`` ends by exec'ing the real
server; we intercept ``os.execve`` to capture the child invocation instead.
"""

import argparse
import os
import stat

import pytest

from mempalace import cli
from mempalace.server_registry import load_or_create_server_token, server_token_path


class _ExecCalled(Exception):
    """Raised by the patched os.execve to stop cmd_serve at the exec boundary."""


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Point ~ at a temp dir so server token state never touches the real home."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows
    # Don't inherit a token or an opt-out from the ambient environment.
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", raising=False)
    return tmp_path


@pytest.fixture
def capture_exec(monkeypatch):
    """Capture the child argv/env cmd_serve would launch, instead of running it.

    cmd_serve takes the os.execve branch on POSIX and the subprocess.run branch
    on Windows. Patch both (rather than forcing os.name, which breaks
    Path.home() on Windows) so the test is platform-agnostic.
    """
    import subprocess

    captured = {}

    def _capture(argv, env):
        captured["argv"] = argv
        captured["env"] = env
        raise _ExecCalled()

    monkeypatch.setattr(cli.os, "execve", lambda path, argv, env: _capture(argv, env))
    monkeypatch.setattr(subprocess, "run", lambda argv, env=None, **kw: _capture(argv, env))
    return captured


def _serve_args(tmp_path, **over):
    base = dict(
        host="127.0.0.1",
        port=8765,
        backend=None,
        global_backend=None,
        palace=str(tmp_path / "palace"),
        token=None,
        tls_cert=None,
        tls_key=None,
        read_only=False,
        allow_insecure=False,
        no_token=False,
    )
    base.update(over)
    return argparse.Namespace(**base)


def test_token_helper_creates_0600_and_reuses(isolated_home):
    palace = str(isolated_home / "palace")
    token1, created1 = load_or_create_server_token(palace)
    assert created1 is True
    assert token1

    path = server_token_path(palace)
    assert path.exists()
    if os.name == "posix":
        # POSIX permission bits aren't meaningful on Windows (files report 0o666).
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600, oct(mode)
        dir_mode = stat.S_IMODE(path.parent.stat().st_mode)
        assert dir_mode == 0o700, oct(dir_mode)

    token2, created2 = load_or_create_server_token(palace)
    assert created2 is False
    assert token2 == token1  # stable across restarts


@pytest.mark.parametrize("leftover", [b"", b"\xff\xfe\x00bad"], ids=["empty", "not-utf8"])
def test_token_helper_replaces_a_file_left_by_a_crash(isolated_home, leftover):
    palace = str(isolated_home / "palace")
    path = server_token_path(palace)
    path.parent.mkdir(parents=True)
    path.write_bytes(leftover)

    token, created = load_or_create_server_token(palace)

    assert token and created is True
    assert path.read_text().strip() == token


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_token_helper_never_writes_through_a_symlink(isolated_home):
    palace = str(isolated_home / "palace")
    path = server_token_path(palace)
    path.parent.mkdir(parents=True)
    victim = isolated_home / "victim.txt"
    victim.write_text("")
    try:
        os.symlink(str(victim), str(path))
    except OSError:
        pytest.skip("symlink creation not permitted here")

    token, _created = load_or_create_server_token(palace)

    assert victim.read_text() == ""
    assert not path.is_symlink()
    assert path.read_text().strip() == token


@pytest.mark.parametrize("leftover", [None, b""], ids=["fresh", "empty-leftover"])
def test_concurrent_starts_settle_on_the_token_on_disk(isolated_home, leftover):
    import subprocess
    import sys

    palace = str(isolated_home / "palace")
    path = server_token_path(palace)
    if leftover is not None:
        path.parent.mkdir(parents=True)
        path.write_bytes(leftover)
    child = (
        "import sys;from mempalace import server_registry as s;"
        "print(s.load_or_create_server_token(sys.argv[1])[0])"
    )
    env = dict(os.environ, HOME=str(isolated_home), USERPROFILE=str(isolated_home))
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", child, palace], env=env, stdout=subprocess.PIPE, text=True
        )
        for _ in range(6)
    ]
    tokens = {p.communicate(timeout=120)[0].strip() for p in procs}

    assert tokens == {path.read_text().strip()}


def test_loopback_serve_requires_the_stored_token_by_default(isolated_home, capture_exec, capsys):
    """Any process or OS user on this machine can reach loopback, so it needs a token."""
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="127.0.0.1"))
    env = capture_exec["env"]
    path = server_token_path(str(isolated_home / "palace"))
    assert env.get("MEMPALACE_MCP_HTTP_TOKEN_FILE") == str(path)
    assert "MEMPALACE_MCP_HTTP_TOKEN" not in env
    assert "MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN" not in env
    token = path.read_text().strip()
    assert token
    out = capsys.readouterr().out
    assert "Authorization: Bearer <token>" in out
    assert token not in out


def test_loopback_serve_keeps_an_explicit_token(isolated_home, capture_exec, capsys):
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="127.0.0.1", token="s3cret-token"))
    env = capture_exec["env"]
    assert env.get("MEMPALACE_MCP_HTTP_TOKEN") == "s3cret-token"
    assert all("s3cret-token" not in part for part in capture_exec["argv"])
    assert "s3cret-token" not in capsys.readouterr().out


def test_proxied_loopback_serve_generates_a_token(isolated_home, capture_exec, monkeypatch):
    monkeypatch.setenv("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS", "box.example.ts.net")
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="127.0.0.1"))
    env = capture_exec["env"]
    path = server_token_path(str(isolated_home / "palace"))
    # Handed to the server by path, like any generated token.
    assert env.get("MEMPALACE_MCP_HTTP_TOKEN_FILE") == str(path)
    assert "MEMPALACE_MCP_HTTP_TOKEN" not in env
    assert path.read_text().strip()


def test_no_token_opts_a_loopback_bind_out(isolated_home, capture_exec, capsys):
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="127.0.0.1", no_token=True))
    env = capture_exec["env"]
    assert "MEMPALACE_MCP_HTTP_TOKEN" not in env
    assert "MEMPALACE_MCP_HTTP_TOKEN_FILE" not in env
    # Without it the server would mint the stored token itself.
    assert env.get("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN") == "1"
    assert not server_token_path(str(isolated_home / "palace")).exists()
    assert "none (--no-token)" in capsys.readouterr().out


def test_no_token_is_refused_on_a_network_bind(isolated_home, capture_exec):
    with pytest.raises(SystemExit) as exc:
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0", no_token=True))
    assert exc.value.code == 2
    assert "argv" not in capture_exec


def test_no_token_is_refused_on_a_proxied_loopback_bind(isolated_home, capture_exec, monkeypatch):
    """A proxy publishes this hub, so only --allow-insecure may make it tokenless."""
    monkeypatch.setenv("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS", "memory.example.com")
    with pytest.raises(SystemExit) as exc:
        cli.cmd_serve(_serve_args(isolated_home, host="127.0.0.1", no_token=True))
    assert exc.value.code == 2
    assert "argv" not in capture_exec


def test_non_loopback_autogenerates_token_in_env_not_argv(isolated_home, capture_exec):
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    env = capture_exec["env"]
    argv = capture_exec["argv"]
    path = server_token_path(str(isolated_home / "palace"))
    # Persisted for reuse on the next start (0600 on POSIX), and handed to the
    # server by path, so the value is in neither its argv nor its environment.
    assert path.exists()
    token = path.read_text(encoding="utf-8").strip()
    assert token, "a token must be generated for a network-exposed bind"
    assert env.get("MEMPALACE_MCP_HTTP_TOKEN_FILE") == str(path)
    assert "MEMPALACE_MCP_HTTP_TOKEN" not in env
    assert all(token not in value for value in env.values())
    assert all(token not in part for part in argv)
    assert "--token" not in argv
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_allow_insecure_skips_token_and_sets_escape_hatch(isolated_home, capture_exec):
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0", allow_insecure=True))
    env = capture_exec["env"]
    assert env.get("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN") == "1"
    assert "MEMPALACE_MCP_HTTP_TOKEN" not in env
    assert not server_token_path(str(isolated_home / "palace")).exists()


def test_read_only_flag_forwarded_to_child(isolated_home, capture_exec):
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, read_only=True))
    assert "--read-only" in capture_exec["argv"]


def test_explicit_token_is_used_and_not_in_argv(isolated_home, capture_exec):
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0", token="my-secret-token"))
    env = capture_exec["env"]
    argv = capture_exec["argv"]
    assert env["MEMPALACE_MCP_HTTP_TOKEN"] == "my-secret-token"
    assert all("my-secret-token" not in part for part in argv)
    # An explicitly-provided token is not persisted to the server token file.
    assert not server_token_path(str(isolated_home / "palace")).exists()


def test_token_file_is_passed_by_path(isolated_home, capture_exec, monkeypatch):
    token_file = isolated_home / "token"
    token_file.write_text("file-secret-token\n", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    env = capture_exec["env"]
    assert env["MEMPALACE_MCP_HTTP_TOKEN_FILE"] == str(token_file)
    assert "MEMPALACE_MCP_HTTP_TOKEN" not in env
    assert all("file-secret-token" not in value for value in env.values())
    assert all("file-secret-token" not in part for part in capture_exec["argv"])
    # A configured token is not replaced by an auto-generated one.
    assert not server_token_path(str(isolated_home / "palace")).exists()


def _token_line(out):
    """The `token    :` line of the startup banner."""
    lines = [line for line in out.splitlines() if line.startswith("  token    :")]
    assert len(lines) == 1, out
    return lines[0]


def test_token_file_banner_names_the_file(isolated_home, capture_exec, monkeypatch, capsys):
    # MEMPALACE_MCP_HTTP_TOKEN is unset when the token comes from a file, so the
    # banner names that file, not the palace's stored token, which this server
    # does not use.
    token_file = isolated_home / "token"
    token_file.write_text("file-secret-token\n", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    out = capsys.readouterr().out
    assert _token_line(out) == f"  token    : {token_file}  (from MEMPALACE_MCP_HTTP_TOKEN_FILE)"
    assert str(server_token_path(str(isolated_home / "palace"))) not in out
    assert "file-secret-token" not in out


def test_reused_generated_token_banner_names_the_token_file(isolated_home, capture_exec, capsys):
    # A token generated on an earlier start is reused, not printed again.
    palace = str(isolated_home / "palace")
    token, created = load_or_create_server_token(palace)
    assert created is True
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    out = capsys.readouterr().out
    assert _token_line(out).startswith(f"  token    : {server_token_path(palace)}  (0600;")
    assert token not in out


def test_env_token_banner_names_no_file(isolated_home, capture_exec, monkeypatch, capsys):
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "env-secret-token")
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    out = capsys.readouterr().out
    assert "  token    :" not in out
    assert "env-secret-token" not in out


def test_env_token_is_passed_as_value(isolated_home, capture_exec, monkeypatch):
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "env-secret-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", "")
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    env = capture_exec["env"]
    assert env["MEMPALACE_MCP_HTTP_TOKEN"] == "env-secret-token"
    assert "MEMPALACE_MCP_HTTP_TOKEN_FILE" not in env


def test_explicit_token_drops_an_inherited_token_file(isolated_home, capture_exec, monkeypatch):
    # The server refuses both forms at once, so the flag's value must not
    # reach it beside a token file inherited from the caller's environment.
    token_file = isolated_home / "token"
    token_file.write_text("file-secret-token", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0", token="flag-token"))
    env = capture_exec["env"]
    assert env["MEMPALACE_MCP_HTTP_TOKEN"] == "flag-token"
    assert "MEMPALACE_MCP_HTTP_TOKEN_FILE" not in env


def test_token_and_token_file_together_are_refused(
    isolated_home, capture_exec, monkeypatch, capsys
):
    token_file = isolated_home / "token"
    token_file.write_text("file-secret-token", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "env-secret-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    assert excinfo.value.code == 2
    assert "argv" not in capture_exec
    err = capsys.readouterr().err
    assert "MEMPALACE_MCP_HTTP_TOKEN_FILE" in err
    assert "secret-token" not in err


def test_unreadable_token_file_is_refused(isolated_home, capture_exec, monkeypatch):
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(isolated_home / "missing"))
    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_serve(_serve_args(isolated_home, host="0.0.0.0"))
    assert excinfo.value.code == 2
    assert "argv" not in capture_exec
    # No silent fallback to a freshly generated token.
    assert not server_token_path(str(isolated_home / "palace")).exists()


def test_tls_paths_forwarded_and_validated(isolated_home, capture_exec, tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("x")
    key.write_text("x")
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home, tls_cert=str(cert), tls_key=str(key)))
    argv = capture_exec["argv"]
    assert "--tls-cert" in argv and "--tls-key" in argv


def test_tls_requires_both_cert_and_key(isolated_home, capture_exec, tmp_path):
    cert = tmp_path / "cert.pem"
    cert.write_text("x")
    with pytest.raises(SystemExit):
        cli.cmd_serve(_serve_args(isolated_home, tls_cert=str(cert), tls_key=None))


def test_child_never_imports_from_the_working_directory(isolated_home, capture_exec):
    """The server child runs the installed package, not a cwd ``mempalace/``.

    ``serve`` runs from wherever the operator stands, which may be an untrusted
    checkout. ``python -m mempalace.mcp_server`` would import a ``mempalace/``
    planted there first; the launcher drops the cwd entry and PYTHONSAFEPATH
    keeps 3.11+ from adding it at all.
    """
    with pytest.raises(_ExecCalled):
        cli.cmd_serve(_serve_args(isolated_home))
    argv = capture_exec["argv"]
    assert "-m" not in argv
    assert argv[1] == "-c"
    assert "runpy.run_module('mempalace.mcp_server'" in argv[2]
    assert "del sys.path[0]" in argv[2]
    assert argv[3:7] == ["--transport", "http", "--host", "127.0.0.1"]
    assert capture_exec["env"]["PYTHONSAFEPATH"] == "1"
