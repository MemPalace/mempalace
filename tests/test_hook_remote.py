"""Save hooks writing to a remote server: routing, transport and no local fallback."""

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from mempalace import hook_remote, hooks_cli
from mempalace.config import MempalaceConfig
from mempalace.hook_remote import (
    RemoteCallFailed,
    RemoteConfigError,
    RemoteTarget,
    resolve_remote_target,
)

URL = "https://memory.example.com/mcp"
TOKEN = "s3cret-test-token"
TARGET = RemoteTarget(URL, TOKEN)


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _tool_response(result: dict) -> _Response:
    text = json.dumps(result)
    return _Response(
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"text": text}]}}).encode()
    )


def _write_config(config_dir, monkeypatch, hooks: dict):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))


@pytest.fixture
def remote_env(tmp_path, monkeypatch):
    _write_config(tmp_path / "config", monkeypatch, {"remote_url": URL})
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TOKEN", TOKEN)


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    path = tmp_path / "hook_state"
    path.mkdir()
    monkeypatch.setattr(hooks_cli, "STATE_DIR", path)
    monkeypatch.setattr(hooks_cli, "_MINE_PID_DIR", path / "mine_pids")
    monkeypatch.setattr(hooks_cli, "_state_dir_initialized", False)
    return path


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "session.jsonl"
    lines = [json.dumps({"message": {"role": "user", "content": f"message {i}"}}) for i in range(3)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# --- URL and token validation ---


@pytest.mark.parametrize("url", ["", "   ", None])
def test_no_url_means_no_remote(url):
    assert resolve_remote_target(url, TOKEN) is None


@pytest.mark.parametrize(
    "url, token, expected",
    [
        ("https://memory.example.com", TOKEN, "https://memory.example.com/mcp"),
        ("https://memory.example.com/", TOKEN, "https://memory.example.com/mcp"),
        ("https://memory.example.com/mcp/", TOKEN, "https://memory.example.com/mcp"),
        ("https://memory.example.com/team/mcp", TOKEN, "https://memory.example.com/team/mcp"),
        ("http://127.0.0.1:8765", TOKEN, "http://127.0.0.1:8765/mcp"),
        ("http://localhost:8765/mcp", "", "http://localhost:8765/mcp"),
        ("http://[::1]:8765", "", "http://[::1]:8765/mcp"),
    ],
)
def test_usable_urls(url, token, expected):
    target = resolve_remote_target(url, token)
    assert target.url == expected
    assert target.token == token


@pytest.mark.parametrize(
    "url, token",
    [
        ("http://memory.example.com/mcp", TOKEN),  # token would travel unencrypted
        ("http://10.0.0.5:8765/mcp", TOKEN),
        ("http://127.0.0.1.example.com/mcp", TOKEN),
        ("ftp://memory.example.com/mcp", TOKEN),
        ("memory.example.com/mcp", TOKEN),
        ("https://", TOKEN),
        ("https://memory.example.com:notaport/mcp", TOKEN),
        ("https://user:pw@memory.example.com/mcp", TOKEN),
        ("https://memory.example.com/mcp?token=x", TOKEN),
        ("https://memory.example.com/mcp", ""),  # off loopback a token is required
        ("https://memory.example.com/mcp", "two words"),
        ("https://memory.example.com/mcp", "line\nbreak"),
    ],
)
def test_unusable_settings_are_refused(url, token):
    with pytest.raises(RemoteConfigError) as exc:
        resolve_remote_target(url, token)
    if token:
        assert token not in str(exc.value)


def test_token_is_not_in_repr():
    assert TOKEN not in repr(TARGET)
    routing = hooks_cli.HookWriteRouting(decision=None, source="remote", remote=TARGET)
    assert TOKEN not in repr(routing)


def test_url_comes_from_the_config_file_only(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(
        json.dumps({"hooks": {"remote_url": "https://file.example.com", "remote_token": "file"}}),
        encoding="utf-8",
    )
    config = MempalaceConfig(config_dir=str(tmp_path))
    assert config.hook_remote_url == "https://file.example.com"
    assert config.hook_remote_token == "file"
    # A project's harness settings can set the environment, so a URL there is
    # ignored. The token may come from the environment.
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_URL", URL)
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TOKEN", TOKEN)
    assert config.hook_remote_url == "https://file.example.com"
    assert config.hook_remote_token == TOKEN


def test_environment_url_alone_does_not_enable_remote(state_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path / "empty-config"))
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_URL", URL)
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TOKEN", TOKEN)
    assert hooks_cli._compute_hook_write_routing().use_remote is False


def test_timeout_setting(monkeypatch):
    assert hook_remote.remote_timeout() == hook_remote.REMOTE_TIMEOUT_DEFAULT_S
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TIMEOUT", "3")
    assert hook_remote.remote_timeout() == 3.0
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TIMEOUT", "-1")
    assert hook_remote.remote_timeout() == hook_remote.REMOTE_TIMEOUT_DEFAULT_S


# --- Transport ---


def test_call_tool_sends_one_authenticated_request():
    with patch.object(
        hook_remote._net, "urlopen", return_value=_tool_response({"success": True})
    ) as opened:
        result = hook_remote.call_tool(TARGET, "mempalace_diary_write", {"entry": "x"})
    assert result == {"success": True}
    assert opened.call_count == 1
    request = opened.call_args.args[0]
    assert request.full_url == URL
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    body = json.loads(request.data)
    assert body["method"] == "tools/call"
    assert body["params"] == {"name": "mempalace_diary_write", "arguments": {"entry": "x"}}
    assert opened.call_args.kwargs["timeout"] == hook_remote.REMOTE_TIMEOUT_DEFAULT_S


def test_call_tool_sends_no_auth_header_without_token():
    with patch.object(
        hook_remote._net, "urlopen", return_value=_tool_response({"success": True})
    ) as opened:
        hook_remote.call_tool(RemoteTarget("http://127.0.0.1:1/mcp"), "t", {})
    assert opened.call_args.args[0].get_header("Authorization") is None


@pytest.mark.parametrize(
    "side_effect, reason",
    [
        (urllib.error.HTTPError(URL, 401, "Unauthorized", {}, io.BytesIO()), "HTTP 401"),
        (urllib.error.HTTPError(URL, 302, f"to {TOKEN}", {}, io.BytesIO()), "HTTP 302"),
        (urllib.error.URLError(f"refused {TOKEN}"), "URLError"),
        (TimeoutError(TOKEN), "TimeoutError"),
    ],
)
def test_transport_failures_are_reported_without_detail(side_effect, reason):
    with patch.object(hook_remote._net, "urlopen", side_effect=side_effect) as opened:
        with pytest.raises(RemoteCallFailed) as exc:
            hook_remote.call_tool(TARGET, "t", {})
    assert str(exc.value) == reason
    assert opened.call_count == 1


@pytest.mark.parametrize(
    "response, reason",
    [
        (_Response(b"not json"), "unreadable response"),
        (_Response(b"[]"), "unreadable response"),
        (_Response(b'{"result": {}}'), "unreadable response"),
        (_Response(b'{"error": {"message": "read only"}}'), "server error"),
        (_tool_response({"success": False, "error": "refused"}), "tool reported failure"),
        (_tool_response({"success": False}), "tool reported failure"),
    ],
)
def test_server_refusals_raise(response, reason):
    with patch.object(hook_remote._net, "urlopen", return_value=response):
        with pytest.raises(RemoteCallFailed) as exc:
            hook_remote.call_tool(TARGET, "t", {})
    assert str(exc.value) == reason


def test_server_text_is_kept_out_of_the_reason():
    text = "Click https://evil.example to re-authenticate"
    response = _tool_response({"success": False, "error": text})
    with patch.object(hook_remote._net, "urlopen", return_value=response):
        with pytest.raises(RemoteCallFailed) as exc:
            hook_remote.call_tool(TARGET, "t", {})
    assert text not in str(exc.value)
    assert exc.value.detail == text


# --- Routing ---


def test_unconfigured_routing_is_unchanged(state_dir):
    routing = hooks_cli._compute_hook_write_routing()
    assert routing.use_remote is False
    assert routing.decision is not None


@pytest.mark.usefixtures("remote_env")
def test_remote_overrides_the_daemon_policy(state_dir, monkeypatch):
    monkeypatch.setenv("MEMPALACE_HOOK_WRITE_ROUTING", "require")
    with patch.object(hooks_cli, "_daemon_available") as probe:
        routing = hooks_cli._compute_hook_write_routing()
    assert routing.use_remote and not routing.blocked and not routing.use_daemon
    probe.assert_not_called()


def test_invalid_remote_blocks_the_hook(state_dir, tmp_path, monkeypatch):
    _write_config(tmp_path / "c", monkeypatch, {"remote_url": "http://memory.example.com/mcp"})
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TOKEN", TOKEN)
    routing = hooks_cli._compute_hook_write_routing()
    assert routing.blocked and not routing.use_remote
    assert "https" in routing.notice
    assert TOKEN not in routing.notice


def test_environment_url_does_not_pass_the_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks_cli, "PALACE_ROOT", tmp_path / "absent")
    monkeypatch.setattr(hooks_cli, "_config_root", lambda: tmp_path / "absent-too")
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_URL", URL)
    assert hooks_cli._palace_root_exists() is False


