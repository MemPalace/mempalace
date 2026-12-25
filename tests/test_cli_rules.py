"""Tests for `mempalace rules` — the canonical shared-brain rules renderer."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from mempalace.instructions_cli import (
    COORDINATION_SKILL_POINTER,
    MCP_LIGHT_SUBSTITUTIONS,
    SHARED_BRAIN_RULES_FILE,
    apply_coordination_shape,
    apply_mcp_shape,
    render_shared_brain_rules,
)

REPO_ROOT = Path(__file__).parent.parent
PROTOCOL_DOC = REPO_ROOT / "integrations" / "shared" / "coordination-protocol.md"
LOGSTREAM_SKILL = REPO_ROOT / "skills" / "mempalace-logstream" / "SKILL.md"


def _snippet_from_protocol_doc() -> str:
    """The ```text fence under '## System-Prompt Snippet' in the canonical doc."""
    text = PROTOCOL_DOC.read_text(encoding="utf-8")
    match = re.search(
        r"^## System-Prompt Snippet$.*?^```text$\n(.*?)^```$",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match, "coordination-protocol.md lost its System-Prompt Snippet fence"
    return match.group(1)


def _strip_tool_tokens(text: str) -> str:
    """Replace classic and light tool tokens so the remaining prose can be compared."""
    tokens = [full for full, _light in MCP_LIGHT_SUBSTITUTIONS]
    tokens.extend(light for _full, light in MCP_LIGHT_SUBSTITUTIONS)
    for token in sorted(set(tokens), key=len, reverse=True):
        text = text.replace(token, "<TOOL>")
    return text


class TestSharedBrainRulesTemplate:
    def test_packaged_template_matches_canonical_doc(self):
        """The doc says it is the single source of truth; the packaged copy the
        CLI renders must be byte-identical, or the two drift per-agent — the
        exact failure the template exists to prevent."""
        assert SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8") == _snippet_from_protocol_doc()

    def test_website_guide_copy_matches_canonical_doc(self):
        """website/guide/shared-brain.md embeds the snippet for readers; it
        drifts silently without a pin (there is no runtime path through it)."""
        guide = REPO_ROOT / "website" / "guide" / "shared-brain.md"
        match = re.search(
            r"^## 5\. Wire the protocol into each agent$.*?^```text$\n(.*?)^```$",
            guide.read_text(encoding="utf-8"),
            flags=re.MULTILINE | re.DOTALL,
        )
        assert match, "shared-brain.md lost its snippet fence"
        assert match.group(1) == SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8")

    def test_template_keeps_the_identity_placeholders(self):
        content = SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8")
        assert "<HOST>" in content
        assert "<HARNESS>" in content
        assert "<PROJECT>" in content
        assert "<AGENT_ID>" not in content

    def test_identity_parameter_is_named_per_tool_class(self):
        """The writer argument is not the same on every tool: drawers and
        checkpoint take 'added_by', diary 'agent_name', events/tasks/acks and
        patches 'from_agent', artifacts 'created_by'. The old universal
        'from_agent/created_by in every call' claim was literally unusable and
        cost agents their writer attribution, so it must not come back."""
        content = SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8")
        collapsed = " ".join(content.split())
        assert "in every MemPalace call" not in collapsed
        assert "from_agent/created_by" not in collapsed
        assert "`added_by` for drawers and checkpoint" in collapsed
        assert "`agent_name` for diary entries" in collapsed
        assert "`from_agent` for events, tasks, acks" in collapsed
        assert "`created_by` for artifacts" in collapsed

    @pytest.mark.parametrize(
        ("param", "tools"),
        [
            ("added_by", ("mempalace_add_drawer", "mempalace_checkpoint")),
            ("agent_name", ("mempalace_diary_write",)),
            (
                "from_agent",
                (
                    "mempalace_event_append",
                    "mempalace_task_create",
                    "mempalace_event_ack",
                    "mempalace_patch_submit",
                ),
            ),
            ("created_by", ("mempalace_artifact_put",)),
        ],
    )
    def test_named_identity_parameter_is_declared_by_those_tools(self, param, tools):
        """Each identity name the rules give must be a property the tool
        schemas declare today; tools/call refuses an undeclared argument with
        -32602, so a rename on either side would make the rules unusable again.
        The light server's palace_exec/palace_coordinate must accept it too."""
        from mempalace.mcp_light_server import LIGHT_TOOLS
        from mempalace.mcp_server import TOOLS

        collapsed = " ".join(SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8").split())
        assert f"`{param}` for " in collapsed
        for tool in tools:
            assert param in TOOLS[tool]["input_schema"]["properties"], f"{tool} lacks {param}"
        light_tool = "palace_exec" if param in ("added_by", "agent_name") else "palace_coordinate"
        assert param in LIGHT_TOOLS[light_tool]["input_schema"]["properties"]

    def test_watcher_triggers_are_imperative_and_enumerated(self):
        """A capability-conditional watcher rule ('if your harness can...')
        reads as optional and agents skip it. Declared-idle chat plus an
        enumerated listen/claim/delegate list is the load-bearing sentence."""
        content = SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8")
        collapsed = " ".join(content.lower().split())
        assert "do not arm a background watcher at session start" in collapsed
        assert "the user asked you to listen" in collapsed
        assert "status=claimed" in collapsed
        assert "you delegate" in collapsed
        assert "if your harness can run a background process, start" not in collapsed
        assert "always include a topic" not in collapsed


class TestRenderSharedBrainRules:
    def test_substitutes_tuple_everywhere(self):
        rendered = render_shared_brain_rules("windows", "grok", "mempalace")
        assert "<HOST>" not in rendered
        assert "<HARNESS>" not in rendered
        assert "<PROJECT>" not in rendered
        assert "windows:grok:<project>" in rendered
        assert "windows:grok:mempalace" in rendered
        # The default names the full mempalace-mcp server the plugins and skills register.
        assert "mempalace_event_list" in rendered
        assert "palace_coordinate EVENT LIST" not in rendered

        light = render_shared_brain_rules("windows", "grok", "mempalace", mcp="light")
        assert "palace_coordinate EVENT LIST" in light
        assert "--mcp light" in light.splitlines()[0]

    def test_light_mcp_swaps_tool_tokens_only(self):
        full = render_shared_brain_rules("mac", "claude", "myapp", mcp="full")
        light = render_shared_brain_rules("mac", "claude", "myapp", mcp="light")
        assert "palace_coordinate EVENT LIST" in light
        assert "mempalace_event_list" not in light
        assert "mempalace logstream watch" in light
        assert "mempalace logstream watch" in full
        assert "`added_by` for drawers and checkpoint" in light
        # The start marker records --mcp light so a re-render keeps the same
        # tool names; the body prose otherwise stays identical.
        assert "--mcp light" in light.splitlines()[0]
        assert "--mcp light" not in full.splitlines()[0]
        assert _strip_tool_tokens(full.split("\n", 1)[1]) == _strip_tool_tokens(
            light.split("\n", 1)[1]
        )

    def test_apply_mcp_shape_rejects_unknown(self):
        with pytest.raises(ValueError, match="full"):
            apply_mcp_shape("x", "pql")

    def test_wrapped_in_sync_markers(self):
        rendered = render_shared_brain_rules("aero", "opencode", "myapp")
        lines = rendered.splitlines()
        assert lines[0].startswith("<!-- mempalace-shared-brain:start")
        assert lines[-1] == "<!-- mempalace-shared-brain:end -->"
        assert "canonical source" in lines[0]
        assert "--host aero --harness opencode --project myapp" in lines[0]

    @pytest.mark.parametrize(
        "bad",
        ["", "   ", "two words", "tab\tid", "x-->", "a{b}", "Windows", "grok:tui", "MemPalace"],
    )
    def test_rejects_non_token_components(self, bad):
        """Each component is a lowercase token; colons join them, they are not inside them."""
        with pytest.raises(ValueError):
            render_shared_brain_rules(bad, "grok", "mempalace")
        with pytest.raises(ValueError):
            render_shared_brain_rules("windows", bad, "mempalace")
        with pytest.raises(ValueError):
            render_shared_brain_rules("windows", "grok", bad)


class TestCoordinationSkillMode:
    def test_default_is_inline_and_unchanged(self):
        default = render_shared_brain_rules("mac", "claude", "myapp")
        assert default == render_shared_brain_rules("mac", "claude", "myapp", coordination="inline")
        assert "--coordination" not in default
        assert "mempalace-logstream" not in default
        assert "mempalace_event_list" in default

    def test_skill_mode_keeps_memory_and_points_at_the_skill(self):
        rendered = render_shared_brain_rules("mac", "claude", "myapp", coordination="skill")
        # Identity and memory rules stay in the always-loaded block.
        assert "mac:claude:<project>" in rendered
        assert "mempalace_search" in rendered
        assert "mempalace_add_drawer" in rendered
        # The declared-idle rule stays verbatim; the protocol detail moves to the skill.
        collapsed = " ".join(rendered.lower().split())
        assert "do not arm a background watcher at session start" in collapsed
        assert "engage the logstream when collaborating, delegating" in collapsed
        assert "load the `mempalace-logstream` skill" in collapsed
        assert "mempalace_event_list" not in rendered
        assert "mempalace logstream watch" not in rendered
        assert "mempalace_patch_submit" not in rendered
        assert rendered.splitlines()[-1] == "<!-- mempalace-shared-brain:end -->"

    def test_skill_mode_marker_reproduces_the_render(self):
        """A later in-place re-render must not silently restore the inline section."""
        first_line = render_shared_brain_rules(
            "mac", "claude", "myapp", coordination="skill"
        ).splitlines()[0]
        assert "--host mac --harness claude --project myapp --coordination skill" in first_line

    def test_skill_mode_composes_with_light_mcp(self):
        light = render_shared_brain_rules(
            "mac", "claude", "myapp", mcp="light", coordination="skill"
        )
        assert "palace_query FIND" in light
        assert "mempalace_search" not in light
        assert "mempalace-logstream" in light
        first_line = light.splitlines()[0]
        assert "--mcp light --coordination skill" in first_line

    def test_rejects_unknown_coordination(self):
        with pytest.raises(ValueError, match="inline"):
            apply_coordination_shape("x", "plugin")

    def test_rejects_template_without_the_section(self):
        with pytest.raises(ValueError, match="Coordination"):
            apply_coordination_shape("no heading here\n", "skill")

    def test_rejects_template_without_the_inbox_rule(self):
        with pytest.raises(ValueError, match="inbox"):
            apply_coordination_shape("Coordination (logstream):\n- idle only\n", "skill")

    def test_logstream_skill_carries_the_section_the_block_drops(self):
        """Skill mode removes these rules from the system prompt, so the skill
        must hold them exactly: every bullet after the declared-idle rule,
        with only the identity placeholder made generic."""
        template = SHARED_BRAIN_RULES_FILE.read_text(encoding="utf-8")
        dropped = template[template.index("- Inbox:") :]
        dropped = dropped.replace("<HOST>:<HARNESS>:<project>", "<host>:<harness>:<project>")
        assert "<HOST>" not in dropped
        assert dropped in LOGSTREAM_SKILL.read_text(encoding="utf-8")

    def test_pointer_names_the_shipped_skill(self):
        assert LOGSTREAM_SKILL.is_file()
        assert "`mempalace-logstream`" in COORDINATION_SKILL_POINTER
        assert "name: mempalace-logstream" in LOGSTREAM_SKILL.read_text(encoding="utf-8")


class TestRulesCli:
    def test_cli_renders_coordination_skill(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "mempalace.cli",
                "rules",
                "--host",
                "mac",
                "--harness",
                "claude",
                "--project",
                "myapp",
                "--coordination",
                "skill",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0
        assert "mempalace-logstream" in result.stdout
        assert "mempalace_event_list" not in result.stdout
        assert "--coordination skill" in result.stdout

    def test_cli_renders_rules(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "mempalace.cli",
                "rules",
                "--host",
                "windows",
                "--harness",
                "codex",
                "--project",
                "mempalace",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "windows:codex:mempalace" in result.stdout
        assert "<HOST>" not in result.stdout
        assert "mempalace-shared-brain:start" in result.stdout
        assert "mempalace_event_list" in result.stdout
        assert "palace_coordinate EVENT LIST" not in result.stdout

    def test_cli_renders_light_mcp(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "mempalace.cli",
                "rules",
                "--host",
                "mac",
                "--harness",
                "claude",
                "--project",
                "myapp",
                "--mcp",
                "light",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "palace_query FIND" in result.stdout
        assert "mempalace_search" not in result.stdout

    def test_cli_rejects_bad_host(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "mempalace.cli",
                "rules",
                "--host",
                "two words",
                "--harness",
                "grok",
                "--project",
                "mempalace",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1
        assert "lowercase token" in result.stderr
