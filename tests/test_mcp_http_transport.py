# tests/test_mcp_http_transport.py
"""
Tests for the opt-in HTTP transport added for #1801.

These exercise the *production* server built by
``mempalace.mcp_server._build_http_server`` over a real loopback socket on an
ephemeral port — the earlier version of this file reimplemented the endpoint in
Starlette and guarded on ``pytest.importorskip("starlette")``/``uvicorn``,
neither of which is a project dependency, so it was silently skipped in CI and
the real ``_serve_http`` handler had zero coverage.

Design constraints
------------------
* Real sockets, but bound to ``127.0.0.1:0`` (OS-assigned port) so there is no
  port conflict on any CI runner.
* Pure stdlib (``http.client``, ``threading``) — no third-party deps.
* Server runs in a daemon thread and is shut down in fixture teardown.
"""

import http.client
import json
import logging
import os
import socket
import socketserver
import ssl
import threading
import time

import pytest

from mempalace import mcp_server as mcp

# Most tests drive an open loopback hub; the default token has its own tests.
pytestmark = pytest.mark.usefixtures("tokenless_http_hub")


def _post(port, path, body, headers=None, host_header=None):
    """Raw POST with full control over Host / Origin / Authorization headers."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        headers = headers or {}
        conn.putrequest("POST", path, skip_host=(host_header is not None))
        if host_header is not None:
            conn.putheader("Host", host_header)
        conn.putheader("Content-Type", "application/json")
        # Let a caller override Content-Length (used to fake an oversized body)
        # instead of emitting a second, conflicting header.
        if not any(k.lower() == "content-length" for k in headers):
            conn.putheader("Content-Length", str(len(raw)))
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        conn.send(raw)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _get(port, path, headers=None):
    return _send(port, "GET", path, headers)[:2]


def _send(port, method, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read(), resp.getheader("Allow")
    finally:
        conn.close()


@pytest.fixture
def http_server():
    """A running production MCP HTTP server on an ephemeral loopback port."""
    httpd = mcp._build_http_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield port, httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("path", ["/mcp", "/mcp/light"])
@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_mcp_endpoints_answer_other_methods_with_405_allow_post(http_server, method, path):
    """No SSE stream and no sessions: streamable-HTTP clients probing with
    GET or ending a session with DELETE get 405 Allow: POST, not 404/501."""
    port, _ = http_server
    status, _, allow = _send(port, method, path)
    assert (status, allow) == (405, "POST")


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_mcp_405_still_requires_auth(http_server, method):
    port, hub = http_server
    hub.auth_token = "test-405-token"
    assert _send(port, method, "/mcp")[0] == 401
    status, _, allow = _send(port, method, "/mcp", {"Authorization": "Bearer test-405-token"})
    assert (status, allow) == (405, "POST")


def test_delete_elsewhere_is_not_found(http_server):
    port, _ = http_server
    assert _send(port, "DELETE", "/statusz")[0] == 404


def test_listen_backlog_admits_connection_burst():
    """A burst of simultaneous clients must not be dropped while nothing accepts.

    ``socketserver.TCPServer`` defaults to ``request_queue_size = 5``: with the
    accept loop busy (or before its first accept), the 7th+ pending connection
    is dropped and the client sees a connect timeout. The MCP HTTP server
    fronts a palace behind a single RWLock, so a burst of session handshakes
    arriving while one slow request holds the lock is the normal case, not an
    anomaly. Bind the production server but never start ``serve_forever`` —
    nothing accepts, so every connection parks in the listen queue, the
    deterministic worst case for a busy accept loop.
    """
    httpd = mcp._build_http_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    conns = []
    established = 0
    try:
        for _ in range(20):
            try:
                conns.append(socket.create_connection(("127.0.0.1", port), timeout=2.0))
                established += 1
            except OSError:
                pass
        assert established == 20, (
            f"listen backlog dropped {20 - established}/20 pending connections "
            f"(request_queue_size={type(httpd).request_queue_size})"
        )
    finally:
        for s in conns:
            s.close()
        httpd.server_close()


def test_post_dispatches_to_handle_request(http_server):
    """A real POST to /mcp reaches handle_request and returns its JSON-RPC reply."""
    port, _ = http_server
    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert status == 200
    payload = json.loads(body)
    assert payload["id"] == 1
    names = {t["name"] for t in payload["result"]["tools"]}
    assert "mempalace_search" in names


def test_initialize_reports_server_info(http_server):
    port, _ = http_server
    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 7, "method": "initialize"})
    assert status == 200
    assert json.loads(body)["result"]["serverInfo"]["name"] == "mempalace"


def test_initialize_instructions_follow_the_endpoint_catalog(http_server):
    """/mcp/light serves the three-tool catalog, so its initialize must not
    point the model at ``mempalace_status``, which only /mcp exposes."""
    from mempalace.mcp_instructions import LIGHT_MCP_SERVER_INSTRUCTIONS, MCP_SERVER_INSTRUCTIONS

    port, _ = http_server
    request = {"jsonrpc": "2.0", "id": 7, "method": "initialize"}
    status, body = _post(port, "/mcp", request)
    assert status == 200
    assert json.loads(body)["result"]["instructions"] == MCP_SERVER_INSTRUCTIONS
    status, body = _post(port, "/mcp/light", request)
    assert status == 200
    light = json.loads(body)["result"]["instructions"]
    assert light == LIGHT_MCP_SERVER_INSTRUCTIONS
    assert "mempalace_status" not in light


def test_light_endpoint_reuses_http_auth_and_exposes_three_tools(http_server):
    port, hub = http_server
    hub.auth_token = "test-light-token"
    headers = {"Authorization": "Bearer test-light-token"}
    path = "/mcp/light"
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    assert _post(port, path, request)[0] == 401
    assert _post(port, path, request, headers, host_header="wrong.example")[0] == 403
    assert _post(port, path, request, {**headers, "Origin": "https://wrong.example"})[0] == 403
    status, body = _post(port, path, request, headers)
    assert status == 200
    assert json.loads(body)["result"]["serverInfo"]["name"] == "mempalace-light"
    list_request = {**request, "method": "tools/list"}
    status, body = _post(port, path, list_request, headers)
    assert status == 200
    assert {tool["name"] for tool in json.loads(body)["result"]["tools"]} == {
        "palace_coordinate",
        "palace_exec",
        "palace_query",
    }
    assert _get(port, path, headers)[0] == 405
    status, body = _post(port, "/mcp", list_request, headers)
    assert status == 200
    full_names = {tool["name"] for tool in json.loads(body)["result"]["tools"]}
    assert "mempalace_search" in full_names
    assert "palace_query" not in full_names


def _light_call(port, name, arguments):
    status, body = _post(
        port,
        "/mcp/light",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert status == 200
    return json.loads(body)


def test_light_http_coordination_preserves_author_and_body(http_server, monkeypatch, config):
    port, _ = http_server
    monkeypatch.setattr(mcp, "_config", config)
    author = "test:codex:mempalace"
    body = "First line.\n  Second line."
    event = {
        "action": "event_append",
        "type": "status",
        "from_agent": author,
        "stream": "project/example",
        "room": "status",
        "body": body,
    }
    status, body_bytes = _post(
        port,
        "/mcp/light",
        {
            "jsonrpc": "1.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "palace_coordinate", "arguments": event},
        },
    )
    assert status == 200
    assert json.loads(body_bytes)["error"]["code"] == -32600
    appended = _light_call(port, "palace_coordinate", event)
    assert json.loads(appended["result"]["content"][0]["text"])["success"]
    response = _light_call(port, "palace_coordinate", "EVENT LIST stream:project/example")
    (item,) = json.loads(response["result"]["content"][0]["text"])["events"]
    assert (item["from_agent"], item["body"]) == (author, body)


def test_light_http_read_only_hides_and_refuses_writes(http_server, monkeypatch):
    port, _ = http_server
    monkeypatch.setattr(mcp, "_READ_ONLY", True)
    status, body = _post(port, "/mcp/light", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert status == 200
    assert [tool["name"] for tool in json.loads(body)["result"]["tools"]] == ["palace_query"]
    response = _light_call(port, "palace_exec", 'ADD IN example/test "Never saved"')
    assert "read-only" in json.dumps(response).lower()
    assert "error" in _light_call(port, "mempalace_add_drawer", {})


def test_light_http_search_resolves_wings_and_enriches_core_results(http_server, monkeypatch):
    port, _ = http_server
    original = "keep this  spacing\nand line break"

    def search(query, wing):
        assert (query, wing) == ("example", "project_demo")
        return {"results": [{"distance": 0.2, "content": original}]}

    monkeypatch.setattr(mcp, "tool_list_wings", lambda: {"wings": ["project_demo"]})
    monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", search)
    result = _light_call(port, "palace_query", "FIND example IN demo")
    payload = json.loads(result["result"]["content"][0]["text"])
    assert payload["results"][0]["content"] == original
    assert payload["results"][0]["recency_rank"] == 1


class TestPalaceReadsDoNotStarveTheHub:
    """Slow palace reads must not block protocol traffic or other reads."""

    @staticmethod
    def _request(port, body, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request(
                "POST",
                "/mcp",
                json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def _call(self, port, name, arguments, req_id=1, timeout=10):
        status, payload = self._request(
            port,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            timeout=timeout,
        )
        assert status == 200, payload
        text = payload["result"]["content"][0]["text"]
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return payload["result"]

    @staticmethod
    def _patch_slow_search(monkeypatch, hold_s=0.7):
        started = threading.Event()

        def slow_search(**_kwargs):
            started.set()
            time.sleep(hold_s)
            return {"query": "x", "results": []}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", slow_search)
        return started

    @pytest.mark.parametrize("method", ["initialize", "tools/list"])
    def test_protocol_method_completes_while_search_holds(self, http_server, monkeypatch, method):
        port, _ = http_server
        started = self._patch_slow_search(monkeypatch, hold_s=0.8)
        errors = []

        def searcher():
            try:
                self._call(port, "mempalace_search", {"query": "x"}, req_id=11)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=searcher)
        thread.start()
        assert started.wait(timeout=2)
        started_at = time.perf_counter()
        status, payload = self._request(port, {"jsonrpc": "2.0", "id": 1, "method": method})
        elapsed = time.perf_counter() - started_at
        thread.join(timeout=5)

        assert not errors, errors
        assert status == 200
        if method == "initialize":
            assert payload["result"]["serverInfo"]["name"] == "mempalace"
        else:
            assert "mempalace_search" in {tool["name"] for tool in payload["result"]["tools"]}
        assert elapsed < 0.4, f"{method} waited on search: {elapsed:.3f}s"

    def test_two_searches_overlap(self, http_server, monkeypatch):
        port, _ = http_server
        in_flight = threading.Barrier(2, timeout=3)
        max_in_flight = {"n": 0}
        current = {"n": 0}
        lock = threading.Lock()
        errors = []

        def slow_search(**_kwargs):
            with lock:
                current["n"] += 1
                max_in_flight["n"] = max(max_in_flight["n"], current["n"])
            try:
                in_flight.wait()
                time.sleep(0.5)
            finally:
                with lock:
                    current["n"] -= 1
            return {"query": "x", "results": []}

        def run_search(req_id):
            try:
                self._call(port, "mempalace_search", {"query": "x"}, req_id=req_id)
            except Exception as exc:
                errors.append(exc)

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", slow_search)
        threads = [threading.Thread(target=run_search, args=(req_id,)) for req_id in (21, 22)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

        assert not errors, errors
        assert max_in_flight["n"] == 2, "searches stayed serialized on the HTTP lock"

    @pytest.mark.parametrize("tool_name", ["mempalace_add_drawer", "mempalace_memories_filed_away"])
    def test_state_changes_wait_for_in_flight_search(self, http_server, monkeypatch, tool_name):
        port, _ = http_server
        search_started = threading.Event()
        search_release = threading.Event()
        write_started = threading.Event()

        def slow_search(**_kwargs):
            search_started.set()
            search_release.wait(timeout=5)
            return {"query": "x", "results": []}

        def state_change(**_kwargs):
            write_started.set()
            return {"success": True}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", slow_search)
        monkeypatch.setitem(mcp.TOOLS[tool_name], "handler", state_change)
        search_thread = threading.Thread(
            target=lambda: self._call(port, "mempalace_search", {"query": "x"}, req_id=31)
        )
        search_thread.start()
        assert search_started.wait(timeout=2)
        write_thread = threading.Thread(target=lambda: self._call(port, tool_name, {}, req_id=32))
        write_thread.start()
        time.sleep(0.25)
        assert not write_started.is_set(), f"{tool_name} ran while a palace read was in flight"
        search_release.set()
        search_thread.join(timeout=5)
        write_thread.join(timeout=5)
        assert write_started.is_set()

    @staticmethod
    def _patch_stepwise_mine(monkeypatch, log, files=3, step_s=0.3):
        """A mine that reaches mine_yield_point() before each of its files."""
        from mempalace.palace import mine_yield_point

        started = threading.Event()

        def stepwise_mine(**kwargs):
            started.set()
            tag = kwargs.get("source", "mine")
            for i in range(files):
                mine_yield_point()
                log.append((f"{tag}:file{i}:start", time.monotonic()))
                time.sleep(step_s)
                log.append((f"{tag}:file{i}:end", time.monotonic()))
            return {"success": True}

        monkeypatch.setitem(mcp.TOOLS["mempalace_mine"], "handler", stepwise_mine)
        return started

    def test_a_read_runs_between_the_files_of_a_mine(self, http_server, monkeypatch):
        """A hub mine held the exclusive lock for its whole run, so a status
        call waited for all of it. It now runs between files, never inside one."""
        port, _ = http_server
        log: list = []
        mine_started = self._patch_stepwise_mine(monkeypatch, log)

        def quick_search(**_kwargs):
            log.append(("search", time.monotonic()))
            return {"query": "x", "results": []}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", quick_search)
        mine_thread = threading.Thread(
            target=lambda: self._call(port, "mempalace_mine", {"source": "m"}, req_id=41)
        )
        mine_thread.start()
        assert mine_started.wait(timeout=2)
        time.sleep(0.05)  # inside file0
        self._call(port, "mempalace_search", {"query": "x"}, req_id=42)
        mine_thread.join(timeout=10)
        assert not mine_thread.is_alive()

        names = [name for name, _ in log]
        search_at = names.index("search")
        assert search_at < names.index("m:file2:end"), "the read waited for the whole mine"
        assert names[search_at - 1].endswith(":end"), f"read ran inside a file: {names}"

    def test_single_file_mine_serves_reader_between_embedding_batches(
        self, http_server, tmp_path, monkeypatch
    ):
        from concurrent.futures import ThreadPoolExecutor

        from mempalace import convo_miner, palace

        port, _ = http_server
        source = tmp_path / "chat.txt"
        size = palace.READER_YIELD_ROWS
        source.write_text(
            "\n\n".join(f"> question {i}\n" + "answer " * 60 for i in range(size + 3)),
            encoding="utf-8",
        )
        path = str(tmp_path / "palace")
        cls = type(palace.get_collection(path))
        original = cls.upsert
        first = threading.Event()
        resume = threading.Event()
        order = []

        def upsert(self, *args, **kwargs):
            result = original(self, *args, **kwargs)
            if not first.is_set():
                first.set()
                assert resume.wait(10)
            return result

        def mine(**kwargs):
            convo_miner.mine_convos(str(source), path, wing="chats")
            return {"success": True}

        def read(**kwargs):
            order.append("read")
            return {"count": palace.get_collection(path).count()}

        def write(**kwargs):
            order.append("write")
            return {"count": palace.get_collection(path).count()}

        monkeypatch.setattr(cls, "upsert", upsert)
        monkeypatch.setitem(mcp.TOOLS["mempalace_mine"], "handler", mine)
        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", read)
        monkeypatch.setitem(mcp.TOOLS["mempalace_add_drawer"], "handler", write)
        lock = mcp._HTTP_REQUEST_LOCK
        with ThreadPoolExecutor(max_workers=3) as pool:
            mining = pool.submit(self._call, port, "mempalace_mine", {"source": str(source)}, 1, 30)
            try:
                assert first.wait(10)
                reading = pool.submit(self._call, port, "mempalace_search", {"query": "q"}, 2)
                writing = pool.submit(self._call, port, "mempalace_add_drawer", {"text": "x"}, 3)
                deadline = time.monotonic() + 5
                while not (lock._waiting_readers and lock._waiting_writers):
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
            finally:
                resume.set()
            assert reading.result()["count"] == size
            assert mining.result()["success"]
            assert writing.result()["count"] == size + 4  # all turns and the registry
            assert order == ["read", "write"]

    def test_reader_progress_inside_cpu_phase_does_not_admit_mutation(
        self, http_server, monkeypatch
    ):
        """An HTTP mine's CPU handoff permits a search, not a competing write."""
        from mempalace.palace import mine_yield_readers_point

        port, _ = http_server
        cpu_started = threading.Event()
        resume_cpu = threading.Event()
        finish_mine = threading.Event()
        read_ran = threading.Event()
        other_write_ran = threading.Event()
        errors = []

        def in_cpu_mine(**_kwargs):
            cpu_started.set()
            assert resume_cpu.wait(timeout=5)
            assert mine_yield_readers_point() is True
            assert not other_write_ran.is_set()
            assert finish_mine.wait(timeout=5)
            return {"success": True}

        def read(**_kwargs):
            read_ran.set()
            return {"query": "needle", "results": []}

        def other_write(**_kwargs):
            other_write_ran.set()
            return {"success": True}

        monkeypatch.setitem(mcp.TOOLS["mempalace_mine"], "handler", in_cpu_mine)
        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", read)
        monkeypatch.setitem(mcp.TOOLS["mempalace_add_drawer"], "handler", other_write)

        def call(name, args, request_id):
            try:
                self._call(port, name, args, req_id=request_id)
            except Exception as exc:
                errors.append(exc)

        mine_thread = threading.Thread(
            target=call, args=("mempalace_mine", {"source": "project"}, 951), daemon=True
        )
        read_thread = threading.Thread(
            target=call, args=("mempalace_search", {"query": "needle"}, 952), daemon=True
        )
        write_thread = threading.Thread(
            target=call, args=("mempalace_add_drawer", {"text": "x"}, 953), daemon=True
        )
        mine_thread.start()
        assert cpu_started.wait(timeout=5)
        read_thread.start()
        deadline = time.monotonic() + 5
        while mcp._HTTP_REQUEST_LOCK._waiting_readers == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert mcp._HTTP_REQUEST_LOCK._waiting_readers > 0

        write_thread.start()
        try:
            resume_cpu.set()
            assert read_ran.wait(timeout=5), "a reader was not served inside hallway CPU work"
            assert not other_write_ran.is_set(), "a competing mutation slipped into CPU work"
        finally:
            finish_mine.set()
            resume_cpu.set()
            mine_thread.join(timeout=5)
            read_thread.join(timeout=5)
            write_thread.join(timeout=5)
        assert not any(t.is_alive() for t in (mine_thread, read_thread, write_thread))
        assert other_write_ran.is_set()
        assert not errors, errors

    def test_a_second_mine_waits_for_the_first(self, http_server, monkeypatch):
        port, _ = http_server
        log: list = []
        first_started = self._patch_stepwise_mine(monkeypatch, log, files=2, step_s=0.2)
        first = threading.Thread(
            target=lambda: self._call(port, "mempalace_mine", {"source": "a"}, req_id=51)
        )
        first.start()
        assert first_started.wait(timeout=2)
        second = threading.Thread(
            target=lambda: self._call(port, "mempalace_mine", {"source": "b"}, req_id=52)
        )
        second.start()
        first.join(timeout=10)
        second.join(timeout=10)
        names = [name for name, _ in log]
        assert names.index("a:file1:end") < names.index("b:file0:start"), names


