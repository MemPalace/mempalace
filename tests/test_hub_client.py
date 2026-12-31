"""HubClient: discovery, authenticated requests, and the safe 401 retry."""

import http.client
import http.server
import json
import os
import socket
import threading
import urllib.error
from pathlib import Path

import pytest

from mempalace import hub_client, server_registry
from mempalace.hub_client import HubClient, HubIdentityError
from tests._hub_fakes import LISTENER_KEY, ProvingHub, answer_healthz, hub_info


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.delenv(hub_client.HUB_FORWARD_ENV, raising=False)
    return tmp_path


def _live_record(monkeypatch, info):
    monkeypatch.setattr(server_registry, "read_live_serverinfo", lambda _palace: info)


def _write_palace_token(palace, token):
    path = server_registry.server_token_path(palace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")


class TestDiscover:
    def test_no_hub_record_means_no_hub(self, isolated_home, monkeypatch):
        _live_record(monkeypatch, None)
        assert HubClient.discover(str(isolated_home / "palace")) is None

    def test_a_stale_record_for_a_dead_pid_means_no_hub(self, isolated_home):
        palace = str(isolated_home / "palace")
        path = server_registry.serverinfo_path(palace)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"pid": 2**31 - 2, "host": "127.0.0.1", "port": 8765}), encoding="utf-8"
        )
        assert HubClient.discover(palace) is None

    def test_a_process_never_forwards_to_itself(self, isolated_home, monkeypatch):
        _live_record(monkeypatch, {"pid": os.getpid(), "host": "127.0.0.1", "port": 1})
        assert HubClient.discover(str(isolated_home / "palace")) is None

    def test_the_kill_switch_turns_forwarding_off(self, isolated_home, monkeypatch):
        _live_record(monkeypatch, {"pid": -1, "host": "127.0.0.1", "port": 1})
        monkeypatch.setenv(hub_client.HUB_FORWARD_ENV, "0")
        assert HubClient.discover(str(isolated_home / "palace")) is None

    def test_no_palace_means_no_hub(self, isolated_home):
        assert HubClient.discover(None) is None

    def test_a_live_hub_is_dialled_on_loopback(self, isolated_home, monkeypatch):
        info = {"pid": -1, "host": "0.0.0.0", "port": 7, "capabilities": ["x"], "read_only": True}
        _live_record(monkeypatch, info)
        hub = HubClient.discover(str(isolated_home / "palace"))
        assert hub.base_url == "http://127.0.0.1:7"
        assert hub.pid == -1
        assert hub.capabilities == ["x"]
        assert hub.read_only is True


@pytest.fixture
def proving_hub():
    hubs = []

    def start(answer=None, **kwargs):
        hub = ProvingHub(answer, **kwargs)
        hubs.append(hub)
        return hub

    yield start
    for hub in hubs:
        hub.stop()


def _unauthorized_then(reply):
    calls = []

    def answer(token, body):
        calls.append(token)
        return (401, b"") if len(calls) == 1 else (200, reply)

    return answer


