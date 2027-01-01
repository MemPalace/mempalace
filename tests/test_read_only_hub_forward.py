"""Read-only stdio MCP sessions must stay read-only when a live hub serves the palace.

Covers all three stdio->hub forwarding surfaces:
1. ``mempalace.mcp_server._dispatch_stdio_request`` (``python -m mempalace.mcp_server`` /
   ``mempalace-mcp --read-only``)
2. ``mempalace.mcp_proxy`` (thin ``mempalace-mcp`` proxy loop with ``MEMPALACE_MCP_READ_ONLY``)
3. ``mempalace.mcp_light_server`` (``mempalace-light-mcp`` via both ``--read-only`` and
   ``MEMPALACE_MCP_READ_ONLY``, plus defense-in-depth inside ``_LightHubProxy``)

Unit tests use an in-memory stub hub that records every POST; subprocess tests
exercise the real console/module entry points against a loopback stub HTTP hub.
"""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path

import pytest
from _mcp_server_helpers import _keep_server_command_line_state

from mempalace import hub_client, mcp_light_server, mcp_proxy, mcp_server, server_registry
from mempalace.config import MempalaceConfig
from mempalace.tool_capabilities import READ_ONLY_ALLOWED_TOOLS, READ_ONLY_REFUSED_TOOLS
from tests._hub_fakes import LISTENER_KEY, answer_healthz

REPO_ROOT = Path(__file__).resolve().parents[1]

_TRUTHY_ENV_VALUES = ("1", "true", "yes", "on", "  TRUE  ", "y")
_FALSY_ENV_VALUES = ("0", "false", "no", "off", "", "   ")


class _StubHub:
    base_url = "http://127.0.0.1:0/stub"

    def __init__(self, *, extra_tools=()):
        self.posted = []
        self._extra_tools = list(extra_tools)

    def post(self, request, *, timeout=None):
        self.posted.append(request)
        if isinstance(request, dict) and request.get("method") == "tools/list":
            tools = [{"name": name} for name in mcp_server.TOOLS] + self._extra_tools
            return {"jsonrpc": "2.0", "id": request.get("id"), "result": {"tools": tools}}
        return {
            "jsonrpc": "2.0",
            "id": request.get("id") if isinstance(request, dict) else None,
            "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
        }


def _call(name, arguments=None, *, req_id=1):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    req = {"jsonrpc": "2.0", "method": "tools/call", "params": params}
    if req_id is not _OMIT_ID:
        req["id"] = req_id
    return req


_OMIT_ID = object()


@pytest.fixture(autouse=True)
def _clean_read_only_state(monkeypatch):
    monkeypatch.delenv("MEMPALACE_MCP_READ_ONLY", raising=False)
    monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
    monkeypatch.setattr(mcp_light_server, "_READ_ONLY", False)


# ---------------------------------------------------------------------------
# Path 1: mempalace.mcp_server._dispatch_stdio_request (runtime.py)
# ---------------------------------------------------------------------------