class TestEmbeddingDoesNotHoldTheHttpLock:
    """Embedding inference must not extend how long unrelated requests wait."""

    @staticmethod
    def _request(port, body, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request(
                "POST",
                "/mcp",
                json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def _call(self, port, name, arguments, req_id=1, timeout=10):
        status, payload = self._request(
            port,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            timeout=timeout,
        )
        assert status == 200, payload
        text = payload["result"]["content"][0]["text"]
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return payload["result"]

    def test_status_completes_while_diary_write_embeds(self, http_server, monkeypatch):
        """A write's embedding phase must not stall an unrelated status read."""

        port, _ = http_server
        # Make diary_write call embedding_section then return success.
        embed_started = threading.Event()

        def slow_diary(**_kwargs):
            from mempalace.embedding import embedding_section

            with embedding_section():
                embed_started.set()
                time.sleep(1.0)
            return {"success": True}

        monkeypatch.setitem(mcp.TOOLS["mempalace_diary_write"], "handler", slow_diary)

        def quick_status(**_kwargs):
            return {"total_drawers": 0, "wings": {}, "rooms": {}}

        monkeypatch.setitem(mcp.TOOLS["mempalace_status"], "handler", quick_status)

        errors = []

        def writer():
            try:
                self._call(
                    port,
                    "mempalace_diary_write",
                    {"agent_name": "a", "entry": "x"},
                    req_id=61,
                )
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        assert embed_started.wait(timeout=3)
        started_at = time.perf_counter()
        result = self._call(port, "mempalace_status", {}, req_id=62)
        elapsed = time.perf_counter() - started_at
        thread.join(timeout=5)

        assert not errors, errors
        assert result["total_drawers"] == 0
        assert elapsed < 0.5, f"status waited on diary embedding: {elapsed:.3f}s"

    def test_status_completes_while_checkpoint_embeds(self, http_server, monkeypatch):
        """A multi-item checkpoint must yield the lock during each item's embed.

        ``mempalace_checkpoint`` is a composite of ``check_duplicate`` /
        ``add_drawer`` / ``diary_write``; ``check_duplicate`` and
        ``diary_write`` already release the request lock around embedding
        inference (``embedding_release``), while ``add_drawer`` does not —
        which is why the composite must carry the flag itself rather than
        inherit it. Held monolithically, an N-item checkpoint blocks every
        palace request for the whole batch; with the release installed, a
        concurrent read lands inside the first item's embed window.
        """
        port, _ = http_server
        first_embed_started = threading.Event()

        def slow_checkpoint(**_kwargs):
            from mempalace.embedding import embedding_section

            for item in range(2):
                with embedding_section():
                    if item == 0:
                        first_embed_started.set()
                    time.sleep(1.0)
            return {"added": [], "duplicates": [], "errors": []}

        monkeypatch.setitem(mcp.TOOLS["mempalace_checkpoint"], "handler", slow_checkpoint)

        def quick_status(**_kwargs):
            return {"total_drawers": 0, "wings": {}, "rooms": {}}

        monkeypatch.setitem(mcp.TOOLS["mempalace_status"], "handler", quick_status)

        errors = []

        def writer():
            try:
                self._call(
                    port,
                    "mempalace_checkpoint",
                    {"items": [{"wing": "w", "room": "r", "content": "x"}]},
                    req_id=71,
                )
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        assert first_embed_started.wait(timeout=3)
        started_at = time.perf_counter()
        result = self._call(port, "mempalace_status", {}, req_id=72)
        elapsed = time.perf_counter() - started_at
        thread.join(timeout=5)

        assert not errors, errors
        assert result["total_drawers"] == 0
        assert elapsed < 0.9, f"status waited on the checkpoint's embedding: {elapsed:.3f}s"

    def test_status_completes_while_search_embeds(self, http_server, monkeypatch):
        port, _ = http_server
        embed_started = threading.Event()

        def slow_search(**_kwargs):
            from mempalace.embedding import embedding_section

            with embedding_section():
                embed_started.set()
                time.sleep(1.0)
            return {"query": "x", "results": []}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", slow_search)

        def quick_status(**_kwargs):
            return {"total_drawers": 0, "wings": {}, "rooms": {}}

        monkeypatch.setitem(mcp.TOOLS["mempalace_status"], "handler", quick_status)

        errors = []

        def searcher():
            try:
                self._call(port, "mempalace_search", {"query": "x"}, req_id=71)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=searcher)
        thread.start()
        assert embed_started.wait(timeout=3)
        started_at = time.perf_counter()
        self._call(port, "mempalace_status", {}, req_id=72)
        elapsed = time.perf_counter() - started_at
        thread.join(timeout=5)

        assert not errors, errors
        assert elapsed < 0.5, f"status waited on search embedding: {elapsed:.3f}s"

    def test_write_still_waits_for_search_backend_phase(self, http_server, monkeypatch):
        """Releasing only around embedding must not let writes overlap a read's backend work."""
        port, _ = http_server
        search_backend_started = threading.Event()
        search_release = threading.Event()
        write_started = threading.Event()

        def search_with_backend_hold(**_kwargs):
            from mempalace.embedding import embedding_section

            with embedding_section():
                time.sleep(0.05)  # brief embed window — lock released
            search_backend_started.set()
            search_release.wait(timeout=5)
            return {"query": "x", "results": []}

        def state_change(**_kwargs):
            write_started.set()
            return {"success": True}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", search_with_backend_hold)
        monkeypatch.setitem(mcp.TOOLS["mempalace_add_drawer"], "handler", state_change)

        search_thread = threading.Thread(
            target=lambda: self._call(port, "mempalace_search", {"query": "x"}, req_id=81)
        )
        search_thread.start()
        assert search_backend_started.wait(timeout=3)
        write_thread = threading.Thread(
            target=lambda: self._call(
                port,
                "mempalace_add_drawer",
                {"wing": "w", "room": "r", "content": "c"},
                req_id=82,
            )
        )
        write_thread.start()
        time.sleep(0.25)
        assert not write_started.is_set(), "write ran during search backend phase"
        search_release.set()
        search_thread.join(timeout=5)
        write_thread.join(timeout=5)
        assert write_started.is_set()

    def test_cli_compatible_search_keeps_the_request_lock(self, http_server, monkeypatch):
        """The CLI capture lock is held across embed, so this path must not drop the lease."""
        port, _ = http_server
        seen = []

        def cli_search(**_kwargs):
            from mempalace.embedding import _embedding_section_hook_local

            seen.append(getattr(_embedding_section_hook_local, "hook", None))
            return {"query": "x", "cli_output": "ok"}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", cli_search)
        result = self._call(
            port,
            "mempalace_search",
            {"query": "x", "cli_compatible": True},
            req_id=91,
        )
        assert result["cli_output"] == "ok"
        assert seen == [None]

    def test_plain_search_installs_the_embedding_hook(self, http_server, monkeypatch):
        port, _ = http_server
        seen = []

        def plain_search(**_kwargs):
            from mempalace.embedding import _embedding_section_hook_local

            seen.append(getattr(_embedding_section_hook_local, "hook", None))
            return {"query": "x", "results": []}

        monkeypatch.setitem(mcp.TOOLS["mempalace_search"], "handler", plain_search)
        self._call(port, "mempalace_search", {"query": "x"}, req_id=92)
        assert seen[0] is not None


def test_embedding_reacquires_the_request_lock_before_releasing_lifecycle():
    """Reconnect takes the lifecycle lock first, so it must not win that lock
    until the embedding request holds its lease again."""
    entered = threading.Event()
    release_embed = threading.Event()
    still_holding = threading.Event()
    lifecycle_seen = threading.Event()
    left_request = threading.Event()
    errors = []

    def embedder():
        try:
            with mcp._HTTP_REQUEST_LOCK:
                with mcp._http_release_request_lock_for_embedding("write"):
                    entered.set()
                    assert release_embed.wait(timeout=3)
                still_holding.set()
                assert lifecycle_seen.wait(timeout=3)
            left_request.set()
        except Exception as exc:
            errors.append(exc)
            still_holding.set()
            left_request.set()

    def reconnect():
        try:
            assert entered.wait(timeout=3)
            with mcp._http_embedding_lifecycle():
                assert still_holding.is_set()
                assert mcp._HTTP_REQUEST_LOCK._writer is True
                lifecycle_seen.set()
                assert left_request.wait(timeout=3)
                with mcp._HTTP_REQUEST_LOCK:
                    assert mcp._HTTP_REQUEST_LOCK._writer is True
        except Exception as exc:
            errors.append(exc)
            lifecycle_seen.set()
            left_request.set()

    embed_thread = threading.Thread(target=embedder)
    reconnect_thread = threading.Thread(target=reconnect)
    embed_thread.start()
    try:
        assert entered.wait(timeout=3)
        reconnect_thread.start()
        time.sleep(0.2)
        assert not still_holding.is_set()
        release_embed.set()
        embed_thread.join(timeout=5)
        reconnect_thread.join(timeout=5)
    finally:
        release_embed.set()
        lifecycle_seen.set()
        left_request.set()
        embed_thread.join(timeout=5)
        reconnect_thread.join(timeout=5)

    assert not errors, errors
    assert still_holding.is_set()
    assert left_request.is_set()


class TestRWLockYield:
    """_RWLock.yield_write: the handoff a stepwise writer uses between steps."""

    @staticmethod
    def _in_thread(fn):
        thread = threading.Thread(target=fn, daemon=True)
        thread.start()
        return thread

    def test_queued_reader_runs_before_the_writer_resumes(self):
        lock = mcp._RWLock()
        order: list = []
        lock.acquire_write()

        def reader():
            with lock.read_lock():
                order.append("read")

        thread = self._in_thread(reader)
        time.sleep(0.1)
        assert order == []  # blocked by the writer
        lock.yield_write()
        order.append("writer resumed")
        thread.join(timeout=2)
        lock.release_write()
        assert order == ["read", "writer resumed"]

    def test_queued_writer_takes_its_turn(self):
        lock = mcp._RWLock()
        order: list = []
        lock.acquire_write()

        def writer():
            with lock:
                order.append("other writer")

        thread = self._in_thread(writer)
        time.sleep(0.1)
        lock.yield_write()
        order.append("writer resumed")
        thread.join(timeout=2)
        lock.release_write()
        assert order == ["other writer", "writer resumed"]

    def test_no_op_without_waiters_and_for_a_thread_not_holding_it(self):
        lock = mcp._RWLock()
        lock.acquire_write()
        started = time.monotonic()
        lock.yield_write()
        assert time.monotonic() - started < 0.05
        assert lock._writer

        done = threading.Event()

        def stranger():
            lock.yield_write()
            done.set()

        self._in_thread(stranger)
        assert done.wait(timeout=1)
        assert lock._writer  # still held by this thread
        lock.release_write()

    def test_readers_still_wait_for_a_queued_writer_outside_a_yield(self):
        lock = mcp._RWLock()
        lock.acquire_read()
        entered = threading.Event()
        self._in_thread(lock.acquire_write)
        time.sleep(0.1)  # writer now queued behind our read
        self._in_thread(lambda: (lock.acquire_read(), entered.set()))
        assert not entered.wait(timeout=0.2), "writer preference was lost"
        lock.release_read()


class TestRWLockReaderOnlyHandoff:
    """A hallway CPU stage yields to reads but never another mutation."""

    def test_queued_reader_runs_without_admitting_waiting_writer(self):
        lock = mcp._RWLock()
        order = []
        lock.acquire_write()

        def reader():
            with lock.read_lock():
                order.append("reader")

        def other_writer():
            with lock:
                order.append("other writer")

        reader_thread = threading.Thread(target=reader, daemon=True)
        writer_thread = threading.Thread(target=other_writer, daemon=True)
        reader_thread.start()
        time.sleep(0.05)
        writer_thread.start()
        time.sleep(0.05)
        assert lock._waiting_readers >= 1
        assert lock._waiting_writers >= 1

        try:
            assert lock.yield_to_waiting_readers() is True
            order.append("mine resumed")
            assert order == ["reader", "mine resumed"]
            assert lock.owns_write()
        finally:
            lock.release_write()
        reader_thread.join(timeout=2)
        writer_thread.join(timeout=2)
        assert order == ["reader", "mine resumed", "other writer"]

    def test_late_reader_cannot_extend_reader_only_handoff(self):
        """Only the readers queued before the CPU yield may enter it."""
        lock = mcp._RWLock()
        initial_entered = threading.Event()
        late_started = threading.Event()
        late_entered = threading.Event()
        observed = []

        def late_reader():
            late_started.set()
            with lock.read_lock():
                late_entered.set()

        late_thread = threading.Thread(target=late_reader, daemon=True)

        def initial_reader():
            with lock.read_lock():
                initial_entered.set()
                late_thread.start()
                if not late_started.wait(timeout=3):
                    observed.append("late thread never started")
                    return
                observed.append(late_entered.wait(timeout=0.2))

        initial_thread = threading.Thread(target=initial_reader, daemon=True)
        lock.acquire_write()
        initial_thread.start()
        deadline = time.monotonic() + 3
        while lock._waiting_readers == 0 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert lock._waiting_readers == 1, "initial reader did not queue"
        try:
            assert lock.yield_to_waiting_readers() is True
            assert initial_entered.is_set()
            assert observed == [False], "a late reader entered the frozen handoff"
            assert not late_entered.is_set()
            assert lock.owns_write()
            assert lock.try_acquire_read() is False
        finally:
            lock.release_write()
        initial_thread.join(timeout=3)
        late_thread.join(timeout=3)
        assert not initial_thread.is_alive()
        assert not late_thread.is_alive()
        assert late_entered.is_set()

    def test_late_reader_rejected_during_frozen_handoff(self):
        """Exercise the frozen admission interval independently of scheduling."""
        lock = mcp._RWLock()
        entered = threading.Event()
        started = threading.Event()

        # The writer has yielded to previously queued readers. The existing
        # handoff must not admit a late read, even with writer preference
        # temporarily lifted for that original cohort.
        with lock._cond:
            lock._readers_only_handoff = True
            lock._readers_only_owed = {object()}
            lock._handoff = True
            lock._waiting_writers = 1

        def late_reader():
            started.set()
            with lock.read_lock():
                entered.set()

        thread = threading.Thread(target=late_reader, daemon=True)
        thread.start()
        try:
            assert started.wait(timeout=2)
            assert not entered.wait(timeout=0.15)
            assert lock.try_acquire_read() is False
        finally:
            with lock._cond:
                lock._readers_only_handoff = False
                lock._readers_only_owed = set()
                lock._handoff = False
                lock._waiting_writers = 0
                lock._cond.notify_all()
            thread.join(timeout=2)
        assert not thread.is_alive()
        assert entered.is_set()

    def test_no_reader_does_not_yield_to_writer(self):
        lock = mcp._RWLock()
        lock.acquire_write()
        entered = threading.Event()

        def other_writer():
            with lock:
                entered.set()

        thread = threading.Thread(target=other_writer, daemon=True)
        thread.start()
        time.sleep(0.05)
        try:
            assert lock._waiting_writers >= 1
            assert lock.yield_to_waiting_readers() is False
            assert lock.owns_write()
            assert not entered.is_set()
        finally:
            lock.release_write()
        assert entered.wait(timeout=2)
        thread.join(timeout=2)


def test_healthz_ok(http_server):
    port, _ = http_server
    status, body = _get(port, "/healthz")
    assert status == 200
    assert body == b"ok\n"


def test_healthz_proves_the_listener_on_a_connection_it_keeps_open(http_server):
    """A local client checks the proof, then sends its request on the same socket."""
    from mempalace import server_registry

    port, httpd = http_server
    httpd.listener_key = "unit-test-listener-key-0123456789"
    nonce = "n" * 32
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", f"/healthz?nonce={nonce}")
        response = conn.getresponse()
        assert response.read() == b"ok\n"
        proof = response.getheader(server_registry.LISTENER_PROOF_HEADER)
        assert proof == server_registry.listener_proof(
            httpd.listener_key, nonce, conn.sock.getpeername()
        )
        assert not response.will_close
        conn.request("GET", "/healthz")
        assert conn.getresponse().read() == b"ok\n"
    finally:
        conn.close()


@pytest.mark.parametrize("query", ["", "?nonce=", "?nonce=short", "?nonce=" + "x" * 200])
def test_healthz_gives_no_proof_without_a_valid_nonce(http_server, query):
    from mempalace import server_registry

    port, httpd = http_server
    httpd.listener_key = "unit-test-listener-key-0123456789"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/healthz" + query)
        response = conn.getresponse()
        assert response.read() == b"ok\n"
        assert response.getheader(server_registry.LISTENER_PROOF_HEADER) is None
        assert response.will_close
    finally:
        conn.close()


def test_healthz_gives_no_proof_without_a_listener_key(http_server):
    from mempalace import server_registry

    port, _httpd = http_server
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/healthz?nonce=" + "n" * 32)
        response = conn.getresponse()
        response.read()
        assert response.getheader(server_registry.LISTENER_PROOF_HEADER) is None
    finally:
        conn.close()


def test_statusz_ok_distinguishes_absent_verdict_from_failed_one(http_server, monkeypatch):
    """`ok: null` means no integrity verdict exists, not that one came back bad.

    It is the answer for a non-chroma backend (#1931) and for a palace above
    the startup-probe size limit — the palace in #2240 is about four times the
    default. Collapsing it with ``bool()`` reported every such server as
    unhealthy, which is a negative verdict nobody produced.
    """
    port, _ = http_server

    monkeypatch.setattr(
        mcp,
        "_sqlite_integrity_payload",
        lambda: {"checked": False, "ok": None, "errors": [], "reason": "probe skipped"},
    )
    assert json.loads(_get(port, "/statusz")[1])["ok"] is True

    monkeypatch.setattr(
        mcp,
        "_sqlite_integrity_payload",
        lambda: {"checked": True, "ok": False, "errors": ["malformed inverted index"]},
    )
    assert json.loads(_get(port, "/statusz")[1])["ok"] is False


def test_statusz_reports_machine_readable_server_and_client_state(http_server, monkeypatch):
    monkeypatch.setattr(mcp, "_sqlite_integrity_payload", lambda: {"ok": True, "errors": []})
    port, _ = http_server

    assert _get(port, "/healthz", headers={"User-Agent": "codex-test"})[0] == 200
    status, body = _get(port, "/statusz", headers={"User-Agent": "codex-test"})

    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    assert payload["server"]["name"] == "mempalace"
    assert payload["server"]["transport"] == "http"
    assert payload["server"]["port"] == port
    assert payload["requests"]["total"] >= 1
    assert payload["requests"]["by_status"]["200"] >= 1
    assert payload["clients"]["active_window_seconds"] == mcp._HTTP_ACTIVE_CLIENT_WINDOW_S
    assert payload["clients"]["recent"]
    first = payload["clients"]["recent"][0]
    assert first["peer"] == "127.0.0.1"
    assert first["peer_hint"] == "127.0.0.1"
    assert first["user_agent"] == "codex-test"
    assert first["last_path"] == "/healthz"
    assert "Authorization" not in json.dumps(payload)
    if mcp._config.palace_path:
        assert mcp._config.palace_path not in json.dumps(payload)


def test_statusz_stays_healthy_when_no_integrity_verdict_exists(http_server, monkeypatch):
    """An absent verdict is not a failed one.

    A palace with no chroma.sqlite3 yet reports ``ok: None``. Collapsing that
    with ``bool()`` would tell every monitor that a freshly installed server is
    unhealthy. Only a probe that reported something turns /statusz red: a dirty
    quick_check, or a probe that failed to run and recorded why.
    """
    monkeypatch.setattr(
        mcp,
        "_sqlite_integrity_payload",
        lambda: {"checked": False, "ok": None, "errors": [], "reason": "no quick_check ran"},
    )
    port, _ = http_server

    status, body = _get(port, "/statusz", headers={"User-Agent": "codex-test"})

    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    assert payload["palace"]["sqlite_integrity"]["checked"] is False
    assert payload["palace"]["sqlite_integrity"]["ok"] is None


def test_statusz_stays_healthy_for_a_real_palace_with_no_database(
    http_server, monkeypatch, tmp_path
):
    """End to end: a real empty palace, the real payload, the real endpoint.

    The two tests around this one substitute the payload, so they pin the
    health expression and nothing else. This one runs the gate against a
    directory that genuinely has no chroma.sqlite3 and checks what the
    endpoint publishes.
    """
    monkeypatch.setattr(type(mcp._config), "palace_path", property(lambda self: str(tmp_path)))
    monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: True)
    monkeypatch.setattr(mcp, "_selected_backend_name", lambda: "chroma")
    monkeypatch.setattr(mcp, "_sqlite_integrity_checked", False)
    monkeypatch.setattr(mcp, "_sqlite_integrity_errors", [])
    monkeypatch.setattr(mcp, "_sqlite_integrity_check_error", "")
    monkeypatch.setattr(mcp, "_sqlite_integrity_no_verdict_reason", "")
    port, _ = http_server

    status, body = _get(port, "/statusz", headers={"User-Agent": "codex-test"})

    assert status == 200
    payload = json.loads(body)
    integrity = payload["palace"]["sqlite_integrity"]
    assert integrity["checked"] is False
    assert integrity["ok"] is None
    assert "chroma.sqlite3" in integrity["reason"]
    assert payload["ok"] is True


