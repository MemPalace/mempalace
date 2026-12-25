"""A session's last turns survive a busy, failed or killed hook child.

Nothing runs after a session's last hook, so work its detached child could not
do stays on disk: the running mine starts one more, or a later hook picks it up.
"""

import contextlib
import io
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from mempalace import cli, hooks_cli, hub_client, mcp_server, miner, palace
from mempalace.daemon import LOCK_REFUSAL_ERROR_CLASS

DEAD_PID = "999999999 1"


@pytest.fixture(autouse=True)
def spawned(monkeypatch, tmp_path):
    """Isolated hook state; children are recorded instead of started."""
    state = tmp_path / ".mempalace" / "hook_state"
    state.mkdir(parents=True)
    monkeypatch.setattr(hooks_cli, "PALACE_ROOT", state.parent)
    monkeypatch.setattr(hooks_cli, "STATE_DIR", state)
    monkeypatch.setattr(hooks_cli, "_MINE_PID_DIR", state / "mine_pids")
    monkeypatch.setattr(hooks_cli, "_noted_mine_request", None)
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "palace"))
    monkeypatch.delenv("MEMPAL_DIR", raising=False)
    monkeypatch.setattr(hooks_cli, "_output", lambda _data: None)
    # The watchdog is a process of its own; the slot release is what matters here.
    monkeypatch.setattr(
        miner,
        "_arm_hook_mine_exit_watchdog",
        lambda exit_code=0: miner._cleanup_mine_pid_file(),
    )
    children = []

    def popen(cmd, **kwargs):
        children.append(SimpleNamespace(cmd=list(cmd), env=kwargs["env"]))
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(hooks_cli.subprocess, "Popen", popen)
    return children


def _transcript(tmp_path, name, turns=3):
    path = tmp_path / f"{name}.jsonl"
    path.write_text("", encoding="utf-8")
    _add_turns(path, *(f"{name} turn {i}" for i in range(turns)))
    return path


def _add_turns(path, *texts):
    with open(path, "a", encoding="utf-8") as handle:
        for text in texts:
            row = {"type": "user", "message": {"role": "user", "content": text}}
            handle.write(json.dumps(row) + "\n")


def _run_mine(monkeypatch, child, mine):
    """Run a recorded mine child in this process, with ``mine`` as the miner."""
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", child.env["MEMPALACE_MINE_PID_FILE"])
    monkeypatch.setattr(hooks_cli, "_noted_mine_request", None)
    monkeypatch.setattr(sys, "argv", ["mempalace", *child.cmd[child.cmd.index("mine") :]])
    monkeypatch.setattr(cli, "cmd_mine", mine)
    with contextlib.suppress(SystemExit):
        cli.main()


def _kill(child):
    """What a killed child leaves behind: its slot, held by a dead process."""
    with open(child.env["MEMPALACE_MINE_PID_FILE"], "w", encoding="ascii") as handle:
        handle.write(DEAD_PID)


def _run_hook(monkeypatch, name="session-start", **data):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "other", **data})))
    hooks_cli.run_hook(name, "claude-code")


def _requests():
    return sorted(hooks_cli._MINE_PID_DIR.glob("*.request"))


def _payloads():
    return sorted(hooks_cli.STATE_DIR.glob("diary_checkpoint_*.json"))


def _tried_long_ago(path):
    past = time.time() - 24 * 3600
    os.utime(path, (past, past))


def _log():
    return (hooks_cli.STATE_DIR / "hook.log").read_text(encoding="utf-8")


# --- transcript mines ---


def test_turns_added_during_a_mine_are_mined_once_it_ends(tmp_path, monkeypatch, spawned):
    transcript = _transcript(tmp_path, "s")
    seen = []

    def mine(args):
        seen.append(transcript.read_text(encoding="utf-8"))
        if len(seen) == 1:
            _add_turns(transcript, "the last words")
            # Two hooks fire while this mine runs. Its slot is taken.
            hooks_cli._ingest_transcript(str(transcript))
            hooks_cli._ingest_transcript(str(transcript))
            assert len(spawned) == 1

    hooks_cli._ingest_transcript(str(transcript))
    _run_mine(monkeypatch, spawned[0], mine)

    # Exactly one more, for the same transcript.
    assert len(spawned) == 2
    assert spawned[1].cmd == spawned[0].cmd
    _run_mine(monkeypatch, spawned[1], mine)
    assert "the last words" not in seen[0]
    assert "the last words" in seen[1]
    assert len(spawned) == 2
    assert _requests() == []


