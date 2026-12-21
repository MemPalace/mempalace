"""A write refused because the palace daemon owns the writer lease runs in it.

Issue #1888: with a daemon holding the lease for its lifetime, every mutating
tool on a stdio MCP server answered ``Peer MCP writer active``. The call is now
handed to the daemon's ``mcp_tool`` job kind, but only when the holder is
provably that daemon, and never in a way that could apply the write twice.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error

import pytest

from mempalace import daemon, daemon_forward, service


def _tools_call(name, arguments, req_id=7):
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _text_result(response):
    assert "error" not in response, response
    return json.loads(response["result"]["content"][0]["text"])


# --- end to end: a real daemon process owns the palace ---------------------


@pytest.fixture
def daemon_process(tmp_path, monkeypatch, palace_path):
    """A real ``mempalace.daemon serve`` process holding the palace lease."""
    monkeypatch.setenv(daemon.STATE_ROOT_ENV, str(tmp_path / "daemon-state"))
    env = os.environ.copy()
    proc = subprocess.Popen(
        [sys.executable, "-m", "mempalace.daemon", "serve", "--palace", palace_path],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 60
        client = None
        while time.monotonic() < deadline and proc.poll() is None:
            client = daemon.get_client_if_running(palace_path, health_timeout=1.0)
            if client is not None:
                break
            time.sleep(0.1)
        if client is None:
            proc.kill()
            _out, err = proc.communicate(timeout=10)
            pytest.fail(f"daemon did not come up: {err.decode(errors='replace')[-2000:]}")
        yield proc, client
    finally:
        if proc.poll() is None:
            try:
                daemon.stop_daemon(palace_path)
            except Exception:  # noqa: BLE001 - fall through to kill
                pass
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        if proc.stderr is not None:
            proc.stderr.close()


def test_write_refused_by_a_daemon_lease_runs_in_the_daemon(daemon_process, monkeypatch, config):
    from mempalace import mcp_server

    proc, client = daemon_process
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.delenv(mcp_server._MCP_ALLOW_PEER_WRITER_ENV, raising=False)
    # The lease wait must be skipped for a daemon, not merely survived.
    monkeypatch.setattr(mcp_server, "_MCP_WRITER_CALL_WAIT_SECONDS", 30.0)
    mcp_server._release_mcp_writer_lock()

    started = time.monotonic()
    response = mcp_server.handle_request(
        _tools_call("mempalace_delete_hallway", {"hallway_id": "no-such-hallway"})
    )
    elapsed = time.monotonic() - started

    # Exactly the tool's own result: no job envelope (success/exit_code) added.
    assert _text_result(response) == {"deleted": False}
    assert response["id"] == 7
    assert elapsed < 25, f"waited out the lease ({elapsed:.1f}s) instead of forwarding"
    # This process never became the writer.
    assert mcp_server._MCP_WRITER_LOCK_CM is None

    jobs = client.list_jobs()
    assert [(j["kind"], j["state"]) for j in jobs] == [("mcp_tool", "succeeded")]


def test_kill_switch_keeps_the_daemon_lease_refusal(daemon_process, monkeypatch, config):
    from mempalace import mcp_server

    _proc, client = daemon_process
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.delenv(mcp_server._MCP_ALLOW_PEER_WRITER_ENV, raising=False)
    monkeypatch.setattr(mcp_server, "_MCP_WRITER_CALL_WAIT_SECONDS", 0.3)
    monkeypatch.setenv("MEMPALACE_HUB_FORWARD", "0")
    mcp_server._release_mcp_writer_lock()

    response = mcp_server.handle_request(
        _tools_call("mempalace_delete_hallway", {"hallway_id": "no-such-hallway"})
    )

    assert response["error"]["code"] == -32001
    assert response["error"]["data"]["failure_kind"] == "peer_contention"
    assert "holder" not in response["error"]["data"]
    assert client.list_jobs() == []


def test_maintenance_tool_is_not_forwarded_and_keeps_the_refusal(
    daemon_process, monkeypatch, config
):
    from mempalace import mcp_server

    proc, client = daemon_process
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.delenv(mcp_server._MCP_ALLOW_PEER_WRITER_ENV, raising=False)
    mcp_server._release_mcp_writer_lock()

    response = mcp_server.handle_request(_tools_call("mempalace_sync", {}))

    assert response["error"]["code"] == -32001
    data = response["error"]["data"]
    assert data["failure_kind"] == "peer_contention"
    # The daemon's own pid: on Windows a venv's python.exe can be a launcher
    # whose pid is not the interpreter's.
    assert data["holder_pid"] == client.health()["pid"]
    assert data["holder"] == "daemon"
    assert "not a daemon-forwardable write tool" in data["daemon_forward"]
    assert client.list_jobs() == []


# --- the holder must be provably the palace's live daemon -----------------


def _register(palace, pid):
    daemon.ensure_token(str(palace))
    daemon.endpoint_path(str(palace)).write_text(
        json.dumps({"host": "127.0.0.1", "port": 1, "pid": pid}), encoding="utf-8"
    )
    daemon.pid_path(str(palace)).write_text(f"{pid}\n", encoding="utf-8")


def test_holder_check_rejects_unknown_self_and_unregistered_holders(tmp_path, monkeypatch):
    monkeypatch.setenv(daemon.STATE_ROOT_ENV, str(tmp_path / "state"))
    palace = tmp_path / "palace"
    palace.mkdir()

    assert not daemon_forward.lease_holder_is_daemon(str(palace), None)
    assert not daemon_forward.lease_holder_is_daemon(None, 1234)
    # Nothing registered.
    assert not daemon_forward.lease_holder_is_daemon(str(palace), 1234)

    # This process is never a target, even when registered.
    _register(palace, os.getpid())
    assert not daemon_forward.lease_holder_is_daemon(str(palace), os.getpid())


def test_holder_check_rejects_a_dead_registered_daemon(tmp_path, monkeypatch):
    monkeypatch.setenv(daemon.STATE_ROOT_ENV, str(tmp_path / "state"))
    palace = tmp_path / "palace"
    palace.mkdir()
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=30)
    _register(palace, dead.pid)

    assert not daemon_forward.lease_holder_is_daemon(str(palace), dead.pid)


def test_holder_check_rejects_a_holder_that_is_not_the_registered_daemon(tmp_path, monkeypatch):
    monkeypatch.setenv(daemon.STATE_ROOT_ENV, str(tmp_path / "state"))
    palace = tmp_path / "palace"
    palace.mkdir()
    monkeypatch.setattr(daemon, "_registration_state", lambda path: ("live", 4242))

    assert daemon_forward.lease_holder_is_daemon(str(palace), 4242)
    assert not daemon_forward.lease_holder_is_daemon(str(palace), 4243)


def test_hub_forward_kill_switch_turns_daemon_forwarding_off(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_registration_state", lambda path: ("live", 4242))
    monkeypatch.setenv("MEMPALACE_HUB_FORWARD", "0")

    assert not daemon_forward.lease_holder_is_daemon(str(tmp_path), 4242)


def test_refusal_without_a_daemon_holder_still_waits_and_refuses(monkeypatch, config):
    """An unknown holder (no PID recorded) keeps today's wait-then-refuse."""
    from mempalace import mcp_server, palace

    def always_busy(palace_path):
        raise palace.MineAlreadyRunning(f"palace {palace_path} is held by another writer")

    def no_forward(*a, **kw):
        raise AssertionError("must not forward to an unknown holder")

    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.delenv(mcp_server._MCP_ALLOW_PEER_WRITER_ENV, raising=False)
    monkeypatch.setattr(palace, "mine_palace_lock", always_busy)
    monkeypatch.setattr(mcp_server, "_MCP_WRITER_CALL_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(daemon_forward, "forward_write", no_forward)

    started = time.monotonic()
    response = mcp_server.handle_request(
        _tools_call("mempalace_delete_hallway", {"hallway_id": "h"})
    )

    assert time.monotonic() - started >= 0.3
    assert response["error"]["code"] == -32001
    assert "holder" not in response["error"]["data"]
    assert "holder_pid" not in response["error"]["data"]


def test_lock_refusal_carries_the_holder_pid(tmp_path):
    from mempalace.palace import MineAlreadyRunning, mine_palace_lock

    palace = tmp_path / "palace"
    palace.mkdir()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import os, sys\n"
                "from mempalace.palace import mine_palace_lock\n"
                "with mine_palace_lock(sys.argv[1]):\n"
                "    print(os.getpid(), flush=True)\n"
                "    sys.stdin.read()\n"
            ),
            str(palace),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=os.environ.copy(),
    )
    try:
        # The interpreter's own pid: a venv launcher's pid can differ on Windows.
        holder_pid = int(holder.stdout.readline().strip())
        with pytest.raises(MineAlreadyRunning) as refused:
            with mine_palace_lock(str(palace)):
                pass
        assert refused.value.holder_pid == holder_pid
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
        holder.stdout.close()


