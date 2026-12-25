"""Tests for the ``mempalace hermes install`` CLI command helpers.

The end-to-end install flow runs Hermes' own commands and writes into the
user's Hermes home, so these tests drive its pieces: the Hermes home and
dependency layout, the ``config.yaml`` edit, and the backfill.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import types
from pathlib import Path

import pytest
import yaml

from mempalace.cli import (
    _atomic_write_text,
    _hermes_dependency_layout,
    _install_dependencies,
    _resolve_hermes_home,
    _update_hermes_config_yaml,
)

# ---------------------------------------------------------------------------
# _resolve_hermes_home
# ---------------------------------------------------------------------------


def _args(hermes_home=None):
    return types.SimpleNamespace(hermes_home=hermes_home)


def test_resolve_hermes_home_uses_explicit_arg(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)
    explicit = tmp_path / "custom-home"
    assert _resolve_hermes_home(_args(str(explicit))) == explicit.resolve()


def test_resolve_hermes_home_uses_env_var(tmp_path, monkeypatch):
    target = tmp_path / "env-home"
    monkeypatch.setenv("HERMES_HOME", str(target))
    assert _resolve_hermes_home(_args(None)) == target


def test_resolve_hermes_home_defaults_to_dot_hermes(monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert _resolve_hermes_home(_args(None)) == Path("~/.hermes").expanduser()


def test_resolve_hermes_home_refuses_cwd(monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)
    # ``.`` resolves to CWD — would silently install plugin files there.
    with pytest.raises(SystemExit) as excinfo:
        _resolve_hermes_home(_args("."))
    assert excinfo.value.code == 2


def test_resolve_hermes_home_refuses_root(monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        _resolve_hermes_home(_args("/"))
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# _atomic_write_text
# ---------------------------------------------------------------------------


def test_atomic_write_text_creates_parent_dirs(tmp_path):
    target = tmp_path / "deep" / "nested" / "file.yaml"
    _atomic_write_text(target, "hello\n")
    assert target.read_text() == "hello\n"


def test_atomic_write_text_overwrites_existing(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("original\n")
    _atomic_write_text(target, "replaced\n")
    assert target.read_text() == "replaced\n"
    # No stray .tmp left behind.
    assert not (tmp_path / "f.txt.tmp").exists()


# ---------------------------------------------------------------------------
# _update_hermes_config_yaml
# ---------------------------------------------------------------------------


def test_yaml_update_adds_memory_section_when_missing(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("model: claude-opus\n")
    status, msg = _update_hermes_config_yaml(config, "mempalace")
    assert status == "updated"
    data = yaml.safe_load(config.read_text())
    assert data["memory"]["provider"] == "mempalace"
    assert data["model"] == "claude-opus"
    assert "Updated" in msg


def test_yaml_update_replaces_existing_provider(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("memory:\n  provider: honcho\n")
    status, _ = _update_hermes_config_yaml(config, "mempalace")
    assert status == "updated"
    assert yaml.safe_load(config.read_text())["memory"]["provider"] == "mempalace"


def test_yaml_update_handles_scalar_memory_value(tmp_path):
    # Original line-based heuristic produced duplicate `memory:` keys for this.
    config = tmp_path / "config.yaml"
    config.write_text("memory: ~\nmodel: x\n")
    status, _ = _update_hermes_config_yaml(config, "mempalace")
    assert status == "updated"
    data = yaml.safe_load(config.read_text())
    assert data["memory"]["provider"] == "mempalace"
    assert data["model"] == "x"
    # Exactly one top-level ``memory:`` key. The earlier heuristic produced
    # two when the original value was a scalar — yaml round-tripping rules
    # that out structurally, but assert it via the actual count to catch any
    # future regression at the serialiser level.
    text = config.read_text()
    top_level_memory = sum(
        1 for line in text.splitlines() if line.startswith("memory:") or line.rstrip() == "memory:"
    )
    assert top_level_memory == 1


def test_yaml_update_creates_file_when_missing(tmp_path):
    config = tmp_path / "config.yaml"
    assert not config.exists()
    status, _ = _update_hermes_config_yaml(config, "mempalace")
    assert status == "updated"
    assert config.exists()
    assert yaml.safe_load(config.read_text())["memory"]["provider"] == "mempalace"


def test_yaml_update_noop_when_already_set(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("memory:\n  provider: mempalace\n")
    status, msg = _update_hermes_config_yaml(config, "mempalace")
    # Distinct from "error" — caller should NOT fail the install for this.
    assert status == "noop"
    assert "already has" in msg


def test_yaml_update_rejects_non_mapping(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("- not\n- a\n- mapping\n")
    status, msg = _update_hermes_config_yaml(config, "mempalace")
    # Distinct from "noop" — install command should exit non-zero.
    assert status == "error"
    assert "not a YAML mapping" in msg


def test_yaml_update_handles_malformed_yaml(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("{ this is: not: parseable\n")
    status, msg = _update_hermes_config_yaml(config, "mempalace")
    assert status == "error"
    assert "Could not parse" in msg


def test_yaml_update_is_atomic(tmp_path):
    # The write happens via _atomic_write_text — no .tmp leaks on success.
    config = tmp_path / "config.yaml"
    config.write_text("model: x\n")
    _update_hermes_config_yaml(config, "mempalace")
    assert not (tmp_path / "config.yaml.tmp").exists()


# ---------------------------------------------------------------------------
# Permissions and backups
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_atomic_write_text_keeps_the_existing_mode_and_starts_new_files_private(tmp_path):
    existing = tmp_path / "config.yaml"
    existing.write_text("a: 1\n")
    existing.chmod(0o640)
    _atomic_write_text(existing, "a: 2\n")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640

    fresh = tmp_path / "new.yaml"
    _atomic_write_text(fresh, "b: 1\n")
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_yaml_update_backs_up_the_file_it_rewrites(tmp_path):
    config = tmp_path / "config.yaml"
    original = "# my comment\nmodel: x  # inline\n"
    config.write_text(original)
    status, msg = _update_hermes_config_yaml(config, "mempalace")
    assert status == "updated"
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == original
    assert str(backups[0]) in msg


def test_yaml_update_makes_no_backup_without_a_change_or_a_file(tmp_path):
    config = tmp_path / "config.yaml"
    _update_hermes_config_yaml(config, "mempalace")  # creates it
    _update_hermes_config_yaml(config, "mempalace")  # noop
    assert not list(tmp_path.glob("config.yaml.bak-*"))


# ---------------------------------------------------------------------------
# Where mempalace gets installed
# ---------------------------------------------------------------------------


def _managed(home):
    facts = home / "installs" / "abc123" / "facts.json"
    facts.parent.mkdir(parents=True)
    env = home / "installs" / "abc123" / "environments" / "gen1"
    facts.write_text(json.dumps({"packages": {"venv": {"environment": str(env)}}}))


def _legacy(home):
    python = home / "hermes-agent" / "venv" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.touch()
    return python


def test_layout_is_managed_even_with_a_leftover_legacy_venv(tmp_path):
    _legacy(tmp_path)
    _managed(tmp_path)
    assert _hermes_dependency_layout(tmp_path) == ("managed", None)


def test_layout_of_a_profile_home_is_read_at_its_root(tmp_path):
    _managed(tmp_path)
    profile = tmp_path / "profiles" / "work"
    profile.mkdir(parents=True)
    assert _hermes_dependency_layout(profile) == ("managed", None)


def test_layout_is_legacy_with_only_the_old_venv(tmp_path):
    python = _legacy(tmp_path)
    assert _hermes_dependency_layout(tmp_path) == ("legacy", str(python))


def test_layout_is_none_without_hermes(tmp_path):
    assert _hermes_dependency_layout(tmp_path) == ("none", None)


def test_managed_install_runs_pm_repair_against_that_home(tmp_path, monkeypatch):
    _managed(tmp_path)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {}).get("HERMES_HOME")))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr("mempalace.cli._find_hermes", lambda: "/usr/bin/hermes")
    monkeypatch.setattr("subprocess.run", fake_run)
    ok, _ = _install_dependencies(tmp_path, "mempalace>=1")
    assert ok is True
    assert calls == [(["/usr/bin/hermes", "pm", "repair"], str(tmp_path))]


def test_managed_install_never_pip_installs(tmp_path, monkeypatch):
    _managed(tmp_path)
    _legacy(tmp_path)
    monkeypatch.setattr("mempalace.cli._find_hermes", lambda: None)
    monkeypatch.setattr(
        "subprocess.run", lambda *a, **k: pytest.fail("nothing should run without hermes")
    )
    ok, message = _install_dependencies(tmp_path, "mempalace>=1")
    assert ok is False
    assert "hermes pm repair" in message


def test_managed_install_skips_pm_repair_when_the_provider_is_not_set(tmp_path, monkeypatch):
    """pm repair only prepares the active provider's dependencies, so with
    config.yaml not updated it would succeed without installing mempalace."""
    _managed(tmp_path)
    monkeypatch.setattr("mempalace.cli._find_hermes", lambda: "/usr/bin/hermes")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("must not run"))
    ok, message = _install_dependencies(tmp_path, "mempalace>=1", provider_set=False)
    assert ok is False
    assert "memory.provider" in message


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable bits")
def test_find_hermes_never_takes_one_from_a_relative_path_entry(tmp_path, monkeypatch):
    from mempalace.cli import _find_hermes

    here = tmp_path / "here"
    here.mkdir()
    planted = here / "hermes"
    planted.write_text("#!/bin/sh\n")
    planted.chmod(0o755)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", os.pathsep.join([".", ""]))
    assert _find_hermes() is None

    real_bin = tmp_path / "bin"
    real_bin.mkdir()
    real = real_bin / "hermes"
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(real_bin)]))
    assert _find_hermes() == str(real)


def test_legacy_install_pip_installs_into_the_venv(tmp_path, monkeypatch):
    python = _legacy(tmp_path)
    calls = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kw: calls.append(cmd) or types.SimpleNamespace(returncode=0),
    )
    ok, _ = _install_dependencies(tmp_path, "mempalace>=1.2")
    assert ok is True
    assert calls == [
        [str(python), "-m", "pip", "install", "--quiet", "--upgrade", "mempalace>=1.2"]
    ]


def test_no_hermes_installs_nothing_and_never_uses_this_python(tmp_path, monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("must not install"))
    ok, message = _install_dependencies(tmp_path, "mempalace>=1")
    assert ok is None
    assert sys.executable not in message


# ---------------------------------------------------------------------------
# One palace, collection and wing for the provider, installer and backfill
# ---------------------------------------------------------------------------


def test_palace_target_follows_the_provider_precedence(tmp_path, monkeypatch):
    from mempalace.config import MempalaceConfig
    from mempalace.integrations.hermes import resolve_palace_target

    monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)
    monkeypatch.delenv("MEMPALACE_WING", raising=False)
    default = resolve_palace_target(str(tmp_path))
    assert default.palace_path == str(Path(MempalaceConfig().palace_path).expanduser())
    assert default.collection_name == MempalaceConfig().collection_name
    assert default.wing == ""

    (tmp_path / "mempalace.json").write_text(
        json.dumps({"palace_path": str(tmp_path / "from-json"), "wing": "wing_hermes"})
    )
    from_json = resolve_palace_target(str(tmp_path))
    assert from_json.palace_path == str(tmp_path / "from-json")
    assert from_json.classify_wing("pytest everything") == "wing_hermes"

    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "from-env"))
    assert resolve_palace_target(str(tmp_path)).palace_path == str(tmp_path / "from-env")


def test_palace_target_routes_wings_like_the_live_provider(provider_module=None):
    from mempalace.integrations.hermes import PalaceTarget

    wing_config = {
        "wing_rain": {"keywords": ["rain"]},
        "wing_ai": {"keywords": ["ai"]},
    }
    target = PalaceTarget("/p", "c", wing_config=wing_config)
    # Whole-word matching: "said" must not route to wing_ai.
    assert target.classify_wing("She said rain is available") == "wing_rain"
    assert target.classify_wing("write some ai bindings") == "wing_ai"
    assert target.classify_wing("nothing matches") == "wing_general"


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


@pytest.fixture
def palace(tmp_path):
    from mempalace.integrations.hermes import PalaceTarget, backfill as hb

    target = PalaceTarget(str(tmp_path / "palace"), "mempalace_drawers")
    return target, hb.open_target_collection(target)


def _docs(collection, source):
    return collection.get(where={"source_file": source}, include=["documents"])["documents"]


def _export(path, sessions):
    path.write_text("\n".join(json.dumps(s) for s in sessions) + "\n")
    return path


def _turns(*pairs):
    messages = []
    for user, assistant in pairs:
        messages.append({"role": "user", "content": user, "active": 1, "compacted": 0})
        messages.append({"role": "assistant", "content": assistant, "active": 1, "compacted": 0})
    return messages


def test_backfill_retries_a_failed_exchange_on_the_next_run(tmp_path, palace, monkeypatch):
    from mempalace import convo_miner
    from mempalace.integrations.hermes import backfill as hb

    target, col = palace
    export = _export(
        tmp_path / "e.jsonl",
        [{"id": "s1", "messages": _turns(("q1", "a1"), ("q2", "a2"), ("q3", "a3"))}],
    )
    real = convo_miner.file_conversation_exchange
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disk hiccup")
        return real(*args, **kwargs)

    monkeypatch.setattr(convo_miner, "file_conversation_exchange", fail_second)
    first = hb.backfill_sessions(hb.read_export(export), target, collection=col)
    assert (first.filed, first.failed) == (2, 1)

    monkeypatch.setattr(convo_miner, "file_conversation_exchange", real)
    second = hb.backfill_sessions(hb.read_export(export), target, collection=col)
    assert (second.filed, second.already_filed, second.failed) == (1, 2, 0)
    docs = _docs(col, "hermes-session:s1")
    assert sorted(d.split("\n")[0] for d in docs) == ["User: q1", "User: q2", "User: q3"]


def test_backfill_waits_out_a_mine_holding_the_palace_lock(tmp_path, palace, monkeypatch):
    from mempalace import convo_miner
    from mempalace.integrations.hermes import backfill as hb
    from mempalace.palace import MineAlreadyRunning

    target, col = palace
    export = _export(tmp_path / "e.jsonl", [{"id": "s1", "messages": _turns(("q", "a"))}])
    real = convo_miner.file_conversation_exchange
    refused = []

    def busy_once(*args, **kwargs):
        if not refused:
            refused.append(1)
            raise MineAlreadyRunning("mine in progress")
        return real(*args, **kwargs)

    monkeypatch.setattr(convo_miner, "file_conversation_exchange", busy_once)
    monkeypatch.setattr(hb, "LOCK_RETRY_DELAYS", (0,))
    result = hb.backfill_sessions(hb.read_export(export), target, collection=col)
    assert refused and (result.filed, result.failed) == (1, 0)


def test_backfill_files_only_the_sessions_an_export_gained(tmp_path, palace):
    from mempalace.integrations.hermes import backfill as hb

    target, col = palace
    path = tmp_path / "e.jsonl"
    _export(path, [{"id": "s1", "messages": _turns(("q1", "a1"))}])
    assert hb.backfill_sessions(hb.read_export(path), target, collection=col).filed == 1
    _export(
        path,
        [
            {"id": "s1", "messages": _turns(("q1", "a1"), ("q1b", "a1b"))},
            {"id": "s2", "messages": _turns(("q2", "a2"))},
        ],
    )
    again = hb.backfill_sessions(hb.read_export(path), target, collection=col)
    assert (again.filed, again.already_filed) == (2, 1)


def test_backfill_skips_turns_the_live_provider_already_filed(tmp_path, palace):
    """Live drawers and backfilled ones share ``hermes-session:<id>``, and
    the live drawer's fingerprint covers the raw turn despite tool traffic."""
    from mempalace.convo_miner import file_conversation_exchange
    from mempalace.integrations.hermes import (
        _compose_exchange_text,
        backfill as hb,
        make_turn_fingerprint,
    )

    target, col = palace
    file_conversation_exchange(
        col,
        wing="wing_general",
        room="conversations",
        text=_compose_exchange_text("check the weather", "Bring an umbrella."),
        source_file="hermes-session:live1",
        agent="hermes",
        extra_metadata={"turn_fp": make_turn_fingerprint("check the weather")},
    )
    messages = [
        {"role": "user", "content": "check the weather", "active": 1, "compacted": 0},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "1", "name": "w", "input": {}}],
        },
        {"role": "tool", "content": "rainy", "active": 1, "compacted": 0},
        {"role": "assistant", "content": "Bring an umbrella.", "active": 1, "compacted": 0},
    ]
    export = _export(tmp_path / "e.jsonl", [{"id": "live1", "messages": messages}])
    result = hb.backfill_sessions(hb.read_export(export), target, collection=col)
    assert (result.filed, result.already_filed) == (0, 1)
    assert len(_docs(col, "hermes-session:live1")) == 1