def test_a_mine_without_newer_turns_starts_nothing(tmp_path, monkeypatch, spawned):
    hooks_cli._ingest_transcript(str(_transcript(tmp_path, "s")))
    _run_mine(monkeypatch, spawned[0], lambda args: None)
    assert len(spawned) == 1
    assert _requests() == []


def test_two_sessions_do_not_share_a_follow_up(tmp_path, monkeypatch, spawned):
    first, second = _transcript(tmp_path, "one"), _transcript(tmp_path, "two")
    hooks_cli._ingest_transcript(str(first))
    hooks_cli._ingest_transcript(str(second))
    assert len(spawned) == 2

    _run_mine(monkeypatch, spawned[1], lambda args: hooks_cli._ingest_transcript(str(second)))
    assert ["two.jsonl" in " ".join(child.cmd) for child in spawned] == [False, True, True]
    _run_mine(monkeypatch, spawned[0], lambda args: None)
    assert len(spawned) == 3
    # The second session's follow-up still has its request to serve.
    assert len(_requests()) == 1


def test_a_killed_mine_is_started_again_by_the_next_hook(tmp_path, monkeypatch, spawned):
    transcript = _transcript(tmp_path, "s")
    hooks_cli._ingest_transcript(str(transcript))

    _run_hook(monkeypatch)
    assert len(spawned) == 1, "the mine is still running"

    _kill(spawned[0])
    _run_hook(monkeypatch)
    assert len(spawned) == 2
    assert spawned[1].cmd == spawned[0].cmd
    _run_mine(monkeypatch, spawned[1], lambda args: None)
    assert _requests() == []


def test_a_failed_mine_is_retried_later_and_never_in_a_loop(tmp_path, monkeypatch, spawned):
    def refuse(args):
        sys.exit(1)

    hooks_cli._ingest_transcript(str(_transcript(tmp_path, "s")))
    _run_mine(monkeypatch, spawned[0], refuse)
    assert len(spawned) == 1, "a failed mine must not start itself again"
    [request] = _requests()

    _run_hook(monkeypatch)
    assert len(spawned) == 2
    _run_mine(monkeypatch, spawned[1], refuse)
    _run_hook(monkeypatch)
    assert len(spawned) == 2, "the next retry waits"

    _tried_long_ago(request)
    _run_hook(monkeypatch)
    assert len(spawned) == 3


def test_a_mine_that_waited_for_the_lock_serves_the_requests_made_meanwhile(
    tmp_path, monkeypatch, spawned
):
    transcript = _transcript(tmp_path, "s")
    attempts = []

    @contextlib.contextmanager
    def lock(_palace_path):
        attempts.append(1)
        if len(attempts) == 1:
            raise palace.MineAlreadyRunning("busy")
        yield

    def mine(args):
        with contextlib.ExitStack() as stack:
            hooks_cli.hold_palace_lock_for_hook_mine(stack, "p", str(transcript), "convos")

    monkeypatch.setattr(palace, "mine_palace_lock", lock)
    monkeypatch.setattr(
        hooks_cli.time, "sleep", lambda _s: hooks_cli._ingest_transcript(str(transcript))
    )
    hooks_cli._ingest_transcript(str(transcript))
    _run_mine(monkeypatch, spawned[0], mine)
    assert len(attempts) == 2
    assert len(spawned) == 1
    assert _requests() == []


@pytest.mark.skipif(os.name != "nt", reason="only Windows venvs start Python through a launcher")
def test_the_slot_of_a_venv_launcher_is_released(tmp_path, monkeypatch):
    slot = tmp_path / "slot.pid"
    slot.write_text(f"{os.getppid()} {int(time.time())}")
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", str(slot))
    miner._cleanup_mine_pid_file()
    assert not slot.exists()


# --- diary checkpoints ---