def test_lock_holder_pid_parsing():
    from mempalace.palace import _lock_holder_pid

    assert _lock_holder_pid("PID 123 (mempalace-mcp)") == 123
    assert _lock_holder_pid("PID 9") == 9
    assert _lock_holder_pid("another writer (identity not recorded)") is None
    assert _lock_holder_pid("PID 12x") is None


# --- forward_write against a scripted daemon client -------------------------


class _FakeClient:
    """Stands in for DaemonClient; records every submit."""

    def __init__(self, palace_path, *, health=None, submit=None, wait=None):
        self.palace_path = palace_path
        self._health = health
        self._submit = submit
        self._wait = wait
        self.submits = []

    def health(self, *, timeout=5.0):
        return self._health

    def submit(self, kind, payload, *, dedupe_key=None, priority=0):
        self.submits.append((kind, payload))
        if isinstance(self._submit, BaseException):
            raise self._submit
        return self._submit or {"id": "job-1", "state": "queued"}

    def wait(self, job_id, *, timeout, stop_on_lock_deferral=False):
        assert stop_on_lock_deferral is True
        if isinstance(self._wait, BaseException):
            raise self._wait
        return self._wait


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """Make 4242 the live daemon for a palace and script its client."""
    palace = tmp_path / "palace"
    palace.mkdir()
    canonical = daemon.canonical_palace_path(str(palace))
    monkeypatch.setattr(daemon, "_registration_state", lambda path: ("live", 4242))
    healthy = {
        "ok": True,
        "worker_alive": True,
        "pid": 4242,
        "palace_path": canonical,
    }
    made = []

    def install(**kwargs):
        kwargs.setdefault("health", healthy)

        def factory(palace_path):
            client = _FakeClient(palace_path, **kwargs)
            made.append(client)
            return client

        monkeypatch.setattr(daemon, "DaemonClient", factory)
        return made

    return str(palace), install


