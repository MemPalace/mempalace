"""``mempalace init --empty`` (#557): an empty, usable palace and an untouched project.

These run the real parser, ``cmd_init``, config and backend. Nothing on the
``--empty`` path is mocked except tripwires that fail the test if a skipped
step (detection, LLM probe, mine prompt) runs anyway.
"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from _mcp_server_helpers import _patch_mcp_server

from mempalace.cli import main
from mempalace.config import MempalaceConfig


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A private config dir, and every variable ``init`` sets rolled back after."""
    config_dir = tmp_path / "config"
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))
    # ``init --palace`` and ``--backend`` export these for the rest of the
    # process. delenv() of an unset variable records no undo, so set first.
    for name in (
        "MEMPALACE_PALACE_PATH",
        "MEMPAL_PALACE_PATH",
        "MEMPALACE_BACKEND",
        "MEMPALACE_BACKEND_EXPLICIT",
    ):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    project = tmp_path / "project"
    project.mkdir()
    return {"config_dir": config_dir, "project": project, "palace": tmp_path / "palace"}


def _run(argv):
    """Run ``mempalace <argv>``; return the exit code (0 when it returns)."""
    with patch.object(sys, "argv", ["mempalace", *argv]):
        try:
            main()
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
    return 0


def _snapshot(directory: Path) -> dict:
    """Every path under ``directory`` with its bytes (``None`` for directories)."""
    return {
        str(p.relative_to(directory)): (None if p.is_dir() else p.read_bytes())
        for p in sorted(directory.rglob("*"))
    }


def _skipped_steps_must_not_run():
    """Tripwires for every step ``--empty`` skips."""

    def boom(name):
        def _fail(*_a, **_k):
            raise AssertionError(f"init --empty ran {name}")

        return _fail

    return [
        patch("mempalace.project_scanner.discover_entities", side_effect=boom("entity detection")),
        patch(
            "mempalace.room_detector_local.detect_rooms_local", side_effect=boom("room detection")
        ),
        patch("mempalace.cli._run_pass_zero", side_effect=boom("corpus-origin detection")),
        patch("mempalace.cli.get_provider", side_effect=boom("the LLM provider probe")),
        patch("mempalace.cli._maybe_run_mine_after_init", side_effect=boom("the mine prompt")),
        patch(
            "mempalace.cli._ensure_mempalace_files_gitignored",
            side_effect=boom("the .gitignore step"),
        ),
        patch("builtins.input", side_effect=boom("an interactive prompt")),
    ]


def _run_empty(argv):
    patches = _skipped_steps_must_not_run()
    for p in patches:
        p.start()
    try:
        return _run(argv)
    finally:
        for p in reversed(patches):
            p.stop()


def _config_json(env) -> dict:
    return json.loads((env["config_dir"] / "config.json").read_text(encoding="utf-8"))


def test_empty_writes_nothing_into_a_fresh_project_and_mcp_works(env, monkeypatch, kg, capsys):
    project = env["project"]
    (project / ".git").mkdir()  # a git repo: plain init would edit .gitignore
    (project / "notes.md").write_text("Alice and Bob ship the parser.\n", encoding="utf-8")
    before = _snapshot(project)

    code = _run_empty(["init", str(project), "--empty", "--palace", str(env["palace"])])

    assert code == 0
    assert _snapshot(project) == before
    out = capsys.readouterr().out
    assert "Palace ready" in out

    # MCP status and search answer with an empty palace, not "No palace found".
    config = MempalaceConfig(config_dir=str(env["config_dir"]))
    assert config.palace_path == str(env["palace"])
    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace import mcp_server

    status = mcp_server.tool_status()
    assert "error" not in status, status
    assert status["total_drawers"] == 0
    assert status["wings"] == {}

    found = mcp_server.tool_search(query="parser")
    assert "error" not in found, found
    assert found["results"] == []

    # And so does the CLI status command.
    assert _run(["--palace", str(env["palace"]), "status"]) == 0
    captured = capsys.readouterr()
    assert "0 drawers" in captured.out + captured.err


