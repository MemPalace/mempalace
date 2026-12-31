"""Hub discovery plus CLI and stdio forwarding.

A long-lived HTTP hub (``mempalace serve``) holds the MCP writer lease for
its lifetime, which locks the save hooks' spawned ``mempalace mine`` CLI out
of the palace — transcript capture would silently stop on the hub machine.
These tests cover the fix: the HTTP transport records a per-palace
serverinfo file, and ``cmd_mine`` forwards forwardable mines to the live hub
over HTTP instead of colliding with the lease.

Read-only ``mempalace search`` also forwards to the live hub so agent shell
commands do not cold-load a private copy of a large HNSW index per process.
"""

import argparse
import builtins
import http.client
import io
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mempalace import cli, hub_client, server_registry
from mempalace.config import MempalaceConfig
from tests._hub_fakes import LISTENER_KEY, ProvingHub, answer_healthz

_LEGACY_E5_FINGERPRINT = "1199f1b7ac5fc158c1bc5843c3e3e2bf5d8a1b717c69ccd82412a0b160468b05"


@pytest.fixture
def e5_config_file(isolated_home, monkeypatch):
    from mempalace.generic_onnx_embedding import GenericONNXEmbedding

    config_dir = isolated_home / ".mempalace"
    config_dir.mkdir(exist_ok=True)
    config_path = config_dir / "config.json"
    config_path.write_text(
        json.dumps(
            {"embedding_model": "e5-small", "embedding_device": "cpu", "embedding_threads": 2}
        )
    )
    monkeypatch.setattr(
        GenericONNXEmbedding,
        "_lazy_load",
        lambda _self: pytest.fail("The E5 compatibility probe loaded the model"),
    )
    return config_path


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_HUB_FORWARD", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    return tmp_path


def _mine_args(source_dir, **overrides):
    defaults = dict(
        dir=str(source_dir),
        palace=None,
        backend=None,
        global_backend=None,
        mode="convos",
        wing=None,
        no_gitignore=False,
        include_ignored=None,
        agent="mempalace",
        limit=0,
        redetect_origin=False,
        dry_run=False,
        daemon=False,
        background=False,
        extract="exchange",
        max_chunks_per_file=None,
        kg_extract=False,
        include_subagents=False,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _search_args(**overrides):
    defaults = dict(
        query="needle",
        palace=None,
        backend=None,
        global_backend=None,
        wing=None,
        room=None,
        results=5,
        since=None,
        before=None,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


# ── server_registry ──────────────────────────────────────────────────


class TestServerRegistry:
    def test_write_then_read_live_roundtrip(self, isolated_home):
        palace = str(isolated_home / "palace")
        path = server_registry.write_serverinfo(
            palace,
            host="127.0.0.1",
            port=8765,
            scheme="http",
            read_only=False,
            capabilities=["search_cli_compatible"],
            search_config_fingerprint="config-digest",
            listener_key=LISTENER_KEY,
        )
        if os.name != "nt":
            assert oct(os.stat(path).st_mode & 0o777) == "0o600"
        else:
            assert path.exists()
        info = server_registry.read_live_serverinfo(palace)
        assert info is not None
        assert info["pid"] == os.getpid()
        assert info["port"] == 8765
        assert info["read_only"] is False
        assert info["capabilities"] == ["search_cli_compatible"]
        assert info["search_config_fingerprint"] == "config-digest"

    def test_shares_directory_with_server_token(self, isolated_home):
        palace = str(isolated_home / "palace")
        assert (
            server_registry.serverinfo_path(palace).parent
            == server_registry.server_token_path(palace).parent
        )

    def test_dead_pid_record_is_ignored(self, isolated_home):
        palace = str(isolated_home / "palace")
        path = server_registry.serverinfo_path(palace)
        path.parent.mkdir(parents=True)
        # PID 2**22+5 is above the default macOS/Linux pid_max — never alive.
        path.write_text(
            json.dumps({"pid": 2**22 + 5, "host": "127.0.0.1", "port": 8765, "scheme": "http"})
        )
        assert server_registry.read_live_serverinfo(palace) is None

    def test_missing_or_corrupt_record_is_ignored(self, isolated_home):
        palace = str(isolated_home / "palace")
        assert server_registry.read_live_serverinfo(palace) is None
        path = server_registry.serverinfo_path(palace)
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        assert server_registry.read_live_serverinfo(palace) is None

    def test_clear_only_removes_own_record(self, isolated_home):
        palace = str(isolated_home / "palace")
        server_registry.write_serverinfo(
            palace,
            host="127.0.0.1",
            port=8765,
            scheme="http",
            read_only=False,
            listener_key=LISTENER_KEY,
        )
        path = server_registry.serverinfo_path(palace)
        # Another (newer) hub's record must survive our atexit cleanup.
        other = json.loads(path.read_text())
        other["pid"] = os.getpid() + 1
        path.write_text(json.dumps(other))
        server_registry.clear_serverinfo(palace)
        assert path.exists()
        # Our own record is removed.
        own = json.loads(path.read_text())
        own["pid"] = os.getpid()
        path.write_text(json.dumps(own))
        server_registry.clear_serverinfo(palace)
        assert not path.exists()

    def test_wildcard_bind_dialed_via_loopback(self):
        info = {"host": "0.0.0.0", "port": 9999, "scheme": "http"}
        assert server_registry.client_base_url(info) == "http://127.0.0.1:9999"
        info = {"host": "192.168.0.7", "port": 9999, "scheme": "https"}
        assert server_registry.client_base_url(info) == "https://192.168.0.7:9999"

    def test_target_palace_token_precedes_process_environment(self, isolated_home, monkeypatch):
        palace = str(isolated_home / "palace-b")
        token_path = server_registry.server_token_path(palace)
        token_path.parent.mkdir(parents=True)
        token_path.write_text("palace-b-token\n")
        monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "palace-a-token")

        assert server_registry.load_server_tokens(palace)[0] == "palace-b-token"

    def test_process_environment_is_fallback_without_palace_token(self, isolated_home, monkeypatch):
        palace = str(isolated_home / "palace")
        monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "explicit-token")

        assert server_registry.load_server_tokens(palace) == ("explicit-token",)


# ── mine forwarding ──────────────────────────────────────────────────


class _FakeHub:
    """Minimal /healthz + /mcp endpoint standing in for `mempalace serve`."""

    def __init__(
        self,
        mine_result=None,
        search_result=None,
        sync_result=None,
        rpc_error=None,
        required_token=None,
        diary_result=None,
    ):
        self.requests = []
        self.auth_headers = []
        outer = self

        mine_result = mine_result or {"success": True, "mode": "convos", "output": "filed 1"}
        diary_result = diary_result or {"success": True, "entry_id": "diary_1"}
        search_result = search_result or {
            "query": "needle",
            "filters": {"wing": None, "room": None},
            "results": [
                {
                    "text": "matching drawer",
                    "wing": "project",
                    "room": "decisions",
                    "source_file": "notes.md",
                    "similarity": 0.91,
                    "bm25_score": 1.25,
                }
            ],
        }
        sync_result = sync_result or {
            "success": True,
            "scanned": 10,
            "kept": 8,
            "gitignored": 1,
            "missing": 1,
            "unresolved": 0,
            "no_source": 0,
            "out_of_scope": 0,
            "by_source": {},
            "unresolved_by_source": {},
            "removed_drawers": 0,
            "removed_closets": 0,
        }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if not answer_healthz(self):
                    self.send_error(404)

            def do_POST(self):
                authorization = self.headers.get("Authorization")
                outer.auth_headers.append(authorization)
                if required_token is not None and authorization != f"Bearer {required_token}":
                    # Like the real hub: read the body before refusing, or the
                    # close can reset the connection ahead of the 401 on Windows.
                    self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    self.send_error(401)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                request = json.loads(self.rfile.read(length))
                outer.requests.append(request)
                if rpc_error is not None:
                    payload = {"jsonrpc": "2.0", "id": request.get("id"), "error": rpc_error}
                else:
                    tool_name = request.get("params", {}).get("name")
                    if tool_name == "mempalace_search":
                        tool_result = search_result
                    elif tool_name == "mempalace_sync":
                        tool_result = sync_result
                    elif tool_name == "mempalace_diary_write":
                        tool_result = diary_result
                    else:
                        tool_result = mine_result
                    payload = {
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "result": {"content": [{"type": "text", "text": json.dumps(tool_result)}]},
                    }
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def fake_hub(isolated_home):
    hub = _FakeHub()
    yield hub
    hub.stop()