class TestRuntimeStdioHubGuard:
    @pytest.fixture
    def hub(self, monkeypatch):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setattr(mcp_server, "_READ_ONLY", True)
        return stub

    @pytest.mark.parametrize("name", sorted(READ_ONLY_REFUSED_TOOLS))
    def test_refused_tool_never_reaches_the_hub(self, hub, name):
        response = mcp_server._dispatch_stdio_request(_call(name, {}))
        assert hub.posted == []
        assert response["id"] == 1
        assert response["error"]["code"] == -32003
        assert response["error"]["data"] == {"tool": name}

    @pytest.mark.parametrize("req_id", [0, None, _OMIT_ID], ids=["id-0", "id-null", "no-id"])
    def test_refused_tool_blocked_regardless_of_id_shape(self, hub, req_id):
        response = mcp_server._dispatch_stdio_request(
            _call("mempalace_add_drawer", {}, req_id=req_id)
        )
        assert hub.posted == []
        assert response["error"]["code"] == -32003
        assert response["id"] == (None if req_id is _OMIT_ID else req_id)

    @pytest.mark.parametrize("raw", _TRUTHY_ENV_VALUES)
    def test_env_var_enforces_read_only_before_hub_forward(self, monkeypatch, raw):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", raw)

        response = mcp_server._dispatch_stdio_request(_call("mempalace_add_drawer", {}))
        assert stub.posted == []
        assert response["error"]["code"] == -32003

        listed = mcp_server._dispatch_stdio_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == set(READ_ONLY_ALLOWED_TOOLS)

    @pytest.mark.parametrize("raw", _FALSY_ENV_VALUES)
    def test_falsy_env_var_allows_writes_to_forward(self, monkeypatch, raw):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", raw)

        request = _call("mempalace_add_drawer", {})
        mcp_server._dispatch_stdio_request(request)
        assert stub.posted == [request]

    def test_cli_flag_wins_over_falsy_env_var(self, monkeypatch):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "0")
        mcp_server._apply_server_flags(read_only=True)

        response = mcp_server._dispatch_stdio_request(_call("mempalace_delete_drawer", {}))
        assert stub.posted == []
        assert response["error"]["code"] == -32003

    @pytest.mark.parametrize(
        "name",
        [
            "mempalace_search",
            "mempalace_status",
            "mempalace_list_wings",
            "mempalace_kg_query",
            "mempalace_event_list",
            "mempalace_reconnect",
        ],
    )
    def test_read_only_allowed_tools_still_forward_to_hub(self, hub, name):
        request = _call(name, {})
        mcp_server._dispatch_stdio_request(request)
        assert hub.posted == [request]

    def test_unknown_tool_fails_closed_before_hub(self, hub):
        response = mcp_server._dispatch_stdio_request(_call("mempalace_future_write", {}))
        assert hub.posted == []
        assert response["error"]["code"] == -32601

    @pytest.mark.parametrize(
        "params",
        [
            None,
            [],
            "bad",
            {},
            {"name": 123},
            {"name": ["mempalace_add_drawer"]},
            {"name": "mempalace_add_drawer", "arguments": "not-a-dict"},
        ],
    )
    def test_malformed_tools_call_params_refused_before_hub(self, hub, params):
        request = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params}
        response = mcp_server._dispatch_stdio_request(request)
        assert hub.posted == []
        assert response["error"]["code"] == -32602

    def test_forwarded_tools_list_hides_refused_unknown_and_malformed_entries(self, monkeypatch):
        stub = _StubHub(
            extra_tools=[
                {"name": "mempalace_future_write"},
                {"missing_name": True},
                None,
                "bad",
            ]
        )
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setattr(mcp_server, "_READ_ONLY", True)

        request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        response = mcp_server._dispatch_stdio_request(request)
        names = {tool["name"] for tool in response["result"]["tools"]}
        assert names == set(mcp_server.TOOLS) - READ_ONLY_REFUSED_TOOLS
        assert "mempalace_future_write" not in names

    def test_forwarded_tools_list_error_is_passed_through(self, hub, monkeypatch):
        error = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": "x"}}
        monkeypatch.setattr(hub, "post", lambda request: error)
        request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        assert mcp_server._dispatch_stdio_request(request) == error

    @pytest.mark.parametrize(
        "payload",
        [
            [_call("mempalace_add_drawer", {})],
            [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            7,
            "ping",
            None,
        ],
    )
    def test_jsonrpc_batch_and_non_dict_never_reach_hub(self, hub, payload):
        response = mcp_server._dispatch_stdio_request(payload)
        assert hub.posted == []
        assert response["error"]["code"] == -32600

    def test_hub_failure_fallback_preserves_read_only(self, monkeypatch):
        class _DeadHub:
            base_url = "http://127.0.0.1:0/dead"

            def post(self, request):
                raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: _DeadHub())
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "true")

        listed = mcp_server._dispatch_stdio_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        )
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == set(READ_ONLY_ALLOWED_TOOLS)

    def test_writes_are_forwarded_when_not_read_only(self, hub, monkeypatch):
        monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
        request = _call("mempalace_add_drawer", {})
        mcp_server._dispatch_stdio_request(request)
        assert hub.posted == [request]


# ---------------------------------------------------------------------------
# Path 2: mempalace.mcp_proxy (thin stdio proxy)
# ---------------------------------------------------------------------------


class _FakeLocal(mcp_proxy._LocalServer):
    def __init__(self):
        super().__init__()
        self.load_count = 0

    def load(self):
        self.load_count += 1
        return mcp_server