def test_statusz_reports_unhealthy_when_the_payload_has_no_verdict_key(http_server, monkeypatch):
    """A payload shape without `ok` at all must fail closed, not open.

    All three shapes set the key today, so this pins the default rather than a
    reachable state: `.get("ok")` alone would answer None and read as healthy.
    """
    monkeypatch.setattr(mcp, "_sqlite_integrity_payload", lambda: {"errors": []})
    port, _ = http_server

    status, body = _get(port, "/statusz", headers={"User-Agent": "codex-test"})

    assert status == 200
    assert json.loads(body)["ok"] is False


def test_statusz_stays_healthy_on_a_non_chroma_backend(http_server, monkeypatch, tmp_path):
    """#1931's shape reached /statusz as unhealthy until now.

    A non-chroma backend has answered `ok: None` since #1931, and `bool()`
    turned that into a red endpoint for every such server. This is the case
    the health flag was already getting wrong, independent of an absent
    database.
    """
    monkeypatch.setattr(type(mcp._config), "palace_path", property(lambda self: str(tmp_path)))
    monkeypatch.setattr(mcp, "_selected_backend_name", lambda: "qdrant")
    monkeypatch.setattr(mcp, "_sqlite_integrity_checked", True)
    monkeypatch.setattr(mcp, "_sqlite_integrity_errors", [])
    monkeypatch.setattr(mcp, "_sqlite_integrity_check_error", "")
    monkeypatch.setattr(mcp, "_sqlite_integrity_no_verdict_reason", "")
    port, _ = http_server

    status, body = _get(port, "/statusz", headers={"User-Agent": "codex-test"})

    assert status == 200
    payload = json.loads(body)
    assert payload["palace"]["sqlite_integrity"]["ok"] is None
    assert "qdrant" in payload["palace"]["sqlite_integrity"]["reason"]
    assert payload["ok"] is True