def _register_hub(palace, hub, read_only=False, capabilities=None, search_config_fingerprint=None):
    if capabilities is None:
        capabilities = ["search_cli_compatible"]
    if search_config_fingerprint is None:
        search_config_fingerprint = MempalaceConfig(palace_path=palace).search_config_fingerprint
    server_registry.write_serverinfo(
        palace,
        host="127.0.0.1",
        port=hub.port,
        scheme="http",
        read_only=read_only,
        capabilities=capabilities,
        search_config_fingerprint=search_config_fingerprint,
        listener_key=LISTENER_KEY,
    )


def _disown_record(palace):
    """Re-stamp the serverinfo pid so the record looks like another process's
    hub. ``write_serverinfo`` records our own pid, which a client correctly
    refuses to dial — that is the "I am the hub" guard, not a missing hub."""
    path = server_registry.serverinfo_path(palace)
    record = json.loads(path.read_text())
    parent_pid = os.getppid()
    assert parent_pid != os.getpid()
    assert server_registry._pid_alive(parent_pid)
    record["pid"] = parent_pid
    path.write_text(json.dumps(record))


@pytest.mark.parametrize("entry", ["thin", "light", "full"])
@pytest.mark.parametrize(
    "hub_version, forwards",
    [("legacy", False), ("missing", False), ("pinned", True), ("minilm-missing", True)],
)
def test_stdio_entry_points_check_e5_before_forwarding(
    entry, hub_version, forwards, isolated_home, e5_config_file, fake_hub, monkeypatch
):
    from _mcp_server_helpers import _keep_server_command_line_state

    from mempalace import mcp_light_server, mcp_proxy, mcp_server, update_awareness

    if hub_version == "minilm-missing":
        e5_config_file.write_text('{"embedding_model": "minilm"}')
    palace = str(isolated_home / "palace")
    fingerprint = _LEGACY_E5_FINGERPRINT if hub_version == "legacy" else None
    _register_hub(palace, fake_hub, search_config_fingerprint=fingerprint)
    _disown_record(palace)
    if hub_version.endswith("missing"):
        path = server_registry.serverinfo_path(palace)
        record = json.loads(path.read_text())
        del record["search_config_fingerprint"]
        path.write_text(json.dumps(record))

    _keep_server_command_line_state(monkeypatch)
    monkeypatch.setattr(mcp_server, "_config", MempalaceConfig())
    for name in (
        "_restore_stdout",
        "_startup_preflight",
        "_install_shutdown_signal_handlers",
        "_maybe_eager_warmup_embedder",
        "_start_idle_exit_watchdog",
        "_start_write_stall_watchdog",
    ):
        monkeypatch.setattr(mcp_server, name, lambda: None)
    monkeypatch.setattr(mcp_light_server, "_restore_stdout", lambda: None)
    monkeypatch.setattr(update_awareness, "schedule_update_check", lambda: None)
    monkeypatch.setenv("PYTHONPATH", "")

    local_calls = []

    def handle_local(request):
        local_calls.append(request["params"]["name"])
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"content": [{"type": "text", "text": '{"results": []}'}]},
        }

    monkeypatch.setattr(mcp_server, "handle_request", handle_local)
    requests = [
        {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
    ]
    for req_id, (target, args) in enumerate(
        (("search", {"query": "needle"}), ("check_duplicate", {"content": "needle"})), start=12
    ):
        params = (
            {"name": "palace_query", "arguments": {"target": target, **args}}
            if entry == "light"
            else {"name": f"mempalace_{target}", "arguments": args}
        )
        requests.append({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": params})
    monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(r) + "\n" for r in requests)))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    args = ["mempalace-light-mcp" if entry == "light" else "mempalace-mcp", "--palace", palace]
    if entry == "full":
        args.append("--read-only")  # The console script delegates to full stdio.
    monkeypatch.setattr(sys, "argv", args)

    (mcp_light_server.main if entry == "light" else mcp_proxy.main)()

    tools = ["mempalace_search", "mempalace_check_duplicate"]
    hub_tools = [r["params"]["name"] for r in fake_hub.requests if r["method"] == "tools/call"]
    assert hub_tools == (tools if forwards else [])
    assert local_calls == ([] if forwards else tools)
    replies = list(map(json.loads, output.getvalue().splitlines()))
    assert [r["id"] for r in replies] == [10, 11, 12, 13]
    assert all("result" in r for r in replies)
    if entry == "light":
        assert len(replies[1]["result"]["tools"]) == 3
    else:
        assert [r["method"] for r in fake_hub.requests[:2]] == ["initialize", "tools/list"]


def test_light_stdio_rechecks_e5_when_the_hub_restarts(isolated_home, e5_config_file, monkeypatch):
    from mempalace import mcp_light_server

    palace = str(isolated_home / "palace")
    current = MempalaceConfig(palace_path=palace).search_config_fingerprint
    old = hub_client.HubClient(
        palace, {"port": 8765, "listener_key": "old", "search_config_fingerprint": current}
    )
    restart = hub_client.HubClient(
        palace,
        {"port": 8765, "listener_key": "new", "search_config_fingerprint": _LEGACY_E5_FINGERPRINT},
    )
    proxy = mcp_light_server._LightHubProxy(old, palace)
    monkeypatch.setattr(hub_client.HubClient, "discover", classmethod(lambda cls, _path: restart))

    def offline(_request):
        raise hub_client.HubIdentityError("Hub restarted")

    sent = []
    monkeypatch.setattr(old, "post", offline)
    monkeypatch.setattr(restart, "post", sent.append)
    monkeypatch.setattr(proxy, "_fallback_local", lambda _request, **kwargs: kwargs)

    response = proxy.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "palace_query",
                "arguments": {"target": "search", "query": "needle"},
            },
        }
    )

    assert sent == []
    assert response == {"local_only": True}


