"""Schema tests for Claude plugin hook config: timeout must be bounded."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_CONFIG = REPO_ROOT / ".claude-plugin" / "hooks" / "hooks.json"

# Per-event hook-level timeout bounds (seconds): (floor, ceiling).
#
# Stop is fire-and-forget for the mine subprocess (_spawn_mine returns
# after a detached Popen), but the handler also calls _save_diary_direct
# synchronously, which touches chromadb. 10..30s is generous for that
# work without leaving room for runaway hangs to freeze the session.
#
# PreCompact runs _mine_sync synchronously with a per-target subprocess
# timeout of 60s in mempalace/hooks_cli.py. The hook-level floor of 60
# keeps the inner bound from being truncated, and the ceiling of 90
# bounds the worst case at ~30s above that.
# SessionEnd backgrounds all of its work in the shell wrapper — the foreground
# only forks the detached child and returns in milliseconds — so its timeout is
# a generous backstop on a near-instant operation, not a synchronous-work bound
# like Stop/PreCompact. A bound is still required (#1465) so a wedged fork can
# never fall back to the 600s command default.
EVENT_TIMEOUT_BOUNDS: dict[str, tuple[int, int]] = {
    "Stop": (10, 30),
    "SessionEnd": (5, 30),
    "PreCompact": (60, 90),
}

WRAPPER_SCRIPTS = {
    "Stop": "mempal-stop-hook.sh",
    "SessionEnd": "mempal-session-end-hook.sh",
    "PreCompact": "mempal-precompact-hook.sh",
}

# The name each event passes to `mempalace hook run --hook`.
HOOK_NAMES = {
    "Stop": "stop",
    "SessionEnd": "session-end",
    "PreCompact": "precompact",
}

HOOK_PAYLOAD = '{"session_id":"s1","cwd":"C:\\\\Users\\\\Zoë 日本"}'.encode("utf-8")


@pytest.fixture(scope="module")
def hook_config() -> dict:
    return json.loads(HOOK_CONFIG.read_text(encoding="utf-8"))


@pytest.mark.parametrize("event", sorted(EVENT_TIMEOUT_BOUNDS))
def test_plugin_hook_timeout_within_bounds(hook_config: dict, event: str) -> None:
    """Each declared plugin hook must declare a positive bounded timeout (#1465).

    Without ``timeout``, Claude Code falls back to the 600s command default
    and a hung ``mempalace hook run`` freezes the interactive session for
    up to ten minutes before being canceled.
    """
    floor, ceiling = EVENT_TIMEOUT_BOUNDS[event]
    assert event in hook_config.get("hooks", {}), f"missing event {event!r} in hook config"
    entries = hook_config["hooks"][event]
    assert isinstance(entries, list) and entries, f"no entries declared for {event}"
    # Pin cardinality: the plugin config intentionally declares exactly one
    # command per event. A duplicate entry would silently double-fire the
    # hook and pass per-hook bounds, so cardinality drift must fail loudly.
    assert len(entries) == 1, (
        f"{event} expected exactly one entry, found {len(entries)}; "
        "duplicate entries would double-fire the hook"
    )
    for entry in entries:
        sub_hooks = entry.get("hooks")
        assert isinstance(sub_hooks, list) and sub_hooks, (
            f"{event} entry missing non-empty 'hooks' array"
        )
        assert len(sub_hooks) == 1, (
            f"{event} entry expected exactly one hook command, found {len(sub_hooks)}"
        )
        for hook in sub_hooks:
            assert hook.get("type") == "command", (
                f"unexpected hook type for {event}: {hook.get('type')!r}"
            )
            assert "timeout" in hook, f"{event} hook missing 'timeout' key"
            timeout = hook["timeout"]
            # bool subclasses int, so reject it explicitly: True == 1 must fail.
            is_real_int = isinstance(timeout, int) and not isinstance(timeout, bool)
            assert is_real_int and floor <= timeout <= ceiling, (
                f"{event} hook timeout must be an int in [{floor}, {ceiling}]s; got {timeout!r}"
            )


def test_no_unbounded_events_in_plugin_config(hook_config: dict) -> None:
    """No plugin hook event may ship without an explicit bounds entry.

    Adding a new event (SessionStart, PreToolUse, etc.) to
    ``.claude-plugin/hooks/hooks.json`` without registering bounds in
    ``EVENT_TIMEOUT_BOUNDS`` would silently fall back to the 600s
    Claude Code command default and re-introduce the regression.
    """
    declared_events = set(hook_config.get("hooks", {}).keys())
    bounded_events = set(EVENT_TIMEOUT_BOUNDS)
    unbounded = declared_events - bounded_events
    assert not unbounded, (
        f"plugin hook events without timeout bounds: {sorted(unbounded)}. "
        "Add a (floor, ceiling) entry to EVENT_TIMEOUT_BOUNDS in this test "
        "after deciding the worst-case freeze the event can tolerate."
    )


def test_session_end_hook_uses_background_wrapper(hook_config: dict) -> None:
    """Claude SessionEnd should use the backgrounding wrapper, not PreCompact."""
    events = hook_config.get("hooks", {})

    assert "SessionEnd" in events
    assert "PreCompact" in events
    assert events["SessionEnd"] != events["PreCompact"]

    commands = [
        hook["command"]
        for entry in events["SessionEnd"]
        for hook in entry.get("hooks", [])
        if hook.get("type") == "command"
    ]

    assert any("mempal-session-end-hook.sh" in command for command in commands)
    assert not any("mempal-precompact-hook.sh" in command for command in commands)


@pytest.mark.parametrize("event, wrapper", sorted(WRAPPER_SCRIPTS.items()))
def test_plugin_hook_command_serves_both_host_shells(
    hook_config: dict, event: str, wrapper: str
) -> None:
    """One command starts the .sh wrapper from sh or bash, and the .ps1 from PowerShell.

    Claude Code runs a hook command through sh on macOS and Linux and through
    Git Bash on Windows when it finds it. Without Git Bash it uses PowerShell,
    where ``bash`` is missing or is the WSL launcher (#1660). ``$true`` is empty
    in sh and bash and "True" in PowerShell. No nested quoting: PowerShell
    splits it and strips the path separators (#3167).
    """
    command = hook_config["hooks"][event][0]["hooks"][0]["command"]

    assert command == (
        f'. "${{CLAUDE_PLUGIN_ROOT}}/hooks/mempal-hook$true" {HOOK_NAMES[event]}; '
        f'exec bash "${{CLAUDE_PLUGIN_ROOT}}/hooks/{wrapper}"'
    )


def test_file_sourced_by_sh_holds_only_comments() -> None:
    """sh and bash source this file on every hook, so it must stay a no-op."""
    lines = (HOOK_CONFIG.parent / "mempal-hook").read_text(encoding="utf-8").splitlines()

    assert lines and all(line.startswith("#") for line in lines)


def _windows_bash() -> str | None:
    """A bash that runs Windows scripts (Git Bash), never the WSL launcher."""
    found = shutil.which("bash")
    if found and "system32" not in found.lower() and "windowsapps" not in found.lower():
        return found
    git = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git"
    for candidate in (git / "bin" / "bash.exe", git / "usr" / "bin" / "bash.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def _fake_plugin_root(tmp_path: Path) -> Path:
    """The plugin's hooks under a path with a space, with wrappers that leave a marker."""
    root = tmp_path / "plugin cache" / "mempalace" / "9.9.9"
    hooks = root / "hooks"
    shutil.copytree(HOOK_CONFIG.parent, hooks)
    for wrapper in WRAPPER_SCRIPTS.values():
        (hooks / wrapper).write_text(
            '#!/bin/bash\nhere="${BASH_SOURCE[0]%/*}"\ncat > "$here/' + wrapper + '.ran"\n',
            encoding="utf-8",
            newline="\n",
        )
    return root


def _host_command(hook_config: dict, event: str, plugin_root: str) -> str:
    # Claude Code substitutes ${CLAUDE_PLUGIN_ROOT} into the text before the
    # shell parses it.
    command = hook_config["hooks"][event][0]["hooks"][0]["command"]
    return command.replace("${CLAUDE_PLUGIN_ROOT}", plugin_root)


@pytest.mark.parametrize("host", ["bash", "sh"])
@pytest.mark.parametrize("event, wrapper", sorted(WRAPPER_SCRIPTS.items()))
def test_plugin_hook_command_runs_under_bash_host(
    hook_config: dict, event: str, wrapper: str, host: str, tmp_path: Path
) -> None:
    """The command hands stdin to the wrapper, and adds no output, under sh and bash.

    Under Git Bash Claude Code substitutes forward-slash paths, so the root is
    passed in POSIX form, as it is on macOS and Linux.
    """
    if sys.platform == "win32":
        shell = _windows_bash() if host == "bash" else None
    else:
        shell = shutil.which(host)
    if shell is None:
        pytest.skip(f"no {host} available")
    root = _fake_plugin_root(tmp_path)

    result = subprocess.run(
        [shell, "-c", _host_command(hook_config, event, root.as_posix())],
        input=HOOK_PAYLOAD,
        capture_output=True,
        timeout=60,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert (root / "hooks" / f"{wrapper}.ran").read_bytes() == HOOK_PAYLOAD


class PowerShellHost:
    """Runs hook commands the way Claude Code does on Windows without Git Bash.

    PATH holds a recording ``mempalace`` and a ``bash`` that fails like the WSL
    launcher, and nothing else.
    """

    def __init__(self, executable: str, hook_config: dict, tmp_path: Path) -> None:
        self.executable = executable
        self.hook_config = hook_config
        self.root = _fake_plugin_root(tmp_path)
        self.bin = tmp_path / "bin dir"
        self.temp = tmp_path / "temp"
        self.calls = tmp_path / "calls.jsonl"
        self.release = tmp_path / "release"
        self.bin.mkdir()
        self.temp.mkdir()
        recorder = tmp_path / "recorder.py"
        recorder.write_text(
            "import json, os, sys, time\n"
            "stdin = sys.stdin.buffer.read().decode('utf-8')\n"
            "if 'session-end' in sys.argv:\n"
            "    deadline = time.monotonic() + 60\n"
            f"    while not os.path.exists({str(self.release)!r}) and time.monotonic() < deadline:\n"
            "        time.sleep(0.05)\n"
            "call = {'argv': sys.argv[1:], 'stdin': stdin, 'safe': os.environ.get('PYTHONSAFEPATH')}\n"
            f"with open({str(self.calls)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(call) + '\\n')\n"
            'print(\'{"from": "mempalace"}\')\n'
            "sys.exit(int(os.environ.get('RECORDER_EXIT', '0')))\n",
            encoding="utf-8",
        )
        (self.bin / "mempalace.cmd").write_text(
            f'@"{sys.executable}" "{recorder}" %*\n', encoding="utf-8"
        )
        (self.bin / "bash.cmd").write_text("@exit /b 127\n", encoding="utf-8")

    def run(self, event: str, **env: str) -> subprocess.CompletedProcess:
        # Claude Code rewrites the placeholder to an environment reference here.
        command = _host_command(self.hook_config, event, "${env:CLAUDE_PLUGIN_ROOT}")
        return subprocess.run(
            [self.executable, "-NoProfile", "-NonInteractive"]
            + ["-ExecutionPolicy", "Bypass", "-Command", command],
            input=HOOK_PAYLOAD,
            capture_output=True,
            env={
                **os.environ,
                "CLAUDE_PLUGIN_ROOT": str(self.root),
                "PATH": str(self.bin),
                "TEMP": str(self.temp),
                "TMP": str(self.temp),
                **env,
            },
            timeout=60,
        )

    def recorded(self) -> list[dict]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(params=["powershell", "pwsh"])
def powershell_host(request, hook_config: dict, tmp_path: Path) -> PowerShellHost:
    if sys.platform != "win32":
        pytest.skip("Claude Code uses PowerShell for hooks only on Windows")
    executable = shutil.which(request.param)
    if executable is None:
        pytest.skip(f"no {request.param} available")
    return PowerShellHost(executable, hook_config, tmp_path)


def _expected_call(event: str) -> dict:
    hook = HOOK_NAMES[event]
    return {
        "argv": ["hook", "run", "--hook", hook, "--harness", "claude-code"],
        "stdin": HOOK_PAYLOAD.decode("utf-8"),
        "safe": "1",
    }


@pytest.mark.parametrize("event", ["Stop", "PreCompact"])
@pytest.mark.parametrize("exit_code", [0, 2])
def test_plugin_hook_runs_mempalace_under_powershell(
    powershell_host: PowerShellHost, event: str, exit_code: int
) -> None:
    """Without Git Bash the hook still runs, and its reply and exit code come back (#1660)."""
    result = powershell_host.run(event, RECORDER_EXIT=str(exit_code))

    assert result.returncode == exit_code, result.stderr
    assert json.loads(result.stdout) == {"from": "mempalace"}
    assert powershell_host.recorded() == [_expected_call(event)]


def test_session_end_returns_before_the_save_under_powershell(
    powershell_host: PowerShellHost,
) -> None:
    """SessionEnd has a 1.5s budget, so the save must outlive the hook process."""
    result = powershell_host.run("SessionEnd")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {}
    # The recorder is still waiting for the release file: the hook did not wait
    # for it.
    assert powershell_host.recorded() == []

    powershell_host.release.touch()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if powershell_host.recorded() and not list(powershell_host.temp.glob("tmp*.tmp")):
            break
        time.sleep(0.05)
    assert powershell_host.recorded() == [_expected_call("SessionEnd")]
    assert not list(powershell_host.temp.glob("tmp*.tmp")), "payload file left behind"


@pytest.mark.parametrize("event", sorted(WRAPPER_SCRIPTS))
def test_missing_mempalace_fails_visibly_under_powershell(
    powershell_host: PowerShellHost, event: str
) -> None:
    (powershell_host.bin / "mempalace.cmd").unlink()

    result = powershell_host.run(event)

    assert result.returncode == 1
    assert result.stdout == b""
    assert b"could not find the mempalace command on PATH" in result.stderr
