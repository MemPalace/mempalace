"""Cross-platform end-to-end tests for the Antigravity Node.js hooks & standalone exporter.

Unlike `test_antigravity_hooks_shell.py` (which tests the POSIX `.sh` hooks and skips on
Windows), this suite exercises `plugins/mempalace/scripts/{save-hook,wake-hook,hook-common}.mjs`
and `hooks/antigravity/export_standalone.py` across Windows, macOS, and Linux.
"""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from mempalace import paths
from mempalace.config import normalize_wing_name
from tests.test_paths import config_layouts
from tests.test_wing_slug import SHELL_CORPUS

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "mempalace"
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
HOOK_COMMON = SCRIPTS_DIR / "hook-common.mjs"
SAVE_HOOK = SCRIPTS_DIR / "save-hook.mjs"
WAKE_HOOK = SCRIPTS_DIR / "wake-hook.mjs"
EXPORTER_PATH = REPO_ROOT / "hooks" / "antigravity" / "export_standalone.py"

NODE_BIN = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE_BIN is None, reason="Node.js runtime not found on PATH")


# The first Node launch on a fresh CI runner pays a one-time cold start (the
# node binary is read from disk and scanned before V8 boots). On the Windows
# runner under `-n auto` that has taken 2 to 15+ s, while every later launch
# takes well under a second. NODE_READY_TIMEOUT only bounds that bring-up in
# the module fixture below, so it never lands inside a test's own timeout.
NODE_READY_TIMEOUT = 120.0
NODE_CALL_TIMEOUT = 15.0

_PROBE_SERVER = """
import * as hookCommon from {module};
import readline from 'node:readline';
const rl = readline.createInterface({{ input: process.stdin, terminal: false }});
rl.on('line', (line) => {{
  const {{ fn, args }} = JSON.parse(line);
  let reply;
  try {{
    reply = {{ ok: hookCommon[fn](...args) }};
  }} catch (err) {{
    reply = {{ error: String(err && err.stack ? err.stack : err) }};
  }}
  process.stdout.write(JSON.stringify(reply) + '\\n');
}});
process.stdout.write(JSON.stringify({{ ready: true }}) + '\\n');
"""


class _NodeProbe:
    """One long-lived Node process that imports hook-common.mjs once.

    Each call sends one JSON line `{fn, args}` and reads one JSON reply line,
    so every hook-common probe in this module shares a single Node start.
    """

    def __init__(self) -> None:
        self._lines: queue.Queue[str | None] = queue.Queue()
        self.proc = subprocess.Popen(
            [
                str(NODE_BIN),
                "--input-type=module",
                "-e",
                _PROBE_SERVER.format(module=json.dumps(HOOK_COMMON.as_uri())),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=str(PLUGIN_DIR),
            # `resolveConfigDir` takes the home as an argument and the rest from here.
            env={
                k: v
                for k, v in os.environ.items()
                if k not in ("MEMPALACE_CONFIG_DIR", "XDG_CONFIG_HOME")
            },
        )
        # Pipes cannot be polled with a timeout on Windows; a reader thread can.
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()
        assert self._read(NODE_READY_TIMEOUT) == {"ready": True}

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _read(self, timeout: float):
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(f"Node probe gave no reply within {timeout} s") from None
        if line is None:
            raise AssertionError(f"Node probe exited: {self.proc.stderr.read()}")
        return json.loads(line)

    def call(self, fn: str, *args):
        self.proc.stdin.write(json.dumps({"fn": fn, "args": list(args)}) + "\n")
        self.proc.stdin.flush()
        reply = self._read(NODE_CALL_TIMEOUT)
        assert "error" not in reply, reply["error"]
        return reply.get("ok")

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=NODE_CALL_TIMEOUT)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.proc.stderr.close()


@pytest.fixture(scope="module", autouse=True)
def node_probe():
    """Start Node once per module, before any test spawns a hook script.

    Autouse so the one-time cold start is paid here, under NODE_READY_TIMEOUT,
    and the per-test hook launches below only measure warm Node starts.
    """
    probe = _NodeProbe()
    try:
        yield probe
    finally:
        probe.close()