class TestMcpProxyReadOnlyGuard:
    @pytest.fixture
    def hub(self, monkeypatch):
        stub = _StubHub(extra_tools=[{"name": "mempalace_future_write"}, {"bad": 1}])
        monkeypatch.setattr(
            hub_client.HubClient, "discover", classmethod(lambda cls, palace_path: stub)
        )
        return stub

    @pytest.mark.parametrize("name", sorted(READ_ONLY_REFUSED_TOOLS))
    def test_env_read_only_refuses_every_mutating_tool_without_loading_server(
        self, hub, monkeypatch, name
    ):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "1")
        local = _FakeLocal()

        response = mcp_proxy._handle(_call(name, {}), "/p", local)
        assert hub.posted == []
        assert local.load_count == 0
        assert response["error"]["code"] == -32003
        assert response["error"]["data"] == {"tool": name}

    @pytest.mark.parametrize("raw", _TRUTHY_ENV_VALUES)
    def test_env_truthy_variants_block_writes_and_filter_tools_list(self, hub, monkeypatch, raw):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", raw)
        local = _FakeLocal()

        refused = mcp_proxy._handle(_call("mempalace_add_drawer", {}), "/p", local)
        assert refused["error"]["code"] == -32003
        assert hub.posted == []

        listed = mcp_proxy._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "/p", local)
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == set(READ_ONLY_ALLOWED_TOOLS)
        assert "mempalace_future_write" not in names
        assert local.load_count == 0

    @pytest.mark.parametrize("raw", _FALSY_ENV_VALUES)
    def test_env_falsy_variants_allow_writes_and_full_tools_list(self, hub, monkeypatch, raw):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", raw)
        local = _FakeLocal()

        write_req = _call("mempalace_add_drawer", {})
        mcp_proxy._handle(write_req, "/p", local)
        assert hub.posted == [write_req]

        listed = mcp_proxy._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "/p", local)
        names = {tool.get("name") for tool in listed["result"]["tools"] if isinstance(tool, dict)}
        assert "mempalace_add_drawer" in names

    def test_proxy_unknown_tool_and_batch_never_reach_hub(self, hub, monkeypatch):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "yes")
        local = _FakeLocal()

        unknown = mcp_proxy._handle(_call("mempalace_future_write", {}), "/p", local)
        assert unknown["error"]["code"] == -32601

        batch = mcp_proxy._handle([_call("mempalace_add_drawer", {})], "/p", local)
        assert batch["error"]["code"] == -32600

        assert hub.posted == []
        assert local.load_count == 0

    def test_proxy_reads_still_forward_in_read_only_mode(self, hub, monkeypatch):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "true")
        local = _FakeLocal()

        for tool_name in ("mempalace_search", "mempalace_reconnect"):
            req = _call(tool_name, {})
            mcp_proxy._handle(req, "/p", local)
        assert [r["params"]["name"] for r in hub.posted] == [
            "mempalace_search",
            "mempalace_reconnect",
        ]
        assert local.load_count == 0

    def test_proxy_loop_enforces_read_only_end_to_end(self, hub, monkeypatch):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "true")
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            json.dumps(_call("mempalace_add_drawer", {"content": "x"}, req_id=2)),
            json.dumps(_call("mempalace_search", {"query": "q"}, req_id=3)),
            json.dumps([_call("mempalace_delete_drawer", {"drawer_id": "d1"}, req_id=4)]),
        ]
        monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)

        mcp_proxy._run_proxy_loop("/p")

        replies = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        assert [r["id"] for r in replies] == [1, 2, 3, None]
        listed_names = {t["name"] for t in replies[0]["result"]["tools"]}
        assert listed_names == set(READ_ONLY_ALLOWED_TOOLS)
        assert replies[1]["error"]["code"] == -32003
        assert "result" in replies[2]
        assert replies[3]["error"]["code"] == -32600
        # Only tools/list and mempalace_search reached the hub.
        assert [r["method"] for r in hub.posted] == ["tools/list", "tools/call"]
        assert hub.posted[1]["params"]["name"] == "mempalace_search"

    def test_proxy_local_fallback_propagates_read_only(self, monkeypatch, tmp_path):
        _keep_server_command_line_state(monkeypatch)
        monkeypatch.setattr(mcp_server, "_restore_stdout", lambda: None)
        monkeypatch.setattr(mcp_server, "_start_idle_exit_watchdog", lambda: None)
        monkeypatch.setattr(mcp_server, "_start_write_stall_watchdog", lambda: None)
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        monkeypatch.setattr(sys, "argv", ["mempalace-mcp", "--palace", str(tmp_path / "palace")])

        local = mcp_proxy._LocalServer(read_only=True)
        module = local.load()
        assert module is mcp_server
        assert mcp_server._READ_ONLY is True

    def test_proxy_hub_error_fallback_keeps_tools_list_read_only(self, monkeypatch):
        class _DeadHub:
            base_url = "http://127.0.0.1:0/dead"

            def post(self, request):
                raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(
            hub_client.HubClient, "discover", classmethod(lambda cls, palace_path: _DeadHub())
        )
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "true")
        local = _FakeLocal()

        listed = mcp_proxy._handle({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}, "/p", local)
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == set(READ_ONLY_ALLOWED_TOOLS)
        assert local.load_count == 1

    @pytest.mark.parametrize("mode", ["no-hub", "hub-down", "cached-module"])
    def test_proxy_handle_read_only_kwarg_propagates_to_local_fallback(
        self, monkeypatch, tmp_path, mode
    ):
        """_handle(..., read_only=True) with env unset must keep local fallback read-only."""
        _keep_server_command_line_state(monkeypatch)
        monkeypatch.setattr(mcp_server, "_restore_stdout", lambda: None)
        monkeypatch.setattr(mcp_server, "_start_idle_exit_watchdog", lambda: None)
        monkeypatch.setattr(mcp_server, "_start_write_stall_watchdog", lambda: None)
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        palace = str(tmp_path / "palace")
        monkeypatch.setattr(sys, "argv", ["mempalace-mcp", "--palace", palace])

        if mode == "hub-down":

            class _DeadHub:
                base_url = "http://127.0.0.1:0/dead"

                def post(self, request):
                    raise urllib.error.URLError("connection refused")

            monkeypatch.setattr(
                hub_client.HubClient, "discover", classmethod(lambda cls, _p: _DeadHub())
            )
        else:
            monkeypatch.setattr(hub_client.HubClient, "discover", classmethod(lambda cls, _p: None))

        local = mcp_proxy._LocalServer()
        if mode == "cached-module":
            # Pre-load in RW mode first, then invoke _handle(..., read_only=True).
            local.load()
            assert mcp_server._READ_ONLY is False

        listed = mcp_proxy._handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            palace,
            local,
            read_only=True,
        )
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == set(READ_ONLY_ALLOWED_TOOLS)
        assert names.isdisjoint(READ_ONLY_REFUSED_TOOLS)
        assert mcp_server._READ_ONLY is True

    def test_proxy_cli_read_only_flag_routes_to_full_server(self, monkeypatch):
        called = []
        monkeypatch.setattr(sys, "argv", ["mempalace-mcp", "--read-only"])
        monkeypatch.setattr(mcp_server, "main", lambda: called.append("full"))
        monkeypatch.setattr(
            hub_client.HubClient,
            "discover",
            classmethod(lambda cls, palace: pytest.fail("should bypass thin proxy")),
        )

        mcp_proxy.main()
        assert called == ["full"]