def test_export_rows_follow_hermes_flags_and_summaries_are_never_filed(tmp_path, palace):
    from mempalace.integrations.hermes import backfill as hb

    target, col = palace
    messages = [
        # Archived by compaction: still history.
        {"role": "user", "content": "archived question", "active": 0, "compacted": 1},
        {"role": "assistant", "content": "archived answer", "active": 0, "compacted": 1},
        # Removed by a rewind.
        {"role": "user", "content": "REWOUND question", "active": 0, "compacted": 0},
        {"role": "assistant", "content": "REWOUND answer", "active": 0, "compacted": 0},
        # The compaction summary Hermes generated.
        {
            "role": "user",
            "content": "[CONTEXT COMPACTION — REFERENCE ONLY] GENERATED_SUMMARY",
            "active": 1,
            "compacted": 0,
            "_compressed_summary": True,
            "display_kind": "hidden",
        },
        {"role": "user", "content": "live question", "active": 1, "compacted": 0},
        {"role": "assistant", "content": "live answer", "active": 1, "compacted": 0},
    ]
    export = _export(tmp_path / "e.jsonl", [{"id": "s1", "messages": messages}])
    hb.backfill_sessions(hb.read_export(export), target, collection=col)
    text = "\n".join(_docs(col, "hermes-session:s1"))
    assert "archived answer" in text and "live answer" in text
    assert "REWOUND" not in text
    assert "GENERATED_SUMMARY" not in text