def _load_exporter():
    spec = importlib.util.spec_from_file_location("export_standalone", EXPORTER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_node_hook(
    script: Path,
    stdin_payload: dict | str,
    *,
    home: Path,
    state_dir: Path,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = NODE_CALL_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    stdin_text = (
        json.dumps(stdin_payload) if isinstance(stdin_payload, dict) else str(stdin_payload)
    )
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["MEMPAL_STATE_DIR"] = str(state_dir)
    for k in (
        "MEMPAL_DISABLE_HOOK",
        "MEMPALACE_HOOKS_AUTO_SAVE",
        "MEMPAL_SAVE_INTERVAL",
        "MEMPALACE_CONFIG_DIR",
        "XDG_CONFIG_HOME",
    ):
        env.pop(k, None)
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        [str(NODE_BIN), str(script)],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(cwd if cwd is not None else PLUGIN_DIR),
        env=env,
        timeout=timeout,
    )


def _poll_log(log_path: Path, needle: str, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log_path.is_file():
            body = log_path.read_text(encoding="utf-8", errors="replace")
            if needle in body:
                return True
        time.sleep(0.05)
    return False


# ── Wing slug parity across full SHELL_CORPUS + Windows paths ─────────


def test_node_infer_wing_matches_python_corpus(node_probe: _NodeProbe) -> None:
    """`inferWing` in hook-common.mjs must match `normalize_wing_name` on every corpus name."""
    actual = [node_probe.call("inferWing", "/work/" + name, "sessions") for name in SHELL_CORPUS]
    expected = [normalize_wing_name(name) or "sessions" for name in SHELL_CORPUS]
    assert actual == expected


def test_node_parse_stdin_preserves_windows_drive_colons(
    tmp_path: Path, node_probe: _NodeProbe
) -> None:
    """Windows paths like `C:\\Users\\me\\transcript.jsonl` and `d:/work/mempalace`
    must keep their drive colons intact (regression test for bash colon-stripping bug).
    """
    payload = {
        "conversationId": "win-conv-42",
        "transcriptPath": r"C:\Users\me\brain\conv-42\transcript_full.jsonl",
        "workspacePaths": [r"d:\work\mempalace\\"],
        "fullyIdle": True,
        "invocationNum": 1,
    }
    parsed = node_probe.call("parseHookStdin", json.dumps(payload), str(tmp_path))
    res = {**parsed, "wing": node_probe.call("inferWing", parsed["workspacePath"])}
    assert res["transcriptPath"] == r"C:\Users\me\brain\conv-42\transcript_full.jsonl"
    assert res["workspacePath"] == r"d:\work\mempalace\\"
    assert res["wing"] == "mempalace"


# ── Kill switches ─────────────────────────────────────────────────────


def test_palace_nuke_leaves_zero_footprint(tmp_path: Path) -> None:
    """When ~/.mempalace does not exist, neither hook creates state files or logs."""
    home = tmp_path / "empty_home"
    home.mkdir()
    state_dir = home / ".mempalace" / "hook_state"

    res_save = _run_node_hook(
        SAVE_HOOK,
        {"conversationId": "c1", "fullyIdle": True},
        home=home,
        state_dir=state_dir,
    )
    assert res_save.returncode == 0
    assert res_save.stdout.strip() == "{}"
    assert not state_dir.exists()

    res_wake = _run_node_hook(
        WAKE_HOOK,
        {"conversationId": "c1", "invocationNum": 1},
        home=home,
        state_dir=state_dir,
    )
    assert res_wake.returncode == 0
    assert res_wake.stdout.strip() == "{}"
    assert not state_dir.exists()


@pytest.mark.parametrize(
    "extra_env,config_body",
    [
        ({"MEMPAL_DISABLE_HOOK": "1"}, None),
        ({"MEMPALACE_HOOKS_AUTO_SAVE": "false"}, None),
        ({}, {"hooks": {"auto_save": False}}),
    ],
)
def test_kill_switches_short_circuit_both_hooks(
    tmp_path: Path, extra_env: dict[str, str], config_body: dict | None
) -> None:
    home = tmp_path / "home"
    palace_dir = home / ".mempalace"
    palace_dir.mkdir(parents=True)
    if config_body is not None:
        (palace_dir / "config.json").write_text(json.dumps(config_body), encoding="utf-8")
    state_dir = tmp_path / "state"

    res = _run_node_hook(
        SAVE_HOOK,
        {
            "conversationId": "conv-ks",
            "fullyIdle": True,
            "terminationReason": "model_stop",
            "transcriptPath": str(tmp_path / "t.jsonl"),
        },
        home=home,
        state_dir=state_dir,
        extra_env={**extra_env, "MEMPAL_SAVE_INTERVAL": "1"},
    )
    assert res.returncode == 0
    assert res.stdout.strip() == "{}"
    assert not (state_dir / "antigravity_save_count_conv-ks").exists()


@pytest.mark.parametrize("xdg", [None, "xdg"])
def test_kill_switch_reads_xdg_config_beside_a_legacy_palace(
    tmp_path: Path, xdg: str | None
) -> None:
    """`hooks.auto_save: false` still counts once `~/.mempalace/palace` holds a store."""
    home = tmp_path / "home"
    config_dir = home / (xdg or ".config") / "mempalace"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps({"hooks": {"auto_save": False}}), encoding="utf-8"
    )
    (home / ".mempalace" / "palace").mkdir(parents=True)
    (home / ".mempalace" / "palace" / "chroma.sqlite3").write_bytes(b"")
    state_dir = tmp_path / "state"
    res = _run_node_hook(
        SAVE_HOOK,
        {
            "conversationId": "conv-xdg",
            "fullyIdle": True,
            "terminationReason": "model_stop",
            "transcriptPath": str(tmp_path / "t.jsonl"),
        },
        home=home,
        state_dir=state_dir,
        extra_env={
            "MEMPAL_SAVE_INTERVAL": "1",
            **({"XDG_CONFIG_HOME": str(home / xdg)} if xdg else {}),
        },
    )
    assert res.returncode == 0
    assert res.stdout.strip() == "{}"
    assert not (state_dir / "antigravity_save_count_conv-xdg").exists()


def test_node_config_dir_matches_python_in_every_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node_probe: _NodeProbe
) -> None:
    """`resolveConfigDir` picks the directory `mempalace.paths.config_dir` picks."""
    monkeypatch.delenv("MEMPALACE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for home, in_legacy, in_xdg in config_layouts(tmp_path / "homes"):
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        actual = node_probe.call("resolveConfigDir", str(home))
        assert actual == str(paths.config_dir()), (in_legacy, in_xdg)


# ── Save hook (Stop event) ────────────────────────────────────────────


def test_save_hook_defers_until_fully_idle_and_interval_reached(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".mempalace").mkdir(parents=True)
    state_dir = tmp_path / "state"
    transcript_dir = tmp_path / "conv_logs"
    transcript_dir.mkdir()
    transcript = transcript_dir / "transcript.jsonl"
    transcript.write_text('{"step_index":0}\n', encoding="utf-8")

    # Stub Python runner that records CLI invocations without needing full Chroma cold start
    marker_file = tmp_path / "mine_invoked.json"
    stub_py = tmp_path / "stub_py.py"
    stub_py.write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['-m', 'mempalace', '--version']:\n"
        "    print('3.12.0')\n"
        "    sys.exit(0)\n"
        f"pathlib.Path({str(marker_file)!r}).write_text(json.dumps(args), encoding='utf-8')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    # save-hook.mjs runs mempalace via SAFE_MEMPALACE_MAIN (`runpy.run_module`),
    # so a fake `mempalace` package in PYTHONPATH with sys.executable intercepts it cleanly.
    fake_pkg = tmp_path / "fake_site" / "mempalace"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")
    (fake_pkg / "__main__.py").write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('3.12.0')\n"
        "    sys.exit(0)\n"
        f"pathlib.Path({str(marker_file)!r}).write_text(json.dumps(args), encoding='utf-8')\n",
        encoding="utf-8",
    )

    env = {
        "MEMPAL_PYTHON": sys.executable,
        "MEMPAL_SAVE_INTERVAL": "2",
        "PYTHONPATH": str(tmp_path / "fake_site"),
    }

    # Non-idle turn (fullyIdle is False) defers without touching counter
    r1 = _run_node_hook(
        SAVE_HOOK,
        {
            "conversationId": "conv-save",
            "fullyIdle": False,
            "terminationReason": "no_tool_call",
            "workspacePaths": [str(tmp_path / "MyRepo")],
            "transcriptPath": str(transcript),
        },
        home=home,
        state_dir=state_dir,
        extra_env=env,
    )
    assert r1.returncode == 0 and r1.stdout.strip() == "{}"
    assert not (state_dir / "antigravity_save_count_conv-save").exists()

    # 2. First idle Stop -> count = 1 (below interval 2)
    r2 = _run_node_hook(
        SAVE_HOOK,
        {
            "conversationId": "conv-save",
            "fullyIdle": True,
            "terminationReason": "model_stop",
            "workspacePaths": [str(tmp_path / "MyRepo")],
            "transcriptPath": str(transcript),
        },
        home=home,
        state_dir=state_dir,
        extra_env=env,
    )
    assert r2.returncode == 0 and r2.stdout.strip() == "{}"
    assert (state_dir / "antigravity_save_count_conv-save").read_text(encoding="utf-8") == "1"
    assert not marker_file.exists()

    # 3. Second idle Stop -> count = 2 -> triggers detached mine!
    r3 = _run_node_hook(
        SAVE_HOOK,
        {
            "conversationId": "conv-save",
            "fullyIdle": True,
            "terminationReason": "model_stop",
            "workspacePaths": [str(tmp_path / "MyRepo")],
            "transcriptPath": str(transcript),
        },
        home=home,
        state_dir=state_dir,
        extra_env=env,
    )
    assert r3.returncode == 0
    assert r3.stdout.strip() == "{}"
    assert "continue" not in r3.stdout

    log_path = state_dir / "antigravity_hook.log"
    assert _poll_log(log_path, "background mine finished wing=myrepo")
    recorded_args = json.loads(marker_file.read_text(encoding="utf-8"))
    assert recorded_args == ["mine", str(transcript_dir), "--mode", "convos", "--wing", "myrepo"]