# ---------------------------------------------------------------------------
# Path 3: mempalace.mcp_light_server (Light MCP server & _LightHubProxy)
# ---------------------------------------------------------------------------


_LIGHT_MUTATING_CALLS = [
    ("palace_exec", 'ADD IN w/r "secret"'),
    ("palace_exec", {"action": "add_drawer", "wing": "w", "room": "r", "content": "secret"}),
    ("palace_exec", "UPDATE drw_1 CONTENT updated"),
    ("palace_exec", "DELETE DRAWER drw_1"),
    ("palace_exec", "DELETE SOURCE a.md COMMIT"),
    ("palace_exec", 'CHECKPOINT {"items": []}'),
    ("palace_exec", "MINE /tmp/repo"),
    ("palace_exec", "SYNC APPLY"),
    ("palace_exec", "KG ADD Alice -> likes -> chess"),
    ("palace_exec", "KG INVALIDATE Alice -> likes -> chess"),
    ("palace_exec", "KG SUPERSEDE Alice -> job: old => new"),
    ("palace_exec", "TUNNEL CREATE a/r1 -> b/r2"),
    ("palace_exec", "TUNNEL DELETE tun_1"),
    ("palace_exec", "HALLWAY DELETE hw_1"),
    ("palace_exec", 'DIARY WRITE bot "hello"'),
    ("palace_exec", "SETTINGS silent_save:false"),
    ("palace_exec", "UNPARSEABLE GARBAGE"),
    (
        "palace_coordinate",
        'TASK CREATE project:p from:a to:b goal:"g" branch:br base:abc done:"d"',
    ),
    ("palace_coordinate", "EVENT APPEND type:note stream:s room:r from:a"),
    ("palace_coordinate", "EVENT ACK id:evt_1 from:a status:applied"),
    ("palace_coordinate", "ARTIFACT PUT kind:patch content:diff created_by:a"),
    ("palace_coordinate", "PATCH SUBMIT content:diff from:a stream:s"),
    ("palace_coordinate", {"action": "event_append", "stream": "s", "room": "r", "type": "t"}),
    ("palace_coordinate", "UNPARSEABLE GARBAGE"),
    ("palace_query", "FILED"),
    ("palace_query", {"target": "filed"}),
    ("palace_query", {"target": "memories_filed_away"}),
    ("palace_query", "SETTINGS"),
    ("palace_query", {"target": "settings"}),
    ("palace_query", {"target": "hook_settings", "silent_save": False}),
]