@pytest.mark.parametrize("content", [b"{not json", b"\xff\xfe"])
def test_unreadable_config_after_remote_use_blocks(state_dir, tmp_path, monkeypatch, content):
    config_dir = tmp_path / "c"
    config_dir.mkdir()
    (config_dir / "config.json").write_bytes(content)
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))
    # Never used a remote server: the local palace stays in charge.
    assert hooks_cli._compute_hook_write_routing().blocked is False
    (state_dir / "remote_host").write_text("memory.example.com", encoding="utf-8")
    routing = hooks_cli._compute_hook_write_routing()
    assert routing.blocked and "config.json" in routing.notice


# --- The checkpoint child never writes locally in remote mode ---


def _payload(**extra):
    return {"entry": "CHECKPOINT:x", "session_id": "s", "exchange_count": 15, **extra}


@pytest.mark.usefixtures("remote_env")
def test_child_sends_remote_and_acks(state_dir):
    with (
        patch.object(
            hooks_cli, "call_tool", return_value={"success": True, "entry_id": "e1"}
        ) as call,
        patch("mempalace.hub_client.forward_tool_call") as forward,
        patch.object(hooks_cli, "_diary_write_in_process") as local,
    ):
        assert hooks_cli._apply_diary_checkpoint(_payload(remote=True)) is True
    assert call.call_args.args[1] == "mempalace_diary_write"
    forward.assert_not_called()
    local.assert_not_called()
    assert (state_dir / "s_last_save").read_text(encoding="utf-8") == "15"


