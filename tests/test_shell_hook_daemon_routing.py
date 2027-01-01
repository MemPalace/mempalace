"""Editor shell routing adapted from 1346154262's PR #2636 (5a6466cc)."""

import json
import os
import shlex
import subprocess
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import pytest

from mempalace import cli, daemon, hooks_cli
from mempalace.write_routing import (
    ResolvedWriteRoutingPolicy,
    WriteRoutingError,
    WriteRoutingPolicy,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolate_hook_watchdog(monkeypatch):
    monkeypatch.delenv("MEMPALACE_MINE_PID_FILE", raising=False)


@pytest.mark.parametrize(
    "policy, available, expected",
    [
        ("direct", True, "direct"),
        ("prefer", False, "direct"),
        ("prefer", True, "daemon"),
        ("require", True, "daemon"),
        ("require", False, "blocked"),
        ("invalid", True, "blocked"),
        ("require", True, "failed"),
    ],
)
def test_hook_mine_policy(monkeypatch, tmp_path, policy, available, expected):
    probes = []
    submissions = []
    direct = []
    target = str(tmp_path / "quoted ' target")

    class Config:
        palace_path = str(tmp_path / "palace")

        def resolve_write_routing(self, scope):
            assert scope == "hooks"
            if policy == "invalid":
                raise WriteRoutingError("invalid test policy")
            return ResolvedWriteRoutingPolicy(policy=WriteRoutingPolicy(policy), source="test")

    monkeypatch.setattr(cli, "MempalaceConfig", Config)
    monkeypatch.setattr(hooks_cli, "MempalaceConfig", Config)
    monkeypatch.setattr(
        hooks_cli, "_HOOK_WRITE_ROUTING_CONTEXT", ContextVar("test_route", default=None)
    )
    monkeypatch.setattr(cli, "_exit_on_misspelled_embedding_model", lambda: None)
    monkeypatch.setenv("MEMPALACE_HOOK_WRITE_ROUTING", policy)
    monkeypatch.setattr(hooks_cli, "_log", lambda message: None)
    monkeypatch.setattr(
        cli, "_resolve_cli_write_routing_or_exit", lambda *a: pytest.fail("CLI policy")
    )
    monkeypatch.setattr(
        cli, "_forward_mine_to_hub", lambda args, *a, **kw: direct.append(args.dir) or True
    )

    def probe(palace, *, health_timeout):
        probes.append(health_timeout)
        return object() if available else None

    def submit(kind, payload, **kwargs):
        submissions.append((kind, payload, kwargs))
        if expected == "failed":
            raise daemon.DaemonError("lost reply")
        return {"state": "succeeded", "result": {"success": True}}

    monkeypatch.setattr(daemon, "get_client_if_running", probe)
    monkeypatch.setattr(daemon, "submit_job", submit)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mempalace",
            "mine",
            target,
            "--mode",
            "convos",
            "--wing",
            "demo ' wing",
            "--hook-routing",
        ],
    )
    if expected in {"blocked", "failed"}:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
    else:
        cli.main()
    assert probes == ([] if policy in {"direct", "invalid"} else [daemon.HOOK_PROBE_TIMEOUT])
    assert direct == ([target] if expected == "direct" else [])
    assert len(submissions) == int(expected in {"daemon", "failed"})
    if submissions:
        kind, payload, options = submissions[0]
        assert kind == "mine"
        assert payload["source"] == target
        assert payload["wing"] == "demo ' wing"
        assert payload["mode"] == "convos"
        assert options["auto_start"] is False
        assert options["wait"] is True
        assert options["timeout"] == 60.0
        assert options["dedupe_key"] == hooks_cli._daemon_mine_dedupe_key(
            target, "convos", "demo ' wing"
        )
        assert options["dedupe_key"] != hooks_cli._daemon_mine_dedupe_key(
            target, "convos", "different wing"
        )


def test_normal_cli_keeps_default_daemon_wait(monkeypatch, tmp_path):
    calls = []

    def submit(*args, **kwargs):
        calls.append(kwargs)
        return {"state": "succeeded", "result": {"success": True}}

    monkeypatch.setattr(daemon, "submit_job", submit)
    cli._submit_daemon_cli_job(
        "mine",
        {"source": str(tmp_path)},
        SimpleNamespace(palace=str(tmp_path)),
        background=False,
    )
    assert len(calls) == 1
    assert "timeout" not in calls[0]
    assert "dedupe_key" not in calls[0]
    assert calls[0]["wait"] is True