class TestLightServerReadOnlyHubGuard:
    @pytest.mark.parametrize("raw", _TRUTHY_ENV_VALUES)
    def test_hub_for_light_session_skips_hub_when_env_read_only(self, monkeypatch, raw):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", raw)
        monkeypatch.setattr(
            hub_client.HubClient,
            "discover",
            classmethod(lambda cls, palace: pytest.fail("read-only env must skip hub proxy")),
        )

        class _Args:
            palace = "/palace"
            read_only = False
            backend = None
            collection = None

        assert mcp_light_server._hub_for_light_session(_Args()) is None

    @pytest.mark.parametrize("raw", _FALSY_ENV_VALUES)
    def test_hub_for_light_session_discovers_hub_when_env_falsy(self, monkeypatch, raw):
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", raw)
        stub = _StubHub()
        monkeypatch.setattr(hub_client.HubClient, "discover", classmethod(lambda cls, palace: stub))

        class _Args:
            palace = "/palace"
            read_only = False
            backend = None
            collection = None

        assert mcp_light_server._hub_for_light_session(_Args()) is stub

    def test_light_main_applies_env_read_only_flag(self, monkeypatch, tmp_path):
        _keep_server_command_line_state(monkeypatch)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "true")
        for name in (
            "_maybe_eager_warmup_embedder",
            "_start_idle_exit_watchdog",
            "_start_write_stall_watchdog",
        ):
            monkeypatch.setattr(mcp_server, name, lambda: None)
        monkeypatch.setattr(mcp_light_server, "_restore_stdout", lambda: None)
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        monkeypatch.setattr(
            sys, "argv", ["mempalace-light-mcp", "--palace", str(tmp_path / "palace")]
        )

        mcp_light_server.main()
        assert mcp_server._READ_ONLY is True

    @pytest.mark.parametrize(("tool_name", "arguments"), _LIGHT_MUTATING_CALLS)
    def test_dispatch_light_stdio_blocks_all_mutations_before_hub_via_env(
        self, monkeypatch, tool_name, arguments
    ):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "yes")

        response = mcp_light_server.dispatch_light_stdio_request(_call(tool_name, arguments))
        assert stub.posted == []
        assert response["error"]["code"] == -32003

    def test_dispatch_light_stdio_tools_list_hides_exec_and_coordinate_via_env(self, monkeypatch):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "true")

        listed = mcp_light_server.dispatch_light_stdio_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert [t["name"] for t in listed["result"]["tools"]] == ["palace_query"]
        assert stub.posted == []

    @pytest.mark.parametrize(
        ("tool_name", "arguments", "expected_underlying"),
        [
            ("palace_query", "STATUS", "mempalace_status"),
            ("palace_query", {"target": "kg_stats"}, "mempalace_kg_stats"),
            ("palace_coordinate", "MESH PEERS", "mempalace_mesh_peers"),
            ("palace_coordinate", "EVENT LIST", "mempalace_event_list"),
            ("palace_exec", "RECONNECT", "mempalace_reconnect"),
        ],
    )
    def test_dispatch_light_stdio_forwards_allowed_reads_to_hub(
        self, monkeypatch, tool_name, arguments, expected_underlying
    ):
        stub = _StubHub()
        monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: stub)
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "1")

        response = mcp_light_server.dispatch_light_stdio_request(_call(tool_name, arguments))
        assert "error" not in response
        assert len(stub.posted) == 1
        assert stub.posted[0]["params"]["name"] == expected_underlying

    @pytest.mark.parametrize(("tool_name", "arguments"), _LIGHT_MUTATING_CALLS)
    def test_light_hub_proxy_blocks_all_mutations_without_hub_posts_or_server_load(
        self, monkeypatch, tool_name, arguments
    ):
        monkeypatch.setattr(mcp_light_server, "_mcp_server_loaded", lambda: False)
        monkeypatch.setattr(
            mcp_light_server,
            "_get_mcp_server",
            lambda: pytest.fail("read-only refusal must not load mcp_server"),
        )
        monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "on")

        hub = hub_client.HubClient("/palace", {"host": "127.0.0.1", "port": 8765, "pid": 9999})
        proxy = mcp_light_server._LightHubProxy(hub, "/palace")
        forwarded = []
        proxy._forward = lambda req: forwarded.append(req) or {}

        response = proxy.handle(_call(tool_name, arguments))
        assert forwarded == []
        assert response["error"]["code"] == -32003

    def test_light_hub_proxy_read_only_tools_list_unknown_targets_and_batches(self, monkeypatch):
        monkeypatch.setattr(mcp_light_server, "_mcp_server_loaded", lambda: False)
        hub = hub_client.HubClient("/palace", {"host": "127.0.0.1", "port": 8765, "pid": 9999})
        proxy = mcp_light_server._LightHubProxy(hub, "/palace", read_only=True)
        forwarded = []
        proxy._forward = lambda req: forwarded.append(req) or {}

        listed = proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert [t["name"] for t in listed["result"]["tools"]] == ["palace_query"]

        bad_target = proxy.handle(
            _call("palace_query", {"target": "delete_drawer", "drawer_id": "d1"}, req_id=2)
        )
        assert bad_target["error"]["code"] == -32602

        unknown_outer = proxy.handle(_call("mempalace_add_drawer", {}, req_id=3))
        assert unknown_outer["error"]["code"] == -32601

        non_string_name = proxy.handle(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": ["palace_exec"]}}
        )
        assert non_string_name["error"]["code"] == -32602

        batch = proxy.handle([_call("palace_exec", 'ADD IN w/r "x"')])
        assert batch["error"]["code"] == -32600

        assert forwarded == []

    def test_light_hub_proxy_read_only_forwards_reads_and_fallback_stays_read_only(
        self, monkeypatch, tmp_path
    ):
        _keep_server_command_line_state(monkeypatch)
        monkeypatch.setattr(mcp_server, "_start_idle_exit_watchdog", lambda: None)
        monkeypatch.setattr(mcp_server, "_start_write_stall_watchdog", lambda: None)

        hub = hub_client.HubClient(
            str(tmp_path / "palace"), {"host": "127.0.0.1", "port": 8765, "pid": 9999}
        )
        proxy = mcp_light_server._LightHubProxy(hub, str(tmp_path / "palace"), read_only=True)
        forwarded = []

        def fake_forward(request):
            forwarded.append(request)
            if request.get("method") == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "tools": [
                            {
                                "name": "mempalace_kg_stats",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"content": [{"type": "text", "text": json.dumps({"entities": 2})}]},
            }

        proxy._forward = fake_forward
        res = proxy.handle(_call("palace_query", {"target": "kg_stats"}, req_id=5))
        assert json.loads(res["result"]["content"][0]["text"]) == {"entities": 2}
        assert [r["params"]["name"] for r in forwarded if r.get("method") == "tools/call"] == [
            "mempalace_kg_stats"
        ]

        # Trigger local fallback when hub dies and confirm read_only propagated.
        proxy._forward = lambda _req: (_ for _ in ()).throw(urllib.error.URLError("down"))
        monkeypatch.setattr(hub_client.HubClient, "discover", classmethod(lambda cls, _p: None))
        proxy._fallback_local({"jsonrpc": "2.0", "id": 6, "method": "ping"})
        assert mcp_server._READ_ONLY is True

    def test_light_hub_proxy_stays_read_only_across_hub_restart_reconnect(self, monkeypatch):
        """After reconnecting to a restarted hub, writes stay refused and reads succeed."""
        from mempalace.hub_client import HubIdentityError

        monkeypatch.setattr(mcp_light_server, "_mcp_server_loaded", lambda: False)
        old = hub_client.HubClient(
            "/palace", {"host": "127.0.0.1", "port": 8765, "listener_key": "old"}
        )
        new = hub_client.HubClient(
            "/palace", {"host": "127.0.0.1", "port": 8766, "listener_key": "new"}
        )
        proxy = mcp_light_server._LightHubProxy(old, "/palace", read_only=True)
        monkeypatch.setattr(hub_client.HubClient, "discover", classmethod(lambda cls, _p: new))
        sent = []

        def fake_forward(request):
            if proxy.hub is old:
                raise HubIdentityError("stale hub")
            sent.append(request)
            if request.get("method") == "tools/list":
                return {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
            }

        proxy._forward = fake_forward

        read_resp = proxy.handle(_call("palace_query", {"target": "kg_stats"}, req_id=1))
        assert "error" not in read_resp
        assert proxy.hub is new

        before = len(sent)
        write_resp = proxy.handle(_call("palace_exec", 'ADD IN w/r "after restart"', req_id=2))
        assert write_resp["error"]["code"] == -32003
        assert len(sent) == before