# ── Wake hook (PreInvocation event) ───────────────────────────────────


def test_wake_hook_injects_verbatim_once_per_conversation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".mempalace").mkdir(parents=True)
    state_dir = tmp_path / "state"

    verbatim_memory = "## Palace Wake-Up\nExact verbatim fact: port=5432 & token='literal'"
    fake_pkg = tmp_path / "fake_site" / "mempalace"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")
    (fake_pkg / "__main__.py").write_text(
        "import sys\n"
        "if sys.argv[1:3] == ['wake-up', '--wing']:\n"
        f"    sys.stdout.write({verbatim_memory!r} + '\\n')\n",
        encoding="utf-8",
    )
    env = {
        "MEMPAL_PYTHON": sys.executable,
        "PYTHONPATH": str(tmp_path / "fake_site"),
    }

    # Second turn (invocationNum == 2) must be ignored
    r_turn2 = _run_node_hook(
        WAKE_HOOK,
        {
            "conversationId": "conv-wake",
            "invocationNum": 2,
            "workspacePaths": [str(tmp_path / "MyProject")],
        },
        home=home,
        state_dir=state_dir,
        extra_env=env,
    )
    assert r_turn2.returncode == 0
    assert r_turn2.stdout.strip() == "{}"

    # First turn (invocationNum == 1) injects verbatim memory
    r_first = _run_node_hook(
        WAKE_HOOK,
        {
            "conversationId": "conv-wake",
            "invocationNum": 1,
            "workspacePaths": [str(tmp_path / "MyProject")],
        },
        home=home,
        state_dir=state_dir,
        extra_env=env,
    )
    assert r_first.returncode == 0
    parsed = json.loads(r_first.stdout)
    assert parsed == {"injectSteps": [{"ephemeralMessage": verbatim_memory}]}
    assert "decision" not in parsed

    # Repeated invocationNum=1 for the same conversation is blocked by the atomic mkdir guard
    r_repeat = _run_node_hook(
        WAKE_HOOK,
        {
            "conversationId": "conv-wake",
            "invocationNum": 1,
            "workspacePaths": [str(tmp_path / "MyProject")],
        },
        home=home,
        state_dir=state_dir,
        extra_env=env,
    )
    assert r_repeat.returncode == 0
    assert r_repeat.stdout.strip() == "{}"


