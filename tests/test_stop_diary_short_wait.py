"""Stop waits a short budget for the daemon to file its diary checkpoint.

A queued daemon used to hold Stop for the full 30s diary wait. Stop now waits
2s (``MEMPALACE_HOOK_DIARY_WAIT_SECS``) and leaves the job with the daemon. The
next Stop looks that job up, so one save interval files one checkpoint.
SessionEnd keeps the 30s wait.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from mempalace import hooks_cli, service
from mempalace.daemon import DaemonNotAccepted, DaemonWaitTimeout, QueueStore, job_to_dict
from mempalace.hooks_cli import SAVE_INTERVAL, hook_session_end, hook_stop


class _LocalDaemon:
    """The daemon's job table and diary writer, without HTTP or a worker thread.

    While ``slow``, a wait gives up and the job stays queued. ``run_queued``
    then does what the worker would do after the hook has gone.
    """

    def __init__(self, path: Path):
        self.store = QueueStore(path)
        self.slow = True
        self.fail = False
        self.waits: list[float] = []

    def submit(self, kind, payload, *, dedupe_key=None, priority=0):
        return job_to_dict(
            self.store.enqueue(kind, payload, dedupe_key=dedupe_key, priority=priority)
        )

    def wait(self, job_id, *, timeout, stop_on_lock_deferral=False):
        self.waits.append(float(timeout))
        if self.slow:
            time.sleep(min(timeout, 2.5))
            raise DaemonWaitTimeout(job_id, "queued")
        self.run_queued()
        return self.get_job(job_id)

    def get_job(self, job_id):
        try:
            return job_to_dict(self.store.get(job_id))
        except Exception as exc:
            raise DaemonNotAccepted(str(exc), status=404) from exc

    def run_queued(self):
        while (job := self.store.claim_next()) is not None:
            if self.fail:
                result = {"success": False, "error": "palace is damaged"}
            else:
                result = service.execute_job(job.kind, job.payload)
            state = "succeeded" if result["success"] else "failed"
            self.store.finish(job.id, state=state, result=result)


class _Session:
    def __init__(self, tmp_path, state, monkeypatch):
        self.tmp_path, self.state, self.monkeypatch = tmp_path, state, monkeypatch
        self.transcript = tmp_path / "session.jsonl"
        self.daemons: dict[str, _LocalDaemon] = {}
        self.toasts: list[str] = []
        self.use("palace")

    def use(self, name):
        palace = self.tmp_path / name
        palace.mkdir(exist_ok=True)
        self.palace = str(palace)
        self.monkeypatch.setenv("MEMPALACE_PALACE_PATH", self.palace)
        self.daemon = self.daemons.setdefault(name, _LocalDaemon(self.tmp_path / f"{name}.sqlite3"))

    @contextmanager
    def _routed(self):
        class Config:
            hooks_auto_save = True
            hook_silent_save = True
            hook_desktop_toast = True
            hook_use_daemon = True
            palace_path = self.palace

        with (
            patch("mempalace.hooks_cli.MempalaceConfig", return_value=Config()),
            patch("mempalace.hooks_cli._daemon_available", return_value=True),
            patch("mempalace.daemon.ensure_client", return_value=self.daemon),
            patch("mempalace.daemon.get_client_if_running", return_value=self.daemon),
            patch("mempalace.hooks_cli._ingest_transcript"),
            patch("mempalace.hooks_cli._maybe_auto_ingest"),
            patch("mempalace.hooks_cli._desktop_toast", self.toasts.append),
            patch("mempalace.hooks_cli._output") as output,
        ):
            yield output

    def _fire(self, hook, messages):
        rows = [{"message": {"role": "user", "content": f"note {i}"}} for i in range(messages)]
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        data = {
            "session_id": "sess",
            "transcript_path": str(self.transcript),
            "stop_hook_active": False,
        }
        with self._routed() as output:
            hook(data, "claude-code")
        return output.call_args.args[0].get("systemMessage", "")

    def stop(self, messages):
        return self._fire(hook_stop, messages)

    def end(self, messages):
        return self._fire(hook_session_end, messages)

    def filed(self):
        """Message count of every checkpoint in the current palace, oldest first."""
        from mempalace.mcp_server import tool_diary_read

        entries = tool_diary_read("claude", last_n=100).get("entries", [])
        return sorted(int(e["content"].split("|msgs:")[1].split("|")[0]) for e in entries)


@pytest.fixture
def session(tmp_path, monkeypatch):
    root = tmp_path / ".mempalace"
    state = root / "hook_state"
    state.mkdir(parents=True)
    monkeypatch.setattr(hooks_cli, "PALACE_ROOT", root)
    monkeypatch.setattr(hooks_cli, "STATE_DIR", state)
    monkeypatch.setattr(hooks_cli, "_MINE_PID_DIR", state / "mine_pids")
    monkeypatch.setattr(hooks_cli, "_state_dir_initialized", False)
    for key in ("MEMPALACE_WRITE_ROUTING", "MEMPALACE_HOOK_WRITE_ROUTING"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MEMPALACE_HOOK_DIARY_WAIT_SECS", "0.01")
    return _Session(tmp_path, state, monkeypatch)


def test_busy_daemon_holds_stop_for_two_seconds(session, monkeypatch):
    monkeypatch.delenv("MEMPALACE_HOOK_DIARY_WAIT_SECS")
    started = time.monotonic()
    message = session.stop(SAVE_INTERVAL)

    assert 1.9 < time.monotonic() - started < 3.0
    assert "checkpoint queued" in message
    session.daemon.run_queued()
    assert session.filed() == [SAVE_INTERVAL]


def test_one_checkpoint_per_interval_while_the_daemon_is_busy(session):
    for messages in range(SAVE_INTERVAL, 2 * SAVE_INTERVAL + 2):
        session.stop(messages)
    session.daemon.run_queued()

    assert session.filed() == [SAVE_INTERVAL, 2 * SAVE_INTERVAL]


def test_job_filed_after_the_wait_is_acknowledged_and_moves_the_save_marker(session):
    session.stop(SAVE_INTERVAL)
    assert not (session.state / "last_checkpoint").exists() and session.toasts == []
    session.daemon.run_queued()
    session.daemon.slow = False
    session.stop(SAVE_INTERVAL + 1)
    ack = json.loads((session.state / "last_checkpoint").read_text(encoding="utf-8"))
    assert ack["msgs"] == SAVE_INTERVAL
    assert session.toasts == [f"Checkpoint saved - {SAVE_INTERVAL} messages archived"]
    for messages in range(SAVE_INTERVAL + 2, 2 * SAVE_INTERVAL + 1):
        session.stop(messages)

    assert session.filed() == [SAVE_INTERVAL, 2 * SAVE_INTERVAL]


def test_job_that_fails_after_the_wait_is_filed_again_by_the_next_stop(session):
    session.daemon.fail = True
    session.stop(SAVE_INTERVAL)
    session.daemon.run_queued()
    session.daemon.fail = session.daemon.slow = False
    message = session.stop(SAVE_INTERVAL + 1)

    assert "1 checkpoint saved" in message
    assert session.filed() == [SAVE_INTERVAL + 1]


def test_checkpoint_left_with_another_palace_does_not_count_for_this_one(session):
    session.stop(SAVE_INTERVAL)
    session.use("other")
    session.daemon.slow = False
    session.stop(SAVE_INTERVAL + 1)
    assert session.filed() == [SAVE_INTERVAL + 1]

    held = session.daemons["palace"].store.claim_next()
    assert Path(held.payload["palace_path"]).name == "palace"
    assert f"|msgs:{SAVE_INTERVAL}|" in held.payload["entry"]


def test_session_end_keeps_30s_wait_and_clears_the_record(session):
    session.stop(SAVE_INTERVAL)
    session.daemon.slow = False
    session.end(SAVE_INTERVAL + 1)

    assert session.daemon.waits[-1] == 30
    assert session.filed() == [SAVE_INTERVAL, SAVE_INTERVAL + 1]
    assert not list(session.state.glob("sess_*"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 2.0), ("0.4", 0.4), ("0", 2.0), ("nope", 2.0), ("inf", 2.0)],
)
def test_stop_diary_wait_env_override(session, monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("MEMPALACE_HOOK_DIARY_WAIT_SECS")
    else:
        monkeypatch.setenv("MEMPALACE_HOOK_DIARY_WAIT_SECS", value)
    session.daemon.slow = False
    session.stop(SAVE_INTERVAL)

    assert session.daemon.waits == [expected]
