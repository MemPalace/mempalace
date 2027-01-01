"""The published-package smoke test must go red when an install is broken.

A stand-in ``mempalace`` command plays each failure, so nothing here embeds or
downloads. The workflow runs the script against real installs.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "published-package.yml"

_spec = importlib.util.spec_from_file_location(
    "smoke_installed", REPO_ROOT / "scripts" / "smoke_installed.py"
)
smoke_installed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke_installed)

# Appends each call and its environment to calls.jsonl, then acts out MODE.
FAKE_CLI = """
import json, os, pathlib, sys
step = sys.argv[1]
with open(CALLS, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": sys.argv[1:], "env": dict(os.environ)}) + "\\n")
store = pathlib.Path(os.environ["MEMPALACE_PALACE_PATH"])
if step == "mine":
    if MODE == "mine-crashes":
        sys.exit("AttributeError: 'Tokenizer' object has no attribute 'enable_truncation'")
    store.mkdir()
    for note in pathlib.Path(sys.argv[2]).iterdir():
        (store / note.name).write_bytes(note.read_bytes())
if step == "search":
    if MODE == "search-crashes":
        sys.exit("Search error")
    print((store / ("bread.md" if MODE == "wrong-hit" else "decision.md")).read_text("utf-8"))
"""


@pytest.fixture
def fake_cli(tmp_path):
    def make(mode):
        calls = tmp_path / "calls.jsonl"
        script = tmp_path / "fake_mempalace.py"
        script.write_text(f"CALLS = {str(calls)!r}\nMODE = {mode!r}\n{FAKE_CLI}", encoding="utf-8")
        return [sys.executable, str(script)], calls

    return make


def test_passes_when_search_returns_the_mined_text(fake_cli, monkeypatch, tmp_path):
    monkeypatch.setenv("MEMPALACE_BACKEND", "qdrant")
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "real-palace"))
    command, calls = fake_cli("works")

    smoke_installed.smoke(command)

    seen = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    assert [call["args"][0] for call in seen] == ["--version", "mine", "search"]
    for call in seen:
        # The caller's palace and settings must not reach the smoke run.
        assert "MEMPALACE_BACKEND" not in call["env"]
        home = Path(call["env"]["HOME"])
        assert home != Path.home() and call["env"]["USERPROFILE"] == str(home)
        assert Path(call["env"]["MEMPALACE_PALACE_PATH"]).parent == home
        assert not home.exists(), "the temporary home should be gone"


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("mine-crashes", "'mine' exited with status 1"),
        ("search-crashes", "'search' exited with status 1"),
        ("wrong-hit", "'search' did not return the mined text"),
    ],
)
def test_fails_and_shows_the_output_when_a_step_breaks(fake_cli, capsys, mode, reason):
    command, _ = fake_cli(mode)
    with pytest.raises(smoke_installed.SmokeFailure, match=reason):
        smoke_installed.smoke(command)
    if mode == "mine-crashes":
        assert "enable_truncation" in capsys.readouterr().out


def test_missing_command_exits_nonzero_after_printing_the_versions(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(smoke_installed.sysconfig, "get_path", lambda name: str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert smoke_installed.main([]) == 1
    out = capsys.readouterr().out
    assert "\nchromadb==" in out
    assert "::error::SMOKE TEST FAILED: cannot run" in out


def test_query_shares_no_word_with_the_notes():
    """Otherwise keyword matching alone could pass while embedding is broken."""
    notes = " ".join(smoke_installed.NOTES.values()).lower()
    assert not [word for word in smoke_installed.QUERY.lower().split() if word in notes]


def test_workflow_runs_daily_without_secrets_or_a_pip_cache():
    text = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    triggers = workflow[True]  # YAML 1.1 reads the key `on` as a boolean.
    assert triggers["schedule"] and "workflow_dispatch" in triggers
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in text and "cache:" not in text
    assert "python scripts/smoke_installed.py" in text
