"""A Codex session that ended without a save is mined at a later session start.

Stop saves every 15 prompts. A shorter session, or the end of a longer one, was
never saved when Codex was killed or runs no SessionEnd hook.
"""

import json
import os
import subprocess
import time

import pytest

from mempalace import hooks_cli

DAY = 24 * 3600


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """A palace root, an empty Codex home, and a mine that records its transcript."""
    root = tmp_path / ".mempalace"
    state_dir = root / "hook_state"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(hooks_cli, "PALACE_ROOT", root)
    monkeypatch.setattr(hooks_cli, "STATE_DIR", state_dir)
    monkeypatch.setattr(hooks_cli, "_MINE_PID_DIR", state_dir / "mine_pids")
    monkeypatch.setattr(hooks_cli, "_state_dir_initialized", False)
    monkeypatch.setattr(hooks_cli, "_output", lambda data: None)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv("MEMPALACE_HOOKS_AUTO_SAVE", raising=False)
    return Codex(tmp_path / "codex" / "sessions", monkeypatch)


class Codex:
    def __init__(self, sessions, monkeypatch):
        self.sessions = sessions
        self.children = []
        self.mined = []
        self.exit_code = 0
        self.during_mine = lambda path: None
        monkeypatch.setattr(hooks_cli, "_spawn_mine", lambda cmd: self.children.append(cmd) or True)
        monkeypatch.setattr(hooks_cli.subprocess, "run", self._run)

    def _run(self, cmd, **kwargs):
        args = cmd[cmd.index("mine") :]
        assert args[2:] == ["--mode", "convos", "--wing", "reactor"]
        assert os.path.isfile(kwargs["env"]["MEMPALACE_MINE_PID_FILE"])
        self.mined.append(os.path.basename(args[1]).split("-", 1)[1][: -len(".jsonl")])
        self.during_mine(args[1])
        return subprocess.CompletedProcess(cmd, self.exit_code)

    def start(self, session_id, harness="codex"):
        """Run the session-start hook, then each child it started; return what they mined."""
        self.children.clear()
        self.mined = []
        hooks_cli.hook_session_start({"session_id": session_id, "transcript_path": None}, harness)
        for cmd in self.children:
            hooks_cli.run_catch_up(cmd[-1])
        return self.mined

    def transcript(self, session_id, prompts=3, age=0, source="cli"):
        path = self.sessions / "2026" / "12" / "25" / f"rollout-{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = {"id": session_id, "cwd": "/home/u/reactor", "source": source}
        records = [{"type": "session_meta", "payload": meta}]
        for i in range(prompts):
            for kind in ("user_message", "agent_message"):
                records.append(
                    {"type": "event_msg", "payload": {"type": kind, "message": f"{kind} {i}"}}
                )
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        stamp = time.time() + 1 - age
        os.utime(path, (stamp, stamp))
        return path


def test_short_session_is_saved_when_the_next_one_starts(codex):
    assert codex.start("one") == []
    codex.transcript("one")
    codex.transcript("two", prompts=0)
    assert codex.start("two") == ["one"]


def test_a_transcript_is_mined_once_until_it_changes(codex):
    codex.start("one")
    codex.transcript("one")
    assert codex.start("two") == ["one"]
    assert codex.start("three") == []
    codex.transcript("one", prompts=4)
    assert codex.start("four") == ["one"]


def test_turns_added_during_the_mine_are_mined_at_the_next_start(codex):
    codex.start("one")
    codex.transcript("one")
    codex.during_mine = lambda path: codex.transcript("one", prompts=4)
    assert codex.start("two") == ["one"]
    codex.during_mine = lambda path: None
    assert codex.start("three") == ["one"]
    assert codex.start("four") == []


def test_a_failing_mine_is_tried_three_times(codex):
    codex.start("one")
    codex.transcript("one")
    codex.exit_code = 1
    assert [codex.start(f"s{i}") for i in range(4)] == [["one"], ["one"], ["one"], []]
    log = (hooks_cli.STATE_DIR / "hook.log").read_text(encoding="utf-8")
    assert log.count("giving up until it changes") == 1
    codex.transcript("one", prompts=4)
    codex.exit_code = 0
    assert codex.start("last") == ["one"]


def test_sessions_older_than_the_first_start_are_left_alone(codex):
    codex.transcript("before", age=DAY)
    assert codex.start("one") == []
    assert codex.start("two") == []