def test_empty_leaves_an_existing_project_config_byte_identical(env):
    project = env["project"]
    (project / ".git").mkdir()
    (project / "mempalace.yaml").write_text(
        "wing: my_wing\n"
        "rooms:\n"
        "  - name: backend\n"
        "    description: hand-written\n"
        "exclude_patterns:\n"
        "  - build/\n",
        encoding="utf-8",
    )
    (project / "entities.json").write_text('{"people": ["Alice"], "projects": []}\n')
    (project / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    before = _snapshot(project)

    assert _run_empty(["init", str(project), "--empty", "--palace", str(env["palace"])]) == 0

    assert _snapshot(project) == before


def test_empty_refuses_a_missing_project_and_creates_nothing(env, tmp_path, capsys):
    typo = tmp_path / "porject"

    code = _run_empty(["init", str(typo), "--empty", "--palace", str(env["palace"])])

    assert code == 1
    assert f"Directory not found: {typo}" in capsys.readouterr().out
    assert not typo.exists()
    assert not env["palace"].exists()
    assert not env["config_dir"].exists()


def test_empty_cannot_be_combined_with_auto_mine(env, capsys):
    code = _run_empty(
        ["init", str(env["project"]), "--empty", "--auto-mine", "--palace", str(env["palace"])]
    )

    assert code == 2
    assert "--empty and --auto-mine" in capsys.readouterr().err
    assert not env["palace"].exists()
    assert not env["config_dir"].exists()


def test_empty_honors_palace_lang_and_embedding_model(env):
    code = _run_empty(
        [
            "init",
            str(env["project"]),
            "--empty",
            "--palace",
            str(env["palace"]),
            "--lang",
            "en,pt-br",
            "--embedding-model",
            "embeddinggemma",
        ]
    )

    assert code == 0
    assert _config_json(env) == {
        "palace_path": str(env["palace"]),
        "entity_languages": ["en", "pt-br"],
        "embedding_model": "embeddinggemma",
    }
    # The brand-new collection records the chosen model, as a first mine would.
    from mempalace.palace import get_collection

    col = get_collection(str(env["palace"]), create=False)
    assert col.get_stored_embedder_identity().model_name == "embeddinggemma"
    assert col.count() == 0


def test_empty_honors_backend(env, kg, monkeypatch):
    import mempalace.backends.embedding_wrapper as embedding_wrapper

    monkeypatch.setattr(
        embedding_wrapper,
        "_embed_texts",
        lambda texts, **_kwargs: [[float(len(text)), 1.0] for text in texts],
    )
    code = _run_empty(
        [
            "init",
            str(env["project"]),
            "--empty",
            "--backend",
            "sqlite_exact",
            "--palace",
            str(env["palace"]),
        ]
    )

    assert code == 0
    assert _config_json(env)["backend"] == "sqlite_exact"
    artifacts = sorted(os.listdir(env["palace"]))
    assert "sqlite_exact.sqlite3" in artifacts
    assert "chroma.sqlite3" not in artifacts

    config = MempalaceConfig(config_dir=str(env["config_dir"]))
    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace import mcp_server

    status = mcp_server.tool_status()
    assert "error" not in status, status
    assert status["total_drawers"] == 0
    assert status["backend"] == "sqlite_exact"


def test_empty_refuses_a_palace_built_by_another_backend(env, capsys):
    palace = env["palace"]
    palace.mkdir()
    from mempalace.palace import get_collection

    get_collection(str(palace), create=True, backend="sqlite_exact")
    before = _snapshot(palace)

    code = _run_empty(
        ["init", str(env["project"]), "--empty", "--backend", "chroma", "--palace", str(palace)]
    )

    assert code == 1
    assert "could not create the palace" in capsys.readouterr().err
    assert _snapshot(palace) == before
    assert "backend" not in _config_json(env)


def test_empty_keeps_the_drawers_of_an_existing_palace(env):
    from mempalace.palace import get_collection

    palace = str(env["palace"])
    col = get_collection(palace, create=True)
    col.add(
        ids=["drawer_keep_me"],
        documents=["A drawer written before init --empty."],
        metadatas=[{"wing": "w", "room": "r"}],
    )
    del col

    assert _run_empty(["init", str(env["project"]), "--empty", "--palace", palace]) == 0

    col = get_collection(palace, create=False)
    assert col.count() == 1
    assert col.get(ids=["drawer_keep_me"])["documents"] == ["A drawer written before init --empty."]


def test_plain_init_still_detects_rooms_and_writes_the_project_config(env):
    """Without --empty nothing changes: detection runs and mempalace.yaml is written."""
    project = env["project"]
    (project / ".git").mkdir()
    (project / "src").mkdir()
    (project / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")

    with patch("mempalace.cli._maybe_run_mine_after_init") as mine_prompt:
        code = _run(["init", str(project), "--yes", "--no-llm", "--palace", str(env["palace"])])

    assert code == 0
    assert (project / "mempalace.yaml").is_file()
    assert "mempalace.yaml" in (project / ".gitignore").read_text(encoding="utf-8")
    mine_prompt.assert_called_once()


def test_init_help_documents_empty(capsys):
    assert _run(["init", "--help"]) == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--empty" in help_text
    assert "no files written to the project directory" in help_text