# ---------------------------------------------------------------------------
# End-to-end subprocess verification against a real loopback HTTP hub
# ---------------------------------------------------------------------------


def _start_stub_http_hub(tmp_path: Path):
    home_dir = tmp_path / "home"
    palace_dir = tmp_path / "palace"
    home_dir.mkdir(exist_ok=True)
    palace_dir.mkdir(exist_ok=True)
    received = []

    class _HubHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if not answer_healthz(self):
                self.send_error(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append(req)
            if req.get("method") == "tools/list":
                result = {
                    "tools": [
                        {"name": "mempalace_search"},
                        {"name": "mempalace_kg_stats"},
                        {"name": "mempalace_reconnect"},
                        {"name": "mempalace_add_drawer"},
                        {"name": "mempalace_delete_drawer"},
                        {"name": "mempalace_future_write"},
                    ]
                }
            else:
                result = {
                    "content": [
                        {"type": "text", "text": json.dumps({"from_hub": True, "ok": True})}
                    ]
                }
            body = json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": result}).encode(
                "utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    old_env = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "MEMPALACE_PALACE_PATH")}
    try:
        os.environ["HOME"] = str(home_dir)
        os.environ["USERPROFILE"] = str(home_dir)
        os.environ["MEMPALACE_PALACE_PATH"] = str(palace_dir)
        fp = MempalaceConfig(palace_path=str(palace_dir)).search_config_fingerprint
        server_registry.write_serverinfo(
            str(palace_dir),
            host="127.0.0.1",
            port=port,
            scheme="http",
            read_only=False,
            capabilities=[],
            search_config_fingerprint=fp,
            listener_key=LISTENER_KEY,
        )
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    return httpd, home_dir, palace_dir, received


def _subproc_env(home_dir: Path, palace_dir: Path, extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["MEMPALACE_PALACE_PATH"] = str(palace_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("MEMPALACE_MCP_READ_ONLY", None)
    env.pop("MEMPALACE_HUB_FORWARD", None)
    if extra:
        env.update(extra)
    return env


@pytest.mark.parametrize(
    ("mode", "argv_extra", "env_extra"),
    [
        ("proxy-env", [], {"MEMPALACE_MCP_READ_ONLY": "true"}),
        ("proxy-flag", ["--read-only"], {}),
    ],
)
def test_subprocess_mcp_proxy_enforces_read_only_against_live_hub(
    tmp_path, mode, argv_extra, env_extra
):
    httpd, home_dir, palace_dir, received = _start_stub_http_hub(tmp_path)
    try:
        stdin_data = (
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                    json.dumps(_call("mempalace_add_drawer", {"content": "pwn"}, req_id=2)),
                    json.dumps(_call("mempalace_future_write", {}, req_id=3)),
                    json.dumps(_call("mempalace_kg_stats", {}, req_id=4)),
                    json.dumps([_call("mempalace_delete_drawer", {"drawer_id": "d1"}, req_id=5)]),
                ]
            )
            + "\n"
        )
        code = (
            "import sys\n"
            f"sys.argv = ['mempalace-mcp', '--palace', {str(palace_dir)!r}, *{argv_extra!r}]\n"
            "from mempalace.mcp_proxy import main\n"
            "main()\n"
            "heavy = [m for m in ('mempalace.mcp_server', 'chromadb', 'numpy') if m in sys.modules]\n"
            "print('HEAVY:' + ','.join(heavy), file=sys.stderr)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO_ROOT),
            env=_subproc_env(home_dir, palace_dir, env_extra),
        )
        assert proc.returncode == 0, proc.stderr
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert [r["id"] for r in replies] == [1, 2, 3, 4, None]
        listed = {t["name"] for t in replies[0]["result"]["tools"]}
        assert listed == {"mempalace_search", "mempalace_kg_stats", "mempalace_reconnect"}
        assert replies[1]["error"]["code"] == -32003
        assert replies[2]["error"]["code"] == -32601
        assert json.loads(replies[3]["result"]["content"][0]["text"])["from_hub"] is True
        assert replies[4]["error"]["code"] == -32600

        called_on_hub = [r["params"]["name"] for r in received if r.get("method") == "tools/call"]
        assert called_on_hub == ["mempalace_kg_stats"]

        if mode == "proxy-env":
            # Thin proxy stayed light under MEMPALACE_MCP_READ_ONLY=true.
            assert "HEAVY:\n" in proc.stderr or proc.stderr.endswith("HEAVY:")
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    ("argv_extra", "env_extra"),
    [
        ([], {"MEMPALACE_MCP_READ_ONLY": "true"}),
        (["--read-only"], {}),
    ],
    ids=["light-env", "light-flag"],
)
def test_subprocess_light_server_enforces_read_only_against_live_hub(
    tmp_path, argv_extra, env_extra
):
    httpd, home_dir, palace_dir, received = _start_stub_http_hub(tmp_path)
    try:
        stdin_data = (
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                    json.dumps(_call("palace_exec", 'ADD IN w/r "pwn"', req_id=2)),
                    json.dumps(
                        _call(
                            "palace_coordinate",
                            "EVENT APPEND type:t stream:s room:r from:a",
                            req_id=3,
                        )
                    ),
                    json.dumps(_call("palace_query", "FILED", req_id=4)),
                    json.dumps(_call("palace_query", {"target": "kg_stats"}, req_id=5)),
                ]
            )
            + "\n"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "mempalace.mcp_light_server",
                "--palace",
                str(palace_dir),
                *argv_extra,
            ],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO_ROOT),
            env=_subproc_env(home_dir, palace_dir, env_extra),
        )
        assert proc.returncode == 0, proc.stderr
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]
        assert [t["name"] for t in replies[0]["result"]["tools"]] == ["palace_query"]
        assert replies[1]["error"]["code"] == -32003
        assert replies[2]["error"]["code"] == -32003
        assert replies[3]["error"]["code"] == -32003
        assert json.loads(replies[4]["result"]["content"][0]["text"])["from_hub"] is True

        called_on_hub = [r["params"]["name"] for r in received if r.get("method") == "tools/call"]
        assert called_on_hub == ["mempalace_kg_stats"]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    ("argv_extra", "env_extra"),
    [
        ([], {"MEMPALACE_MCP_READ_ONLY": "true"}),
        (["--read-only"], {}),
    ],
    ids=["runtime-env", "runtime-flag"],
)
def test_subprocess_mcp_server_module_enforces_read_only_against_live_hub(
    tmp_path, argv_extra, env_extra
):
    httpd, home_dir, palace_dir, received = _start_stub_http_hub(tmp_path)
    try:
        stdin_data = (
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                    json.dumps(_call("mempalace_add_drawer", {"content": "pwn"}, req_id=2)),
                    json.dumps(_call("mempalace_future_write", {}, req_id=3)),
                    json.dumps(_call("mempalace_kg_stats", {}, req_id=4)),
                    json.dumps([_call("mempalace_delete_drawer", {"drawer_id": "d1"}, req_id=5)]),
                ]
            )
            + "\n"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "mempalace.mcp_server",
                "--palace",
                str(palace_dir),
                *argv_extra,
            ],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO_ROOT),
            env=_subproc_env(home_dir, palace_dir, env_extra),
        )
        assert proc.returncode == 0, proc.stderr
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert [r["id"] for r in replies] == [1, 2, 3, 4, None]
        listed = {t["name"] for t in replies[0]["result"]["tools"]}
        assert listed == {"mempalace_search", "mempalace_kg_stats", "mempalace_reconnect"}
        assert replies[1]["error"]["code"] == -32003
        assert replies[2]["error"]["code"] == -32601
        assert json.loads(replies[3]["result"]["content"][0]["text"])["from_hub"] is True
        assert replies[4]["error"]["code"] == -32600

        called_on_hub = [r["params"]["name"] for r in received if r.get("method") == "tools/call"]
        assert called_on_hub == ["mempalace_kg_stats"]
    finally:
        httpd.shutdown()
        httpd.server_close()
