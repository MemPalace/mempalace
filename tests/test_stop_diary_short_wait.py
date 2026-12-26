"""Stop waits a short budget for the daemon to file its diary checkpoint.

A queued daemon used to hold Stop for the full 30s diary wait. Stop now waits
2s (``MEMPALACE_HOOK_DIARY_WAIT_SECS``). A job the daemon accepted stays with
the daemon. A write it did not take is kept in ``hook_state/pending_diary/``,
one file per entry, and a later save submits it again after its own entry.
SessionEnd keeps the original 30s wait.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from mempalace import hooks_cli, service
from mempalace.daemon import DaemonError, DaemonWaitTimeout, QueueStore, job_to_dict
from mempalace.hooks_cli import SAVE_INTERVAL, hook_session_end, hook_stop

_TOKEN = "STOPFIX-PAYLOAD"
_PARKED = {
    "id": "job-parked",
    "state": "queued",
    "error": {
        "error_class": "LockHeldByOtherProcess",
        "message": "palace /p is held by PID 999 (mempalace-mcp)",
    },
    "result": None,
}
_REFUSED = {
    "id": "job-refused",
    "state": "failed",
    "result": {"success": False, "error": "refused by the writer"},
}


class _HookConfig:
    hooks_auto_save = True
    hook_silent_save = True
    hook_desktop_toast = False
    hook_use_daemon = True
    palace_path = "/tmp/palace"


@pytest.fixture
def hook_state(tmp_path, monkeypatch):
    root = tmp_path / ".mempalace"
    state = root / "hook_state"
    state.mkdir(parents=True)
    monkeypatch.setattr(hooks_cli, "PALACE_ROOT", root)
    monkeypatch.setattr(hooks_cli, "STATE_DIR", state)
    monkeypatch.setattr(hooks_cli, "_MINE_PID_DIR", state / "mine_pids")
    monkeypatch.setattr(hooks_cli, "_state_dir_initialized", False)
    for key in (
        "MEMPALACE_HOOK_DIARY_WAIT_SECS",
        "MEMPALACE_WRITE_ROUTING",
        "MEMPALACE_HOOK_WRITE_ROUTING",
        "MEMPALACE_HOOKS_DAEMON",
    ):
        monkeypatch.delenv(key, raising=False)
    return state


def _write_transcript(path: Path, count: int, last: str) -> None:
    rows = [{"message": {"role": "user", "content": f"note {index}"}} for index in range(count - 1)]
    rows.append({"message": {"role": "user", "content": last}})
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )


def _queued(state: Path) -> list[dict]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (state / "pending_diary").glob("*.json")
    ]


def _session_of(payload: dict) -> str:
    return payload["idempotency_key"].split(":")[0]


def _log_text(state: Path) -> str:
    return (state / "hook.log").read_text()


def _succeeded(entry_id: str = "e1") -> dict:
    return {
        "id": "job",
        "state": "succeeded",
        "result": {"success": True, "entry_id": entry_id},
    }


@contextmanager
def _routed(submit=None, config=_HookConfig):
    with (
        patch("mempalace.hooks_cli.MempalaceConfig", return_value=config()),
        patch("mempalace.hooks_cli._daemon_available", return_value=True),
        patch("mempalace.hooks_cli._ingest_transcript") as ingest,
        patch("mempalace.hooks_cli._maybe_auto_ingest"),
        patch("mempalace.hooks_cli._output") as output,
        patch("mempalace.hooks_cli.subprocess.Popen"),
    ):
        if submit is None:
            yield ingest, output
        else:
            with patch("mempalace.hooks_cli._submit_daemon_job", side_effect=submit):
                yield ingest, output


def _stop(transcript: Path, session_id: str) -> None:
    hook_stop(
        {
            "session_id": session_id,
            "transcript_path": str(transcript),
            "stop_hook_active": False,
        },
        "claude-code",
    )


def _save(tmp_path: Path, session_id: str, script) -> list[tuple[str, float]]:
    """One Stop-hook save. ``script(session)`` says how the daemon answers each write.

    Returns ``(session, timeout)`` for every submission, in order.
    """
    transcript = tmp_path / f"{session_id}.jsonl"
    _write_transcript(transcript, 2, f"from {session_id}")
    calls: list[tuple[str, float]] = []

    def submit(kind, payload, **kwargs):
        assert kind == "diary_write"
        session = kwargs["dedupe_key"].split(":")[0]
        calls.append((session, float(kwargs["timeout"])))
        answer = script(session)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    with _routed(submit):
        hooks_cli._save_diary_direct(
            str(transcript), session_id, agent_name="claude", hook_event="stop"
        )
    return calls


def _refuse(session):
    return DaemonError("daemon refused")


def test_stop_timeout_leaves_the_job_with_the_daemon(hook_state, tmp_path):
    transcript = tmp_path / "session.jsonl"
    _write_transcript(transcript, SAVE_INTERVAL, _TOKEN)
    seen: list[tuple[dict, float, str]] = []

    def submit(kind, payload, **kwargs):
        timeout = float(kwargs["timeout"])
        seen.append((payload, timeout, kwargs["dedupe_key"]))
        time.sleep(min(timeout, 2.5))
        raise DaemonWaitTimeout("job-slow", "queued")

    started = time.monotonic()
    with _routed(submit):
        _stop(transcript, "stop-tail")
    elapsed = time.monotonic() - started

    assert elapsed < 3.0
    assert len(seen) == 1
    payload, timeout, dedupe_key = seen[0]
    assert 1.5 <= timeout <= 2.0
    assert _TOKEN in payload["entry"]
    key = "stop-tail:" + hashlib.sha256(payload["entry"].encode("utf-8")).hexdigest()
    assert payload["idempotency_key"] == dedupe_key == key
    assert not (hook_state / "last_checkpoint").exists()
    assert _queued(hook_state) == []


def test_failed_submission_is_queued_with_its_key(hook_state, tmp_path):
    transcript = tmp_path / "session.jsonl"
    _write_transcript(transcript, SAVE_INTERVAL, _TOKEN)
    sent: list[dict] = []

    def submit(kind, payload, **kwargs):
        sent.append(payload)
        raise DaemonError("connection reset after the request was sent")

    with _routed(submit):
        _stop(transcript, "stop-failed")

    assert _queued(hook_state) == sent
    assert sent[0]["idempotency_key"].startswith("stop-failed:")
    assert not (hook_state / "last_checkpoint").exists()


def test_next_save_submits_its_own_entry_before_the_queued_one(hook_state, tmp_path):
    _save(tmp_path, "earlier", _refuse)

    calls = _save(tmp_path, "later", lambda session: _succeeded())

    assert [session for session, _ in calls] == ["later", "earlier"]
    assert _queued(hook_state) == []
    assert (hook_state / "last_checkpoint").exists()


def test_replay_that_times_out_leaves_the_queue(hook_state, tmp_path):
    _save(tmp_path, "earlier", _refuse)

    def slow_for_earlier(session):
        return DaemonWaitTimeout("job-old", "running") if session == "earlier" else _succeeded()

    _save(tmp_path, "later", slow_for_earlier)
    calls = _save(tmp_path, "third", slow_for_earlier)

    assert [session for session, _ in calls] == ["third"]
    assert _queued(hook_state) == []


def test_current_failure_does_not_use_up_older_entries(hook_state, tmp_path):
    _save(tmp_path, "earlier", _refuse)

    calls = _save(tmp_path, "later", _refuse)

    assert [session for session, _ in calls] == ["later"]
    assert sorted(_session_of(item) for item in _queued(hook_state)) == ["earlier", "later"]


def test_entry_that_always_fails_is_dropped_and_logged(hook_state, tmp_path):
    _save(tmp_path, "bad", _refuse)

    def reject_bad(session):
        return _REFUSED if session == "bad" else _succeeded()

    attempts = 0
    for index in range(8):
        calls = _save(tmp_path, f"ok-{index}", reject_bad)
        attempts += [session for session, _ in calls].count("bad")
        if index == 3:
            assert [_session_of(item) for item in _queued(hook_state)] == ["bad"]
            assert "dropped" not in _log_text(hook_state)

    assert attempts == 5
    assert _queued(hook_state) == []
    assert "Pending diary entry dropped after 5 attempts" in _log_text(hook_state)


def test_queue_is_bounded_and_drops_the_oldest(hook_state, tmp_path, monkeypatch):
    monkeypatch.setattr(hooks_cli, "_PENDING_DIARY_MAX_ENTRIES", 3)
    folder = hook_state / "pending_diary"
    aged: set[Path] = set()
    for index in range(5):
        _save(tmp_path, f"s{index}", _refuse)
        for path in set(folder.glob("*.json")) - aged:
            os.utime(path, (1000 + index, 1000 + index))
            aged.add(path)

    assert sorted(_session_of(item) for item in _queued(hook_state)) == ["s2", "s3", "s4"]
    assert "Pending diary entry dropped, more than 3 queued" in _log_text(hook_state)


def test_replay_stays_inside_the_stop_budget(hook_state, tmp_path, monkeypatch):
    for index in range(3):
        _save(tmp_path, f"old-{index}", _refuse)
    monkeypatch.setenv("MEMPALACE_HOOK_DIARY_WAIT_SECS", "0.4")

    def slow_for_old(session):
        if session == "new":
            return _succeeded()
        time.sleep(0.45)
        return DaemonError("still busy")

    calls = _save(tmp_path, "new", slow_for_old)

    assert len(calls) == 2, "the first replay used the rest of the budget"
    assert calls[1][1] <= 0.4
    assert len(_queued(hook_state)) == 3


def test_session_end_keeps_30s_diary_wait(hook_state, tmp_path, monkeypatch):
    monkeypatch.setenv("MEMPALACE_HOOK_DIARY_WAIT_SECS", "0.25")
    transcript = tmp_path / "session.jsonl"
    _write_transcript(transcript, 2, "session-end-note")
    timeouts: list[float] = []

    def submit(kind, payload, **kwargs):
        if kind == "diary_write":
            timeouts.append(float(kwargs["timeout"]))
        return _succeeded()

    with _routed(submit):
        hook_session_end(
            {
                "session_id": "sess-end",
                "transcript_path": str(transcript),
                "stop_hook_active": False,
            },
            "claude-code",
        )

    assert timeouts == [30]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 2.0), ("0.4", 0.4), ("0", 2.0), ("nope", 2.0), ("inf", 2.0)],
)
def test_stop_diary_wait_env_override(hook_state, tmp_path, monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("MEMPALACE_HOOK_DIARY_WAIT_SECS", value)

    calls = _save(tmp_path, "sess", lambda session: _succeeded())

    assert calls == [("sess", expected)]


def test_lock_deferral_is_not_queued(hook_state, tmp_path):
    transcript = tmp_path / "session.jsonl"
    _write_transcript(transcript, SAVE_INTERVAL, "parked-entry")

    with _routed(lambda kind, payload, **kwargs: _PARKED):
        _stop(transcript, "stop-parked")

    assert _queued(hook_state) == []
    assert not (hook_state / "last_checkpoint").exists()


@pytest.mark.parametrize("use_daemon", [True, False], ids=["daemon", "direct"])
def test_lone_surrogate_does_not_stop_the_hook(hook_state, tmp_path, use_daemon):
    # Half an emoji, which JSON allows, at the start of a recent user message.
    transcript = tmp_path / "session.jsonl"
    _write_transcript(transcript, SAVE_INTERVAL, "cut \ud83d")

    class Config(_HookConfig):
        hook_use_daemon = use_daemon

    sent: list[str] = []

    def submit(kind, payload, **kwargs):
        sent.append(payload["entry"].encode("utf-8").decode("utf-8"))
        return _succeeded()

    with _routed(submit, Config) as (ingest, output):
        _stop(transcript, "stop-surrogate")

    ingest.assert_called_once_with(str(transcript))
    output.assert_called_once()
    assert json.dumps(output.call_args.args[0], ensure_ascii=False).encode("utf-8")
    assert [entry.count("cut \ufffd") for entry in sent] == ([1] if use_daemon else [])


class _LocalDaemon:
    """The daemon's job table and diary writer, without HTTP or a worker thread.

    While ``slow``, a wait gives up and the job stays queued. ``run_queued``
    then does what the worker would do after the hook has gone.
    """

    def __init__(self, path: Path):
        self.store = QueueStore(path)
        self.slow = True

    def submit(self, kind, payload, *, dedupe_key=None, priority=0):
        job = self.store.enqueue(kind, payload, dedupe_key=dedupe_key, priority=priority)
        return job_to_dict(job)

    def wait(self, job_id, *, timeout, stop_on_lock_deferral=False):
        if self.slow:
            raise DaemonWaitTimeout(job_id, "queued")
        self.run_queued()
        return job_to_dict(self.store.get(job_id))

    def run_queued(self):
        while (job := self.store.claim_next()) is not None:
            result = service.execute_job(job.kind, job.payload)
            state = "succeeded" if result["success"] else "failed"
            self.store.finish(job.id, state=state, result=result)


def test_slow_daemon_files_each_checkpoint_once(hook_state, tmp_path, monkeypatch):
    from mempalace.mcp_server import tool_diary_read

    palace = tmp_path / "palace"
    palace.mkdir()
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(palace))

    class Config(_HookConfig):
        palace_path = str(palace)

    daemon = _LocalDaemon(tmp_path / "queue.sqlite3")
    transcript = tmp_path / "session.jsonl"
    with (
        patch("mempalace.daemon.ensure_client", return_value=daemon),
        _routed(config=Config),
    ):
        for stop in range(4):
            daemon.slow = stop < 3
            _write_transcript(transcript, SAVE_INTERVAL + stop, f"marker-{stop}")
            _stop(transcript, "slow-session")
            daemon.run_queued()

    diary = tool_diary_read("claude", last_n=100)
    contents = [item["content"] for item in diary["entries"]]
    copies = [sum(text.endswith(f"marker-{stop}") for text in contents) for stop in range(4)]
    assert copies == [1, 1, 1, 1]


_WRITER = """
import sys, time
from pathlib import Path
from mempalace import hooks_cli