def test_statusz_reports_unhealthy_on_a_dirty_verdict(http_server, monkeypatch):
    """The case that must still turn /statusz red."""
    monkeypatch.setattr(
        mcp,
        "_sqlite_integrity_payload",
        lambda: {
            "checked": True,
            "ok": False,
            "errors": ["malformed inverted index for FTS5 table main.embedding_fulltext_search"],
        },
    )
    port, _ = http_server

    status, body = _get(port, "/statusz", headers={"User-Agent": "codex-test"})

    assert status == 200
    assert json.loads(body)["ok"] is False


def test_unknown_path_404(http_server):
    port, _ = http_server
    assert _post(port, "/nope", {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 404
    assert _get(port, "/nope")[0] == 404


def test_invalid_json_returns_parse_error(http_server):
    port, _ = http_server
    status, body = _post(port, "/mcp", b"{not valid json")
    assert status == 400
    assert json.loads(body)["error"]["code"] == -32700


def test_non_string_method_gets_jsonrpc_error(http_server):
    """A malformed envelope must come back as JSON-RPC, not a dropped socket."""
    port, _ = http_server
    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 3, "method": 123})
    assert status == 200
    payload = json.loads(body)
    assert payload["id"] == 3
    assert payload["error"]["code"] == -32601


def test_dispatch_failure_returns_jsonrpc_error(http_server, monkeypatch):
    """An unexpected dispatch failure answers -32603 instead of closing the socket."""
    port, _ = http_server

    def _boom(_request):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(mcp, "_http_dispatch", _boom)

    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 4, "method": "ping"})
    assert status == 500
    payload = json.loads(body)
    assert payload["id"] == 4
    assert payload["error"]["code"] == -32603
    assert "kaboom" not in body.decode("utf-8")