class TestForwardMineToHub:
    def test_forwards_when_hub_alive(self, isolated_home, tmp_path, fake_hub, capsys):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        args = _mine_args(tmp_path / "convos", wing="myproj")
        handled = cli._forward_mine_to_hub(args, palace)
        assert handled is True
        (request,) = fake_hub.requests
        assert request["params"]["name"] == "mempalace_mine"
        arguments = request["params"]["arguments"]
        assert arguments["mode"] == "convos"
        assert arguments["wing"] == "myproj"
        assert arguments["source"] == str(tmp_path / "convos")
        out = capsys.readouterr().out
        assert "forwarding mine to palace hub" in out
        assert "filed 1" in out

    def test_attaches_bearer_token_when_present(self, isolated_home, tmp_path, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        token_path = server_registry.server_token_path(palace)
        token_path.write_text("sekrit\n")
        cli._forward_mine_to_hub(_mine_args(tmp_path), palace)
        assert fake_hub.auth_headers == ["Bearer sekrit"]

    def test_uses_target_palace_token_instead_of_unrelated_environment_token(
        self, isolated_home, tmp_path, monkeypatch
    ):
        palace = str(isolated_home / "palace-b")
        hub = _FakeHub(required_token="palace-b-token")
        try:
            _register_hub(palace, hub)
            server_registry.server_token_path(palace).write_text("palace-b-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "palace-a-token")

            assert cli._forward_mine_to_hub(_mine_args(tmp_path), palace) is True
            assert hub.auth_headers == ["Bearer palace-b-token"]
            assert len(hub.requests) == 1
        finally:
            hub.stop()

    def test_retries_process_token_after_stale_palace_token_401(
        self, isolated_home, tmp_path, monkeypatch
    ):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="current-token")
        try:
            _register_hub(palace, hub)
            server_registry.server_token_path(palace).write_text("stale-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")

            assert cli._forward_mine_to_hub(_mine_args(tmp_path), palace) is True
            assert hub.auth_headers == ["Bearer stale-token", "Bearer current-token"]
            assert len(hub.requests) == 1
        finally:
            hub.stop()

    def test_no_hub_returns_false(self, isolated_home, tmp_path):
        palace = str(isolated_home / "palace")
        assert cli._forward_mine_to_hub(_mine_args(tmp_path), palace) is False

    def test_read_only_hub_not_forwarded(self, isolated_home, tmp_path, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, read_only=True)
        assert cli._forward_mine_to_hub(_mine_args(tmp_path), palace) is False
        assert fake_hub.requests == []

    def test_env_kill_switch(self, isolated_home, tmp_path, fake_hub, monkeypatch):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        monkeypatch.setenv("MEMPALACE_HUB_FORWARD", "0")
        assert cli._forward_mine_to_hub(_mine_args(tmp_path), palace) is False
        assert fake_hub.requests == []

    def test_unreachable_hub_falls_back(self, isolated_home, tmp_path):
        palace = str(isolated_home / "palace")
        # Bind-then-close: the port is real but nothing listens on it.
        probe = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        dead_port = probe.server_address[1]
        probe.server_close()
        server_registry.write_serverinfo(
            palace,
            host="127.0.0.1",
            port=dead_port,
            scheme="http",
            read_only=False,
            listener_key=LISTENER_KEY,
        )
        assert cli._forward_mine_to_hub(_mine_args(tmp_path), palace) is False

    def test_hub_mine_failure_exits_nonzero(self, isolated_home, tmp_path, capsys):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(mine_result={"success": False, "error": "boom"})
        try:
            _register_hub(palace, hub)
            with pytest.raises(SystemExit) as exc:
                cli._forward_mine_to_hub(_mine_args(tmp_path), palace)
            assert exc.value.code == 1
            assert "boom" in capsys.readouterr().err
        finally:
            hub.stop()

    def test_hub_rpc_error_exits_nonzero_without_direct_fallback(
        self, isolated_home, tmp_path, capsys
    ):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(rpc_error={"code": -32003, "message": "read-only server"})
        try:
            _register_hub(palace, hub)
            with pytest.raises(SystemExit):
                cli._forward_mine_to_hub(_mine_args(tmp_path), palace)
            assert "read-only server" in capsys.readouterr().err
        finally:
            hub.stop()


def _sync_args(source_dir=None, **overrides):
    defaults = dict(
        dir=str(source_dir) if source_dir else None,
        root=[],
        palace=None,
        backend=None,
        global_backend=None,
        wing=None,
        dry_run=True,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class TestForwardSyncToHub:
    def test_forwards_when_hub_alive(self, isolated_home, tmp_path, fake_hub, capsys):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        args = _sync_args(tmp_path / "convos")
        handled = cli._forward_sync_to_hub(args, palace)
        assert handled is True
        (request,) = fake_hub.requests
        assert request["params"]["name"] == "mempalace_sync"
        arguments = request["params"]["arguments"]
        assert arguments["apply"] is False
        assert arguments["project_dir"] == os.path.abspath(str(tmp_path / "convos"))
        out = capsys.readouterr().out
        assert "forwarding sync to palace hub" in out
        assert "DRY RUN" in out

    def test_no_hub_returns_false(self, isolated_home, tmp_path):
        palace = str(isolated_home / "palace")
        assert cli._forward_sync_to_hub(_sync_args(tmp_path), palace) is False

    def test_multi_root_stays_direct(self, tmp_path):
        args = _sync_args(tmp_path / "a", root=[str(tmp_path / "b")])
        assert cli._sync_args_forwardable(args) is False

    def test_explicit_backend_is_not_forwardable(self, tmp_path):
        args = _sync_args(tmp_path, backend="chroma")
        assert cli._sync_args_forwardable(args) is False


class TestForwardSearchToHub:
    def test_forwards_to_read_only_hub_and_prints_cli_results(self, isolated_home, capsys):
        palace = str(isolated_home / "palace")
        hub = _FakeHub()
        try:
            _register_hub(palace, hub, read_only=True)
            args = _search_args(
                wing="project",
                room="decisions",
                results=8,
                since="2026-08-01",
                before="2026-09-01",
            )
            assert cli._forward_search_to_hub(args, palace) is True
            (request,) = hub.requests
            assert request["params"]["name"] == "mempalace_search"
            assert request["params"]["arguments"] == {
                "query": "needle",
                "limit": 8,
                "cli_compatible": True,
                "wing": "project",
                "room": "decisions",
                "since": "2026-08-01",
                "before": "2026-09-01",
            }
            out = capsys.readouterr().out
            assert 'Results for: "needle"' in out
            assert "project / decisions" in out
            assert "matching drawer" in out
        finally:
            hub.stop()

    def test_prints_cli_compatible_hub_output_verbatim(self, isolated_home, capsys):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(search_result={"query": "needle", "cli_output": "exact CLI output\n"})
        try:
            _register_hub(palace, hub)
            assert cli._forward_search_to_hub(_search_args(), palace) is True
            assert capsys.readouterr().out == "exact CLI output\n"
        finally:
            hub.stop()

    def test_prints_cli_compatible_hub_stderr_verbatim(self, isolated_home, capsys):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(
            search_result={
                "query": "needle",
                "cli_output": "exact CLI output\n",
                "cli_error_output": "legacy metric warning\n",
            }
        )
        try:
            _register_hub(palace, hub)
            assert cli._forward_search_to_hub(_search_args(), palace) is True
            captured = capsys.readouterr()
            assert captured.out == "exact CLI output\n"
            assert "forwarding search to palace hub" in captured.err
            assert captured.err.endswith("legacy metric warning\n")
        finally:
            hub.stop()

    @pytest.mark.parametrize("local_token", [None, "stale-token"])
    def test_authenticated_hub_without_matching_token_fails_closed(
        self, isolated_home, local_token, capsys
    ):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="actual-token")
        try:
            _register_hub(palace, hub)
            if local_token is not None:
                server_registry.server_token_path(palace).write_text(local_token)

            with pytest.raises(SystemExit) as exc:
                cli._forward_search_to_hub(_search_args(), palace)
            assert exc.value.code == 1
            assert "not falling back to a local search" in capsys.readouterr().err
            assert hub.requests == []
        finally:
            hub.stop()

    def test_registered_matching_hub_health_failure_does_not_load_local_index(
        self, isolated_home, fake_hub, monkeypatch, capsys
    ):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        monkeypatch.setattr(hub_client.HubClient, "healthy", lambda self: False)

        real_import = builtins.__import__

        def reject_local_searcher(name, *args, **kwargs):
            if name == "mempalace.searcher":
                raise AssertionError("a failed hub must not cold-load local HNSW")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", reject_local_searcher)
        with pytest.raises(SystemExit) as exc:
            cli.cmd_search(_search_args(palace=palace))
        assert exc.value.code == 1
        assert "not falling back to a local search" in capsys.readouterr().err
        assert fake_hub.requests == []

    def test_authenticated_hub_with_matching_token_forwards(self, isolated_home):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="actual-token")
        try:
            _register_hub(palace, hub)
            server_registry.server_token_path(palace).write_text("actual-token")

            assert cli._forward_search_to_hub(_search_args(), palace) is True
            assert len(hub.requests) == 1
            assert hub.auth_headers == ["Bearer actual-token"]
        finally:
            hub.stop()

    def test_authenticated_hub_uses_matching_environment_token(self, isolated_home, monkeypatch):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="environment-token")
        try:
            _register_hub(palace, hub)
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "environment-token")

            assert cli._forward_search_to_hub(_search_args(), palace) is True
            assert len(hub.requests) == 1
            assert hub.auth_headers == ["Bearer environment-token"]
        finally:
            hub.stop()

    def test_authenticated_hub_prefers_target_token_over_unrelated_environment(
        self, isolated_home, monkeypatch
    ):
        palace = str(isolated_home / "palace-b")
        hub = _FakeHub(required_token="palace-b-token")
        try:
            _register_hub(palace, hub)
            server_registry.server_token_path(palace).write_text("palace-b-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "palace-a-token")

            assert cli._forward_search_to_hub(_search_args(), palace) is True
            assert hub.auth_headers == ["Bearer palace-b-token"]
            assert len(hub.requests) == 1
        finally:
            hub.stop()

    def test_authenticated_hub_retries_process_token_after_stale_palace_token(
        self, isolated_home, monkeypatch
    ):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="current-token")
        try:
            _register_hub(palace, hub)
            server_registry.server_token_path(palace).write_text("stale-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")

            assert cli._forward_search_to_hub(_search_args(), palace) is True
            assert hub.auth_headers == ["Bearer stale-token", "Bearer current-token"]
            assert len(hub.requests) == 1
        finally:
            hub.stop()

    def test_no_hub_or_kill_switch_keeps_direct_path(self, isolated_home, monkeypatch, fake_hub):
        palace = str(isolated_home / "palace")
        assert cli._forward_search_to_hub(_search_args(), palace) is False
        _register_hub(palace, fake_hub)
        monkeypatch.setenv("MEMPALACE_HUB_FORWARD", "0")
        assert cli._forward_search_to_hub(_search_args(), palace) is False
        assert fake_hub.requests == []

    def test_old_hub_without_cli_compatible_capability_keeps_direct_path(
        self, isolated_home, fake_hub
    ):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, capabilities=[])
        assert cli._forward_search_to_hub(_search_args(), palace) is False
        assert fake_hub.requests == []

    def test_persisted_config_drift_keeps_direct_path(self, isolated_home, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "config.json").write_text(
            json.dumps({"backend": "qdrant", "palace_path": palace})
        )

        assert cli._forward_search_to_hub(_search_args(), palace) is False
        assert fake_hub.requests == []

    def test_artifact_detected_backend_config_drift_keeps_direct_path(
        self, isolated_home, fake_hub, monkeypatch
    ):
        monkeypatch.delenv("MEMPALACE_BACKEND", raising=False)
        monkeypatch.delenv("MEMPALACE_BACKEND_EXPLICIT", raising=False)
        palace_path = isolated_home / "palace"
        palace_path.mkdir()
        (palace_path / "qdrant_backend.json").write_text("{}")
        palace = str(palace_path)
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        config_path = config_dir / "config.json"
        config_path.write_text(json.dumps({"qdrant_timeout": 5}))
        _register_hub(palace, fake_hub)
        config_path.write_text(json.dumps({"qdrant_timeout": 15}))

        assert cli._forward_search_to_hub(_search_args(), palace) is False
        assert fake_hub.requests == []

    def test_hook_setting_write_keeps_hub_path(self, isolated_home, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)

        MempalaceConfig().set_hook_setting("silent_save", True)

        assert cli._forward_search_to_hub(_search_args(), palace) is True
        assert len(fake_hub.requests) == 1

    def test_invalid_inactive_backend_setting_keeps_hub_path(self, isolated_home, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "config.json").write_text(json.dumps({"milvus_consistency_level": "invalid"}))

        assert cli._forward_search_to_hub(_search_args(), palace) is True
        assert len(fake_hub.requests) == 1

    @pytest.mark.parametrize(
        ("setting", "value"),
        [
            ("embedding_api_key", "rotated-secret"),
            ("embedding_api_model", "new-api-model"),
            ("embedding_api_url", "https://embeddings.example.test"),
        ],
    )
    def test_dormant_embedding_api_config_keeps_hub_path(
        self, isolated_home, fake_hub, setting, value
    ):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "config.json").write_text(json.dumps({setting: value}))

        assert cli._forward_search_to_hub(_search_args(), palace) is True
        assert len(fake_hub.requests) == 1

    def test_active_embedding_api_config_drift_keeps_direct_path(self, isolated_home, fake_hub):
        palace = str(isolated_home / "palace")
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        config_path = config_dir / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "embedding_model": "openai-compat",
                    "embedding_api_model": "embed-v1",
                    "embedding_api_url": "https://old.example.test",
                }
            )
        )
        _register_hub(palace, fake_hub)
        config_path.write_text(
            json.dumps(
                {
                    "embedding_model": "openai-compat",
                    "embedding_api_model": "embed-v1",
                    "embedding_api_url": "https://new.example.test",
                }
            )
        )

        assert cli._forward_search_to_hub(_search_args(), palace) is False
        assert fake_hub.requests == []

    @pytest.mark.parametrize(
        ("setting", "value"),
        [("embedding_device", "cpu"), ("embedding_threads", 2)],
    )
    def test_dormant_local_embedding_config_keeps_hub_path(
        self, isolated_home, fake_hub, setting, value
    ):
        palace = str(isolated_home / "palace")
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        config_path = config_dir / "config.json"
        config = {
            "embedding_model": "openai-compat",
            "embedding_api_model": "embed-v1",
            "embedding_api_url": "https://embeddings.example.test",
        }
        config_path.write_text(json.dumps(config))
        _register_hub(palace, fake_hub)
        config[setting] = value
        config_path.write_text(json.dumps(config))

        assert cli._forward_search_to_hub(_search_args(), palace) is True
        assert len(fake_hub.requests) == 1

    @pytest.mark.parametrize("legacy_hub", [True, False], ids=["legacy-hub", "pinned-hub"])
    def test_cmd_search_checks_e5_vector_space(
        self, isolated_home, fake_hub, monkeypatch, legacy_hub
    ):
        from mempalace import searcher
        from mempalace.generic_onnx_embedding import GenericONNXEmbedding

        palace = str(isolated_home / "palace")
        config_dir = isolated_home / ".mempalace"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "config.json").write_text(
            json.dumps(
                {"embedding_model": "e5-small", "embedding_device": "cpu", "embedding_threads": 2}
            )
        )

        def unexpected_model_load(_self):
            pytest.fail("Checking the E5 fingerprint loaded the model")

        monkeypatch.setattr(GenericONNXEmbedding, "_lazy_load", unexpected_model_load)
        # Captured from the pre-pin Hub with the same file configuration.
        legacy_fingerprint = "1199f1b7ac5fc158c1bc5843c3e3e2bf5d8a1b717c69ccd82412a0b160468b05"
        _register_hub(
            palace, fake_hub, search_config_fingerprint=legacy_fingerprint if legacy_hub else None
        )
        direct_calls = []
        monkeypatch.setattr(searcher, "search", lambda **kwargs: direct_calls.append(kwargs))
        args = _search_args(palace=palace)
        assert cli._search_args_forwardable(args)

        cli.cmd_search(args)

        if legacy_hub:
            assert fake_hub.requests == []
            (call,) = direct_calls
            assert call["palace_path"] == palace
        else:
            assert direct_calls == []
            (request,) = fake_hub.requests
            assert request["params"]["name"] == "mempalace_search"

    def test_hub_start_environment_drift_keeps_direct_path(
        self, isolated_home, fake_hub, monkeypatch
    ):
        palace = str(isolated_home / "palace")
        monkeypatch.setenv("MEMPALACE_BACKEND", "qdrant")
        hub_fingerprint = MempalaceConfig(palace_path=palace).search_config_fingerprint
        monkeypatch.delenv("MEMPALACE_BACKEND")
        _register_hub(
            palace,
            fake_hub,
            search_config_fingerprint=hub_fingerprint,
        )

        assert cli._forward_search_to_hub(_search_args(), palace) is False
        assert fake_hub.requests == []

    def test_hub_rpc_error_exits_without_local_fallback(self, isolated_home, capsys):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(rpc_error={"code": -32000, "message": "search failed"})
        try:
            _register_hub(palace, hub)
            with pytest.raises(SystemExit) as exc:
                cli._forward_search_to_hub(_search_args(), palace)
            assert exc.value.code == 1
            assert "search failed" in capsys.readouterr().err
        finally:
            hub.stop()

    def test_cmd_search_does_not_open_local_searcher_when_hub_handles_request(
        self, isolated_home, fake_hub, monkeypatch
    ):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        args = _search_args(palace=palace)

        real_import = builtins.__import__

        def import_without_local_searcher(name, *args, **kwargs):
            if name == "mempalace.searcher":
                raise AssertionError("forwarded search must not import the local storage stack")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", import_without_local_searcher)
        cli.cmd_search(args)
        assert len(fake_hub.requests) == 1

    def test_max_distance_is_forwarded_to_a_hub_that_supports_it(self, isolated_home, fake_hub):
        # A live hub owns the palace index: a search with --max-distance must
        # reach it with the cutoff, not cold-load a second index or lose it.
        palace = str(isolated_home / "palace")
        _register_hub(
            palace, fake_hub, capabilities=["search_cli_compatible", "search_cli_max_distance"]
        )
        args = _search_args(max_distance=0.5)
        assert cli._search_args_forwardable(args) is True
        assert cli._forward_search_to_hub(args, palace) is True
        (request,) = fake_hub.requests
        assert request["params"]["arguments"]["max_distance"] == 0.5

    def test_max_distance_keeps_direct_path_on_a_hub_without_support(self, isolated_home, fake_hub):
        # An older hub refuses max_distance in cli-compatible mode. The direct
        # search honours the cutoff; forwarding without it would drop it.
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        assert cli._forward_search_to_hub(_search_args(max_distance=0.5), palace) is False
        assert fake_hub.requests == []

    def test_search_without_max_distance_does_not_send_one(self, isolated_home, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(
            palace, fake_hub, capabilities=["search_cli_compatible", "search_cli_max_distance"]
        )
        assert cli._forward_search_to_hub(_search_args(), palace) is True
        (request,) = fake_hub.requests
        assert "max_distance" not in request["params"]["arguments"]

    def test_explicit_backend_is_not_forwardable(self):
        assert cli._search_args_forwardable(_search_args()) is True
        assert cli._search_args_forwardable(_search_args(backend="sqlite_exact")) is False

    @pytest.mark.parametrize("length", [201, 250, 251])
    def test_query_the_hub_would_sanitize_is_not_forwardable(self, length):
        assert cli._search_args_forwardable(_search_args(query="x" * 200)) is True
        assert cli._search_args_forwardable(_search_args(query="x" * length)) is False

    def test_query_the_hub_would_strip_is_not_forwardable(self):
        assert cli._search_args_forwardable(_search_args(query=" needle ")) is False

    @pytest.mark.parametrize("results", [0, -1, 101, 500])
    def test_result_count_outside_mcp_range_is_not_forwardable(self, results):
        assert cli._search_args_forwardable(_search_args(results=results)) is False

    @pytest.mark.parametrize("results", [1, 100])
    def test_result_count_at_mcp_boundaries_is_forwardable(self, results):
        assert cli._search_args_forwardable(_search_args(results=results)) is True

    @pytest.mark.parametrize(
        "overrides",
        [
            {"wing": "sales/2026"},
            {"room": " release_notes "},
            {"wing": ""},
        ],
    )
    def test_name_filter_the_hub_rejects_or_rewrites_is_not_forwardable(self, overrides):
        assert cli._search_args_forwardable(_search_args(**overrides)) is False

    def test_valid_name_filters_are_forwardable(self):
        assert (
            cli._search_args_forwardable(_search_args(wing="sales_2026", room="release_notes"))
            is True
        )

    @pytest.mark.parametrize(
        "env_name",
        [
            "MEMPALACE_LANG",
            "MEMPAL_LANG",
            "MEMPALACE_BACKEND",
            "MEMPALACE_EMBEDDING_MODEL",
            "MEMPALACE_EMBEDDING_API_URL",
            "MEMPALACE_QDRANT_URL",
            "MEMPALACE_QDRANT_API_KEY_FILE",
        ],
    )
    def test_per_invocation_search_override_is_not_forwardable(self, monkeypatch, env_name):
        from mempalace.hub_client import SEARCH_OVERRIDE_ENV_VARS

        for name in SEARCH_OVERRIDE_ENV_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(env_name, "en")
        assert cli._search_args_forwardable(_search_args()) is False

    def test_blank_language_override_does_not_disable_forwarding(self, monkeypatch):
        monkeypatch.setenv("MEMPALACE_LANG", "  ")
        monkeypatch.setenv("MEMPAL_LANG", "")
        assert cli._search_args_forwardable(_search_args()) is True


def _checkpoint_payload():
    """The payload ``_save_diary_direct`` hands the detached checkpoint child."""
    return {
        "entry": "CHECKPOINT:2026-09-29|msgs:3",
        "agent_name": "claude",
        "topic": "checkpoint",
        "wing": "wing_project",
        "messages_folded": 3,
        "session_id": "sess1",
        "exchange_count": 3,
        "ack_ts": "2026-09-29T00:00:00Z",
    }


class TestForwardDiaryWriteToHub:
    """The save-hook diary checkpoint must reach a hub that holds the writer
    lease (#2614).

    A long-lived ``mempalace serve`` is the palace's only writer, so an
    in-process ``tool_diary_write`` is refused for as long as it runs and the
    per-save checkpoint is lost. The transcript mine survives only because
    ``cmd_mine`` forwards to the hub; the diary path had no such forward.
    """

    def test_an_impostor_after_the_health_check_leaves_the_write_to_the_caller(
        self, isolated_home, monkeypatch
    ):
        """The hub that passed the probe was replaced before the call: nothing was sent."""
        from mempalace.hub_client import HubClient, forward_tool_call

        palace = str(isolated_home / "palace")
        impostor = ProvingHub(key="not-the-recorded-key")
        try:
            server_registry.write_serverinfo(
                palace,
                host="127.0.0.1",
                port=impostor.port,
                scheme="http",
                read_only=False,
                listener_key=LISTENER_KEY,
            )
            _disown_record(palace)
            monkeypatch.setattr(HubClient, "healthy", lambda self, timeout=0: True)
            result = forward_tool_call(palace, "mempalace_diary_write", {"entry": "private"})
        finally:
            impostor.stop()
        assert result == (False, None)
        assert impostor.bodies == [] and impostor.tokens == []

    def test_forwards_the_checkpoint_and_returns_the_hub_result(self, isolated_home, fake_hub):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        _disown_record(palace)

        handled, result = hub_client.forward_tool_call(
            palace,
            "mempalace_diary_write",
            {"agent_name": "claude", "entry": "CHECKPOINT:2026-09-29", "topic": "checkpoint"},
        )

        assert handled is True
        assert result == {"success": True, "entry_id": "diary_1"}
        (request,) = fake_hub.requests
        assert request["method"] == "tools/call"
        assert request["params"]["name"] == "mempalace_diary_write"
        assert request["params"]["arguments"] == {
            "agent_name": "claude",
            "entry": "CHECKPOINT:2026-09-29",
            "topic": "checkpoint",
        }

    def test_no_hub_leaves_the_write_to_the_caller(self, isolated_home):
        assert hub_client.forward_tool_call(
            str(isolated_home / "palace"), "mempalace_diary_write", {"agent_name": "claude"}
        ) == (False, None)

    def test_read_only_hub_leaves_the_write_to_the_caller(self, isolated_home, fake_hub):
        # A read-only hub refuses every palace write, so forwarding would turn
        # a working in-process write into a refusal.
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, read_only=True)
        _disown_record(palace)
        assert hub_client.forward_tool_call(
            palace, "mempalace_diary_write", {"agent_name": "claude"}
        ) == (False, None)
        assert fake_hub.requests == []

    def test_kill_switch_leaves_the_write_to_the_caller(self, isolated_home, fake_hub, monkeypatch):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        _disown_record(palace)
        monkeypatch.setenv("MEMPALACE_HUB_FORWARD", "0")
        assert hub_client.forward_tool_call(
            palace, "mempalace_diary_write", {"agent_name": "claude"}
        ) == (False, None)
        assert fake_hub.requests == []

    def test_unreachable_listener_leaves_the_write_to_the_caller(self, isolated_home):
        # Bind-then-close: the recorded pid is alive, but nothing is listening.
        # Without the health probe the write would be handed to a dead socket
        # and the in-process fallback lost.
        probe = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        dead_port = probe.server_address[1]
        probe.server_close()
        palace = str(isolated_home / "palace")
        server_registry.write_serverinfo(
            palace,
            host="127.0.0.1",
            port=dead_port,
            scheme="http",
            read_only=False,
            listener_key=LISTENER_KEY,
        )
        assert hub_client.forward_tool_call(
            palace, "mempalace_diary_write", {"agent_name": "claude"}
        ) == (False, None)

    def test_hub_refusal_is_a_result_not_a_retry_prompt(self, isolated_home):
        # The hub answered, so the write may already be filed. Reporting it as
        # a result keeps the caller from filing the same content twice.
        palace = str(isolated_home / "palace")
        hub = _FakeHub(diary_result={"success": False, "error": "wing already exists"})
        try:
            _register_hub(palace, hub)
            _disown_record(palace)
            handled, result = hub_client.forward_tool_call(
                palace, "mempalace_diary_write", {"agent_name": "claude"}
            )
            assert handled is True
            assert result == {"success": False, "error": "wing already exists"}
        finally:
            hub.stop()

    def test_jsonrpc_error_becomes_a_failed_result(self, isolated_home):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(rpc_error={"code": -32003, "message": "read-only server"})
        try:
            _register_hub(palace, hub)
            _disown_record(palace)
            handled, result = hub_client.forward_tool_call(
                palace, "mempalace_diary_write", {"agent_name": "claude"}
            )
            assert handled is True
            assert result == {"success": False, "error": "read-only server"}
        finally:
            hub.stop()

    def test_unanswered_request_reports_handled_with_no_result(
        self, isolated_home, fake_hub, monkeypatch
    ):
        # A transport failure after the hub was probed may still have been
        # accepted upstream; `handled=True, result=None` says "do not retry".
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        _disown_record(palace)
        monkeypatch.setattr(
            hub_client.HubClient,
            "post",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("connection reset")),
        )
        assert hub_client.forward_tool_call(
            palace, "mempalace_diary_write", {"agent_name": "claude"}
        ) == (True, None)

    def test_retries_process_token_after_stale_palace_token_401(self, isolated_home, monkeypatch):
        # A hub restarted with an explicit token keeps a generated palace
        # credential on disk that it no longer accepts. The second local
        # credential has to be tried or the checkpoint is lost to a 401.
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="current-token")
        try:
            _register_hub(palace, hub)
            _disown_record(palace)
            server_registry.server_token_path(palace).write_text("stale-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")

            handled, result = hub_client.forward_tool_call(
                palace, "mempalace_diary_write", {"agent_name": "claude"}
            )

            assert (handled, result) == (True, {"success": True, "entry_id": "diary_1"})
            assert hub.auth_headers == ["Bearer stale-token", "Bearer current-token"]
        finally:
            hub.stop()

    def test_unauthenticated_hub_leaves_the_write_to_the_caller(self, isolated_home):
        # The auth gate rejects before dispatch, so nothing was written and the
        # caller's own write is still valid.
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="actual-token")
        try:
            _register_hub(palace, hub)
            _disown_record(palace)
            assert hub_client.forward_tool_call(
                palace, "mempalace_diary_write", {"agent_name": "claude"}
            ) == (False, None)
            assert hub.requests == []
        finally:
            hub.stop()

    def test_unparsable_response_reports_handled_with_no_result(
        self, isolated_home, fake_hub, monkeypatch
    ):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        _disown_record(palace)
        monkeypatch.setattr(
            hub_client.HubClient,
            "post",
            lambda *a, **kw: {"jsonrpc": "2.0", "id": 1},
        )
        assert hub_client.forward_tool_call(
            palace, "mempalace_diary_write", {"agent_name": "claude"}
        ) == (True, None)

    def test_own_hub_is_not_forwarded_to_itself(self, isolated_home):
        # A stdio server running inside the hub process would otherwise forward
        # every call to itself over HTTP.
        palace = str(isolated_home / "palace")
        server_registry.write_serverinfo(
            palace,
            host="127.0.0.1",
            port=8765,
            scheme="http",
            read_only=False,
            listener_key=LISTENER_KEY,
        )
        assert hub_client.forward_tool_call(
            palace, "mempalace_diary_write", {"agent_name": "claude"}
        ) == (False, None)

    def test_save_hook_checkpoint_is_filed_by_the_live_hub(
        self, isolated_home, fake_hub, monkeypatch, tmp_path
    ):
        """End-to-end #2614: with a hub holding the writer lease, the Stop-hook
        checkpoint is filed *by the hub*. The reporter saw it refused with
        "another mine is in progress ... held by PID <hub>" on every save.

        The in-process write is also what pulled ~77 MB of chromadb into a
        hook-budgeted process, so a forwarded checkpoint must not import the
        storage stack at all.
        """
        from mempalace import hooks_cli

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        _disown_record(palace)
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", palace)
        monkeypatch.setattr(hooks_cli, "STATE_DIR", tmp_path)

        real_import = builtins.__import__

        def import_without_storage_stack(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "mempalace.mcp_server" or (level and name == "mcp_server"):
                raise AssertionError("a forwarded checkpoint must not import the storage stack")
            return real_import(name, globals, locals, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", import_without_storage_stack)

        assert hooks_cli._apply_diary_checkpoint(_checkpoint_payload()) is True

        (request,) = fake_hub.requests
        assert request["params"]["name"] == "mempalace_diary_write"
        arguments = request["params"]["arguments"]
        assert arguments["agent_name"] == "claude"
        assert arguments["wing"] == "wing_project"
        assert arguments["topic"] == "checkpoint"
        assert arguments["entry"].startswith("CHECKPOINT:")
        # The ack marker still advances, so the next save is not re-triggered.
        assert (tmp_path / "last_checkpoint").exists()

    def test_save_hook_checkpoint_falls_back_in_process_when_no_hub(
        self, isolated_home, monkeypatch, tmp_path
    ):
        from mempalace import hooks_cli

        palace = str(isolated_home / "palace")
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", palace)
        monkeypatch.setattr(hooks_cli, "STATE_DIR", tmp_path)

        written = {}

        def fake_write_locked(tool_diary_write, **kwargs):
            written.update(kwargs)
            return {"success": True, "entry_id": "diary_local"}

        monkeypatch.setattr(hooks_cli, "_diary_write_locked", fake_write_locked)

        assert hooks_cli._apply_diary_checkpoint(_checkpoint_payload()) is True

        assert written["agent_name"] == "claude"
        assert written["wing"] == "wing_project"
        assert written["topic"] == "checkpoint"
        assert (tmp_path / "last_checkpoint").exists()

    def test_unanswered_hub_checkpoint_is_not_written_again(self, monkeypatch, tmp_path):
        # The hub may already have filed it; a second, in-process write would
        # store the same verbatim entry twice.
        from mempalace import hooks_cli

        monkeypatch.setattr(hooks_cli, "STATE_DIR", tmp_path)
        monkeypatch.setattr(hub_client, "forward_tool_call", lambda *a, **kw: (True, None))

        def refuse_local_write(*args, **kwargs):
            raise AssertionError("the checkpoint must not be written in-process as well")

        monkeypatch.setattr(hooks_cli, "_diary_write_locked", refuse_local_write)

        assert hooks_cli._apply_diary_checkpoint(_checkpoint_payload()) is False
        assert not (tmp_path / "last_checkpoint").exists()


class TestForwardability:
    def test_plain_convo_mine_is_forwardable(self, tmp_path):
        assert cli._mine_args_forwardable(_mine_args(tmp_path), []) is True

    def test_project_include_ignored_is_forwardable(self, tmp_path):
        args = _mine_args(tmp_path, mode="projects")
        assert cli._mine_args_forwardable(args, [".agents/handoffs/note.md"]) is True

    def test_convo_include_subagents_is_forwardable(self, tmp_path):
        args = _mine_args(tmp_path, include_subagents=True)
        assert cli._mine_args_forwardable(args, []) is True

    @pytest.mark.parametrize(
        "overrides,include_ignored",
        [
            (dict(kg_extract=True), []),
            (dict(redetect_origin=True), []),
            (dict(no_gitignore=True), []),
            (dict(max_chunks_per_file=10), []),
            (dict(backend="qdrant"), []),
            (dict(), ["*.log"]),
        ],
    )
    def test_hub_incapable_flags_stay_direct(self, tmp_path, overrides, include_ignored):
        args = _mine_args(tmp_path, **overrides)
        assert cli._mine_args_forwardable(args, include_ignored) is False


class TestStdioProxy:
    """`mempalace-mcp` (stdio) must delegate to a live hub instead of opening
    its own Chroma handles — this is what lets stdio-only harnesses (plugins,
    desktop apps) share one writer with zero client-side reconfiguration."""

    @pytest.fixture
    def proxied_palace(self, isolated_home, monkeypatch):
        palace = str(isolated_home / "palace")
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", palace)
        return palace

    def _local_sentinel(self, monkeypatch):
        from mempalace import mcp_server

        calls = []

        def fake_local(request):
            calls.append(request)
            return {"jsonrpc": "2.0", "id": request.get("id"), "result": "local"}

        monkeypatch.setattr(mcp_server, "handle_request", fake_local)
        return calls

    @staticmethod
    def _disown_record(palace):
        """Re-stamp the serverinfo pid so the record looks like another
        process's hub — write_serverinfo records our own pid, which the
        proxy correctly refuses to dial."""
        path = server_registry.serverinfo_path(palace)
        record = json.loads(path.read_text())
        parent_pid = os.getppid()
        assert parent_pid != os.getpid()
        assert server_registry._pid_alive(parent_pid)
        record["pid"] = parent_pid
        path.write_text(json.dumps(record))

    def test_forwards_request_to_live_hub(self, proxied_palace, fake_hub, monkeypatch):
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        _register_hub(proxied_palace, fake_hub)
        self._disown_record(proxied_palace)
        request = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "mempalace_search", "arguments": {"query": "x"}},
        }
        response = mcp_server._dispatch_stdio_request(request)
        assert local_calls == [], "must not handle locally while a hub is live"
        assert fake_hub.requests == [request]
        assert response["id"] == 7
        assert "result" in response

    def test_retries_process_token_after_stale_palace_token_401(self, proxied_palace, monkeypatch):
        from mempalace import mcp_server

        hub = _FakeHub(required_token="current-token")
        try:
            local_calls = self._local_sentinel(monkeypatch)
            _register_hub(proxied_palace, hub)
            self._disown_record(proxied_palace)
            server_registry.server_token_path(proxied_palace).write_text("stale-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")
            request = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}

            response = mcp_server._dispatch_stdio_request(request)

            assert local_calls == []
            assert response["id"] == 7
            assert hub.auth_headers == ["Bearer stale-token", "Bearer current-token"]
            assert hub.requests == [request]
        finally:
            hub.stop()

    def test_dynamic_proxy_status_adds_local_client_update_state(self, proxied_palace, monkeypatch):
        from mempalace import mcp_proxy, mcp_server

        hub = _FakeHub(mine_result={"updates": {"server": {"enabled": True, "installed": "3.9.0"}}})
        try:
            self._local_sentinel(monkeypatch)
            _register_hub(proxied_palace, hub)
            self._disown_record(proxied_palace)
            monkeypatch.setattr(
                mcp_proxy,
                "cached_update_status",
                lambda: {"enabled": True, "installed": "3.8.0"},
            )
            monkeypatch.setattr(mcp_proxy, "schedule_update_check", lambda: False)
            request = {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "mempalace_status", "arguments": {}},
            }

            response = mcp_server._dispatch_stdio_request(request)

            payload = json.loads(response["result"]["content"][0]["text"])
            assert payload["updates"] == {
                "server": {"enabled": True, "installed": "3.9.0"},
                "client": {"enabled": True, "installed": "3.8.0"},
            }
        finally:
            hub.stop()

    def test_no_hub_handles_locally(self, proxied_palace, monkeypatch):
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        response = mcp_server._dispatch_stdio_request(request)
        assert local_calls == [request]
        assert response["result"] == "local"

    def test_own_process_record_is_not_a_proxy_target(self, proxied_palace, monkeypatch):
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        server_registry.write_serverinfo(
            proxied_palace,
            host="127.0.0.1",
            port=1,
            scheme="http",
            read_only=False,
            listener_key=LISTENER_KEY,
        )
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        mcp_server._dispatch_stdio_request(request)
        assert local_calls == [request], "the hub itself must never proxy to itself"

    def test_kill_switch_disables_proxying(self, proxied_palace, fake_hub, monkeypatch):
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        _register_hub(proxied_palace, fake_hub)
        self._disown_record(proxied_palace)
        monkeypatch.setenv("MEMPALACE_HUB_FORWARD", "0")
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        mcp_server._dispatch_stdio_request(request)
        assert local_calls == [request]
        assert fake_hub.requests == []

    def _register_dead_hub(self, palace):
        probe = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        dead_port = probe.server_address[1]
        probe.server_close()
        server_registry.write_serverinfo(
            palace,
            host="127.0.0.1",
            port=dead_port,
            scheme="http",
            read_only=False,
            listener_key=LISTENER_KEY,
        )
        self._disown_record(palace)

    def test_unreachable_hub_read_request_falls_back_locally(self, proxied_palace, monkeypatch):
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        self._register_dead_hub(proxied_palace)
        request = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        response = mcp_server._dispatch_stdio_request(request)
        assert local_calls == [request]
        assert response["result"] == "local"

    def test_an_impostor_listener_leaves_a_mutating_request_to_run_locally(
        self, proxied_palace, monkeypatch
    ):
        """It never proved it is the hub, so nothing was sent and nothing can be replayed."""
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        impostor = ProvingHub(key="not-the-recorded-key")
        try:
            server_registry.write_serverinfo(
                proxied_palace,
                host="127.0.0.1",
                port=impostor.port,
                scheme="http",
                read_only=False,
                listener_key=LISTENER_KEY,
            )
            self._disown_record(proxied_palace)
            request = {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "mempalace_add_drawer", "arguments": {"content": "x"}},
            }
            response = mcp_server._dispatch_stdio_request(request)
        finally:
            impostor.stop()
        assert local_calls == [request]
        assert response["result"] == "local"
        assert impostor.bodies == [] and impostor.tokens == []

    def test_unreachable_hub_mutating_request_errors_without_local_replay(
        self, proxied_palace, monkeypatch
    ):
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        self._register_dead_hub(proxied_palace)
        request = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "mempalace_add_drawer", "arguments": {"content": "x"}},
        }
        response = mcp_server._dispatch_stdio_request(request)
        assert local_calls == [], "a mutating call must never be replayed locally"
        assert response["error"]["code"] == -32000
        assert "hub" in response["error"]["message"]

    @pytest.mark.parametrize(
        "error",
        [http.client.IncompleteRead(b'{"jsonrpc": '), http.client.BadStatusLine("x")],
        ids=["answer-cut-off", "bad-status-line"],
    )
    def test_hub_answer_that_broke_off_is_a_failed_hub_call(
        self, proxied_palace, fake_hub, monkeypatch, error
    ):
        """The hub got both calls: the write is not replayed, the read is served here."""
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        _register_hub(proxied_palace, fake_hub)
        self._disown_record(proxied_palace)

        def broken_off(*a):
            raise error

        monkeypatch.setattr(hub_client.HubClient, "post", broken_off)
        write = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "mempalace_add_drawer", "arguments": {"content": "x"}},
        }
        read = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}

        assert mcp_server._dispatch_stdio_request(write)["error"]["code"] == -32000
        assert local_calls == [], "a mutating call must never be replayed locally"
        assert mcp_server._dispatch_stdio_request(read)["result"] == "local"
        assert local_calls == [read]

    @pytest.mark.parametrize("tool", ["mempalace_memories_filed_away", "mempalace_hook_settings"])
    def test_a_call_that_changes_state_outside_the_palace_is_not_replayed(
        self, proxied_palace, monkeypatch, tool
    ):
        """memories_filed_away consumes the hook checkpoint, hook_settings writes
        config.json: once the hub may have run either, a local rerun is wrong."""
        from mempalace import mcp_server

        local_calls = self._local_sentinel(monkeypatch)
        self._register_dead_hub(proxied_palace)
        request = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {}},
        }

        response = mcp_server._dispatch_stdio_request(request)

        assert local_calls == [], "a call that changes state was replayed locally"
        assert response["error"]["code"] == -32000

    def test_unreachable_hub_notification_returns_none(self, proxied_palace, monkeypatch):
        from mempalace import mcp_server

        self._local_sentinel(monkeypatch)
        self._register_dead_hub(proxied_palace)
        notification = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "mempalace_add_drawer", "arguments": {"content": "x"}},
        }
        assert mcp_server._dispatch_stdio_request(notification) is None


