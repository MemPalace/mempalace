"""Tests for how MempalaceConfig resolves palace_path."""

import json
import os
import tempfile

import pytest

from mempalace.config import MempalaceConfig


def test_palace_path_expands_tilde_from_config_file():
    """palace_path must expand ~ even when read from config.json, not env."""
    cfg = MempalaceConfig()
    cfg._file_config["palace_path"] = "~/.mempalace/palace"
    result = cfg.palace_path
    assert not result.startswith("~"), (
        f"palace_path returned unexpanded tilde: {result!r}. "
        "This causes mempalace mine to create a literal '~' directory "
        "relative to CWD instead of writing to the home directory."
    )
    assert result == os.path.expanduser("~/.mempalace/palace")


def test_palace_path_expands_tilde_nested():
    """Nested tilde paths (e.g. ~/custom/palace) are also expanded."""
    cfg = MempalaceConfig()
    cfg._file_config["palace_path"] = "~/custom/mempalace"
    result = cfg.palace_path
    assert not result.startswith("~")
    assert result == os.path.expanduser("~/custom/mempalace")


def test_palace_path_absolute_unchanged():
    """Absolute paths pass through without modification."""
    cfg = MempalaceConfig()
    cfg._file_config["palace_path"] = "/tmp/test_palace"
    assert cfg.palace_path == "/tmp/test_palace"


def test_init_persists_constructor_override_not_default():
    """init() must persist the resolved palace_path, not the hardcoded default.

    `mempalace --palace <custom> init` passes palace_path via the constructor
    (mirrored from cli.py's env-var write for cmd_init). The persisted
    config.json must record that custom path so a later invocation with no
    --palace flag (e.g. `mempalace status`) still finds it.
    """
    config_dir = tempfile.mkdtemp()
    custom_palace = os.path.join(tempfile.mkdtemp(), "custom-palace")
    cfg = MempalaceConfig(config_dir=config_dir, palace_path=custom_palace)
    assert cfg.palace_path == custom_palace

    cfg.init()

    with open(os.path.join(config_dir, "config.json")) as f:
        saved = json.load(f)
    assert saved["palace_path"] == custom_palace

    # A later invocation with no override must read the persisted path back.
    later_cfg = MempalaceConfig(config_dir=config_dir)
    assert later_cfg.palace_path == custom_palace


def test_init_does_not_freeze_an_env_var_palace_path():
    """A MEMPALACE_PALACE_PATH set in the environment is not written to
    config.json: the env keeps winning while it is set, and once it is unset
    the palace goes back to the default instead of a stale frozen copy.
    (`mempalace init --palace` records its path explicitly; see test_cli.)
    """
    config_dir = tempfile.mkdtemp()
    custom_palace = os.path.join(tempfile.mkdtemp(), "env-palace")
    os.environ["MEMPALACE_PALACE_PATH"] = custom_palace
    try:
        cfg = MempalaceConfig(config_dir=config_dir)
        cfg.init()
        assert cfg.palace_path == custom_palace
    finally:
        del os.environ["MEMPALACE_PALACE_PATH"]

    with open(os.path.join(config_dir, "config.json")) as f:
        saved = json.load(f)
    assert "palace_path" not in saved
    later_cfg = MempalaceConfig(config_dir=config_dir)
    assert later_cfg.palace_path == os.path.join(config_dir, "palace")


# ── A relative palace_path in config.json ─────────────────────────────


def _relative_config(tmp_path, monkeypatch, value="mypalace"):
    """A config dir whose file says ``value``, and an unrelated current folder."""
    for name in ("MEMPALACE_PALACE_PATH", "MEMPALACE_PALACE", "MEMPAL_PALACE_PATH"):
        monkeypatch.delenv(name, raising=False)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(json.dumps({"palace_path": value}), encoding="utf-8")
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)
    return config_dir, here


def _make_palace(path):
    """A folder every release recognises as a ChromaDB palace."""
    path.mkdir(parents=True)
    (path / "chroma.sqlite3").write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)


def test_relative_palace_path_does_not_depend_on_the_current_folder(tmp_path, monkeypatch):
    config_dir, here = _relative_config(tmp_path, monkeypatch)
    cfg = MempalaceConfig(config_dir=str(config_dir))

    from_here = cfg.palace_path
    monkeypatch.chdir(tmp_path)

    assert from_here == cfg.palace_path == str(config_dir / "mypalace")
    assert MempalaceConfig(config_dir=str(config_dir)).palace_path == from_here
    # The files kept beside the palace follow it.
    assert cfg.tunnel_file == str(config_dir / "tunnels.json")