def _forward(palace, tool="mempalace_add_drawer", args=None):
    return daemon_forward.forward_write(
        palace, 99, tool, args if args is not None else {"content": "x"}, 4242, wait_seconds=1
    )


def test_forward_returns_the_tools_own_result(scripted):
    palace, install = scripted
    made = install(
        wait={
            "id": "job-1",
            "state": "succeeded",
            "result": {
                "success": True,
                "drawer_id": "d1",
                "exit_code": 0,
                "mcp_result": {"success": True, "drawer_id": "d1"},
            },
        }
    )

    error, result = _forward(palace)

    assert error is None
    assert result == {"success": True, "drawer_id": "d1"}
    ((kind, payload),) = made[0].submits
    assert kind == "mcp_tool"
    assert payload["name"] == "mempalace_add_drawer"
    assert payload["arguments"] == {"content": "x"}
    assert payload[daemon_forward.MCP_REPLY_FLAG] is True


def test_forward_returns_a_tool_level_failure_as_a_result(scripted):
    palace, install = scripted
    install(
        wait={
            "id": "job-1",
            "state": "failed",
            "result": {"success": False, "exit_code": 1, "mcp_result": {"error": "bad id"}},
            "error": {"message": "bad id"},
        }
    )

    assert _forward(palace) == (None, {"error": "bad id"})


def test_forward_returns_the_daemons_json_rpc_error_with_the_callers_id(scripted):
    palace, install = scripted
    rpc_error = {"code": -32000, "message": "Internal tool error", "data": {"error_class": "X"}}
    install(
        wait={
            "id": "job-1",
            "state": "failed",
            "result": {"success": False, "exit_code": 1, "mcp_error": rpc_error},
        }
    )

    error, result = _forward(palace)

    assert result is None
    assert error == {"jsonrpc": "2.0", "id": 99, "error": rpc_error}