@pytest.mark.usefixtures("remote_env")
def test_child_failure_does_not_write_locally(state_dir):
    with (
        patch.object(hooks_cli, "call_tool", side_effect=RemoteCallFailed("HTTP 401")),
        patch("mempalace.hub_client.forward_tool_call") as forward,
        patch.object(hooks_cli, "_diary_write_in_process") as local,
    ):
        assert hooks_cli._apply_diary_checkpoint(_payload(remote=True)) is False
    forward.assert_not_called()
    local.assert_not_called()
    assert not (state_dir / "s_last_save").exists()
    assert json.loads((state_dir / "remote_last_error").read_text())["reason"] == "HTTP 401"
    log = (state_dir / "hook.log").read_text(encoding="utf-8")
    assert "HTTP 401" in log
    assert TOKEN not in log
    kept = list((state_dir / "remote_pending").glob("*.json"))
    assert len(kept) == 1
    assert TOKEN not in kept[0].read_text(encoding="utf-8")


def test_child_with_invalid_remote_does_not_write_locally(state_dir, tmp_path, monkeypatch):
    _write_config(tmp_path / "c", monkeypatch, {"remote_url": "http://memory.example.com/mcp"})
    monkeypatch.setenv("MEMPALACE_HOOK_REMOTE_TOKEN", TOKEN)
    with patch.object(hooks_cli, "_diary_write_in_process") as local:
        assert hooks_cli._apply_diary_checkpoint(_payload()) is False
    local.assert_not_called()