def test_export_keeps_the_real_text_a_merged_summary_row_carries(tmp_path, palace):
    from mempalace.integrations.hermes import backfill as hb

    target, col = palace
    merged = (
        "[PRIOR CONTEXT — for reference only; not a new message]\nkept question\n"
        "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]\n"
        "[CONTEXT COMPACTION — REFERENCE ONLY] GENERATED_SUMMARY"
    )
    messages = [
        {
            "role": "user",
            "content": merged,
            "active": 1,
            "compacted": 0,
            "_compressed_summary": True,
        },
        {"role": "assistant", "content": "kept answer", "active": 1, "compacted": 0},
    ]
    export = _export(tmp_path / "e.jsonl", [{"id": "s1", "messages": messages}])
    hb.backfill_sessions(hb.read_export(export), target, collection=col)
    docs = _docs(col, "hermes-session:s1")
    assert len(docs) == 1
    assert "kept question" in docs[0] and "kept answer" in docs[0]
    assert "GENERATED_SUMMARY" not in docs[0]


def test_dry_run_counts_what_is_already_filed(tmp_path, palace, monkeypatch, caplog):
    import logging

    from mempalace.integrations.hermes import backfill as hb

    target, col = palace
    export = _export(tmp_path / "e.jsonl", [{"id": "s1", "messages": _turns(("q", "a"))}])
    hb.backfill_sessions(hb.read_export(export), target, collection=col)
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", target.palace_path)
    with caplog.at_level(logging.INFO, logger="mempalace.backfill"):
        assert hb.main(["--export", str(export), "--hermes-home", str(tmp_path), "--dry-run"]) == 0
    assert "Would file 0 exchanges from 1 sessions (1 already in the palace)" in caplog.text
    assert len(_docs(col, "hermes-session:s1")) == 1


