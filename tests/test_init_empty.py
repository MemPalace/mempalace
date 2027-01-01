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
        "MEMPALACE_EMBEDDING_MODEL",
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


@pytest.mark.parametrize("kind", ["missing", "file", "symlink_loop"])
def test_empty_refuses_a_path_that_is_not_a_directory(env, tmp_path, capsys, kind):
    target = tmp_path / "porject"
    if kind == "file":
        target.write_text("not a directory\n", encoding="utf-8")
    elif kind == "symlink_loop":
        target.symlink_to(target)

    code = _run_empty(["init", str(target), "--empty", "--palace", str(env["palace"])])

    assert code == 1
    assert f"Directory not found: {target}" in capsys.readouterr().out
    assert not (tmp_path / "missing").exists()
    assert not env["palace"].exists()
    assert not env["config_dir"].exists()


def test_empty_dotdot_path_follows_the_platform(env, tmp_path, capsys):
    """``missing/../project``: POSIX looks up ``missing`` first, Windows drops the ``..`` first."""
    target = tmp_path / "missing" / ".." / "project"  # "project" exists; "missing" does not
    before = _snapshot(env["project"])

    code = _run_empty(["init", str(target), "--empty", "--palace", str(env["palace"])])

    if sys.platform == "win32":
        # The path names the real project directory, so it is accepted like any other.
        assert code == 0
        assert env["palace"].exists()
    else:
        assert code == 1
        assert f"Directory not found: {target}" in capsys.readouterr().out
        assert not env["palace"].exists()
        assert not env["config_dir"].exists()
    assert not (tmp_path / "missing").exists()
    assert _snapshot(env["project"]) == before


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


@pytest.mark.parametrize("prior_config", [False, True])
@pytest.mark.parametrize(
    "built_with, requested",
    [
        ("sqlite_exact", ["--backend", "chroma", "--embedding-model", "embeddinggemma"]),
        ("chroma", ["--embedding-model", "embeddinggemma"]),
    ],
    ids=["other-backend", "other-model"],
)
def test_empty_refusal_leaves_the_palace_and_config_json_unchanged(
    env, capsys, built_with, requested, prior_config
):
    palace = env["palace"]
    from mempalace.palace import get_collection

    get_collection(str(palace), create=True, backend=built_with)
    config_file = env["config_dir"] / "config.json"
    if prior_config:
        env["config_dir"].mkdir(exist_ok=True)
        config_file.write_text(
            json.dumps({"palace_path": str(palace), "backend": built_with}), encoding="utf-8"
        )
    config_before = config_file.read_bytes() if prior_config else None
    # Names, not bytes: opening a Chroma palace bumps its SQLite header.
    before = sorted(os.listdir(palace))

    code = _run_empty(
        ["init", str(env["project"]), "--empty", "--palace", str(palace), "--lang", "fr"]
        + requested
    )

    assert code == 1
    assert "mempalace: " in capsys.readouterr().err
    assert sorted(os.listdir(palace)) == before
    if prior_config:
        assert config_file.read_bytes() == config_before
    else:
        assert not config_file.exists()


@pytest.mark.parametrize("prior_config", [False, True])
@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
def test_empty_refuses_a_palace_another_writer_holds(env, tmp_path, capsys, backend, prior_config):
    """A held writer lease is a clean refusal before any storage or setting is written."""
    import subprocess

    palace = str(env["palace"])
    config_file = env["config_dir"] / "config.json"
    if prior_config:
        env["config_dir"].mkdir()
        config_file.write_text('{"entity_languages": ["en"]}', encoding="utf-8")
    config_before = config_file.read_bytes() if prior_config else None
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from mempalace.palace import mine_palace_lock\n"
            "with mine_palace_lock(sys.argv[1]):\n"
            "    print('held', flush=True)\n"
            "    sys.stdin.read()\n",
            palace,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        # Everything beside the palace, minus the holder's lock file.
        around_before = sorted(os.listdir(tmp_path))
        code = _run_empty(
            ["init", str(env["project"]), "--empty", "--backend", backend, "--palace", palace]
            + ["--lang", "fr"]
        )
        around_after = sorted(os.listdir(tmp_path))
    finally:
        holder.communicate(input="", timeout=60)

    assert code == 1
    err = capsys.readouterr().err
    assert "could not create the palace" in err
    assert "Traceback" not in err
    assert not env["palace"].exists()
    assert around_after == around_before
    if prior_config:
        assert config_file.read_bytes() == config_before
    else:
        assert not config_file.exists()


@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
def test_empty_refuses_a_config_dir_that_is_a_file_before_creating_the_palace(
    env, monkeypatch, tmp_path, capsys, backend
):
    config_path = tmp_path / "not-a-dir"
    config_path.write_text("a regular file\n", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_path))

    code = _run_empty(
        ["init", str(env["project"]), "--empty", "--backend", backend]
        + ["--palace", str(env["palace"])]
    )

    assert code == 1
    err = capsys.readouterr().err
    assert "cannot save settings" in err
    assert "is not a directory" in err
    assert not env["palace"].exists()
    assert config_path.read_text(encoding="utf-8") == "a regular file\n"


def test_empty_reports_a_config_save_failure_without_a_traceback(env, capsys):
    def refuse(*_a, **_k):
        raise PermissionError(13, "Permission denied", str(env["config_dir"]))

    with patch.object(MempalaceConfig, "init", refuse):
        code = _run_empty(["init", str(env["project"]), "--empty", "--palace", str(env["palace"])])

    assert code == 1
    err = capsys.readouterr().err
    assert "settings could not be saved" in err
    assert "Permission denied" in err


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
    assert "no edits to mempalace.yaml, entities.json or .gitignore" in help_text
