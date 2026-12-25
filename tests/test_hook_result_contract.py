"""Daemon completion must prove success before acknowledging a hook write."""

import json
from types import SimpleNamespace

import pytest

from mempalace import daemon, hooks_cli, hub_client, service

INVALID_RESULTS = [
    None,
    [],
    "bad",
    {},
    {"success": "false"},
    {"success": 1},
    {"success": None},
    {"success": False, "exit_code": 0},
]


@pytest.fixture
def hook_context(monkeypatch, tmp_path):
    monkeypatch.setattr(hooks_cli, "STATE_DIR", tmp_path)
    monkeypatch.setattr(
        hooks_cli,
        "_current_hook_write_routing",
        lambda: SimpleNamespace(blocked=False, use_daemon=True),
    )
    logs = []
    monkeypatch.setattr(hooks_cli, "_log", logs.append)
    monkeypatch.setattr(hooks_cli, "_spawn_mine", lambda *a, **kw: pytest.fail("direct retry"))
    monkeypatch.setattr(
        hooks_cli.subprocess, "run", lambda *a, **kw: pytest.fail("direct sync retry")
    )
    monkeypatch.setattr(
        hooks_cli, "_queue_diary_checkpoint", lambda *a, **kw: pytest.fail("direct diary retry")
    )
    return logs


def test_transcript_wing_dedupe_preserves_both_real_queue_payloads(
    monkeypatch, tmp_path, hook_context
):
    transcript = tmp_path / "quoted transcript.jsonl"
    transcript.write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(hooks_cli, "_validate_transcript_path", lambda p: transcript)
    monkeypatch.setattr(hooks_cli, "MempalaceConfig", lambda: None)
    queue = daemon.QueueStore(tmp_path / "jobs.sqlite")
    submitted = []

    def submit(kind, payload, **options):
        assert options["wait"] is False
        job = queue.enqueue(kind, payload, dedupe_key=options["dedupe_key"])
        submitted.append(job)
        return daemon.job_to_dict(job)

    monkeypatch.setattr(hooks_cli, "_submit_daemon_job", submit)
    for wing in ["first:wing", "second:wing", "first:wing"]:
        monkeypatch.setattr(hooks_cli, "_project_wing", lambda p, w=wing: w)
        hooks_cli._ingest_transcript(str(transcript))
    assert submitted[0].id != submitted[1].id
    assert submitted[0].id == submitted[2].id
    assert [job.payload["wing"] for job in submitted] == ["first:wing", "second:wing", "first:wing"]
    assert all(job.payload["source"] == str(transcript) for job in submitted)
    assert hooks_cli._daemon_mine_dedupe_key(str(transcript), "convos") == (
        f"hook:mine:convos:{transcript.resolve()}"
    )
    assert hooks_cli._daemon_mine_dedupe_key(str(transcript), "convos", "") == (
        hooks_cli._daemon_mine_dedupe_key(str(transcript), "convos")
    )


@pytest.mark.parametrize("result", [*INVALID_RESULTS, {"success": True}])
def test_sync_mine_refuses_malformed_completion_without_direct_retry(
    monkeypatch, tmp_path, hook_context, result
):
    logs = hook_context
    monkeypatch.setattr(hooks_cli, "_get_mine_targets", lambda: [(str(tmp_path), "projects")])
    calls = []

    def submit(*args, **kwargs):
        calls.append((args, kwargs))
        return {"state": "succeeded", "result": result}

    monkeypatch.setattr(hooks_cli, "_submit_daemon_job", submit)
    hooks_cli._mine_sync()
    assert len(calls) == 1
    assert calls[0][1]["timeout"] == 60
    assert not any("submission failed" in line for line in logs)
    good = isinstance(result, dict) and result.get("success") is True
    assert any("Daemon sync mine failed:" in line for line in logs) is not good