def test_relative_palace_path_collapses_parent_segments(tmp_path, monkeypatch):
    config_dir, _ = _relative_config(tmp_path, monkeypatch, "../shared/palace")
    cfg = MempalaceConfig(config_dir=str(config_dir))
    assert cfg.palace_path == str(tmp_path / "shared" / "palace")


def test_relative_palace_path_with_a_relative_config_dir(tmp_path, monkeypatch):
    _relative_config(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert MempalaceConfig(config_dir="config").palace_path == str(tmp_path / "config" / "mypalace")


def test_empty_palace_path_is_the_default_palace(tmp_path, monkeypatch):
    """An empty value is "not set", as it is for the environment variables:
    neither the current folder nor the config folder itself is the palace."""
    config_dir, _ = _relative_config(tmp_path, monkeypatch, "")
    assert MempalaceConfig(config_dir=str(config_dir)).palace_path == str(config_dir / "palace")


def test_relative_environment_and_argument_stay_on_the_current_folder(tmp_path, monkeypatch):
    config_dir, here = _relative_config(tmp_path, monkeypatch)
    cfg = MempalaceConfig(config_dir=str(config_dir), palace_path="mypalace")
    assert cfg.palace_path == str(here / "mypalace")

    monkeypatch.setenv("MEMPALACE_PALACE_PATH", "mypalace")
    assert MempalaceConfig(config_dir=str(config_dir)).palace_path == str(here / "mypalace")


def test_palace_left_in_the_current_folder_is_reported_once(tmp_path, monkeypatch, capsys):
    """Earlier releases created the palace under the current folder. It is not
    opened any more, so its owner has to be told where it is."""
    config_dir, here = _relative_config(tmp_path, monkeypatch)
    _make_palace(here / "mypalace")

    assert MempalaceConfig(config_dir=str(config_dir)).palace_path == str(config_dir / "mypalace")
    captured = capsys.readouterr()
    assert captured.out == ""
    # Also shown while --palace has that palace open, so not "is not being used".
    assert f"no longer points to the palace at {here / 'mypalace'}:" in captured.err
    assert json.dumps(str(here / "mypalace"), ensure_ascii=False) in captured.err
    assert str(config_dir / "mypalace") in captured.err

    MempalaceConfig(config_dir=str(config_dir)).palace_path
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("backend", ["milvus", "pgvector", "qdrant"])
def test_report_for_a_remote_backend_does_not_advise_the_full_path(
    tmp_path, monkeypatch, capsys, backend
):
    """These backends key their tables on the path as it was written, and refuse
    the same folder under its full path."""
    config_dir, here = _relative_config(tmp_path, monkeypatch)
    (here / "mypalace").mkdir()
    (here / "mypalace" / f"{backend}_backend.json").write_text("{}", encoding="utf-8")

    MempalaceConfig(config_dir=str(config_dir)).palace_path
    err = capsys.readouterr().err
    assert str(here / "mypalace") in err
    assert 'mempalace --palace "mypalace"' in err
    assert json.dumps(str(here / "mypalace"), ensure_ascii=False) not in err


@pytest.mark.parametrize(
    ("value", "argument"),
    [("data\\mypalace", '"data\\mypalace"'), ("data\\", '"data\\\\"')],
    ids=["inside", "at-the-end"],
)
def test_reported_command_passes_the_value_as_configured(
    tmp_path, monkeypatch, capsys, value, argument
):
    """Windows shells do not undo a doubled backslash, and a server backend
    refuses the palace under any other spelling. Only one right before the
    closing quote has to be doubled, or it would escape that quote."""
    config_dir, here = _relative_config(tmp_path, monkeypatch, value)
    (here / value).mkdir(parents=True)
    (here / value / "qdrant_backend.json").write_text("{}", encoding="utf-8")

    MempalaceConfig(config_dir=str(config_dir)).palace_path
    assert f"with mempalace --palace {argument}, run from" in capsys.readouterr().err


def test_no_report_when_the_new_location_holds_a_palace(tmp_path, monkeypatch, capsys):
    config_dir, here = _relative_config(tmp_path, monkeypatch)
    _make_palace(here / "mypalace")
    _make_palace(config_dir / "mypalace")
    MempalaceConfig(config_dir=str(config_dir)).palace_path
    assert capsys.readouterr().err == ""


def test_no_report_for_a_same_named_folder_that_is_not_a_palace(tmp_path, monkeypatch, capsys):
    config_dir, here = _relative_config(tmp_path, monkeypatch)
    (here / "mypalace").mkdir()
    MempalaceConfig(config_dir=str(config_dir)).palace_path
    assert capsys.readouterr().err == ""