def test_dispatch_failure_on_notification_sends_no_body(http_server, monkeypatch):
    """A notification is owed no response body, a failed one included."""
    port, _ = http_server

    def _boom(_request):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(mcp, "_http_dispatch", _boom)

    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 500
    assert body == b""


def test_oversized_request_rejected_413(http_server):
    """A declared Content-Length over the cap is rejected before the body is read."""
    port, _ = http_server
    # Lie about the length: the handler checks the header and returns 413 before
    # reading the (tiny) body, so we never have to ship 16 MiB.
    status, body = _post(
        port,
        "/mcp",
        b"{}",
        headers={"Content-Length": str(mcp._HTTP_MAX_REQUEST_BYTES + 1)},
    )
    assert status == 413
    assert json.loads(body)["error"]["code"] == -32600


def test_notification_returns_202_no_body(http_server):
    port, _ = http_server
    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202
    assert body == b""


def test_rejects_foreign_host_header(http_server):
    """DNS-rebinding guard: a request carrying an attacker domain in Host is 403."""
    port, _ = http_server
    status, _ = _post(
        port,
        "/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        host_header="evil.example.com",
    )
    assert status == 403


def test_rejects_cross_origin(http_server):
    """A browser Origin from a non-loopback page is 403 (rebinding/SSRF guard)."""
    port, _ = http_server
    status, _ = _post(
        port,
        "/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Origin": "https://evil.example"},
    )
    assert status == 403


