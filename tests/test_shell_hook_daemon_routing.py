"""Editor shell hooks must use the hooks policy even when CLI policy differs."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mempalace import cli, daemon, hooks_cli

ROOT = Path(__file__).resolve().parents[1]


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
        ["mempalace", "mine", target, "--mode", "convos", "--wing", "demo", "--hook-routing"],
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
        assert payload["wing"] == "demo"
        assert payload["mode"] == "convos"
        assert options["auto_start"] is False
        assert options["wait"] is True


HOOKS = [
    "cursor/mempal_save_hook_cursor.sh",
    "cursor/mempal_precompact_hook_cursor.sh",
    "antigravity/mempal_save_hook_antigravity.sh",
]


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
    # Keep Stop blocked until its caller has received the hook response.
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
        **os.environ,
        "HOME": str(home),
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "MEMPAL_PYTHON": str(bin_dir / "python") if override or "antigravity" in hook else "",
        "MEMPAL_SAVE_INTERVAL": "1",
        "MEMPAL_DIR": str(project),
        "ROUTING_CALLS": str(calls),
        "PROBE_GATE": str(tmp_path / "probe-gate"),
    }
    hook_path = ROOT / "hooks" / hook
    gate = Path(env["PROBE_GATE"])
    if "precompact" in hook:
        gate.touch()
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
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "MEMPAL_PYTHON": sys.executable,
            "MEMPALACE_HOOK_WRITE_ROUTING": "require",
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    log = tmp_path / ".mempalace/hook_state/cursor_hook.log"
    assert "no direct ChromaDB fallback" in log.read_text()
    assert "snapshotted" not in json.loads(result.stdout)["user_message"]