def test_only_recent_transcripts_are_considered(codex):
    codex.start("one")
    path, state = hooks_cli._catch_up_state("codex", "sessions")
    path.write_text(json.dumps({**state, "since": 0}), encoding="utf-8")
    codex.transcript("old", age=8 * DAY)
    codex.transcript("recent", age=6 * DAY)
    assert codex.start("two") == ["recent"]


def test_each_start_mines_a_few_transcripts_oldest_first(codex):
    codex.start("first")
    path, state = hooks_cli._catch_up_state("codex", "sessions")
    path.write_text(json.dumps({**state, "since": 0}), encoding="utf-8")
    for i in range(7):
        codex.transcript(f"s{i}", age=(7 - i) * 60)
    assert codex.start("a") == ["s0", "s1", "s2", "s3", "s4"]
    assert codex.start("b") == ["s5", "s6"]


def test_sub_agent_rollouts_are_not_mined(codex):
    codex.start("one")
    codex.transcript("helper", source={"subagent": "review"})
    codex.transcript("consolidation", source={"internal": "memory_consolidation"})
    codex.transcript("app", source={"custom": "my-app"})
    assert codex.start("two") == ["app"]


def test_a_session_started_with_auto_save_off_stays_unsaved(codex, monkeypatch):
    codex.start("one")
    monkeypatch.setenv("MEMPALACE_HOOKS_AUTO_SAVE", "0")
    assert codex.start("private") == []
    assert codex.children == []
    codex.transcript("private")
    monkeypatch.delenv("MEMPALACE_HOOKS_AUTO_SAVE")
    assert codex.start("two") == []
    # Resumed with auto-save on, it is an ordinary session again.
    assert codex.start("private") == []
    assert codex.start("three") == ["private"]


def test_a_reverted_session_is_recognised_by_its_thread_id(codex, monkeypatch):
    """After an edit of an earlier prompt Codex goes on in ``<thread id>_<rollout id>``."""
    codex.start("one")
    monkeypatch.setenv("MEMPALACE_HOOKS_AUTO_SAVE", "0")
    codex.start("private")
    codex.transcript("private_r1")
    monkeypatch.delenv("MEMPALACE_HOOKS_AUTO_SAVE")
    assert codex.start("two") == []
    # The session that is starting, resumed after the edit, is skipped as well.
    assert codex.start("private") == []
    assert codex.start("three") == ["private_r1"]


def test_a_transcript_already_being_mined_is_left_for_later(codex, monkeypatch):
    codex.start("one")
    codex.transcript("one")
    with monkeypatch.context() as m:
        m.setattr(hooks_cli, "_claim_mine_slot", lambda cmd: None)
        # More often than a failing mine is tried: waiting is not a failure.
        assert [codex.start(f"s{i}") for i in range(4)] == [[]] * 4
    assert codex.start("three") == ["one"]


def test_the_hook_leaves_the_transcript_folder_to_the_child(codex, monkeypatch):
    """However many transcripts there are, the hook itself reads none of them."""

    def scanned():
        raise AssertionError("the hook must not look at the transcripts")

    monkeypatch.setitem(hooks_cli._CATCH_UP_ROOTS, "codex", scanned)
    monkeypatch.setattr(hooks_cli, "run_catch_up", lambda harness: None)
    codex.start("one")
    assert len(codex.children) == 1


@pytest.mark.parametrize("harness", ["claude-code", "dsh"])
def test_other_harnesses_do_not_catch_up(codex, harness):
    codex.start("one", harness)
    assert codex.children == []


def test_no_child_when_hook_writes_are_blocked(codex, monkeypatch):
    blocked = hooks_cli.HookWriteRouting(decision=None, source="test", error="bad value")
    monkeypatch.setattr(hooks_cli, "_compute_hook_write_routing", lambda: blocked)
    codex.start("one")
    assert codex.children == []


def test_a_job_the_daemon_accepted_is_not_submitted_again(codex, monkeypatch):
    class Daemon:
        blocked = False
        use_daemon = True

    jobs = []
    monkeypatch.setattr(hooks_cli, "_compute_hook_write_routing", Daemon)
    monkeypatch.setattr(
        hooks_cli, "_submit_daemon_job", lambda kind, payload, **kw: jobs.append(payload["source"])
    )
    codex.start("one")
    path = codex.transcript("one")
    codex.start("two")
    codex.start("three")
    assert jobs == [str(path)]
    assert codex.mined == []