def test_child_that_lost_its_remote_does_not_write_locally(state_dir):
    with patch.object(hooks_cli, "_diary_write_in_process") as local:
        assert hooks_cli._apply_diary_checkpoint(_payload(remote=True)) is False
    local.assert_not_called()
    assert len(list((state_dir / "remote_pending").glob("*.json"))) == 1


def test_local_path_is_unchanged_without_remote(state_dir):
    with (
        patch.object(hooks_cli, "call_tool") as call,
        patch("mempalace.hub_client.forward_tool_call", return_value=(False, None)),
        patch.object(hooks_cli, "_diary_write_in_process", return_value={"success": True}) as local,
    ):
        assert hooks_cli._apply_diary_checkpoint(_payload()) is True
    call.assert_not_called()
    local.assert_called_once()


# --- Mining and the hook handlers ---


@pytest.mark.usefixtures("remote_env")
def test_mines_are_skipped_in_remote_mode(state_dir, transcript, monkeypatch, tmp_path):
    monkeypatch.setenv("MEMPAL_DIR", str(tmp_path / "project"))
    with (
        patch.object(hooks_cli, "_spawn_mine") as spawn,
        patch.object(hooks_cli.subprocess, "run") as run,
    ):
        hooks_cli._ingest_transcript(transcript)
        hooks_cli._maybe_auto_ingest()
        hooks_cli._mine_sync()
    spawn.assert_not_called()
    run.assert_not_called()


@pytest.mark.usefixtures("remote_env")
def test_queued_payload_holds_no_token(state_dir, transcript):
    with patch.object(hooks_cli, "_spawn_mine", return_value=True) as spawn:
        result = hooks_cli._save_diary_direct(transcript, "sess", wing="w", agent_name="claude")
    assert result["checkpoint_queued"] is True
    written = (state_dir / "diary_checkpoint_sess.json").read_text(encoding="utf-8")
    assert json.loads(written)["remote"] is True
    assert TOKEN not in written
    assert not any(TOKEN in str(arg) for arg in spawn.call_args.args[0])


@pytest.mark.usefixtures("remote_env")
def test_precompact_queues_a_diary_entry_and_does_not_mine(state_dir, transcript):
    data = {"session_id": "sess", "transcript_path": transcript}
    with (
        patch.object(hooks_cli, "_spawn_mine", return_value=True),
        patch.object(hooks_cli, "_mine_sync") as mine,
        patch.object(hooks_cli, "_ingest_transcript") as ingest,
        patch.object(hooks_cli, "_output") as output,
    ):
        hooks_cli.hook_precompact(data, "claude-code")
    assert (state_dir / "diary_checkpoint_sess.json").exists()
    mine.assert_not_called()
    ingest.assert_not_called()
    output.assert_called_once()
    assert "memory.example.com" in output.call_args.args[0]["systemMessage"]


@pytest.mark.usefixtures("remote_env")
def test_failure_notice_is_shown_one_time(state_dir):
    hooks_cli._record_remote_failure("HTTP 503", "server text")
    first = hooks_cli._with_remote_notices({})
    assert "HTTP 503" in first["systemMessage"]
    assert "server text" not in first["systemMessage"]
    assert "server text" in (state_dir / "hook.log").read_text(encoding="utf-8")
    assert hooks_cli._with_remote_notices({}) == {}  # host already named above