def test_a_token_hub_allows_any_loopback_origin(monkeypatch):
    """With a token the bearer check guards the hub, so a local dev page on
    another port may call it; a tokenless hub accepts only its own origin."""
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "s3cret")
    httpd = mcp._build_http_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        status, _ = _post(
            port,
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Origin": "http://localhost:5173", "Authorization": "Bearer s3cret"},
        )
        assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_bearer_token_enforced_when_configured(monkeypatch):
    """With MEMPALACE_MCP_HTTP_TOKEN set, /mcp requires a matching bearer token."""
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "s3cret")
    monkeypatch.setattr(mcp, "_sqlite_integrity_payload", lambda: {"ok": True, "errors": []})
    httpd = mcp._build_http_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        # No token → 401.
        assert _post(port, "/mcp", ping)[0] == 401
        # Wrong token → 401.
        assert _post(port, "/mcp", ping, headers={"Authorization": "Bearer nope"})[0] == 401
        # Correct token → 200.
        assert _post(port, "/mcp", ping, headers={"Authorization": "Bearer s3cret"})[0] == 200
        # /healthz never requires the token (orchestrator liveness probes).
        assert _get(port, "/healthz")[0] == 200
        # /statusz exposes server/client metadata, so it follows the auth policy.
        assert _get(port, "/statusz")[0] == 401
        status, body = _get(port, "/statusz", headers={"Authorization": "Bearer s3cret"})
        assert status == 200
        assert "recent" in json.loads(body)["clients"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _tokenless_loopback_hub(monkeypatch, tmp_path, *, opted_out=True):
    """A loopback hub, opted out of the token (``serve --no-token``) by default."""
    from types import SimpleNamespace

    if opted_out:
        monkeypatch.setenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", "1")
    else:
        monkeypatch.delenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    palace = str(tmp_path / "palace")
    monkeypatch.setattr(mcp, "_config", SimpleNamespace(palace_path=palace, backend="chroma"))
    httpd = mcp._build_http_server("127.0.0.1", 0)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return httpd, palace


def test_loopback_hub_requires_the_stored_token_by_default(monkeypatch, tmp_path):
    """Another process or OS user can reach a loopback port, so loopback needs the token.

    The hub reuses or mints the palace's stored 0600 token, the one local
    clients read, and every route but /healthz refuses a request without it.
    """
    from mempalace import server_registry

    httpd, palace = _tokenless_loopback_hub(monkeypatch, tmp_path, opted_out=False)
    port = httpd.server_address[1]
    try:
        token = server_registry.load_server_tokens(palace)[0]
        assert token and httpd.auth_token == token
        assert not httpd.local_only_tokenless
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert _post(port, "/mcp", ping)[0] == 401
        assert _post(port, "/mcp/light", ping)[0] == 401
        for path in ("/statusz", "/logstream/stream", "/sync/version_vector"):
            assert _get(port, path)[0] == 401, path
        assert _post(port, "/mcp", ping, headers={"Authorization": f"Bearer {token}"})[0] == 200
        assert _get(port, "/healthz")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_loopback_hub_opted_out_serves_without_a_token(monkeypatch, tmp_path):
    """``serve --no-token`` keeps a tokenless loopback hub, and mints no token file."""
    from mempalace import server_registry

    httpd, palace = _tokenless_loopback_hub(monkeypatch, tmp_path)
    port = httpd.server_address[1]
    try:
        assert httpd.auth_token == ""
        assert httpd.local_only_tokenless
        assert not server_registry.server_token_path(palace).exists()
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert _post(port, "/mcp", ping)[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tokenless_loopback_hub_still_refuses_other_hosts_and_origins(monkeypatch, tmp_path):
    """No token on loopback leans on the Host pin and Origin check: a page that
    rebinds a domain to 127.0.0.1, or a cross-origin browser call, is refused."""
    httpd, _palace = _tokenless_loopback_hub(monkeypatch, tmp_path)
    port = httpd.server_address[1]
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        assert _post(port, "/mcp", ping, host_header=f"evil.example:{port}")[0] == 403
        assert _post(port, "/mcp", ping, headers={"Origin": "https://evil.example"})[0] == 403
        assert _post(port, "/mcp", ping, headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tokenless_loopback_hub_refuses_proxied_requests(monkeypatch, tmp_path):
    """A local proxy relaying outside traffic must not reach a hub with no token."""
    httpd, _palace = _tokenless_loopback_hub(monkeypatch, tmp_path)
    port = httpd.server_address[1]
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        for header in (
            {"X-Forwarded-For": "203.0.113.7"},
            {"X-Forwarded-Host": "box.example.ts.net"},
            {"X-Real-IP": "203.0.113.7"},
            {"Forwarded": "for=203.0.113.7"},
            {"Tailscale-User-Login": "someone@example.com"},
            {"X-Forwarded-Proto": "https"},
            {"X-Forwarded-Server": "proxy"},
            {"X-Original-Host": "memory.example.com"},
            {"CF-Connecting-IP": "203.0.113.7"},
            {"True-Client-IP": "203.0.113.7"},
            {"X-Client-IP": "203.0.113.7"},
            {"Via": "1.1 proxy"},
        ):
            status, body = _post(port, "/mcp", ping, headers=header)
            assert status == 403, header
            assert b"token" in body
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tokenless_loopback_hub_refuses_cross_site_browser_requests(monkeypatch, tmp_path):
    """A page's <img src=.../logstream/stream> sends no Origin but does send
    Sec-Fetch-Site, so it can't hold a stream slot; own clients send neither."""
    httpd, _palace = _tokenless_loopback_hub(monkeypatch, tmp_path)
    port = httpd.server_address[1]
    try:
        for site, expected in (("cross-site", 403), ("same-site", 403)):
            status, _ = _get(port, "/logstream/stream", headers={"Sec-Fetch-Site": site})
            assert status == expected, site
        assert _get(port, "/healthz", headers={"Sec-Fetch-Site": "none"})[0] == 200
        assert _get(port, "/healthz", headers={"Sec-Fetch-Site": "same-origin"})[0] == 200
        assert _get(port, "/healthz")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tokenless_loopback_hub_accepts_only_its_own_origin(monkeypatch, tmp_path):
    httpd, _palace = _tokenless_loopback_hub(monkeypatch, tmp_path)
    port = httpd.server_address[1]
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        assert _post(port, "/mcp", ping)[0] == 200
        assert _post(port, "/mcp", ping, headers={"Origin": f"http://localhost:{port}"})[0] == 200
        other = port + 1 if port < 65535 else port - 1
        assert _post(port, "/mcp", ping, headers={"Origin": f"http://localhost:{other}"})[0] == 403
        assert _post(port, "/mcp", ping, headers={"Origin": "http://127.0.0.1"})[0] == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_post_mcp_requires_a_json_content_type(monkeypatch, tmp_path):
    """text/plain is what a browser can send cross-origin without a preflight."""
    httpd, _palace = _tokenless_loopback_hub(monkeypatch, tmp_path)
    port = httpd.server_address[1]
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
    try:
        for content_type, expected in (
            ("text/plain", 415),
            ("application/x-www-form-urlencoded", 415),
            ("application/json; charset=utf-8", 200),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/mcp", body=raw, headers={"Content-Type": content_type})
                assert conn.getresponse().status == expected, content_type
            finally:
                conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_loopback_hub_enforces_an_explicit_token(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.delenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "explicit-token")
    monkeypatch.setattr(
        mcp, "_config", SimpleNamespace(palace_path=str(tmp_path / "palace"), backend="chroma")
    )
    httpd = mcp._build_http_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        assert _post(port, "/mcp", ping)[0] == 401
        auth = {"Authorization": "Bearer explicit-token"}
        assert _post(port, "/mcp", ping, headers=auth)[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_proxied_loopback_hub_requires_the_stored_token(monkeypatch, tmp_path):
    """A loopback hub fronted by a proxy (EXTRA_ALLOWED_HOSTS set) is reachable
    from other machines, so it mints and requires the palace's token."""
    from types import SimpleNamespace

    from mempalace import server_registry

    monkeypatch.delenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS", "box.example.ts.net")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    palace = str(tmp_path / "palace")
    monkeypatch.setattr(mcp, "_config", SimpleNamespace(palace_path=palace, backend="chroma"))
    httpd = mcp._build_http_server("127.0.0.1", 0)
    try:
        tokens = server_registry.load_server_tokens(palace)
        assert tokens and httpd.auth_token == tokens[0]
    finally:
        httpd.server_close()


def test_network_hub_without_token_or_palace_refuses_to_start(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.delenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setattr(mcp, "_config", SimpleNamespace(palace_path="", backend="chroma"))
    with pytest.raises(ValueError, match="bearer token"):
        mcp._build_http_server("0.0.0.0", 0)


def test_read_only_hides_and_refuses_mutating_tools(http_server, monkeypatch):
    """Read-only mode (#1877): the refused tools are hidden from tools/list AND
    refused at dispatch with -32003, while read tools still work."""
    monkeypatch.setattr(mcp, "_READ_ONLY", True)
    port, _ = http_server

    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert status == 200
    names = {t["name"] for t in json.loads(body)["result"]["tools"]}
    assert "mempalace_search" in names  # read tool stays
    assert "mempalace_add_drawer" not in names  # mutating tool hidden
    assert names.isdisjoint(mcp._READ_ONLY_REFUSED_TOOLS)

    status, body = _post(
        port,
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "mempalace_add_drawer", "arguments": {"content": "x"}},
        },
    )
    assert status == 200
    assert json.loads(body)["error"]["code"] == -32003


def test_read_only_off_exposes_mutating_tools(http_server):
    """Sanity: without read-only, mutating tools are present (guards the test above)."""
    port, _ = http_server
    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in json.loads(body)["result"]["tools"]}
    assert "mempalace_add_drawer" in names


def test_writable_http_refuses_startup_without_writer_lease(monkeypatch):
    monkeypatch.setenv("MEMPALACE_MCP_WRITER_WAIT_SECONDS", "0")
    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    monkeypatch.setattr(
        mcp,
        "_acquire_mcp_writer_lock",
        lambda: (False, "another writer owns the palace"),
    )
    monkeypatch.setattr(
        mcp,
        "_serve_http",
        lambda *args: pytest.fail("server must not bind without the writer lease"),
    )

    with pytest.raises(SystemExit) as exc_info:
        mcp._run_http_loop()

    assert exc_info.value.code == 2


class _FakeClock:
    """Deterministic monotonic clock whose sleep advances time instead of blocking."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _patch_http_startup(monkeypatch, events):
    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_READ_ONLY", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_LOCK_CM", None)
    monkeypatch.setattr(mcp, "_discard_mcp_storage_handles", lambda: None)
    monkeypatch.setattr(mcp, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp, "_start_idle_exit_watchdog", lambda: None)
    monkeypatch.setattr(mcp, "_start_write_stall_watchdog", lambda: None)
    monkeypatch.setattr(mcp, "_serve_http", lambda host, port: events.append("serve"))


def _contended_then_free(attempts_before_free, events):
    """Stand-in for _acquire_mcp_writer_lock: a peer holds the lease N times, then frees it."""

    class Lease:
        def __exit__(self, *exc):
            return False

    state = {"calls": 0}

    def acquire():
        state["calls"] += 1
        events.append("attempt")
        if state["calls"] <= attempts_before_free:
            mcp._MCP_WRITER_READ_ONLY = True
            return False, "another mempalace writer already holds the palace lock"
        mcp._MCP_WRITER_READ_ONLY = False
        mcp._MCP_WRITER_LOCK_CM = Lease()
        return True, ""

    return acquire


def test_writable_http_waits_for_a_peer_to_release_the_writer_lease(monkeypatch):
    """#2500: a transient holder is waited out instead of refusing startup."""
    events = []
    clock = _FakeClock()
    _patch_http_startup(monkeypatch, events)
    monkeypatch.setenv("MEMPALACE_MCP_WRITER_WAIT_SECONDS", "60")
    monkeypatch.setattr(mcp, "_acquire_mcp_writer_lock", _contended_then_free(2, events))
    monkeypatch.setattr(mcp.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(mcp.time, "sleep", clock.sleep)

    mcp._run_http_loop()

    assert events == ["attempt", "attempt", "attempt", "serve"]
    assert clock.sleeps == [0.5, 1.0], "backoff doubles between attempts"


def test_writable_http_exits_2_when_the_writer_lease_wait_runs_out(monkeypatch):
    events = []
    clock = _FakeClock()
    _patch_http_startup(monkeypatch, events)
    monkeypatch.setenv("MEMPALACE_MCP_WRITER_WAIT_SECONDS", "10")
    monkeypatch.setattr(mcp, "_acquire_mcp_writer_lock", _contended_then_free(10**6, events))
    monkeypatch.setattr(mcp.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(mcp.time, "sleep", clock.sleep)

    with pytest.raises(SystemExit) as exc_info:
        mcp._run_http_loop()

    assert exc_info.value.code == 2
    assert "serve" not in events
    assert sum(clock.sleeps) == pytest.approx(10.0), "never sleeps past the configured wait"
    assert max(clock.sleeps) <= 5.0, "backoff is capped"


def test_writable_http_does_not_wait_on_a_writer_setup_failure(monkeypatch):
    """Waiting cannot fix a backend or lock-directory failure, so it refuses at once."""
    events = []
    clock = _FakeClock()
    _patch_http_startup(monkeypatch, events)
    monkeypatch.setenv("MEMPALACE_MCP_WRITER_WAIT_SECONDS", "60")

    def setup_failure():
        events.append("attempt")
        mcp._MCP_WRITER_READ_ONLY = False
        return False, "could not acquire MCP peer-writer lock"

    monkeypatch.setattr(mcp, "_acquire_mcp_writer_lock", setup_failure)
    monkeypatch.setattr(mcp.time, "sleep", clock.sleep)

    with pytest.raises(SystemExit) as exc_info:
        mcp._run_http_loop()

    assert exc_info.value.code == 2
    assert events == ["attempt"]
    assert clock.sleeps == []


def test_writer_wait_zero_restores_immediate_refusal(monkeypatch):
    events = []
    clock = _FakeClock()
    _patch_http_startup(monkeypatch, events)
    monkeypatch.setenv("MEMPALACE_MCP_WRITER_WAIT_SECONDS", "0")
    monkeypatch.setattr(mcp, "_acquire_mcp_writer_lock", _contended_then_free(1, events))
    monkeypatch.setattr(mcp.time, "sleep", clock.sleep)

    with pytest.raises(SystemExit) as exc_info:
        mcp._run_http_loop()

    assert exc_info.value.code == 2
    assert events == ["attempt"]
    assert clock.sleeps == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", 120.0),
        ("45", 45.0),
        ("0", 0.0),
        ("-3", 120.0),
        ("nan", 120.0),
        ("inf", 120.0),
        ("soon", 120.0),
    ],
)
def test_writer_wait_seconds_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("MEMPALACE_MCP_WRITER_WAIT_SECONDS", raw)
    assert mcp._writer_wait_seconds() == expected


def test_read_only_http_skips_writer_lease(monkeypatch):
    calls = []
    monkeypatch.setattr(mcp, "_READ_ONLY", True)
    monkeypatch.setattr(
        mcp,
        "_acquire_mcp_writer_lock",
        lambda: pytest.fail("read-only HTTP must not acquire the writer lease"),
    )
    monkeypatch.setattr(mcp, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp, "_start_idle_exit_watchdog", lambda: None)
    monkeypatch.setattr(mcp, "_serve_http", lambda host, port: calls.append((host, port)))

    mcp._run_http_loop()

    assert calls == [(mcp._args.host, mcp._args.port)]


def test_writable_http_releases_writer_lease_when_serving_ends(monkeypatch):
    events = []

    class DummyLease:
        def __exit__(self, *exc):
            events.append("lease-exit")
            return False

    lease = DummyLease()

    def acquire_writer():
        mcp._MCP_WRITER_LOCK_CM = lease
        return True, ""

    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_LOCK_CM", None)
    monkeypatch.setattr(mcp, "_acquire_mcp_writer_lock", acquire_writer)
    monkeypatch.setattr(mcp, "_discard_mcp_storage_handles", lambda: events.append("discard"))
    monkeypatch.setattr(mcp, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp, "_start_idle_exit_watchdog", lambda: None)
    monkeypatch.setattr(mcp, "_serve_http", lambda host, port: events.append("serve"))

    mcp._run_http_loop()

    assert events == ["serve", "discard", "lease-exit"]
    assert mcp._MCP_WRITER_LOCK_CM is None


def test_writable_http_releases_writer_lease_after_bind_failure(monkeypatch):
    events = []

    class DummyLease:
        def __exit__(self, *exc):
            events.append("lease-exit")
            return False

    lease = DummyLease()

    def acquire_writer():
        mcp._MCP_WRITER_LOCK_CM = lease
        return True, ""

    def fail_bind(host, port):
        events.append("bind-failed")
        raise SystemExit(1)

    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_LOCK_CM", None)
    monkeypatch.setattr(mcp, "_acquire_mcp_writer_lock", acquire_writer)
    monkeypatch.setattr(mcp, "_discard_mcp_storage_handles", lambda: events.append("discard"))
    monkeypatch.setattr(mcp, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp, "_start_idle_exit_watchdog", lambda: None)
    monkeypatch.setattr(mcp, "_serve_http", fail_bind)

    with pytest.raises(SystemExit) as exc_info:
        mcp._run_http_loop()

    assert exc_info.value.code == 1
    assert events == ["bind-failed", "discard", "lease-exit"]
    assert mcp._MCP_WRITER_LOCK_CM is None


def test_two_sequential_writable_mutations_over_http_both_succeed(
    http_server, monkeypatch, tmp_path
):
    """Regression for #2413: two sequential mutating tools/call over HTTP.

    The original bug (v3.5.0): the writer-lease re-entrance credit was
    thread-local (``_palace_lock_holders = threading.local()``). ThreadingHTTPServer
    serves each request on a fresh thread, so the FIRST mutating call acquired the
    per-palace lock and held it for process lifetime; the SECOND call — landing on
    a different handler thread — was not credited as holder, re-opened the lock
    file, and hit the server's OWN flock → ``MineAlreadyRunning`` naming the
    server's own PID.

    The fix (PR #1859, landed in 3.9.0): the re-entrance credit is
    PROCESS-scoped — any thread in the holding process short-circuits via a
    PID-keyed guard rather than re-acquiring the flock. Each request gets its
    own lease scope and releases it when done.

    This test drives two real ``tools/call`` POSTs to the production
    ``_build_http_server`` server in writable mode and asserts BOTH succeed.
    It exercises the full dispatch path:
        _http_dispatch → (exclusive lock) → handle_request
          → _mcp_peer_writer_refusal → _acquire_mcp_writer_lock
              1st call: lease acquired (mine_palace_lock → flock), PID registered
              2nd call: same-process credit → short-circuits (no flock re-acquire)
          → tool_diary_write → _get_collection → col.add(...)
    """
    port, _ = http_server

    # --- writable mode, no peer conflict ---
    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_READ_ONLY", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_LOCK_FAILED", False)
    monkeypatch.setattr(mcp, "_MCP_WRITER_LOCK_ERROR", "")

    # --- point config at tmp_path so mine_palace_lock has a real path ---
    monkeypatch.setattr(
        type(mcp._config), "palace_path", property(lambda self: str(tmp_path / "palace"))
    )
    (tmp_path / "palace").mkdir(parents=True, exist_ok=True)

    # --- record writes via a mock collection ---
    # Mirror ChromaCollection._write_lock (backends/chroma.py:1881-1907): every
    # write method re-enters mine_palace_lock(palace_path) for the duration of
    # the write. This is Site B of the re-entrance chain — the write happens on
    # a ThreadingHTTPServer worker thread while the process-wide writer lease
    # (Site A, held from _acquire_mcp_writer_lock) is already in hand. Under the
    # old thread-local credit (v3.5.0) that worker thread had no re-entrant
    # credit here, re-acquired the flock, and collided with the server's own
    # PID -> MineAlreadyRunning. The process-scoped fix short-circuits it.
    from mempalace.palace import mine_palace_lock

    writes = []

    class _RecordingCollection:
        def add(self, **kwargs):
            with mine_palace_lock(str(tmp_path / "palace")):  # Site B re-entrance
                writes.append(kwargs)

        def count(self):
            return len(writes)

    monkeypatch.setattr(mcp, "_get_collection", lambda create=False: _RecordingCollection())
    monkeypatch.setattr(mcp, "_wal_log", lambda *a, **kw: None)

    # --- reset the writer-lease cache so call #1 does a real acquire ---
    monkeypatch.setattr(mcp, "_MCP_WRITER_LOCK_CM", None)
    monkeypatch.setattr(mcp, "_MCP_WRITER_ATEXIT_REGISTERED", True)  # skip atexit re-register
    monkeypatch.setattr(mcp, "_discard_mcp_storage_handles", lambda: None)

    # --- two sequential real HTTP POSTs ---
    def _diary_call(call_id, entry):
        return {
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": {
                "name": "mempalace_diary_write",
                "arguments": {"agent_name": "test-agent", "entry": entry, "topic": "regression"},
            },
        }

    # First call: acquires the real writer lease (mine_palace_lock → flock).
    status, body = _post(port, "/mcp", _diary_call(1, "first write entry"))
    assert status == 200, f"first call: status={status} body={body[:200]}"
    first = json.loads(body)
    assert "error" not in first, f"first call got JSON-RPC error: {first}"
    first_result = json.loads(first["result"]["content"][0]["text"])
    assert first_result["success"] is True, f"first call not successful: {first_result}"

    # Second call: lands on a DIFFERENT thread (ThreadingHTTPServer).
    # With the old thread-local bug, THIS call would see no credit,
    # re-acquire, and get MineAlreadyRunning naming the server's own PID.
    # Process-scoped fix: same-process PID credit → short-circuits (no flock re-acquire).
    status, body = _post(port, "/mcp", _diary_call(2, "second write entry"))
    assert status == 200, f"second call: status={status} body={body[:200]}"
    second = json.loads(body)
    assert "error" not in second, f"second call got JSON-RPC error (self-conflict?): {second}"
    second_result = json.loads(second["result"]["content"][0]["text"])
    assert second_result["success"] is True, (
        f"second call not successful (thread-local re-entrance bug?): {second_result}"
    )

    # --- both writes landed in the collection ---
    assert len(writes) == 2, f"expected 2 recorded writes, got {len(writes)}"

    # --- lease scope released after each request (per-request lifecycle) ---
    # The writer lease is now scoped to individual requests and released on
    # completion. The test above proves both calls succeeded independently
    # via the process-wide short-circuit; no stale-state assertion needed.
    mcp._discard_mcp_storage_handles()


def _hook_settings_call(req_id):
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {
            "name": "mempalace_hook_settings",
            "arguments": {"silent_save": False, "desktop_toast": True},
        },
    }