def test_sessions_dir_reads_one_file_per_session_and_skips_non_sessions(tmp_path):
    from mempalace.integrations.hermes import backfill as hb

    d = tmp_path / "sessions"
    d.mkdir()
    shared = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
    (d / "abc.jsonl").write_text("\n".join(json.dumps(m) for m in shared))
    (d / "session_abc.json").write_text(
        json.dumps({"messages": shared + [{"role": "user", "content": "q2"}]})
    )
    (d / "sessions.json").write_text(json.dumps({"abc": {"role": "user", "content": "x"}}))
    (d / "request_dump_abc_1.json").write_text(json.dumps([{"role": "user", "content": "dump"}]))

    sessions = list(hb.read_sessions_dir(d))
    assert [s.source_file for s in sessions] == ["hermes-session:abc"]
    assert len(sessions[0].messages) == 3  # the fuller of the two files


def test_backfill_keeps_the_final_answer_of_a_tool_turn(tmp_path):
    from mempalace.integrations.hermes import backfill as hb

    f = tmp_path / "s.json"
    f.write_text(
        json.dumps(
            [
                {"role": "user", "content": "check the weather and tell me if I need an umbrella"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "1", "name": "get_weather", "input": {}}
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "1", "content": "rainy"}],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Yes, bring an umbrella."}],
                },
            ]
        )
    )
    exchanges = hb.parse_session_file(f)
    assert len(exchanges) == 1
    assert "Yes, bring an umbrella." in exchanges[0]["assistant"]