class TestThinStdioProxyTokenRetry:
    def test_retries_process_token_after_stale_palace_token_401(self, isolated_home, monkeypatch):
        palace = str(isolated_home / "palace")
        hub = _FakeHub(required_token="current-token")
        try:
            server_registry.server_token_path(palace).parent.mkdir(parents=True, exist_ok=True)
            server_registry.server_token_path(palace).write_text("stale-token")
            monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")
            request = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}

            client = hub_client.HubClient(
                palace, {"host": "127.0.0.1", "port": hub.port, "listener_key": LISTENER_KEY}
            )
            response = client.post(request)

            assert response["id"] == 7
            assert hub.auth_headers == ["Bearer stale-token", "Bearer current-token"]
            assert hub.requests == [request]
        finally:
            hub.stop()


class TestServeHttpRegistersServerinfo:
    def test_serve_http_writes_then_clears_serverinfo(self, isolated_home, monkeypatch):
        from mempalace import mcp_server

        palace = str(isolated_home / "palace")
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", palace)
        observed = {}

        class DummyHTTPd:
            scheme = "http"
            server_address = ("127.0.0.1", 12345)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def serve_forever(self, poll_interval=0.5):
                observed["during"] = server_registry.read_live_serverinfo(palace)
                observed["served_key"] = getattr(self, "listener_key", None)
                raise KeyboardInterrupt

        monkeypatch.setattr(mcp_server, "_build_http_server", lambda h, p: DummyHTTPd())
        mcp_server._serve_http("127.0.0.1", 12345)
        assert observed["during"] is not None, "hub must be discoverable while serving"
        assert observed["during"]["port"] == 12345
        assert observed["during"]["read_only"] is mcp_server._READ_ONLY
        assert "mine_include_ignored" in observed["during"]["capabilities"]
        assert "mine_include_subagents" in observed["during"]["capabilities"]
        assert "mine_keep_wing" in observed["during"]["capabilities"]
        # Lets `mempalace search --max-distance` forward instead of searching directly.
        assert "search_cli_max_distance" in observed["during"]["capabilities"]
        # A fresh listener key per hub run, so local clients can verify it.
        assert len(observed["during"]["listener_key"]) >= 32
        # The key the record names is the one this server proves with.
        assert observed["served_key"] == observed["during"]["listener_key"]
        # After shutdown the record is gone — no stale forwarding target.
        assert server_registry.read_live_serverinfo(palace) is None

    @pytest.mark.parametrize("startup_model", ["e5-small", "minilm"])
    def test_registered_hub_refuses_forwarded_search_after_e5_config_drift(
        self, isolated_home, e5_config_file, startup_model, monkeypatch
    ):
        from mempalace import mcp_server

        palace = str(isolated_home / "palace")
        e5_config_file.write_text(json.dumps({"embedding_model": startup_model}))
        monkeypatch.setattr(mcp_server, "_config", MempalaceConfig(palace_path=palace))
        monkeypatch.setattr(mcp_server, "_start_peer_sync_thread", lambda: None)
        httpd = mcp_server._build_http_server("127.0.0.1", 0)
        monkeypatch.setattr(mcp_server, "_build_http_server", lambda *_args: httpd)
        monkeypatch.setattr(
            mcp_server, "_http_dispatch", lambda req: {"id": req["id"], "result": {}}
        )
        serve = httpd.serve_forever
        responses = {}

        def verify_while_serving(poll_interval):
            server = threading.Thread(target=serve, kwargs={"poll_interval": poll_interval})
            server.start()
            try:
                info = server_registry.read_live_serverinfo(palace)
                hub = hub_client.HubClient(palace, info)
                responses["before"] = hub.call_tool("mempalace_search", {"query": "needle"})
                changed_model = "minilm" if startup_model == "e5-small" else "e5-small"
                e5_config_file.write_text(json.dumps({"embedding_model": changed_model}))
                responses["after"] = hub.call_tool("mempalace_search", {"query": "needle"})
                responses["ping"] = hub.post({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                # Direct HTTP clients choose the remote server's own settings.
                conn = http.client.HTTPConnection(*httpd.server_address)
                try:
                    conn.request(
                        "POST",
                        "/mcp",
                        body=json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "mempalace_search",
                                    "arguments": {"query": "needle"},
                                },
                            }
                        ),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {httpd.auth_token}",
                        },
                    )
                    responses["direct"] = json.loads(conn.getresponse().read())
                finally:
                    conn.close()
            finally:
                httpd.shutdown()
                server.join()

        monkeypatch.setattr(httpd, "serve_forever", verify_while_serving)
        mcp_server._serve_http("127.0.0.1", 0)

        assert responses["before"]["result"] == {}
        assert responses["after"]["error"]["code"] == -32000
        assert "restart" in responses["after"]["error"]["message"].lower()
        assert responses["ping"]["result"] == {}
        assert responses["direct"]["result"] == {}