@pytest.mark.parametrize("result", [*INVALID_RESULTS, {"success": True, "entry_id": "entry"}])
def test_daemon_checkpoint_only_acknowledges_boolean_success(
    monkeypatch, tmp_path, hook_context, result
):
    monkeypatch.setattr(hooks_cli, "_extract_recent_messages", lambda p: ["remember this"])
    calls = []

    def submit(*args, **kwargs):
        calls.append((args, kwargs))
        return {"state": "succeeded", "result": result}

    monkeypatch.setattr(hooks_cli, "_submit_daemon_job", submit)
    ack = tmp_path / "last_checkpoint"
    ack.write_text("previous", encoding="utf-8")
    out = hooks_cli._save_diary_direct("unused", "session", wing="first", agent_name="claude")
    good = isinstance(result, dict) and result.get("success") is True
    assert len(calls) == 1
    assert out["drawers_filed"] == int(good)
    if good:
        assert json.loads(ack.read_text())["msgs"] == 1
    else:
        assert ack.read_text() == "previous"


@pytest.mark.parametrize("result", [*INVALID_RESULTS, {"success": True, "entry_id": "entry"}])
def test_hub_checkpoint_preserves_save_markers_on_unproved_success(
    monkeypatch, tmp_path, hook_context, result
):
    monkeypatch.setattr(
        hooks_cli, "MempalaceConfig", lambda: SimpleNamespace(palace_path=str(tmp_path))
    )
    monkeypatch.setattr(hub_client, "forward_tool_call", lambda *a, **kw: (True, result))
    monkeypatch.setattr(
        hooks_cli, "_diary_write_in_process", lambda *a: pytest.fail("uncertain replay")
    )
    ack = tmp_path / "last_checkpoint"
    saved = tmp_path / "session_last_save"
    ack.write_text("previous", encoding="utf-8")
    saved.write_text("7", encoding="utf-8")
    out = hooks_cli._apply_diary_checkpoint(
        {"entry": "entry", "session_id": "session", "messages_folded": 2, "exchange_count": 9}
    )
    good = isinstance(result, dict) and result.get("success") is True
    # None: the hub gave no answer, so the entry must not be sent again.
    assert out is (None if result is None else good)
    if good:
        assert json.loads(ack.read_text())["msgs"] == 2
        assert saved.read_text() == "9"
    else:
        assert ack.read_text() == "previous"
        assert saved.read_text() == "7"


@pytest.mark.parametrize("result", INVALID_RESULTS)
def test_job_result_requires_explicit_boolean_success(result):
    assert service.print_job_result(result) != 0


@pytest.mark.parametrize(
    "result, expected",
    [
        ({"success": True}, 0),
        ({"success": True, "exit_code": 2}, 2),
        ({"success": False, "exit_code": 3}, 3),
        ({"success": True, "exit_code": "bad"}, 1),
        ({"success": True, "exit_code": float("inf")}, 1),
    ],
)
def test_explicit_success_and_exit_code_controls(result, expected):
    assert service.print_job_result(result) == expected