def test_wait_timeout_is_not_reported_as_a_failed_submission(monkeypatch, tmp_path, capsys):
    def submit(*args, **kwargs):
        raise daemon.DaemonWaitTimeout("job-1", "running")

    monkeypatch.setattr(daemon, "submit_job", submit)
    with pytest.raises(SystemExit) as exc:
        cli._submit_daemon_cli_job(
            "mine",
            {"source": str(tmp_path)},
            SimpleNamespace(palace=str(tmp_path)),
            background=False,
            timeout=60.0,
        )
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "job-1 is still running" in err
    assert "submission failed" not in err


@pytest.mark.parametrize("override", ["--daemon", "--direct", "--background", "--palace"])
def test_hook_route_rejects_cli_overrides(monkeypatch, tmp_path, override):
    def forbidden(*args, **kwargs):
        pytest.fail("routing override must be refused before resolving or submitting")

    monkeypatch.setattr(hooks_cli, "_current_hook_write_routing", forbidden)
    monkeypatch.setattr(daemon, "submit_job", forbidden)
    monkeypatch.setattr(cli, "_forward_mine_to_hub", forbidden)
    prefix = ["mempalace"]
    suffix = []
    if override == "--palace":
        prefix += [override, str(tmp_path / "palace")]
    else:
        suffix = [override]
    monkeypatch.setattr(
        sys,
        "argv",
        prefix
        + [
            "mine",
            str(tmp_path),
            "--hook-routing",
            *suffix,
        ],
    )
    with pytest.raises(SystemExit):
        cli.main()


POSIX_SHELL = pytest.mark.skipif(
    os.name != "posix" or not Path("/bin/bash").is_file(),
    reason="shipped shell entrypoints require POSIX and /bin/bash",
)
HOOKS = [
    "cursor/mempal_save_hook_cursor.sh",
    "cursor/mempal_precompact_hook_cursor.sh",
    "antigravity/mempal_save_hook_antigravity.sh",
]


def _wait_for_log(path, text, timeout=5):
    """Return the log once a background mine has written ``text`` to it."""
    deadline = time.monotonic() + timeout
    while True:
        log = path.read_text() if path.exists() else ""
        if text in log:
            return log
        assert time.monotonic() < deadline, f"{text!r} not logged: {log}"
        time.sleep(0.02)