class TestCmdMineIntegration:
    def test_include_ignored_routes_normalized_paths_through_hub(
        self, isolated_home, tmp_path, fake_hub, monkeypatch
    ):
        from mempalace import miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, capabilities=["mine_include_ignored"])
        monkeypatch.setattr(miner, "mine", lambda **kw: pytest.fail("must not open a local writer"))
        args = _mine_args(
            tmp_path / "project",
            palace=palace,
            mode="projects",
            include_ignored=[" .agents/handoffs/note.md, docs/private.md ", "reports"],
            limit=1,
            agent="test-agent",
        )
        cli.cmd_mine(args)
        (request,) = fake_hub.requests
        assert request["params"]["arguments"] == {
            "source": str(tmp_path / "project"),
            "mode": "projects",
            "agent": "test-agent",
            "limit": 1,
            "dry_run": False,
            "extract": "exchange",
            "include_ignored": [".agents/handoffs/note.md", "docs/private.md", "reports"],
        }

    def test_include_ignored_old_hub_refused_without_local_fallback(
        self, isolated_home, tmp_path, fake_hub, monkeypatch, capsys
    ):
        from mempalace import miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        monkeypatch.setattr(
            miner, "mine", lambda **kw: pytest.fail("must not fall back to a local writer")
        )
        args = _mine_args(
            tmp_path / "project", palace=palace, mode="projects", include_ignored=["notes"]
        )
        with pytest.raises(SystemExit) as exc:
            cli.cmd_mine(args)
        assert exc.value.code == 1
        assert fake_hub.requests == []
        error = capsys.readouterr().err
        assert "--include-ignored" in error
        assert "upgrade" in error.lower() and "restart" in error.lower()

    def test_include_ignored_without_hub_preserves_local_options(
        self, isolated_home, tmp_path, monkeypatch
    ):
        from mempalace import miner

        calls = []
        monkeypatch.setattr(miner, "mine", lambda **kw: calls.append(kw))
        args = _mine_args(
            tmp_path / "project",
            palace=str(isolated_home / "palace"),
            mode="projects",
            include_ignored=["notes, reports"],
        )
        cli.cmd_mine(args)
        assert calls[0]["include_ignored"] == ["notes", "reports"]
        assert calls[0]["respect_gitignore"] is True

    def test_include_ignored_uncertain_hub_write_is_not_replayed(
        self, isolated_home, tmp_path, fake_hub, monkeypatch, capsys
    ):
        from mempalace import miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, capabilities=["mine_include_ignored"])
        monkeypatch.setattr(
            miner, "mine", lambda **kw: pytest.fail("must not replay an uncertain write")
        )

        def uncertain(*args, **kwargs):
            raise TimeoutError("response lost after submission")

        monkeypatch.setattr(hub_client.HubClient, "post", uncertain)
        args = _mine_args(
            tmp_path / "project", palace=palace, mode="projects", include_ignored=["notes"]
        )
        with pytest.raises(SystemExit) as exc:
            cli.cmd_mine(args)
        assert exc.value.code == 1
        assert "not retrying directly" in capsys.readouterr().err

    def test_include_subagents_routes_through_hub(
        self, isolated_home, tmp_path, fake_hub, monkeypatch
    ):
        from mempalace import convo_miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, capabilities=["mine_include_subagents"])
        monkeypatch.setattr(
            convo_miner, "mine_convos", lambda **kw: pytest.fail("must not open a local writer")
        )
        args = _mine_args(
            tmp_path / "convos", palace=palace, include_subagents=True, agent="test-agent"
        )
        cli.cmd_mine(args)
        (request,) = fake_hub.requests
        assert request["params"]["arguments"] == {
            "source": str(tmp_path / "convos"),
            "mode": "convos",
            "agent": "test-agent",
            "limit": 0,
            "dry_run": False,
            "extract": "exchange",
            "include_subagents": True,
        }

    def test_include_subagents_old_hub_refused_without_local_fallback(
        self, isolated_home, tmp_path, fake_hub, monkeypatch, capsys
    ):
        from mempalace import convo_miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        monkeypatch.setattr(
            convo_miner,
            "mine_convos",
            lambda **kw: pytest.fail("must not fall back to a local writer"),
        )
        args = _mine_args(tmp_path / "convos", palace=palace, include_subagents=True)
        with pytest.raises(SystemExit) as exc:
            cli.cmd_mine(args)
        assert exc.value.code == 1
        assert fake_hub.requests == []
        error = capsys.readouterr().err
        assert "--include-subagents" in error
        assert "upgrade" in error.lower() and "restart" in error.lower()

    def test_convo_mine_without_include_subagents_still_reaches_old_hub(
        self, isolated_home, tmp_path, fake_hub
    ):
        # The argument is sent only when set, so hubs that predate it keep
        # taking the save hooks' plain convos mines.
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        cli.cmd_mine(_mine_args(tmp_path / "convos", palace=palace))
        (request,) = fake_hub.requests
        assert "include_subagents" not in request["params"]["arguments"]

    @pytest.mark.parametrize("supported", [True, False])
    def test_keep_wing_reaches_a_hub_that_supports_it(
        self, isolated_home, tmp_path, fake_hub, capsys, supported
    ):
        # The save hooks always pass it, so an older hub still gets the mine:
        # refusing would leave the session unsaved.
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub, capabilities=["mine_keep_wing"] if supported else [])
        cli.cmd_mine(_mine_args(tmp_path / "convos", palace=palace, wing="alpha", keep_wing=True))
        (request,) = fake_hub.requests
        arguments = request["params"]["arguments"]
        assert arguments["wing"] == "alpha"
        assert arguments.get("keep_wing") is (True if supported else None)
        assert ("does not support --keep-wing" in capsys.readouterr().err) is not supported

    def test_include_subagents_outside_convos_mode_is_not_forwarded(
        self, isolated_home, tmp_path, fake_hub, monkeypatch
    ):
        # The direct path ignores the flag outside convos mode; the hub path
        # must not turn it into an old-hub refusal or a tool argument.
        from mempalace import miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        monkeypatch.setattr(miner, "mine", lambda **kw: pytest.fail("must not open a local writer"))
        args = _mine_args(
            tmp_path / "project", palace=palace, mode="projects", include_subagents=True
        )
        cli.cmd_mine(args)
        (request,) = fake_hub.requests
        assert request["params"]["arguments"]["mode"] == "projects"
        assert "include_subagents" not in request["params"]["arguments"]

    def test_mine_without_mode_forwards_projects_mode(
        self, isolated_home, tmp_path, fake_hub, monkeypatch
    ):
        # `mempalace mine <dir>` leaves --mode unset (None); the hub's tool
        # refuses a null mode, so the forwarder must send the CLI's default.
        from mempalace import miner

        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        monkeypatch.setattr(miner, "mine", lambda **kw: pytest.fail("must not open a local writer"))
        cli.cmd_mine(_mine_args(tmp_path / "project", palace=palace, mode=None))
        (request,) = fake_hub.requests
        assert request["params"]["arguments"]["mode"] == "projects"

    def test_cmd_mine_routes_through_hub(self, isolated_home, tmp_path, fake_hub, monkeypatch):
        palace = str(isolated_home / "palace")
        _register_hub(palace, fake_hub)
        convos = tmp_path / "convos"
        convos.mkdir()
        args = _mine_args(convos, palace=palace)
        cli.cmd_mine(args)
        (request,) = fake_hub.requests
        assert request["params"]["arguments"]["source"] == str(convos)