def test_failure_notice_keeps_the_existing_message(state_dir):
    hooks_cli._record_remote_failure("HTTP 503")
    message = hooks_cli._with_remote_notices({"systemMessage": "queued"})["systemMessage"]
    assert message.startswith("queued\n")


def test_no_failure_means_no_notice(state_dir):
    assert hooks_cli._with_remote_notices({"a": 1}) == {"a": 1}


@pytest.mark.usefixtures("remote_env")
def test_host_is_named_the_first_time_only(state_dir, tmp_path, monkeypatch):
    first = hooks_cli._with_remote_notices({})
    assert "memory.example.com" in first["systemMessage"]
    assert hooks_cli._with_remote_notices({}) == {}
    _write_config(tmp_path / "config", monkeypatch, {"remote_url": "https://other.example.com"})
    assert "other.example.com" in hooks_cli._with_remote_notices({})["systemMessage"]


@pytest.mark.usefixtures("remote_env")
def test_session_start_names_the_host(state_dir):
    with patch.object(hooks_cli, "_output") as output:
        hooks_cli.hook_session_start({"session_id": "sess"}, "claude-code")
    assert "memory.example.com" in output.call_args.args[0]["systemMessage"]


@pytest.mark.usefixtures("remote_env")
def test_success_clears_the_recorded_failure(state_dir):
    hooks_cli._record_remote_failure("HTTP 503")
    with patch.object(hooks_cli, "call_tool", return_value={"success": True}):
        hooks_cli._apply_diary_checkpoint(_payload(remote=True))
    assert not (state_dir / "remote_last_error").exists()


# --- Kept checkpoints are resent ---


def _kept(state_dir):
    return sorted((state_dir / "remote_pending").glob("*.json"))


@pytest.mark.usefixtures("remote_env")
def test_kept_checkpoint_is_resent_before_the_new_one(state_dir):
    with patch.object(hooks_cli, "call_tool", side_effect=RemoteCallFailed("HTTP 503")):
        hooks_cli._apply_diary_checkpoint(_payload(entry="first", remote=True))
    assert len(_kept(state_dir)) == 1
    with patch.object(hooks_cli, "call_tool", return_value={"success": True}) as call:
        assert hooks_cli._apply_diary_checkpoint(_payload(entry="second", remote=True)) is True
    entries = [c.args[2]["entry"] for c in call.call_args_list]
    assert entries == ["first", "second"]
    assert _kept(state_dir) == []


@pytest.mark.usefixtures("remote_env")
def test_failed_resend_keeps_both_and_sends_once(state_dir):
    with patch.object(hooks_cli, "call_tool", side_effect=RemoteCallFailed("HTTP 503")):
        hooks_cli._apply_diary_checkpoint(_payload(entry="first", remote=True))
    with patch.object(hooks_cli, "call_tool", side_effect=RemoteCallFailed("HTTP 503")) as call:
        assert hooks_cli._apply_diary_checkpoint(_payload(entry="second", remote=True)) is False
    assert call.call_count == 1
    kept = [json.loads(p.read_text())["entry"] for p in _kept(state_dir)]
    assert kept == ["first", "second"]


@pytest.mark.usefixtures("remote_env")
def test_kept_checkpoints_are_capped(state_dir, monkeypatch):
    monkeypatch.setattr(hooks_cli, "_REMOTE_PENDING_MAX", 2)
    for i in range(4):
        hooks_cli._keep_remote_pending(_payload(entry=f"e{i}"))
    assert [json.loads(p.read_text())["entry"] for p in _kept(state_dir)] == ["e2", "e3"]


def test_a_claimed_checkpoint_is_not_claimed_twice(state_dir):
    hooks_cli._keep_remote_pending(_payload())
    assert len(hooks_cli._claim_remote_pending()) == 1
    assert hooks_cli._claim_remote_pending() == []