@POSIX_SHELL
@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize("selection", ["explicit", "installed", "explicit-no-cli"])
@pytest.mark.parametrize("mine_exit", [0, 7])
def test_shell_entrypoint_routing(tmp_path, hook, selection, mine_exit, marker_failure=False):
    home = tmp_path / "home"
    state = tmp_path / "state"
    (home / ".mempalace").mkdir(parents=True)
    (home / ".mempalace/config.json").write_text("{}", encoding="utf-8")
    state.mkdir()
    if marker_failure:
        (state / "cursor_routing.pending").mkdir()
    transcript = tmp_path / "quoted ' transcripts" / "session.jsonl"
    transcript.parent.mkdir()
    transcript.write_text('{"message":{"role":"user","content":"remember"}}\n' * 15)
    project = tmp_path / "project with spaces"
    project.mkdir()
    # These must never be imported from the editor's working directory.
    (project / "mempalace.py").write_text('raise RuntimeError("workspace package imported")\n')
    (project / "json.py").write_text('raise RuntimeError("workspace json imported")\n')
    installed = tmp_path / "installed"
    package = installed / "mempalace"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    calls = tmp_path / "calls"
    calls.mkdir()
    gate = tmp_path / "gate"
    # Replace only the transport, not the shell entrypoint, argument handling,
    # interpreter selection or workspace import protection.
    (package / "__main__.py").write_text(
        """import json, os, sys, time
from pathlib import Path
if "--version" in sys.argv:
    raise SystemExit(0)
if len(sys.argv) < 2 or sys.argv[1] != "mine":
    raise SystemExit(91)
started = time.monotonic()
deadline = started + 10
while not Path(os.environ["PROBE_GATE"]).exists():
    if time.monotonic() >= deadline:
        raise SystemExit(92)
    time.sleep(0.01)
st = os.fstat(0)
null = os.stat(os.devnull)
record = {
    "argv": sys.argv[1:],
    "launcher": os.environ["PROBE_LAUNCHER"],
    "stdin_null": (st.st_dev, st.st_ino) == (null.st_dev, null.st_ino),
    "started": started,
    "finished": time.monotonic(),
}
path = Path(os.environ["PROBE_CALLS"]) / str(os.getpid())
temp = path.with_suffix(".tmp")
temp.write_text(json.dumps(record))
temp.replace(path.with_suffix(".json"))
raise SystemExit(int(os.environ["PROBE_EXIT"]))
""",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # No nested script shebang: this also supports spaces in sys.executable.
    python = shlex.quote(sys.executable)
    for name, label in [("selected-python", "explicit"), ("python3", "parser")]:
        launcher = bin_dir / name
        launcher.write_text(
            "#!/bin/sh\nexport PROBE_LAUNCHER=" + label + "\nexec " + python + ' "$@"\n'
        )
        launcher.chmod(0o755)
    if selection != "explicit-no-cli":
        launcher = bin_dir / "mempalace"
        if selection == "explicit":
            launcher.write_text("#!/bin/sh\nexit 93\n")
        else:
            launcher.write_text(
                "#!/bin/sh\nexport PROBE_LAUNCHER=installed\nexec "
                + python
                + ' -c \'import sys; sys.path and sys.path[0] == "" and sys.path.pop(0); '
                + 'import runpy; runpy.run_module("mempalace", run_name="__main__", alter_sys=True)\' "$@"\n'
            )
        launcher.chmod(0o755)
    payload = {
        "conversation_id": "routing",
        "conversationId": "routing",
        "transcript_path": str(transcript),
        "transcriptPath": str(transcript),
        "workspace_roots": [str(project)],
        "workspacePaths": [str(project)],
        "fullyIdle": True,
        "terminationReason": "completed",
        "status": "completed",
    }
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "PATH": str(bin_dir) + ":/usr/bin:/bin",
        "PYTHONPATH": str(installed),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MEMPAL_STATE_DIR": str(state),
        "MEMPAL_SAVE_INTERVAL": "1",
        "MEMPAL_DIR": str(project),
        "MEMPALACE_HOOKS_AUTO_SAVE": "true",
        "PROBE_GATE": str(gate),
        "PROBE_CALLS": str(calls),
        "PROBE_EXIT": str(mine_exit),
    }
    explicit = selection != "installed" or "antigravity" in hook
    if explicit:
        env["MEMPAL_PYTHON"] = str(bin_dir / "selected-python")
    precompact = "precompact" in hook
    try:
        result = subprocess.run(
            ["/bin/bash", str(ROOT / "hooks" / hook)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            cwd=project,
            timeout=5,
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        # The hook must return while its mine is still waiting, without
        # retaining the hook's output pipe: Cursor kills a hook that
        # outlives its timeout, and the mine with it.
        assert list(calls.glob("*.json")) == []
        if precompact:
            assert "snapshotted" not in output["user_message"]
            if marker_failure:
                assert "could not be queued" in output["user_message"]
                assert "is queued" not in output["user_message"]
            else:
                assert "is queued" in output["user_message"]
                assert (state / "cursor_routing.pending").is_file()
    finally:
        gate.touch()

    expected = 1 if "antigravity" in hook else 2
    deadline = time.monotonic() + 5
    records = []
    while time.monotonic() < deadline:
        records = [json.loads(p.read_text()) for p in calls.glob("*.json")]
        log_name = "antigravity_hook.log" if "antigravity" in hook else "cursor_hook.log"
        pending = state / "antigravity_pending_routing"
        if len(records) >= expected and (expected != 1 or not pending.exists()):
            break
        time.sleep(0.02)
    assert len(records) == expected  # Failed transport must not retry directly.
    assert {r["launcher"] for r in records} == ({"explicit"} if explicit else {"installed"})
    for record in records:
        argv = record["argv"]
        assert argv[0] == "mine"
        assert argv.count("--hook-routing") == 1
        mode = argv[argv.index("--mode") + 1]
        assert str(transcript.parent if mode == "convos" else project) in argv
        assert record["stdin_null"]
    assert {r["argv"][r["argv"].index("--mode") + 1] for r in records} == (
        {"convos"} if expected == 1 else {"convos", "projects"}
    )
    if expected == 1:
        assert "--wing" in records[0]["argv"]
    if precompact:
        # One after the other: a mine that finds the palace locked gives up.
        first, second = sorted(records, key=lambda r: r["started"])
        assert second["started"] >= first["finished"]
    if mine_exit and precompact:
        log = _wait_for_log(state / log_name, "mine projects returned non-zero")
        assert "mine convos returned non-zero" in log
    assert not list(project.glob("__pycache__"))


@POSIX_SHELL
def test_precompact_does_not_claim_failed_marker_was_queued(tmp_path):
    test_shell_entrypoint_routing(
        tmp_path, "cursor/mempal_precompact_hook_cursor.sh", "explicit", 0, marker_failure=True
    )


@POSIX_SHELL
def test_cursor_mines_with_the_cli_when_mempal_python_lacks_mempalace(tmp_path):
    """MEMPAL_PYTHON may be a parsing-only interpreter; the mine must still run."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("{}\n")
    calls = tmp_path / "calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    parser = bin_dir / "parser-python"
    # -S hides site-packages, and with it any installed mempalace.
    parser.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n')
    launcher = bin_dir / "mempalace"
    launcher.write_text('#!/bin/sh\necho "$*" >> "$ROUTING_CALLS"\n')
    for script in (parser, launcher):
        script.chmod(0o755)
    subprocess.run(
        ["/bin/bash", str(ROOT / "hooks/cursor/mempal_precompact_hook_cursor.sh")],
        input=json.dumps({"conversation_id": "parser", "transcript_path": str(transcript)}),
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "MEMPAL_STATE_DIR": str(tmp_path / "state"),
            "MEMPALACE_HOOKS_AUTO_SAVE": "true",
            "MEMPAL_PYTHON": str(parser),
            "ROUTING_CALLS": str(calls),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    # The hook may start the mine in the background.
    deadline = time.monotonic() + 5
    while not (calls.exists() and calls.read_text()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert calls.read_text().startswith("mine --hook-routing ")


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell hooks")
@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize("override", [True, False])
def test_shell_hook_mines(tmp_path, hook, override):
    home = tmp_path / "home"
    (home / ".mempalace").mkdir(parents=True)
    (home / ".mempalace/config.json").write_text("{}")
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        (json.dumps({"message": {"role": "user", "content": "remember"}}) + "\n") * 15
    )
    project = tmp_path / "project with spaces"
    project.mkdir()
    calls = tmp_path / "calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Keep the mine blocked until the caller has received the hook response.
    shim = r"""#!/bin/sh
case " $* " in
    *" mine "*)
        while [ ! -f "$PROBE_GATE" ]; do sleep 0.05; done
        while [ "$1" != mine ]; do shift; done
        echo "${0##*/} $*" >> "$ROUTING_CALLS"
        exit 0 ;;
    *" --version "*) exit 0 ;;