def test_backfill_reads_message_per_line_and_session_per_line_jsonl(tmp_path):
    from mempalace.integrations.hermes import backfill as hb

    per_message = tmp_path / "a.jsonl"
    per_message.write_text(
        json.dumps({"role": "user", "content": "hi"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "hello"})
    )
    per_session = tmp_path / "b.jsonl"
    per_session.write_text(
        json.dumps({"id": "b", "messages": [{"role": "user", "content": "plan Q3"}]})
    )
    assert [e["user"] for e in hb.parse_session_file(per_message)] == ["hi"]
    assert [e["user"] for e in hb.parse_session_file(per_session)] == ["plan Q3"]


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        (
            "User: first\nUser: second\nAssistant: answer\n",
            [("first", ""), ("second", "answer")],
        ),
        ("User: q\nAssistant: a\nUser: unanswered\n", [("q", "a"), ("unanswered", "")]),
        ("Assistant: opening\nUser: q\nAssistant: a\n", [("", "opening"), ("q", "a")]),
        ("**User**: bold q\n**Assistant**: bold a\nmore a\n", [("bold q", "bold a\nmore a")]),
    ],
)
def test_markdown_sessions_keep_every_block(tmp_path, markdown, expected):
    from mempalace.integrations.hermes import backfill as hb

    f = tmp_path / "s.md"
    f.write_text(markdown)
    assert [(e["user"], e["assistant"]) for e in hb.parse_session_file(f)] == expected