def _tool_call(name, arguments):
    params = {"name": name, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


class TestRequests:
    def _client(self, isolated_home, hub, **info):
        return HubClient(str(isolated_home / "palace"), hub.info(**info))

    def test_a_tokenless_loopback_hub_gets_no_authorization(self, isolated_home, proving_hub):
        hub = proving_hub()
        self._client(isolated_home, hub).post({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert hub.tokens == [None]

    def test_a_hub_that_requires_a_token_gets_the_palace_token(self, isolated_home, proving_hub):
        _write_palace_token(str(isolated_home / "palace"), "palace-token")
        hub = proving_hub()
        self._client(isolated_home, hub).post({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert hub.tokens == ["Bearer palace-token"]

    def test_a_401_is_retried_once_with_the_second_token(
        self, isolated_home, monkeypatch, proving_hub
    ):
        _write_palace_token(str(isolated_home / "palace"), "stale-token")
        monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")
        hub = proving_hub(_unauthorized_then(b'{"ok": true}'))
        assert self._client(isolated_home, hub).post({}) == {"ok": True}
        assert hub.tokens == ["Bearer stale-token", "Bearer current-token"]

    def test_a_401_with_no_other_token_is_raised(self, isolated_home, proving_hub):
        _write_palace_token(str(isolated_home / "palace"), "only-token")
        hub = proving_hub(lambda token, body: (401, b""))
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._client(isolated_home, hub).post({})
        assert exc.value.code == 401
        assert hub.tokens == ["Bearer only-token"]

    def test_a_request_body_is_the_exact_json_rpc_request(self, isolated_home, proving_hub):
        hub = proving_hub()
        self._client(isolated_home, hub).call_tool("mempalace_search", {"query": "q"}, timeout=12)
        assert json.loads(hub.bodies[0]) == {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mempalace_search", "arguments": {"query": "q"}},
        }

    @pytest.mark.parametrize(
        "tool, key", [("mempalace_mine", "source"), ("mempalace_sync", "project_dir")]
    )
    @pytest.mark.parametrize(
        "typed, sent",
        [
            (".", "work"),
            ("docs", "work/docs"),
            ("link/../docs", "work/link/../docs"),  # the tool follows the link, then goes up
            ("~/other", "other"),
        ],
    )
    def test_a_relative_path_is_that_of_the_caller(
        self, isolated_home, proving_hub, monkeypatch, tool, key, typed, sent
    ):
        """The hub keeps the working directory it was started in, which is not the caller's."""
        (isolated_home / "work").mkdir()
        monkeypatch.chdir(isolated_home / "work")
        hub = proving_hub()
        request = _tool_call(tool, {key: typed, "wing": "w"})
        self._client(isolated_home, hub).post(request)
        body = json.loads(hub.bodies[0])
        path = body["params"]["arguments"][key]
        assert Path(path) == isolated_home / sent
        assert body == _tool_call(tool, {key: path, "wing": "w"})
        assert request == _tool_call(tool, {key: typed, "wing": "w"})  # a replay here reads it

    @pytest.mark.parametrize(
        "request_",
        [
            _tool_call("mempalace_mine", {"source": os.path.abspath("project")}),
            _tool_call("mempalace_mine", {"source": ""}),
            _tool_call("mempalace_mine", {"source": "  "}),
            _tool_call("mempalace_mine", {"source": ["docs"]}),
            _tool_call("mempalace_mine", {}),
            _tool_call("mempalace_mine", "docs"),
            _tool_call("mempalace_sync", {"wing": "w"}),
            _tool_call("mempalace_delete_by_source", {"source_file": "docs/a.md"}),
            _tool_call(["mempalace_mine"], {"source": "docs"}),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["docs"]},
            {**_tool_call("mempalace_mine", {"source": "docs"}), "method": "ping"},
            ["docs"],
        ],
    )
    def test_any_other_request_is_sent_as_it_is(self, isolated_home, proving_hub, request_):
        hub = proving_hub()
        self._client(isolated_home, hub).post(request_)
        assert json.loads(hub.bodies[0]) == request_

    def test_an_empty_body_is_none(self, isolated_home, proving_hub):
        hub = proving_hub(lambda token, body: (200, b""))
        assert (
            self._client(isolated_home, hub).post({"method": "notifications/initialized"}) is None
        )

    def test_healthy_reads_healthz(self, isolated_home, proving_hub):
        hub = proving_hub()
        assert self._client(isolated_home, hub).healthy() is True
        assert hub.healthz_hits == 1

    def test_an_unreachable_hub_is_not_healthy(self, isolated_home, proving_hub):
        hub = proving_hub()
        hub.stop()
        assert self._client(isolated_home, hub).healthy() is False


def _relay_server(handler):
    """A server on another loopback address than the hub's 127.0.0.1."""
    try:
        return http.server.ThreadingHTTPServer(("127.0.0.2", 0), handler)
    except OSError:
        pass

    class V6(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6

    try:
        return V6(("::1", 0), handler)
    except OSError:
        pytest.skip("no second loopback address to relay from")


@pytest.mark.parametrize("server", ["thin", "full", "light"])
def test_each_stdio_server_sends_the_callers_path(isolated_home, proving_hub, monkeypatch, server):
    from mempalace import mcp_light_server, mcp_proxy, mcp_server

    hub = proving_hub(lambda token, body: (200, b'{"result": {"tools": [], "content": []}}'))
    palace = str(isolated_home / "palace")
    client = HubClient(palace, hub.info())
    monkeypatch.setattr(HubClient, "discover", classmethod(lambda cls, palace: client))
    monkeypatch.setattr(mcp_server, "_hub_proxy_target", lambda: client)
    (isolated_home / "work").mkdir()
    monkeypatch.chdir(isolated_home / "work")
    call = _tool_call("mempalace_mine", {"source": "docs"})
    if server == "thin":
        mcp_proxy._handle(call, palace, mcp_proxy._LocalServer())
    elif server == "full":
        mcp_server._dispatch_stdio_request(call)
    else:
        call = _tool_call("palace_exec", {"action": "mine", "source": "docs"})
        mcp_light_server._LightHubProxy(client, palace).handle(call)
    sent = [body for body in map(json.loads, hub.bodies) if body["method"] == "tools/call"]
    assert [body["params"]["arguments"] for body in sent] == [
        {"source": str(isolated_home / "work" / "docs")}
    ]


class TestListenerProof:
    """A process that is not the hub never receives a credential or a payload."""

    def _secret_setup(self, isolated_home, monkeypatch):
        _write_palace_token(str(isolated_home / "palace"), "palace-token")
        monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "process-token")

    def test_a_squatter_without_the_key_gets_nothing(
        self, isolated_home, monkeypatch, proving_hub, caplog
    ):
        """The hub died and another process took its port: its key is not ours."""
        self._secret_setup(isolated_home, monkeypatch)
        squatter = proving_hub(key="the-squatter-does-not-know-the-key")
        # The record the dead hub left names its own key, which the squatter lacks.
        client = HubClient(str(isolated_home / "palace"), hub_info(squatter.port))
        with caplog.at_level("WARNING"):
            assert client.healthy() is False
        assert "did not prove" in caplog.text
        with pytest.raises(HubIdentityError):
            client.call_tool("mempalace_diary_write", {"entry": "secret diary text"})
        assert squatter.tokens == [] and squatter.bodies == []

    def test_a_listener_that_offers_no_proof_gets_nothing(
        self, isolated_home, monkeypatch, proving_hub
    ):
        self._secret_setup(isolated_home, monkeypatch)
        squatter = proving_hub(key=None)
        client = HubClient(str(isolated_home / "palace"), hub_info(squatter.port))
        with pytest.raises(HubIdentityError):
            client.post({})
        assert squatter.tokens == [] and squatter.bodies == []

    def test_a_record_without_a_listener_key_is_not_trusted(
        self, isolated_home, monkeypatch, proving_hub
    ):
        """A record an older MemPalace wrote cannot be verified, so nothing is sent."""
        self._secret_setup(isolated_home, monkeypatch)
        hub = proving_hub()
        client = HubClient(str(isolated_home / "palace"), hub_info(hub.port, key=None))
        with pytest.raises(HubIdentityError, match="restart"):
            client.post({})
        assert client.healthy() is False
        assert hub.tokens == [] and hub.healthz_hits == 0

    def test_a_relayed_proof_for_another_address_is_refused(
        self, isolated_home, monkeypatch, proving_hub
    ):
        """A squatter on another address of the host name relays the nonce to the
        real hub: the proof covers the hub's own address, not the squatter's."""
        self._secret_setup(isolated_home, monkeypatch)
        real = proving_hub()
        relayed = {}

        class Relay(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                conn = http.client.HTTPConnection("127.0.0.1", real.port, timeout=5)
                conn.request("GET", self.path)
                response = conn.getresponse()
                response.read()
                proof = response.getheader(server_registry.LISTENER_PROOF_HEADER)
                conn.close()
                relayed["proof"] = proof
                self.send_response(200)
                self.send_header("Content-Length", "3")
                self.send_header(server_registry.LISTENER_PROOF_HEADER, proof)
                self.end_headers()
                self.wfile.write(b"ok\n")

            def do_POST(self):
                relayed["token"] = self.headers.get("Authorization")
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        relay = _relay_server(Relay)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        relay_host = relay.server_address[0]
        try:
            client = HubClient(
                str(isolated_home / "palace"),
                {
                    "host": f"[{relay_host}]" if ":" in relay_host else relay_host,
                    "port": relay.server_address[1],
                    "listener_key": LISTENER_KEY,
                },
            )
            with pytest.raises(HubIdentityError):
                client.post({})
        finally:
            relay.shutdown()
            relay.server_close()
        assert relayed.get("proof"), "the relay obtained the real hub's proof"
        assert "token" not in relayed
        assert real.tokens == []

    def test_a_hub_that_closes_after_proving_gets_nothing(
        self, isolated_home, monkeypatch, proving_hub
    ):
        """The request must travel on the verified connection, never a new one."""
        self._secret_setup(isolated_home, monkeypatch)
        posted = []

        class Closing(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                answer_healthz(self)
                self.close_connection = True

            def do_POST(self):
                posted.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Closing)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = HubClient(str(isolated_home / "palace"), hub_info(server.server_address[1]))
            with pytest.raises(OSError):
                client.post({})
        finally:
            server.shutdown()
            server.server_close()
        assert posted == []

    @pytest.mark.parametrize(
        "headers",
        [
            # A proof header that is not ASCII must not crash the comparison.
            [(server_registry.LISTENER_PROOF_HEADER, "\u00e9\u00e9"), ("Content-Length", "3")],
            # A body size the listener chose is never allocated.
            [("Content-Length", "100000000000000")],
            # No length at all: refused before reading.
            [],
        ],
    )
    def test_a_hostile_healthz_reply_is_refused_cleanly(self, isolated_home, monkeypatch, headers):
        self._secret_setup(isolated_home, monkeypatch)
        posted = []

        class Hostile(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(b"ok\n")
                self.close_connection = True

            def do_POST(self):
                posted.append(self.headers.get("Authorization"))

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hostile)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = HubClient(str(isolated_home / "palace"), hub_info(server.server_address[1]))
            assert client.healthy() is False
            with pytest.raises(HubIdentityError):
                client.post({})
        finally:
            server.shutdown()
            server.server_close()
        assert posted == []

    def test_the_proof_covers_the_nonce_and_the_address(self):
        key, nonce = "k" * 43, "n" * 32
        base = server_registry.listener_proof(key, nonce, ("127.0.0.1", 8765))
        assert base == server_registry.listener_proof(key, nonce, ("::ffff:127.0.0.1", 8765))
        for other in (
            server_registry.listener_proof(key, "m" * 32, ("127.0.0.1", 8765)),
            server_registry.listener_proof(key, nonce, ("::1", 8765)),
            server_registry.listener_proof(key, nonce, ("127.0.0.1", 8766)),
            server_registry.listener_proof("j" * 43, nonce, ("127.0.0.1", 8765)),
        ):
            assert other != base

    @pytest.mark.parametrize("nonce", ["", "short", "x" * 129, "has space here!!", None, 5])
    def test_malformed_nonces_get_no_proof(self, nonce):
        assert server_registry.valid_listener_nonce(nonce) is False


def test_a_mismatched_search_fingerprint_does_not_match(isolated_home):
    palace = str(isolated_home / "palace")
    assert (
        hub_client.search_fingerprint_matches({"search_config_fingerprint": "other"}, palace)
        is False
    )


def test_tool_result_reads_the_first_text_block():
    payload = {"result": {"content": [{"type": "text", "text": '{"answer": 1}'}]}}
    assert hub_client.tool_result(payload) == {"answer": 1}
    with pytest.raises(KeyError):
        hub_client.tool_result({"error": {"message": "no"}})
