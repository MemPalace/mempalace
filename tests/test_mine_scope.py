"""Which host paths ``mempalace_mine`` may read (``mempalace.mine_scope``).

A mine files every eligible file under its source as drawers that search
returns verbatim, so the source decides what a caller can read. MemPalace's own
data (palace, config, state, token files) is never a source, and a hub other
machines can reach mines only under the roots its operator allows.
"""

import http.client
import json
import os
import threading

import pytest

from mempalace import mine_scope


def _cfg(tmp_path, **over):
    from types import SimpleNamespace

    values = {
        "palace_path": str(tmp_path / "palace"),
        "config_dir": str(tmp_path / "config"),
        "mine_allowed_roots": [],
    }
    values.update(over)
    return SimpleNamespace(**values)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in (
        mine_scope.ALLOWED_ROOTS_ENV,
        "MEMPALACE_CONFIG_DIR",
        "MEMPALACE_DAEMON_STATE_ROOT",
        "MEMPALACE_MCP_HTTP_TOKEN_FILE",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


# ── MemPalace's own data is never a source ──────────────────────────────


def test_an_ordinary_project_may_be_mined(tmp_path, home):
    project = tmp_path / "project"
    project.mkdir()
    assert mine_scope.mine_source_refusal(str(project), _cfg(tmp_path)) is None


@pytest.mark.parametrize(
    "relative",
    ["palace", "palace/peers.json", "palace/sub", "config", "config/config.json"],
)
def test_the_palace_and_config_dir_are_refused(tmp_path, home, relative):
    cfg = _cfg(tmp_path)
    for name in ("palace/sub", "config"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "palace" / "peers.json").write_text("{}", encoding="utf-8")
    refusal = mine_scope.mine_source_refusal(str(tmp_path / relative), cfg)
    assert refusal and "inside" in refusal


def test_the_state_home_and_its_token_files_are_refused(tmp_path, home):
    server = home / ".mempalace" / "server" / "abc"
    server.mkdir(parents=True)
    (server / "token").write_text("secret\n", encoding="utf-8")
    cfg = _cfg(tmp_path)
    for target in (home / ".mempalace", server, server / "token"):
        assert "MemPalace state directory" in mine_scope.mine_source_refusal(str(target), cfg)


def test_a_source_that_contains_protected_data_is_refused(tmp_path, home):
    """Mining $HOME would walk into ~/.mempalace; mining the palace's parent, into the palace."""
    cfg = _cfg(tmp_path)
    for target in (home, tmp_path):
        refusal = mine_scope.mine_source_refusal(str(target), cfg)
        assert refusal and "contains" in refusal and "narrower" in refusal


def test_the_xdg_config_dir_is_refused_even_when_config_is_elsewhere(tmp_path, home):
    xdg = home / ".config" / "mempalace"
    xdg.mkdir(parents=True)
    refusal = mine_scope.mine_source_refusal(str(xdg), _cfg(tmp_path))
    assert refusal and "config directory" in refusal


def test_daemon_state_root_and_token_file_from_env_are_refused(tmp_path, home, monkeypatch):
    daemon_root = tmp_path / "daemon-state"
    (daemon_root / "k").mkdir(parents=True)
    token_dir = tmp_path / "secrets"
    token_dir.mkdir()
    token_file = token_dir / "hub-token.txt"
    token_file.write_text("t\n", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_DAEMON_STATE_ROOT", str(daemon_root))
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))
    cfg = _cfg(tmp_path)
    assert "daemon state" in mine_scope.mine_source_refusal(str(daemon_root / "k"), cfg)
    assert "token file" in mine_scope.mine_source_refusal(str(token_file), cfg)
    assert "token file" in mine_scope.mine_source_refusal(str(token_dir), cfg)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_symlink_into_the_palace_is_refused(tmp_path, home):
    (tmp_path / "palace").mkdir()
    link = tmp_path / "innocent"
    link.symlink_to(tmp_path / "palace", target_is_directory=True)
    assert mine_scope.mine_source_refusal(str(link), _cfg(tmp_path))