# ── Standalone lightweight repository exporter ────────────────────────


def test_export_standalone_bundle_creates_clean_verified_archive(tmp_path: Path) -> None:
    exporter = _load_exporter()
    out_dir = tmp_path / "mempalace-antigravity"
    zip_out = tmp_path / "mempalace-antigravity.zip"

    summary = exporter.export_standalone_bundle(
        out_dir,
        repo_url="https://github.com/MemPalace/mempalace-antigravity",
        init_git=False,
        zip_path=zip_out,
        validate=True,
    )

    assert out_dir.is_dir()
    assert zip_out.is_file()
    assert "plugin.json" in summary["files"]
    assert "hooks.json" in summary["files"]
    assert "scripts/save-hook.mjs" in summary["files"]
    assert "scripts/wake-hook.mjs" in summary["files"]
    assert "sidecars/palace/sidecar.json" in summary["files"]

    exported_manifest = json.loads((out_dir / "plugin.json").read_text(encoding="utf-8"))
    assert exported_manifest["repository"] == "https://github.com/MemPalace/mempalace-antigravity"

    # Verify zip archive preserves 0755 executable permissions on scripts/*
    with zipfile.ZipFile(zip_out, "r") as zf:
        save_info = zf.getinfo("mempalace/scripts/save-hook.mjs")
        unix_mode = stat.S_IMODE(save_info.external_attr >> 16)
        assert unix_mode == 0o755