@pytest.mark.parametrize(
    "health",
    [
        {"ok": True, "worker_alive": True, "pid": 4243, "palace_path": None},
        {"ok": True, "worker_alive": False, "pid": 4242, "palace_path": None},
        {"ok": True, "worker_alive": True, "pid": 4242, "palace_path": "/elsewhere/palace"},
    ],
    ids=["other-pid", "worker-dead", "other-palace"],
)
def test_forward_refuses_a_daemon_that_is_not_the_healthy_holder(scripted, health):
    palace, install = scripted
    if health["palace_path"] is None:
        health = {**health, "palace_path": daemon.canonical_palace_path(palace)}
    made = install(health=health)

    with pytest.raises(daemon_forward.NotForwarded):
        _forward(palace)
    assert made[0].submits == []


def test_forward_refuses_maintenance_tools(scripted):
    palace, install = scripted
    install()

    with pytest.raises(daemon_forward.NotForwarded):
        _forward(palace, tool="mempalace_mine", args={})


def _real_submit_error(tmp_path, monkeypatch, port, key):
    """The exception a real DaemonClient.submit raises against ``port``."""
    monkeypatch.setenv(daemon.STATE_ROOT_ENV, str(tmp_path / "state"))
    palace = tmp_path / "palace"
    palace.mkdir(exist_ok=True)
    daemon.ensure_token(str(palace))
    record = {"host": "127.0.0.1", "port": port, "pid": os.getpid(), "listener_key": key}
    daemon.endpoint_path(str(palace)).write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(daemon.DaemonError) as raised:
        daemon.DaemonClient(str(palace)).submit("mcp_tool", {"name": "mempalace_add_drawer"})
    return raised.value


def _closed_port():
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@pytest.mark.parametrize(
    "listener_kwargs, accepted",
    [
        (None, False),  # nothing listens: refused
        ({"proof_key": "not-the-recorded-key"}, False),  # fails the proof
        ({"proof_key": "k" * 43, "post_status": 400}, False),  # daemon rejected it
        ({"proof_key": "k" * 43, "post_status": 401}, False),
        ({"proof_key": "k" * 43, "drop_post": True}, True),  # sent, reply lost
    ],
    ids=["refused", "wrong-key", "rejected-400", "rejected-401", "reply-lost"],
)
def test_real_client_errors_say_whether_the_daemon_may_have_the_write(
    tmp_path, monkeypatch, listener_kwargs, accepted
):
    from tests._daemon_fakes import DaemonListener

    listener = DaemonListener(**listener_kwargs) if listener_kwargs is not None else None
    try:
        port = listener.port if listener else _closed_port()
        error = _real_submit_error(tmp_path, monkeypatch, port, "k" * 43)
    finally:
        if listener:
            listener.stop()
    assert daemon_forward._submit_not_accepted(error) is (not accepted)
    if listener and listener_kwargs.get("proof_key") != "k" * 43:
        assert all(auth is None for auth in listener.tokens)


@pytest.mark.parametrize(
    "failure",
    [
        daemon.DaemonNotAccepted("did not prove it is this palace's daemon"),
        daemon.DaemonNotAccepted("request body too large", status=400),
    ],
    ids=["unverified", "rejected"],
)
def test_a_submit_the_client_marks_not_accepted_keeps_the_refusal(scripted, failure):
    palace, install = scripted
    made = install(submit=failure)

    with pytest.raises(daemon_forward.NotForwarded, match="did not accept"):
        _forward(palace)
    assert len(made[0].submits) == 1


@pytest.mark.parametrize(
    "cause",
    [
        urllib.error.URLError(ConnectionRefusedError("refused")),
        urllib.error.HTTPError("http://127.0.0.1/jobs", 400, "bad", {}, None),
    ],
    ids=["never-sent", "daemon-rejected"],
)
def test_submit_the_daemon_never_accepted_keeps_the_refusal(scripted, cause):
    palace, install = scripted
    failure = daemon.DaemonError("submit failed")
    failure.__cause__ = cause
    made = install(submit=failure)

    with pytest.raises(daemon_forward.NotForwarded, match="did not accept"):
        _forward(palace)
    assert len(made[0].submits) == 1


@pytest.mark.parametrize(
    "failure",
    [
        daemon.DaemonError("timed out"),
        KeyError("id"),
    ],
    ids=["reply-lost", "reply-unreadable"],
)
def test_submit_with_an_unknown_outcome_is_never_retried_or_refused(scripted, failure):
    palace, install = scripted
    if isinstance(failure, daemon.DaemonError):
        failure.__cause__ = TimeoutError("read timed out")
    made = install(submit=failure)

    error, result = _forward(palace)

    assert result is None
    assert error["error"]["code"] == -32000
    assert error["error"]["data"]["failure_kind"] == "forwarded_outcome_unknown"
    assert error["error"]["data"]["job_id"] is None
    assert len(made[0].submits) == 1