def test_backfill_script_exits_non_zero_when_an_exchange_fails(tmp_path, monkeypatch):
    from mempalace import convo_miner
    from mempalace.integrations.hermes import backfill as hb

    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "palace"))
    export = _export(tmp_path / "e.jsonl", [{"id": "s1", "messages": _turns(("q", "a"))}])

    def boom(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(convo_miner, "file_conversation_exchange", boom)
    assert hb.main(["--export", str(export), "--hermes-home", str(tmp_path)]) == 1


def test_copied_backfill_script_loads_standalone():
    """The installer copies backfill.py into the plugin directory; it has to
    load by path, outside the package."""
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "mempalace/integrations/hermes/backfill.py"
    spec = importlib.util.spec_from_file_location("hermes_backfill", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.main)


@pytest.mark.skipif(os.name == "nt", reason="fake hermes is a POSIX script")
def test_install_end_to_end_with_a_managed_hermes(tmp_path, monkeypatch, capsys):
    """A managed Hermes: no pip, `hermes pm repair` for the dependency,
    state.db history read through `hermes sessions export`, filed into the
    palace the provider resolves."""
    from mempalace.cli import cmd_hermes_install
    from mempalace.palace import get_collection

    home = tmp_path / "hermes"
    home.mkdir()
    _managed(home)
    (home / "state.db").touch()
    (home / "config.yaml").write_text("# keep me\nmodel: x\n")
    palace = tmp_path / "palace"
    (home / "mempalace.json").write_text(json.dumps({"palace_path": str(palace)}))
    monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)

    log = tmp_path / "hermes-calls.txt"
    session = {
        "id": "e2e",
        "messages": [
            {"role": "user", "content": "end to end question", "active": 1, "compacted": 0},
            {"role": "assistant", "content": "end to end answer", "active": 1, "compacted": 0},
        ],
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "hermes"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '|' + os.environ['HERMES_HOME'] + '\\n')\n"
        "if sys.argv[1:3] == ['sessions', 'export']:\n"
        f"    open(sys.argv[3], 'w').write(json.dumps({session!r}) + '\\n')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(
        "subprocess.run",
        _guard_pip(__import__("subprocess").run),
    )
    # A real install has no terminal in CI: answering the prompt must not crash.
    monkeypatch.setattr("builtins.input", _eof)

    args = types.SimpleNamespace(hermes_home=str(home), skip_backfill=False, yes=True)
    cmd_hermes_install(args)  # no SystemExit: everything succeeded

    calls = log.read_text().splitlines()
    assert calls[0] == f"pm repair|{home}"
    assert calls[1].startswith("sessions export ") and calls[1].endswith(f"|{home}")
    assert yaml.safe_load((home / "config.yaml").read_text())["memory"]["provider"] == "mempalace"
    assert list(home.glob("config.yaml.bak-*"))
    manifest = yaml.safe_load((home / "plugins" / "mempalace" / "plugin.yaml").read_text())
    assert manifest["pip_dependencies"][0].startswith("mempalace>=")
    docs = get_collection(str(palace), create=False).get(
        where={"source_file": "hermes-session:e2e"}, include=["documents"]
    )["documents"]
    assert len(docs) == 1 and "end to end answer" in docs[0]
    assert "1 exchanges filed from 1 sessions" in capsys.readouterr().out