def test_a_config_without_config_dir_still_works(tmp_path, home):
    """Several callers patch ``_config`` with a namespace that has no config_dir."""
    from types import SimpleNamespace

    project = tmp_path / "project"
    project.mkdir()
    cfg = SimpleNamespace(palace_path=str(tmp_path / "palace"))
    assert mine_scope.mine_source_refusal(str(project), cfg) is None
    assert mine_scope.mine_source_refusal(str(tmp_path / "palace"), cfg)


# ── include_ignored stays inside the source ─────────────────────────────


@pytest.mark.parametrize(
    "entry",
    ["/etc/passwd", "../outside.txt", "a/../../b", "..\\up", "C:\\Users\\x", "c:/x"],
)
def test_include_ignored_cannot_leave_the_source(entry):
    assert mine_scope.include_ignored_refusal([entry])


@pytest.mark.parametrize("entries", [None, [], [".agents/notes.md", "docs/a b.md", "..x/y"]])
def test_project_relative_include_ignored_is_accepted(entries):
    assert mine_scope.include_ignored_refusal(entries) is None


# ── A hub other machines can reach mines only under allowed roots ───────


def test_a_reachable_hub_with_no_allowed_roots_mines_nothing(tmp_path, home):
    project = tmp_path / "project"
    project.mkdir()
    token = mine_scope.network_request.set(True)
    try:
        refusal = mine_scope.mine_source_refusal(str(project), _cfg(tmp_path))
    finally:
        mine_scope.network_request.reset(token)
    assert refusal and mine_scope.ALLOWED_ROOTS_ENV in refusal and "none are set" in refusal


def test_a_reachable_hub_mines_inside_allowed_roots_only(tmp_path, home, monkeypatch):
    allowed = tmp_path / "shared"
    (allowed / "repo").mkdir(parents=True)
    other = tmp_path / "private"
    other.mkdir()
    monkeypatch.setenv(mine_scope.ALLOWED_ROOTS_ENV, str(allowed))
    cfg = _cfg(tmp_path)
    token = mine_scope.network_request.set(True)
    try:
        assert mine_scope.mine_source_refusal(str(allowed / "repo"), cfg) is None
        assert "outside the allowed" in mine_scope.mine_source_refusal(str(other), cfg)
        # A sibling that only shares the prefix is not inside the root.
        prefixed = tmp_path / "shared-secrets"
        prefixed.mkdir()
        assert mine_scope.mine_source_refusal(str(prefixed), cfg)
    finally:
        mine_scope.network_request.reset(token)


def test_protected_data_stays_refused_inside_an_allowed_root(tmp_path, home, monkeypatch):
    monkeypatch.setenv(mine_scope.ALLOWED_ROOTS_ENV, str(tmp_path))
    (tmp_path / "palace").mkdir()
    token = mine_scope.network_request.set(True)
    try:
        assert mine_scope.mine_source_refusal(str(tmp_path / "palace"), _cfg(tmp_path))
    finally:
        mine_scope.network_request.reset(token)


def test_allowed_roots_come_from_env_then_config(tmp_path, home, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    cfg = _cfg(tmp_path, mine_allowed_roots=[str(a), "relative/ignored", 7])
    roots = mine_scope.allowed_roots(cfg)
    assert roots == [os.path.normcase(os.path.abspath(os.path.realpath(a)))]
    monkeypatch.setenv(mine_scope.ALLOWED_ROOTS_ENV, os.pathsep.join([str(b), "", "rel"]))
    assert mine_scope.allowed_roots(cfg) == [os.path.normcase(os.path.abspath(os.path.realpath(b)))]


def test_config_reads_mine_allowed_roots_from_config_json(tmp_path):
    from mempalace.config import MempalaceConfig

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.json").write_text(
        json.dumps({"mine_allowed_roots": ["/srv/repos", 3, "  ", "/data"]}), encoding="utf-8"
    )
    assert MempalaceConfig(config_dir=str(cfg_dir)).mine_allowed_roots == ["/srv/repos", "/data"]


# ── tool_mine enforces it before any miner runs ─────────────────────────


def _fail_miners(monkeypatch):
    def _boom(**_kwargs):
        raise AssertionError("a refused source reached a miner")

    for target in (
        "mempalace.miner.mine",
        "mempalace.convo_miner.mine_convos",
        "mempalace.format_miner.mine_formats",
    ):
        monkeypatch.setattr(target, _boom)