@pytest.fixture
def diary(monkeypatch):
    """A diary that refuses writes until ``open`` is set, and no hub."""
    fake = SimpleNamespace(open=False, filed=[])

    def write(**kwargs):
        if not fake.open:
            return {"success": False, "error": "busy", "error_class": LOCK_REFUSAL_ERROR_CLASS}
        fake.filed.append(kwargs)
        return {"success": True, "entry_id": "e1"}

    monkeypatch.setattr(mcp_server, "tool_diary_write", write)
    monkeypatch.setattr(mcp_server, "_acquire_mcp_writer_lock", lambda: (True, ""))
    monkeypatch.setattr(mcp_server, "_release_mcp_writer_lock", lambda: None)
    monkeypatch.setattr(hooks_cli, "_DIARY_LOCK_RETRY_DELAYS", ())
    monkeypatch.setattr(hub_client, "forward_tool_call", lambda *a, **kw: (False, None))
    return fake


def _run_checkpoint(monkeypatch, child):
    monkeypatch.setenv("MEMPALACE_MINE_PID_FILE", child.env["MEMPALACE_MINE_PID_FILE"])
    hooks_cli.run_detached_diary_checkpoint(child.cmd[-1])


def _end_session(monkeypatch, transcript, session_id="s"):
    _run_hook(monkeypatch, "session-end", session_id=session_id, transcript_path=str(transcript))


def test_a_refused_session_end_checkpoint_is_filed_once_by_a_later_hook(
    tmp_path, monkeypatch, spawned, diary
):
    _end_session(monkeypatch, _transcript(tmp_path, "s"))
    _run_checkpoint(monkeypatch, spawned[0])
    [payload] = _payloads()
    entry = json.loads(payload.read_text(encoding="utf-8"))["entry"]
    assert "s turn 2" in entry
    assert "mine" in spawned[1].cmd, "the transcript mine still starts"

    diary.open = True
    _run_hook(monkeypatch)
    assert spawned[2].cmd == spawned[0].cmd
    _run_checkpoint(monkeypatch, spawned[2])
    assert [write["entry"] for write in diary.filed] == [entry]
    assert _payloads() == []

    _run_hook(monkeypatch)
    assert len(diary.filed) == 1


def test_a_retry_reuses_the_key_of_the_first_attempt(tmp_path, monkeypatch, spawned, diary):
    """A child can die after filing and before it removes the payload."""
    diary.open = True
    _end_session(monkeypatch, _transcript(tmp_path, "s"))
    [payload] = _payloads()
    before = payload.read_text(encoding="utf-8")
    _run_checkpoint(monkeypatch, spawned[0])
    payload.write_text(before, encoding="utf-8")

    _run_hook(monkeypatch)
    resumed = [c for c in spawned[1:] if "run_detached_diary_checkpoint" in " ".join(c.cmd)]
    _run_checkpoint(monkeypatch, resumed[0])
    keys = [write["idempotency_key"] for write in diary.filed]
    assert len(keys) == 2 and keys[0] and keys[0] == keys[1]


@pytest.mark.parametrize("routes", [("hub", "hub"), ("here", "hub"), ("hub", "here")])
def test_a_retry_through_the_other_writer_files_nothing_new(
    tmp_path, monkeypatch, spawned, collection, routes
):
    """The same crash, with a hub serving the palace for one attempt or both."""
    served = iter(routes)

    def forward(_palace_path, name, arguments, **_kwargs):
        if next(served) == "here":
            return False, None
        refusal, result = mcp_server.call_tool(1, {"name": name, "arguments": arguments})
        assert refusal is None, refusal
        return True, result

    monkeypatch.setattr(hub_client, "forward_tool_call", forward)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda **_kw: collection)
    monkeypatch.setattr(mcp_server, "_mcp_tool_preflight_refusal", lambda *_a: None)
    monkeypatch.setattr(mcp_server, "_acquire_mcp_writer_lock", lambda: (True, ""))
    monkeypatch.setattr(mcp_server, "_release_mcp_writer_lock", lambda: None)
    _end_session(monkeypatch, _transcript(tmp_path, "s"))
    [payload] = _payloads()
    before = payload.read_text(encoding="utf-8")
    _run_checkpoint(monkeypatch, spawned[0])
    filed = collection.get()
    assert filed["ids"]
    payload.write_text(before, encoding="utf-8")

    _run_checkpoint(monkeypatch, spawned[0])
    assert next(served, None) is None, "both attempts ran"
    assert collection.get() == filed
    assert _payloads() == []