def test_read_only_refuses_the_hook_settings_config_write(http_server, monkeypatch, tmp_path):
    """mempalace_hook_settings writes the server's ~/.mempalace/config.json.

    It touches no palace state, so it is correctly absent from _MUTATING_TOOLS,
    the palace-write set the peer-writer lease arbitrates. Read-only gated on
    that set, which let a read-only server persist a config change on behalf of
    a client that is supposed to have no write access at all.

    The first half is the control: it proves the write really does land here, so
    the "unchanged" assertion in the second half cannot pass vacuously.
    """
    home = tmp_path / "home"
    (home / ".mempalace").mkdir(parents=True)
    cfg_file = home / ".mempalace" / "config.json"
    cfg_file.write_text(
        json.dumps({"hooks": {"silent_save": True, "desktop_toast": False}}), encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOMEDRIVE", os.path.splitdrive(str(home))[0] or "C:")
    monkeypatch.setenv("HOMEPATH", os.path.splitdrive(str(home))[1] or str(home))
    # MEMPALACE_CONFIG_DIR wins over HOME: an inherited one would point the
    # tool at another config.json and fail the control below.
    monkeypatch.delenv("MEMPALACE_CONFIG_DIR", raising=False)
    pristine = cfg_file.read_bytes()

    port, _ = http_server

    # Control: the gate is off, so the very same call rewrites config.json.
    # _READ_ONLY is resolved at import from the environment, so pin it rather
    # than inherit whatever the suite was started with.
    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    status, body = _post(port, "/mcp", _hook_settings_call(1))
    assert status == 200
    # The handler reports its own failures inside `result` as {"success": false},
    # not as a JSON-RPC error, so check the payload rather than just the envelope.
    payload = json.loads(body)
    assert "error" not in payload
    assert json.loads(payload["result"]["content"][0]["text"])["success"] is True
    assert cfg_file.read_bytes() != pristine
    cfg_file.write_bytes(pristine)

    # Gate on: hidden from tools/list, refused at dispatch, file left alone.
    monkeypatch.setattr(mcp, "_READ_ONLY", True)

    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in json.loads(body)["result"]["tools"]}
    assert "mempalace_hook_settings" not in names

    status, body = _post(port, "/mcp", _hook_settings_call(3))
    assert status == 200
    assert json.loads(body)["error"]["code"] == -32003
    assert cfg_file.read_bytes() == pristine