esac
exec REAL_PYTHON "$@"
""".replace("REAL_PYTHON", shlex.quote(sys.executable))
    for name in ("python", "mempalace", "python3"):
        script = bin_dir / name
        script.write_text(shim)
        script.chmod(0o755)
    payload = {
        "session_id": "routing",
        "conversation_id": "routing",
        "conversationId": "routing",
        "transcript_path": str(transcript),
        "transcriptPath": str(transcript),
        "workspacePaths": [str(project)],
        "fullyIdle": True,
        "terminationReason": "completed",
    }
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "PATH": str(bin_dir) + ":/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MEMPAL_STATE_DIR": str(home / ".mempalace/hook_state"),
        "MEMPALACE_HOOKS_AUTO_SAVE": "true",
        "MEMPAL_PYTHON": str(bin_dir / "python") if override or "antigravity" in hook else "",
        "MEMPAL_SAVE_INTERVAL": "1",
        "MEMPAL_DIR": str(project),
        "ROUTING_CALLS": str(calls),
        "PROBE_GATE": str(tmp_path / "probe-gate"),
    }
    hook_path = ROOT / "hooks" / hook
    gate = Path(env["PROBE_GATE"])
    try:
        result = subprocess.run(
            ["bash", str(hook_path)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            cwd=ROOT,
            timeout=3,
        )
    finally:
        gate.touch()
    assert result.returncode == 0, result.stderr
    expected_mines = 1 if "antigravity" in hook else 2
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        lines = calls.read_text().splitlines() if calls.exists() else []
        if len(lines) >= expected_mines:
            break
        time.sleep(0.02)
    assert len(lines) == expected_mines
    launcher = "python" if override or "antigravity" in hook else "mempalace"
    assert all(
        line.startswith(launcher + " ") and "--hook-routing" in line.split() for line in lines
    )
    assert any("--mode convos" in line for line in lines)
    if expected_mines == 2:
        assert any(str(project) in line and "--mode projects" in line for line in lines)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell hooks")
def test_precompact_does_not_claim_capture_when_blocked(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("{}\n")
    result = subprocess.run(
        ["bash", str(ROOT / "hooks/cursor/mempal_precompact_hook_cursor.sh")],
        input=json.dumps({"conversation_id": "blocked", "transcript_path": str(transcript)}),
        env={
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path / ".config"),
            "MEMPAL_STATE_DIR": str(tmp_path / ".mempalace/hook_state"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "MEMPALACE_HOOKS_AUTO_SAVE": "true",
            "MEMPAL_PYTHON": sys.executable,
            "MEMPALACE_HOOK_WRITE_ROUTING": "require",
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    log = tmp_path / ".mempalace/hook_state/cursor_hook.log"
    _wait_for_log(log, "no direct ChromaDB fallback", timeout=30)
    assert "snapshotted" not in json.loads(result.stdout)["user_message"]