def _guard_pip(real_run):
    def run(cmd, *args, **kwargs):
        assert "pip" not in cmd, f"managed Hermes must not be pip-installed into: {cmd}"
        return real_run(cmd, *args, **kwargs)

    return run


def _eof(*args):
    raise EOFError


@pytest.mark.skipif(os.name == "nt", reason="fake hermes is a POSIX script")
def test_install_fails_when_state_db_cannot_be_exported(tmp_path, monkeypatch, capsys):
    from mempalace.cli import cmd_hermes_install

    home = tmp_path / "hermes"
    home.mkdir()
    _managed(home)
    (home / "state.db").touch()
    (home / "mempalace.json").write_text(json.dumps({"palace_path": str(tmp_path / "palace")}))
    monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "hermes"
    fake.write_text(
        f"#!{sys.executable}\nimport sys\nsys.exit(3 if sys.argv[1] == 'sessions' else 0)\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    args = types.SimpleNamespace(hermes_home=str(home), skip_backfill=False, yes=True)
    with pytest.raises(SystemExit) as exit_info:
        cmd_hermes_install(args)
    assert exit_info.value.code == 1
    out = capsys.readouterr().out
    assert "was not imported: `hermes sessions export` exited with 3" in out


def test_install_without_a_terminal_skips_the_backfill_prompt(tmp_path, monkeypatch, capsys):
    from mempalace.cli import cmd_hermes_install

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "palace"))
    monkeypatch.setattr("builtins.input", _eof)
    args = types.SimpleNamespace(hermes_home=str(home), skip_backfill=False, yes=False)
    cmd_hermes_install(args)  # no Hermes yet: nothing failed, nothing to install into
    out = capsys.readouterr().out
    assert "Backfill skipped" in out
    assert "Next steps:" in out
