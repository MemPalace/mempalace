"""The hook setup guides must wire what the Claude Code plugin wires."""

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_HOOKS = REPO_ROOT / ".claude-plugin" / "hooks" / "hooks.json"
REFERENCE = "hooks/README.md"
GUIDES = (
    "website/guide/hooks.md",
    "website/guide/claude-code-retention.md",
    "examples/HOOKS_TUTORIAL.md",
)


def _claude_code_hooks(relpath: str) -> dict:
    """The Claude Code settings block in a guide, with script paths cut to names."""
    text = (REPO_ROOT / relpath).read_text(encoding="utf-8")
    blocks = [json.loads(block) for block in re.findall(r"```json\n(.*?)```", text, re.DOTALL)]
    settings = [b["hooks"] for b in blocks if "mempal_save_hook.sh" in json.dumps(b.get("hooks"))]
    assert len(settings) == 1, f"{relpath}: expected one Claude Code hooks block"
    for groups in settings[0].values():
        for group in groups:
            for hook in group["hooks"]:
                hook["command"] = hook["command"].rsplit("/", 1)[-1]
    return settings[0]


def test_reference_wires_every_plugin_event():
    plugin = json.loads(PLUGIN_HOOKS.read_text(encoding="utf-8"))["hooks"]

    assert set(_claude_code_hooks(REFERENCE)) == set(plugin)


@pytest.mark.parametrize("guide", GUIDES)
def test_guide_wires_hooks_like_the_reference(guide):
    assert _claude_code_hooks(guide) == _claude_code_hooks(REFERENCE)