state, transcript, name = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
hooks_cli.STATE_DIR = state
hooks_cli.PALACE_ROOT = state.parent


class Config:
    hook_use_daemon = True
    palace_path = str(state.parent / "palace")


def refuse(*args, **kwargs):
    raise RuntimeError("daemon refused")


hooks_cli.MempalaceConfig = Config
hooks_cli._daemon_available = lambda *args, **kwargs: True
hooks_cli._submit_daemon_job = refuse
(state / f"ready-{name}").touch()
while not (state / "go").exists():
    time.sleep(0.01)
for index in range(5):
    hooks_cli._save_diary_direct(
        transcript, f"{name}-{index}", agent_name="claude", hook_event="stop"
    )
"""


def test_hooks_in_separate_processes_keep_every_queued_entry(hook_state, tmp_path, monkeypatch):
    transcript = tmp_path / "session.jsonl"
    _write_transcript(transcript, 2, "shared note")
    env = dict(os.environ, PYTHONPATH=str(Path(hooks_cli.__file__).parents[1]))
    names = [f"p{index}" for index in range(6)]
    writers = [
        subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(hook_state), str(transcript), name], env=env
        )
        for name in names
    ]
    try:
        deadline = time.monotonic() + 60
        while not all((hook_state / f"ready-{name}").exists() for name in names):
            assert time.monotonic() < deadline, "writers did not start"
            time.sleep(0.05)
        (hook_state / "go").touch()
        assert [writer.wait(timeout=60) for writer in writers] == [0] * len(writers)
    finally:
        for writer in writers:
            if writer.poll() is None:
                writer.kill()

    monkeypatch.setenv("MEMPALACE_HOOK_DIARY_WAIT_SECS", "30")
    calls = _save(tmp_path, "drain", lambda session: _succeeded())

    submitted = {session for session, _ in calls}
    assert submitted == {"drain"} | {f"{name}-{index}" for name in names for index in range(5)}