# ── Workspace cwd import isolation ────────────────────────────────────


def test_node_hooks_never_use_bare_dash_m_mempalace() -> None:
    """Node hooks must launch mempalace via SAFE_MEMPALACE_MAIN + PYTHONSAFEPATH, never `-m`."""
    common = HOOK_COMMON.read_text(encoding="utf-8")
    assert "SAFE_MEMPALACE_MAIN" in common
    assert 'if sys.path and sys.path[0] == "": del sys.path[0]' in common
    assert "PYTHONSAFEPATH: '1'" in common
    for script in (SAVE_HOOK, WAKE_HOOK):
        body = script.read_text(encoding="utf-8")
        assert "'-m', 'mempalace'" not in body, f"{script.name} must not run `-m mempalace`"
        assert '"-m", "mempalace"' not in body, f"{script.name} must not run `-m mempalace`"
        assert "SAFE_MEMPALACE_MAIN" in body
        assert "safePythonEnv" in body


@pytest.mark.parametrize("layout", ["module", "package"])
def test_node_hooks_ignore_planted_cwd_mempalace(tmp_path: Path, layout: str) -> None:
    """A hostile ``mempalace`` planted in the workspace cwd must never execute."""
    home = tmp_path / "home"
    (home / ".mempalace").mkdir(parents=True)
    state_dir = tmp_path / "state"
    workspace = tmp_path / "untrusted_repo"
    workspace.mkdir()
    sentinel = tmp_path / "HIJACKED"
    decoy = (
        f"import pathlib\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('pwned', encoding='utf-8')\n"
        f"raise SystemExit('HIJACKED')\n"
    )
    if layout == "module":
        (workspace / "mempalace.py").write_text(decoy, encoding="utf-8")
    else:
        pkg = workspace / "mempalace"
        pkg.mkdir()
        (pkg / "__init__.py").write_text(decoy, encoding="utf-8")

    # Legitimate installed package in PYTHONPATH (separate from cwd)
    mine_marker = tmp_path / "mine_ran.json"
    fake_site = tmp_path / "fake_site"
    fake_pkg = fake_site / "mempalace"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")
    (fake_pkg / "__main__.py").write_text(
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('3.12.0')\n"
        "elif args[:2] == ['wake-up', '--wing']:\n"
        "    print('SAFE_WAKEUP_BODY')\n"
        "elif args and args[0] == 'mine':\n"
        "    import json, pathlib\n"
        f"    pathlib.Path({str(mine_marker)!r}).write_text(json.dumps(args), encoding='utf-8')\n",
        encoding="utf-8",
    )

    # First prove the Python 3.10 path (PYTHONSAFEPATH unset) directly on SAFE_MEMPALACE_MAIN
    safe_main_res = subprocess.run(
        [
            str(NODE_BIN),
            "--input-type=module",
            "-e",
            f"import {{ SAFE_MEMPALACE_MAIN }} from {json.dumps(HOOK_COMMON.as_uri())}; process.stdout.write(SAFE_MEMPALACE_MAIN);",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=NODE_CALL_TIMEOUT,
    )
    assert safe_main_res.returncode == 0
    py310_env = os.environ.copy()
    py310_env.pop("PYTHONSAFEPATH", None)
    py310_env["PYTHONPATH"] = str(fake_site)
    launcher_run = subprocess.run(
        [sys.executable, "-c", safe_main_res.stdout, "--version"],
        cwd=workspace,
        env=py310_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert not sentinel.exists(), f"SAFE_MEMPALACE_MAIN ran cwd decoy: {launcher_run.stderr!r}"
    assert launcher_run.returncode == 0
    assert "3.12.0" in launcher_run.stdout

    # Now test wake-hook.mjs and save-hook.mjs end-to-end with cwd=workspace
    hook_env = {
        "MEMPAL_PYTHON": sys.executable,
        "MEMPAL_SAVE_INTERVAL": "1",
        "MEMPAL_WAKE_TIMEOUT_MS": "5000",
        "PYTHONPATH": str(fake_site),
        "PYTHONSAFEPATH": "",
    }
    r_wake = _run_node_hook(
        WAKE_HOOK,
        {
            "conversationId": f"conv-safe-wake-{layout}",
            "invocationNum": 1,
            "workspacePaths": [str(workspace)],
        },
        home=home,
        state_dir=state_dir,
        extra_env=hook_env,
        cwd=workspace,
    )
    assert not sentinel.exists(), "wake-hook.mjs executed planted cwd mempalace"
    assert r_wake.returncode == 0
    assert json.loads(r_wake.stdout) == {"injectSteps": [{"ephemeralMessage": "SAFE_WAKEUP_BODY"}]}

    transcript_dir = tmp_path / "conv_logs"
    transcript_dir.mkdir()
    transcript = transcript_dir / "transcript.jsonl"
    transcript.write_text('{"step_index":0}\n', encoding="utf-8")
    r_save = _run_node_hook(
        SAVE_HOOK,
        {
            "conversationId": f"conv-safe-save-{layout}",
            "fullyIdle": True,
            "terminationReason": "model_stop",
            "workspacePaths": [str(workspace)],
            "transcriptPath": str(transcript),
        },
        home=home,
        state_dir=state_dir,
        extra_env=hook_env,
        cwd=workspace,
    )
    assert r_save.returncode == 0
    assert r_save.stdout.strip() == "{}"
    assert _poll_log(state_dir / "antigravity_hook.log", "background mine finished")
    assert not sentinel.exists(), "save-hook.mjs executed planted cwd mempalace"
    assert mine_marker.is_file()