@pytest.mark.parametrize("mode", ["projects", "convos", "extract"])
def test_tool_mine_refuses_the_palace_in_every_mode(monkeypatch, config, mode):
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)
    os.makedirs(config.palace_path, exist_ok=True)
    _fail_miners(monkeypatch)
    result = mcp_server.tool_mine(source=config.palace_path, mode=mode)
    assert result["success"] is False
    assert result["error_class"] == "PermissionError"


def test_tool_mine_refuses_peers_json_as_a_single_convo_file(monkeypatch, config):
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)
    os.makedirs(config.palace_path, exist_ok=True)
    peers = os.path.join(config.palace_path, "peers.json")
    with open(peers, "w", encoding="utf-8") as fh:
        fh.write('{"peers": [{"url": "https://x", "token": "secret"}]}')
    _fail_miners(monkeypatch)
    result = mcp_server.tool_mine(source=peers, mode="convos")
    assert result["success"] is False and "inside the palace" in result["error"]


def test_tool_mine_refuses_include_ignored_escapes(monkeypatch, config, tmp_path):
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)
    _fail_miners(monkeypatch)
    result = mcp_server.tool_mine(source=str(tmp_path), include_ignored=["../.mempalace/x"])
    assert result["success"] is False and result["error_class"] == "PermissionError"


def test_tool_mine_still_mines_an_ordinary_project(monkeypatch, config, tmp_path):
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)
    seen = {}
    monkeypatch.setattr("mempalace.miner.mine", lambda **kw: seen.update(kw))
    result = mcp_server.tool_mine(source=str(tmp_path), dry_run=True)
    assert result["success"] is True and seen["project_dir"] == str(tmp_path)


# ── Over HTTP: the hub's reach decides ──────────────────────────────────


def _serve(httpd):
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return thread


def _call_mine(port, token, source):
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mempalace_mine", "arguments": {"source": source}},
        }
    ).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(
            "POST",
            "/mcp",
            body=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        response = conn.getresponse()
        assert response.status == 200
        payload = json.loads(response.read())
    finally:
        conn.close()
    return json.loads(payload["result"]["content"][0]["text"])


@pytest.fixture
def mine_hub(monkeypatch, config, tmp_path):
    """Start a hub on loopback; ``reachable`` publishes it the way a proxy would."""
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "mine-scope-test-token")
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", raising=False)
    monkeypatch.delenv(mine_scope.ALLOWED_ROOTS_ENV, raising=False)
    seen = []
    monkeypatch.setattr("mempalace.miner.mine", lambda **kw: seen.append(kw["project_dir"]))
    started = []

    def start(reachable):
        if reachable:
            monkeypatch.setenv("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS", "box.example.ts.net")
        else:
            monkeypatch.delenv("MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS", raising=False)
        httpd = mcp_server._build_http_server("127.0.0.1", 0)
        started.append((httpd, _serve(httpd)))
        assert httpd.network_reachable is reachable
        return httpd.server_address[1]

    yield start, seen
    for httpd, thread in started:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_a_reachable_hub_refuses_mines_until_roots_are_allowed(mine_hub, tmp_path, monkeypatch):
    start, seen = mine_hub
    port = start(reachable=True)
    project = tmp_path / "project"
    project.mkdir()
    refused = _call_mine(port, "mine-scope-test-token", str(project))
    assert refused["success"] is False and "none are set" in refused["error"]
    assert seen == []
    monkeypatch.setenv(mine_scope.ALLOWED_ROOTS_ENV, str(tmp_path))
    assert _call_mine(port, "mine-scope-test-token", str(project))["success"] is True
    assert seen == [str(project)]
    # The flag is per request: this thread never saw it.
    assert mine_scope.network_request.get() is False


def test_a_local_only_hub_mines_any_project(mine_hub, tmp_path):
    start, seen = mine_hub
    port = start(reachable=False)
    project = tmp_path / "project"
    project.mkdir()
    assert _call_mine(port, "mine-scope-test-token", str(project))["success"] is True
    assert seen == [str(project)]
