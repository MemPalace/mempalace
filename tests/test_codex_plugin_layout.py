"""Contract tests for hooks bundled in the repository-root Codex plugin."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS = Path("hooks/hooks.json")
FORWARDER = Path("hooks/codex/mempal-hook.sh")
RUNNER = Path(".codex-plugin/hooks/mempal-hook.sh")
RESOLVER = RUNNER.with_name("mempal_hook_run.sh")
SCRIPT_PATHS = (FORWARDER, RUNNER, RESOLVER)
HOOK_ACTIONS = {
    "SessionStart": "session-start",
    "Stop": "stop",
    "PreCompact": "precompact",
}
BASH = shutil.which("bash")
PAYLOAD = '{"session_id":"isolated","text":"测试"}\n'.encode()

needs_posix_bash = pytest.mark.skipif(
    os.name == "nt" or BASH is None, reason="Codex command and executable bits require POSIX Bash"
)


def test_default_codex_hook_configuration() -> None:
    path = REPO_ROOT / HOOKS
    assert path.is_file(), f"missing default Codex hook definition: {HOOKS}"
    entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    assert set(entries) == {*HOOK_ACTIONS, "SessionEnd"}
    # Codex gives SessionEnd 1 second by default and 3 at most.
    assert entries["SessionEnd"][0]["hooks"][0]["timeout"] == 3
    for event, action in {**HOOK_ACTIONS, "SessionEnd": "session-end"}.items():
        [entry] = entries[event]
        assert entry.get("matcher", "") in {"", "*"}
        [handler] = entry["hooks"]
        assert handler["type"] == "command"
        assert handler["command"] == f'"${{PLUGIN_ROOT}}/hooks/codex/mempal-hook.sh" {action}'


@pytest.mark.parametrize("script", SCRIPT_PATHS, ids=lambda path: path.as_posix())
def test_packaged_codex_hook_scripts(script: Path) -> None:
    path = REPO_ROOT / script
    assert path.resolve().is_relative_to(REPO_ROOT), f"{script} escapes the plugin root"
    assert path.is_file(), f"missing packaged Codex script: {script}"
    assert b"\r" not in path.read_bytes(), f"{script} must use LF line endings"
    if os.name != "nt":
        assert os.access(path, os.X_OK), f"packaged Codex script is not executable: {script}"


@pytest.fixture
def installed_plugin(tmp_path: Path) -> Path:
    snapshot = tmp_path / "installed MemPalace 插件"
    for relative in (HOOKS, *SCRIPT_PATHS):
        target = snapshot / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / relative, target)
    return snapshot


@pytest.fixture
def hook_env(tmp_path: Path, installed_plugin: Path) -> dict[str, str]:
    assert BASH is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mempalace = bin_dir / "mempalace"
    mempalace.write_text(
        """#!/bin/sh
printf '%s\\n' "$@" > "$MEMPAL_TEST_ARGS"
cat > "$MEMPAL_TEST_STDIN"
printf '{"fixture":true}\\n'
printf 'mempalace fixture stderr\\n' >&2
exit "$MEMPAL_TEST_EXIT"
""",
        encoding="utf-8",
    )
    mempalace.chmod(0o755)
    return {
        "PATH": os.pathsep.join((str(bin_dir), str(Path(BASH).parent), os.defpath)),
        "LC_ALL": "C",
        "PLUGIN_ROOT": str(installed_plugin),
        "MEMPAL_TEST_ARGS": str(tmp_path / "args.txt"),
        "MEMPAL_TEST_STDIN": str(tmp_path / "stdin.json"),
        "MEMPAL_TEST_EXIT": "0",
    }


def _event_command(snapshot: Path, event: str) -> list[str]:
    assert BASH is not None
    config = json.loads((snapshot / HOOKS).read_text(encoding="utf-8"))
    return [BASH, "-c", config["hooks"][event][0]["hooks"][0]["command"]]


@needs_posix_bash
@pytest.mark.parametrize(
    ("event", "action"),
    [*HOOK_ACTIONS.items(), (None, "stop")],
    ids=[*HOOK_ACTIONS, "original-runner"],
)
@pytest.mark.parametrize("exit_code", [0, 23])
def test_installed_codex_hook_preserves_process_contract(
    event: str | None,
    action: str,
    exit_code: int,
    installed_plugin: Path,
    hook_env: dict[str, str],
    tmp_path: Path,
) -> None:
    command = (
        _event_command(installed_plugin, event)
        if event is not None
        else [str(installed_plugin / RUNNER), action]
    )
    hook_env["MEMPAL_TEST_EXIT"] = str(exit_code)
    result = subprocess.run(
        command, input=PAYLOAD, capture_output=True, cwd=tmp_path, env=hook_env, timeout=10
    )

    assert result.returncode == exit_code, result.stderr
    assert result.stdout == b'{"fixture":true}\n'
    assert result.stderr == b"mempalace fixture stderr\n"
    assert Path(hook_env["MEMPAL_TEST_ARGS"]).read_text(encoding="utf-8").splitlines() == [
        "hook",
        "run",
        "--hook",
        action,
        "--harness",
        "codex",
    ]
    assert Path(hook_env["MEMPAL_TEST_STDIN"]).read_bytes() == PAYLOAD


@needs_posix_bash
@pytest.mark.parametrize("script", SCRIPT_PATHS, ids=lambda path: path.as_posix())
def test_installed_codex_hook_reports_missing_script(
    script: Path, installed_plugin: Path, hook_env: dict[str, str], tmp_path: Path
) -> None:
    (installed_plugin / script).unlink()
    result = subprocess.run(
        _event_command(installed_plugin, "Stop"),
        input=PAYLOAD,
        capture_output=True,
        cwd=tmp_path,
        env=hook_env,
        timeout=10,
    )

    assert result.returncode == 127, result.stderr
    assert script.name.encode() in result.stderr
    assert result.stdout == b""
    assert not Path(hook_env["MEMPAL_TEST_ARGS"]).exists()


@needs_posix_bash
def test_installed_codex_hook_requires_an_executable_forwarder(
    installed_plugin: Path, hook_env: dict[str, str], tmp_path: Path
) -> None:
    (installed_plugin / FORWARDER).chmod(0o644)
    result = subprocess.run(
        _event_command(installed_plugin, "Stop"),
        input=PAYLOAD,
        capture_output=True,
        cwd=tmp_path,
        env=hook_env,
        timeout=10,
    )

    assert result.returncode == 126, result.stderr
    assert b"Permission denied" in result.stderr
    assert not Path(hook_env["MEMPAL_TEST_ARGS"]).exists()