def test_read_only_refuses_the_checkpoint_ack_delete(http_server, monkeypatch, tmp_path):
    """mempalace_memories_filed_away unlinks the Stop hook's checkpoint ack file.

    Consuming that file is the contract of the tool, but it is still a delete of
    state that outlives the process, done for a client with no write access. Same
    two-phase shape as the config test: the control proves the delete lands, so
    the survival assertion afterwards cannot pass vacuously.
    """
    home = tmp_path / "home"
    state_dir = home / ".mempalace" / "hook_state"
    state_dir.mkdir(parents=True)
    ack = state_dir / "last_checkpoint"
    ack.write_text(json.dumps({"msgs": 7, "ts": "2026-01-01T00:00:00"}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOMEDRIVE", os.path.splitdrive(str(home))[0] or "C:")
    monkeypatch.setenv("HOMEPATH", os.path.splitdrive(str(home))[1] or str(home))

    port, _ = http_server
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "mempalace_memories_filed_away", "arguments": {}},
    }

    # Control: the gate is off, so the call consumes the ack file.
    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    status, body = _post(port, "/mcp", call)
    assert status == 200
    assert json.loads(json.loads(body)["result"]["content"][0]["text"])["count"] == 7
    assert not ack.exists()

    # Gate on: refused, and a fresh ack file survives untouched.
    ack.write_text(json.dumps({"msgs": 7, "ts": "2026-01-01T00:00:00"}), encoding="utf-8")
    pristine = ack.read_bytes()
    monkeypatch.setattr(mcp, "_READ_ONLY", True)

    status, body = _post(port, "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in json.loads(body)["result"]["tools"]}
    assert "mempalace_memories_filed_away" not in names

    status, body = _post(port, "/mcp", dict(call, id=3))
    assert status == 200
    assert json.loads(body)["error"]["code"] == -32003
    assert ack.read_bytes() == pristine


@pytest.mark.parametrize(
    "disconnect_exc",
    [
        ConnectionResetError(104, "connection reset by peer"),
        BrokenPipeError(32, "broken pipe"),
        ssl.SSLEOFError("unexpected eof while reading"),
    ],
    ids=["connreset", "brokenpipe", "ssleof"],
)
def test_handle_error_quiets_client_disconnect(caplog, monkeypatch, disconnect_exc):
    """Regression for #2003: a client that hangs up mid-response makes the send
    path raise ConnectionError (BrokenPipeError / ConnectionResetError), or
    ssl.SSLEOFError on the TLS transport. The server must log that quietly at
    DEBUG instead of routing it to the default handler's per-request traceback.
    """
    httpd = mcp._build_http_server("127.0.0.1", 0)
    try:
        delegated = []
        monkeypatch.setattr(
            socketserver.BaseServer,
            "handle_error",
            lambda self, request, addr: delegated.append(addr),
        )
        addr = ("127.0.0.1", 51234)

        with caplog.at_level(logging.DEBUG, logger="mempalace"):
            try:
                raise disconnect_exc
            except type(disconnect_exc):
                httpd.handle_error(None, addr)

        assert delegated == []  # noisy default handler NOT invoked
        rec = next(r for r in caplog.records if "disconnect" in r.getMessage().lower())
        assert rec.levelno == logging.DEBUG
        assert rec.name == "mempalace.mcp_server"
    finally:
        httpd.server_close()


def test_handle_error_delegates_real_errors(monkeypatch):
    """A genuine error is NOT misclassified as a disconnect: it reaches the
    default handler, so its traceback is still surfaced.
    """
    httpd = mcp._build_http_server("127.0.0.1", 0)
    try:
        delegated = []
        monkeypatch.setattr(
            socketserver.BaseServer,
            "handle_error",
            lambda self, request, addr: delegated.append(addr),
        )
        addr = ("127.0.0.1", 51234)
        try:
            raise ValueError("boom")
        except ValueError:
            httpd.handle_error(None, addr)
        assert delegated == [addr]
    finally:
        httpd.server_close()


def _make_self_signed_cert(tmp_path):
    """Write a throwaway self-signed cert/key via openssl; skip if unavailable."""
    import shutil
    import subprocess

    if shutil.which("openssl") is None:
        pytest.skip("openssl not available to generate a test certificate")
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=localhost",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


def test_tls_serves_https(tmp_path, monkeypatch):
    """With --tls-cert/--tls-key (via env), the server speaks TLS: a plain HTTP
    client cannot read it, and an HTTPS client trusting the cert can."""
    import ssl

    cert, key = _make_self_signed_cert(tmp_path)
    monkeypatch.setenv("MEMPALACE_MCP_TLS_CERT", str(cert))
    monkeypatch.setenv("MEMPALACE_MCP_TLS_KEY", str(key))

    httpd = mcp._build_http_server("127.0.0.1", 0)
    assert getattr(httpd, "scheme", "http") == "https"
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        # Full verification on: trust the self-signed cert as the CA and dial
        # "localhost" (the cert CN, resolves to 127.0.0.1) so hostname checking
        # passes without being disabled.
        ctx = ssl.create_default_context(cafile=str(cert))
        conn = http.client.HTTPSConnection("localhost", port, context=ctx, timeout=5)
        try:
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.read() == b"ok\n"
        finally:
            conn.close()

        # A plaintext HTTP client must NOT be able to talk to the TLS socket.
        with pytest.raises(Exception):
            plain = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            plain.request("GET", "/healthz")
            plain.getresponse()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_tls_requires_both_cert_and_key(tmp_path, monkeypatch):
    """A cert without a key (or vice versa) is a startup error, not a silent skip."""
    cert, _key = _make_self_signed_cert(tmp_path)
    monkeypatch.setenv("MEMPALACE_MCP_TLS_CERT", str(cert))
    monkeypatch.delenv("MEMPALACE_MCP_TLS_KEY", raising=False)
    with pytest.raises(ValueError, match="both"):
        mcp._build_http_server("127.0.0.1", 0)


def test_loopback_and_origin_helpers():
    assert mcp._http_is_loopback("127.0.0.1")
    assert mcp._http_is_loopback("localhost")
    assert not mcp._http_is_loopback("0.0.0.0")
    assert not mcp._http_is_loopback("192.168.1.10")
    assert mcp._http_origin_allowed("http://127.0.0.1:8765")
    assert mcp._http_origin_allowed("http://localhost")
    assert not mcp._http_origin_allowed("https://evil.example")
    assert not mcp._http_origin_allowed("garbage")
    allowed = mcp._http_allowed_host_values("127.0.0.1", 8765)
    assert "127.0.0.1:8765" in allowed and "localhost" in allowed


def test_extra_allowed_hosts_extend_the_loopback_pin(monkeypatch):
    """A loopback-bound server behind a fronting proxy (tailscale serve, nginx)
    receives the public name in Host; the operator allowlists it via env."""
    monkeypatch.setenv(
        "MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS",
        "mybox.tail1234.ts.net, Proxy.Example:8443",
    )
    allowed = mcp._http_allowed_host_values("127.0.0.1", 8765)
    # Bare hostname matches with and without the bound port.
    assert "mybox.tail1234.ts.net" in allowed
    assert "mybox.tail1234.ts.net:8765" in allowed
    # host:port entries match exactly (lowercased); no bound-port variant added.
    assert "proxy.example:8443" in allowed
    assert "proxy.example" not in allowed
    # The loopback pin itself is unchanged.
    assert "127.0.0.1:8765" in allowed


def test_extra_allowed_hosts_default_empty(monkeypatch):
    monkeypatch.delenv("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS", raising=False)
    allowed = mcp._http_allowed_host_values("127.0.0.1", 8765)
    assert not any("ts.net" in v for v in allowed)


def test_bind_does_not_resolve_the_address_back_to_a_name(monkeypatch):
    """``http.server.HTTPServer.server_bind`` names the server through
    ``socket.getfqdn``, a reverse lookup that waits out the resolver on a host
    without reverse DNS for the bind address (35 s on one hosted runner).
    Nothing reads the name, so the server binds as ``TCPServer`` does."""
    import http.server

    def _through_the_resolver(*args, **kwargs):
        raise AssertionError("server_bind resolved the bind address through DNS")

    monkeypatch.setattr(socket, "getfqdn", _through_the_resolver)
    monkeypatch.setattr(http.server.HTTPServer, "server_bind", _through_the_resolver)
    httpd = mcp._build_http_server("127.0.0.1", 0)
    try:
        assert httpd.server_name == "127.0.0.1"
        assert httpd.server_port == httpd.server_address[1]
        assert httpd.server_port != 0
    finally:
        httpd.server_close()


def test_bearer_token_read_from_token_file(monkeypatch, tmp_path):
    """MEMPALACE_MCP_HTTP_TOKEN_FILE supplies the bearer token (#2626)."""
    token_file = tmp_path / "token"
    token_file.write_text("file-s3cret\n", encoding="utf-8")
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    monkeypatch.setattr(mcp, "_sqlite_integrity_payload", lambda: {"ok": True, "errors": []})
    httpd = mcp._build_http_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert _post(port, "/mcp", ping)[0] == 401
        # The trailing newline in the file is not part of the token.
        assert _post(port, "/mcp", ping, headers={"Authorization": "Bearer file-s3cret"})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("both_set", [True, False])
def test_misconfigured_token_file_fails_before_bind(monkeypatch, tmp_path, both_set):
    """Both forms set, or an unreadable file, is a startup error, never "no token"."""
    if both_set:
        token_file = tmp_path / "token"
        token_file.write_text("file-s3cret", encoding="utf-8")
        monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "env-s3cret")
    else:
        token_file = tmp_path / "missing"
        monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    with pytest.raises(ValueError, match="MEMPALACE_MCP_HTTP_TOKEN_FILE"):
        mcp._build_http_server("127.0.0.1", 0)


def test_server_discover_skips_the_palace_request_lock():
    """MCP 2026-07-28 clients probe server/discover before falling back to
    initialize. While a palace write holds the exclusive request lock the probe
    must still answer at once; it used to queue until client startup timeouts."""
    mcp._HTTP_REQUEST_LOCK.acquire_write()
    result = {}
    worker = threading.Thread(
        target=lambda: result.update(
            mcp._http_dispatch({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})
        )
    )
    try:
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive(), "server/discover queued behind the palace write lock"
    finally:
        mcp._HTTP_REQUEST_LOCK.release_write()
        worker.join(timeout=5)
    assert result["error"]["code"] == -32601


def _refusal_waits_for_the_body(port, request_line, headers, body):
    """Send the head, check nothing comes back yet, then send the body.

    Returns the status line of the reply that follows the body. A server that
    refused before reading the body would answer while the body is still
    unsent, and on close that unread body resets the connection.
    """
    import socket

    headers = {"Host": f"127.0.0.1:{port}", **headers}
    head = request_line + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    head += f"Content-Length: {len(body)}\r\n\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(head.encode("ascii"))
        sock.settimeout(0.5)
        with pytest.raises(socket.timeout):
            sock.recv(1)
        sock.settimeout(5)
        sock.sendall(body)
        return sock.makefile("rb").readline().decode("ascii")


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "application/json"},  # no token: 401
        {"Content-Type": "application/json", "Authorization": "Bearer wrong"},
    ],
    ids=["no-token", "wrong-token"],
)
def test_a_refused_post_is_answered_after_its_body_is_read(http_server, headers):
    """Otherwise the close can reset the connection ahead of the 401 (seen on Windows)."""
    port, hub = http_server
    hub.auth_token = "the-right-token"
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
    status_line = _refusal_waits_for_the_body(port, "POST /mcp HTTP/1.1\r\n", headers, body)
    assert " 401 " in status_line


@pytest.mark.parametrize(
    "path, content_type, status",
    [("/elsewhere", "application/json", 404), ("/mcp", "text/plain", 415)],
)
def test_other_refused_posts_are_answered_after_the_body_too(
    http_server, path, content_type, status
):
    port, _ = http_server
    status_line = _refusal_waits_for_the_body(
        port, f"POST {path} HTTP/1.1\r\n", {"Content-Type": content_type}, b'{"x": 1}'
    )
    assert f" {status} " in status_line


@pytest.mark.parametrize(
    "authorization, status",
    [("Bearer the-right-token", 413), ("Bearer wrong", 401)],
    ids=["too-large", "too-large-and-unauthorized"],
)
def test_a_body_too_large_to_read_first_is_drained_after_the_refusal(
    http_server, authorization, status
):
    """The hub keeps reading after it refuses, so the client's bytes end in a clean close."""
    import socket

    port, hub = http_server
    hub.auth_token = "the-right-token"
    head = (
        f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Authorization: {authorization}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {mcp._HTTP_MAX_REQUEST_BYTES + 1}\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(head.encode("ascii") + b"x" * 4096)
        reply = b""
        while b"\r\n\r\n" not in reply:
            chunk = sock.recv(4096)
            assert chunk, "the hub closed without a reply"
            reply += chunk
        assert reply.split(b"\r\n", 1)[0].split()[1] == str(status).encode()
        time.sleep(0.2)
        # Still being read: more of the body neither fails nor draws a reset.
        sock.sendall(b"x" * 65536)
        sock.settimeout(3)
        while sock.recv(65536):
            pass