@pytest.mark.parametrize(
    "tool_result",
    [
        {"error": "palace backend mismatch"},
        {"success": "false", "error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
        {"error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
        None,
        {"success": True, "entry_id": "entry"},
    ],
)
def test_actual_diary_job_result_reaches_hook_without_invented_success(
    monkeypatch, tmp_path, hook_context, tool_result
):
    from mempalace import mcp_server

    tool_calls = []

    def tool(**kwargs):
        tool_calls.append(kwargs)
        return tool_result

    monkeypatch.setattr(mcp_server, "tool_diary_write", tool)
    monkeypatch.setattr(hooks_cli, "_extract_recent_messages", lambda p: ["remember"])
    jobs = []

    def submit(kind, payload, **options):
        # Keep the real run_diary_write and execute_job defaults in this path.
        result = service.execute_job(kind, payload)
        state = "succeeded" if bool(result.get("success", True)) else "failed"
        jobs.append({"state": state, "result": result})
        return jobs[-1]

    monkeypatch.setattr(hooks_cli, "_submit_daemon_job", submit)
    ack = tmp_path / "last_checkpoint"
    ack.write_text("previous", encoding="utf-8")
    out = hooks_cli._save_diary_direct("unused", "session", agent_name="claude")
    good = isinstance(tool_result, dict) and tool_result.get("success") is True
    assert len(tool_calls) == len(jobs) == 1
    assert out["drawers_filed"] == int(good)
    assert jobs[0]["result"]["success"] is good
    if good:
        assert json.loads(ack.read_text())["msgs"] == 1
    else:
        assert ack.read_text() == "previous"
        assert jobs[0]["result"].get("error_class") != daemon.LOCK_REFUSAL_ERROR_CLASS
        if isinstance(tool_result, dict) and "error" in tool_result:
            assert jobs[0]["result"]["error"] == tool_result["error"]


@pytest.mark.parametrize(
    "response",
    [
        {"success": "false", "error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
        {"success": 1, "error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
        {"error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
        {"success": False, "error_class": daemon.LOCK_REFUSAL_ERROR_CLASS},
    ],
)
def test_only_explicit_lock_refusal_can_retry_checkpoint(
    monkeypatch, tmp_path, hook_context, response
):
    monkeypatch.setattr(
        hooks_cli, "MempalaceConfig", lambda: SimpleNamespace(palace_path=str(tmp_path))
    )
    monkeypatch.setattr(hub_client, "forward_tool_call", lambda *a, **kw: (False, None))
    # This test calls the real in-process loop through the checkpoint consumer.
    monkeypatch.setattr(hooks_cli, "_DIARY_LOCK_RETRY_DELAYS", (0,))
    calls = []

    def write(*args, **kwargs):
        calls.append(kwargs)
        return response if len(calls) == 1 else {"success": True, "entry_id": "entry"}

    monkeypatch.setattr(hooks_cli, "_diary_write_locked", write)
    ack = tmp_path / "last_checkpoint"
    saved = tmp_path / "session_last_save"
    ack.write_text("previous", encoding="utf-8")
    saved.write_text("7", encoding="utf-8")
    out = hooks_cli._apply_diary_checkpoint(
        {"entry": "entry", "session_id": "session", "messages_folded": 1, "exchange_count": 9}
    )
    genuine_refusal = response.get("success") is False
    assert len(calls) == (2 if genuine_refusal else 1)
    assert out is genuine_refusal
    if genuine_refusal:
        assert saved.read_text() == "9"
    else:
        assert ack.read_text() == "previous"
        assert saved.read_text() == "7"


@pytest.mark.parametrize("code", [256, -1, None, False, "", "0", 0.0])
@pytest.mark.parametrize("success", [False, True])
def test_invalid_exit_status_never_becomes_shell_success(code, success):
    assert service.print_job_result({"success": success, "exit_code": code}) == 1


@pytest.mark.parametrize("action", ["submit", "wait"])
@pytest.mark.parametrize(
    "result",
    [
        None,
        {},
        {"success": False, "stderr": "native boom\n"},
        {"success": False, "error": "native boom"},
    ],
)
def test_actual_cli_keeps_terminal_job_error_once(monkeypatch, tmp_path, capsys, action, result):
    import sys

    from mempalace import cli

    job = {"id": "failed", "state": "failed", "result": result, "error": {"message": "native boom"}}
    monkeypatch.setattr(daemon, "submit_job", lambda *a, **kw: job)
    monkeypatch.setattr(
        daemon, "get_client_if_running", lambda *a, **kw: SimpleNamespace(wait=lambda *a, **kw: job)
    )
    monkeypatch.setattr(cli, "_forward_mine_to_hub", lambda *a, **kw: pytest.fail("direct retry"))
    monkeypatch.setattr(cli, "_exit_on_misspelled_embedding_model", lambda: None)
    argv = (
        ["mine", str(tmp_path), "--daemon"] if action == "submit" else ["daemon", "wait", "failed"]
    )
    monkeypatch.setattr(sys, "argv", ["mempalace", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert capsys.readouterr().err.count("native boom") == 1