@pytest.mark.parametrize(
    ("wait", "state"),
    [
        (daemon.DaemonWaitTimeout("job-1", "running"), "running"),
        (daemon.DaemonError("connection refused"), "unknown"),
        (
            {
                "id": "job-1",
                "state": "queued",
                "error": {"error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
            },
            "queued",
        ),
        ({"id": "job-1", "state": "cancelled", "result": {"success": False}}, "cancelled"),
        (
            {
                "id": "job-1",
                "state": "failed",
                "result": {"success": False, "exit_code": 1},
                "error": {"error_class": "RuntimeError", "message": "boom"},
            },
            "failed",
        ),
    ],
    ids=["wait-timeout", "daemon-gone", "parked-behind-lock", "cancelled", "worker-crash"],
)
def test_accepted_job_without_an_outcome_reports_possibly_applied(scripted, wait, state):
    palace, install = scripted
    made = install(wait=wait)

    error, result = _forward(palace)

    assert result is None
    assert error["id"] == 99
    assert error["error"]["code"] == -32000
    data = error["error"]["data"]
    assert data["failure_kind"] == "forwarded_outcome_unknown"
    assert data["job_id"] == "job-1"
    assert data["job_state"] == state
    assert data["daemon_pid"] == 4242
    assert len(made[0].submits) == 1


def test_older_daemon_reply_without_the_exact_result_is_unwrapped(scripted):
    palace, install = scripted
    install(
        wait={
            "id": "job-1",
            "state": "succeeded",
            "result": {"deleted": True, "success": True, "exit_code": 0, "stderr": "warn\n"},
        }
    )

    assert _forward(palace) == (None, {"deleted": True, "success": True})


# --- the daemon side keeps the exact reply when asked -----------------------


def _stub_tool(monkeypatch, handler, name="mempalace_add_drawer"):
    import mempalace.mcp_server as mcp

    monkeypatch.setattr(
        mcp,
        "TOOLS",
        {name: {"handler": handler, "input_schema": {"type": "object", "properties": {}}}},
    )


def test_run_mcp_tool_keeps_the_raw_result_for_a_forwarded_call(monkeypatch):
    _stub_tool(monkeypatch, lambda: {"deleted": False})

    out = service.run_mcp_tool(
        {"name": "mempalace_add_drawer", "arguments": {}, daemon_forward.MCP_REPLY_FLAG: True}
    )

    assert out["success"] is True
    assert out["exit_code"] == 0
    assert out[daemon_forward.MCP_RESULT_KEY] == {"deleted": False}


def test_run_mcp_tool_answers_a_forwarded_call_as_the_client_would_see_it(monkeypatch):
    def broken():
        raise RuntimeError("/secret/path is unreadable")

    _stub_tool(monkeypatch, broken)

    out = service.run_mcp_tool(
        {"name": "mempalace_add_drawer", "arguments": {}, daemon_forward.MCP_REPLY_FLAG: True}
    )

    assert out["success"] is False
    error = out[daemon_forward.MCP_ERROR_KEY]
    assert error["code"] == -32000
    assert error["data"] == {"error_class": "RuntimeError"}


def test_daemon_side_call_never_forwards(monkeypatch):
    """call_tool without forward_refused_writes keeps a daemon-holder refusal."""
    import mempalace.mcp_server as mcp

    refusal = {
        "jsonrpc": "2.0",
        "id": "daemon-mcp-tool",
        "error": {
            "code": -32001,
            "message": "Peer MCP writer active",
            "data": {"failure_kind": "peer_contention", "holder": "daemon", "holder_pid": 4242},
        },
    }
    _stub_tool(monkeypatch, lambda: pytest.fail("handler ran"))
    monkeypatch.setattr(mcp, "_mcp_tool_preflight_refusal", lambda req_id, tool_name: refusal)
    monkeypatch.setattr(
        daemon_forward, "forward_write", lambda *a, **kw: pytest.fail("daemon forwarded")
    )

    out = service.run_mcp_tool({"name": "mempalace_add_drawer", "arguments": {}})

    assert out["error_class"] == daemon.LOCK_REFUSAL_ERROR_CLASS
