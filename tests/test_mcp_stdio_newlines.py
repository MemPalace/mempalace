"""Every stdio entry point ends a JSON-RPC reply with LF, on Windows too.

Text-mode stdout on Windows writes ``\\n`` as ``\\r\\n``. The streams below are
opened the same way, so the tests check the bytes on any platform.
"""

import io
import json
import sys

import pytest

from mempalace import hub_client, mcp_light_server, mcp_proxy, mcp_server

_PING = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}'


class _Hub:
    base_url = "http://hub"

    def post(self, request, *, timeout=None):
        return {"jsonrpc": "2.0", "id": request["id"], "result": {}}


class _NoNewlineStream(io.StringIO):
    """A replaced stream whose reconfigure() does not know ``newline``."""

    def reconfigure(self, *, encoding=None, errors=None):
        pass


@pytest.fixture
def entry_point(request, monkeypatch, tmp_path):
    from _mcp_server_helpers import _keep_server_command_line_state

    _keep_server_command_line_state(monkeypatch)
    for name in (
        "_restore_stdout",
        "_startup_preflight",
        "_start_idle_exit_watchdog",
        "_start_write_stall_watchdog",
        "_maybe_eager_warmup_embedder",
    ):
        monkeypatch.setattr(mcp_server, name, lambda *a, **k: None)
    monkeypatch.setattr(mcp_light_server, "_restore_stdout", lambda: None)
    monkeypatch.setattr(sys, "argv", ["mempalace-mcp", "--palace", str(tmp_path / "palace")])
    hub = _Hub() if request.param == "proxy" else None
    monkeypatch.setattr(hub_client.HubClient, "discover", classmethod(lambda cls, path: hub))
    return {
        "server": mcp_server._run_stdio_loop,
        "proxy": lambda: mcp_proxy._run_proxy_loop("/p"),
        "light": mcp_light_server.main,
    }[request.param]


_every_entry_point = pytest.mark.parametrize(
    "entry_point", ["server", "proxy", "light"], indirect=True
)


@_every_entry_point
def test_replies_end_in_lf(monkeypatch, entry_point):
    out = io.BytesIO()
    stdin = io.TextIOWrapper(io.BytesIO(_PING + b"\r\n" + _PING + b"\n"), encoding="utf-8")
    stdout = io.TextIOWrapper(out, encoding="utf-8", newline="\r\n")
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    entry_point()

    raw = out.getvalue()
    assert b"\r" not in raw
    assert raw.endswith(b"\n")
    assert [json.loads(line)["id"] for line in raw.splitlines()] == [1, 1]


@_every_entry_point
def test_a_stream_that_rejects_newline_still_serves(monkeypatch, entry_point):
    out = _NoNewlineStream()
    monkeypatch.setattr(sys, "stdin", _NoNewlineStream(_PING.decode() + "\n"))
    monkeypatch.setattr(sys, "stdout", out)

    entry_point()

    assert json.loads(out.getvalue())["id"] == 1


def test_a_proxy_that_loads_the_local_server_keeps_lf(monkeypatch, tmp_path):
    """Loading the server restores stdout, so the proxy sets it up a second time."""
    from _mcp_server_helpers import _keep_server_command_line_state

    _keep_server_command_line_state(monkeypatch)
    out = io.BytesIO()
    restored = io.TextIOWrapper(out, encoding="utf-8", newline="\r\n")
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(
        mcp_server, "_restore_stdout", lambda: monkeypatch.setattr(sys, "stdout", restored)
    )
    monkeypatch.setattr(mcp_server, "_start_idle_exit_watchdog", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_start_write_stall_watchdog", lambda: None)
    monkeypatch.setattr(sys, "argv", ["mempalace-mcp", "--palace", str(tmp_path / "palace")])

    mcp_proxy._LocalServer().load()
    sys.stdout.write("{}\n")
    sys.stdout.flush()

    assert out.getvalue() == b"{}\n"