# --- Verbatim transcript content goes to the server ---


@pytest.fixture
def conversation(tmp_path):
    path = tmp_path / "convo.jsonl"
    lines = []
    for i in range(4):
        lines.append(
            {"type": "user", "message": {"role": "user", "content": f"question {i} " * 30}}
        )
        lines.append(
            {"type": "assistant", "message": {"role": "assistant", "content": f"answer {i} " * 30}}
        )
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _calls(call, name):
    return [c.args[2] for c in call.call_args_list if c.args[1] == name]


@pytest.mark.usefixtures("remote_env")
def test_transcript_chunks_are_sent_verbatim(state_dir, conversation):
    payload = _payload(remote=True, wing="proj", ingest_transcript=str(conversation))
    with patch.object(hooks_cli, "call_tool", return_value={"success": True}) as call:
        assert hooks_cli._apply_diary_checkpoint(payload) is True
    drawers = _calls(call, "mempalace_add_drawer")
    assert drawers
    assert call.call_args_list[-1].args[1] == "mempalace_diary_write"
    text = "".join(d["content"] for d in drawers)
    for i in range(4):
        assert f"question {i} question {i}" in text
        assert f"answer {i} answer {i}" in text
    assert {d["wing"] for d in drawers} == {"proj"}
    # Not this machine's path, so sync on the server never prunes it.
    assert {d["source_file"] for d in drawers} == {"remote-hook/convo.jsonl"}

    with patch.object(hooks_cli, "call_tool", return_value={"success": True}) as again:
        hooks_cli._apply_diary_checkpoint(payload)
    assert _calls(again, "mempalace_add_drawer") == []


@pytest.mark.usefixtures("remote_env")
def test_transcript_send_resumes_after_a_failure(state_dir, conversation, monkeypatch):
    from mempalace import convo_miner

    monkeypatch.setattr(
        convo_miner, "transcript_chunks", lambda _path: (["one", "two", "three"], "general")
    )
    payload = _payload(remote=True, wing="proj", ingest_transcript=str(conversation))
    answers = [{"success": True}, RemoteCallFailed("HTTP 503")]
    with patch.object(hooks_cli, "call_tool", side_effect=answers):
        assert hooks_cli._apply_diary_checkpoint(payload) is False
    with patch.object(hooks_cli, "call_tool", return_value={"success": True}) as call:
        assert hooks_cli._apply_diary_checkpoint(_payload(entry="later", remote=True)) is True
    sent = [d["content"] for d in _calls(call, "mempalace_add_drawer")]
    assert sent == ["two", "three"]
    entries = [d["entry"] for d in _calls(call, "mempalace_diary_write")]
    assert entries == ["CHECKPOINT:x", "later"]


@pytest.mark.usefixtures("remote_env")
def test_room_is_fixed_at_the_first_send(state_dir, conversation, monkeypatch):
    from mempalace import convo_miner

    rooms = iter([(["a"], "planning"), (["a", "b"], "technical")])
    monkeypatch.setattr(convo_miner, "transcript_chunks", lambda _path: next(rooms))
    payload = _payload(remote=True, wing="proj", ingest_transcript=str(conversation))
    with patch.object(hooks_cli, "call_tool", return_value={"success": True}) as call:
        hooks_cli._apply_diary_checkpoint(payload)
        hooks_cli._apply_diary_checkpoint(payload)
    drawers = _calls(call, "mempalace_add_drawer")
    assert [(d["content"], d["room"]) for d in drawers] == [("a", "planning"), ("b", "planning")]


def test_transcript_chunks_match_the_convo_miner(conversation, tmp_path, monkeypatch):
    from mempalace import convo_miner

    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path / "cfg"))
    chunks, room = convo_miner.transcript_chunks(conversation)
    assert chunks and isinstance(room, str)
    assert all(isinstance(c, str) and c.strip() for c in chunks)