def test_a_hub_that_does_not_know_the_key_still_files_the_checkpoint(
    tmp_path, monkeypatch, spawned, diary
):
    calls = []

    def older_hub(_palace_path, name, arguments, **_kwargs):
        calls.append(arguments)
        if "idempotency_key" in arguments:
            error = f"Unknown parameter 'idempotency_key' for tool {name}"
            return True, {"success": False, "error": error}
        return True, {"success": True, "entry_id": "e1"}

    monkeypatch.setattr(hub_client, "forward_tool_call", older_hub)
    _end_session(monkeypatch, _transcript(tmp_path, "s"))
    _run_checkpoint(monkeypatch, spawned[0])
    assert len(calls) == 2 and calls[1]["entry"] == calls[0]["entry"]
    assert _payloads() == []


def test_a_checkpoint_the_hub_never_answered_is_not_sent_twice(
    tmp_path, monkeypatch, spawned, diary
):
    monkeypatch.setattr(hub_client, "forward_tool_call", lambda *a, **kw: (True, None))
    _end_session(monkeypatch, _transcript(tmp_path, "s"))
    _run_checkpoint(monkeypatch, spawned[0])
    assert _payloads() == []
    assert "did not report back" in _log()


def test_session_end_during_a_stop_checkpoint_keeps_its_own_payload(
    tmp_path, monkeypatch, spawned, diary
):
    transcript = _transcript(tmp_path, "s", turns=hooks_cli.SAVE_INTERVAL)
    _run_hook(monkeypatch, "stop", session_id="s", transcript_path=str(transcript))
    _add_turns(transcript, "the last words")
    _end_session(monkeypatch, transcript)

    assert len(spawned) == 2
    stop, end = (json.loads(open(c.cmd[-1], encoding="utf-8").read()) for c in spawned)
    assert "the last words" not in stop["entry"]
    assert "the last words" in end["entry"]
    assert len(_payloads()) == 2


# --- limits ---


@pytest.mark.parametrize(
    "change",
    [{"attempts": hooks_cli._UNFINISHED_MAX_ATTEMPTS}, {"queued_at": 1.0}],
    ids=["too many attempts", "too old"],
)
def test_retries_end_and_say_so(tmp_path, monkeypatch, spawned, diary, change):
    _end_session(monkeypatch, _transcript(tmp_path, "s"))
    _run_checkpoint(monkeypatch, spawned[0])
    started = len(spawned)
    for path in [*_payloads(), *_requests()]:
        _kill(spawned[1])
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, **change}), encoding="utf-8")
        _tried_long_ago(path)

    _run_hook(monkeypatch)
    assert len(spawned) == started
    assert _payloads() == _requests() == []
    assert "Giving up on diary_checkpoint_s:" in _log()
    assert "Giving up on transcript ingest of s.jsonl:" in _log()


def test_work_for_another_palace_is_left_alone(tmp_path, monkeypatch, spawned):
    hooks_cli._ingest_transcript(str(_transcript(tmp_path, "s")))
    _kill(spawned[0])
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "other"))
    _run_hook(monkeypatch)
    assert len(spawned) == 1
    assert len(_requests()) == 1


def test_a_hook_starts_a_bounded_number_of_children(tmp_path, monkeypatch, spawned):
    for name in "abcd":
        hooks_cli._ingest_transcript(str(_transcript(tmp_path, name)))
    for child in list(spawned):
        _kill(child)
    _run_hook(monkeypatch)
    assert len(spawned) == 4 + hooks_cli._UNFINISHED_PER_HOOK


def test_a_disabled_or_unreadable_state_never_breaks_the_hook(tmp_path, monkeypatch, spawned):
    hooks_cli._ingest_transcript(str(_transcript(tmp_path, "s")))
    _kill(spawned[0])
    (hooks_cli.STATE_DIR / "diary_checkpoint_x.json").write_text("not json", encoding="utf-8")
    (hooks_cli._MINE_PID_DIR / "mine_0.request").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_HOOKS_AUTO_SAVE", "false")
    _run_hook(monkeypatch)
    assert len(spawned) == 1

    monkeypatch.delenv("MEMPALACE_HOOKS_AUTO_SAVE")
    _run_hook(monkeypatch)
    assert len(spawned) == 2
