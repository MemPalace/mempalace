"""State and config paths resolve the same way they did before paths.py.

The reference functions below are the expressions the call sites used before
they moved to ``mempalace.paths``; the matrix pins that every helper returns
exactly what those expressions returned.
"""

import ast
import hashlib
import itertools
import json
import os
from pathlib import Path

import pytest

from mempalace import paths
from mempalace.config import MempalaceConfig

MEMPALACE = Path(__file__).resolve().parents[1] / "mempalace"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("MEMPALACE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


def _old_config_dir():
    env_dir = os.environ.get("MEMPALACE_CONFIG_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser()
    legacy = Path.home() / ".mempalace"
    if legacy.is_dir() and (
        any((legacy / m).is_file() for m in ("config.json", "people_map.json"))
        or (legacy / "palace" / "chroma.sqlite3").is_file()
    ):
        return legacy
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and xdg.strip():
        xdg_path = Path(xdg).expanduser()
        if xdg_path.is_absolute():
            return xdg_path / "mempalace"
    return Path.home() / ".config" / "mempalace"


def _old_daemon_key(palace_path):
    canonical = os.path.abspath(os.path.realpath(os.path.expanduser(palace_path)))
    return hashlib.sha256(os.path.normcase(canonical).encode("utf-8")).hexdigest()[:24]


def _old_lock_key(palace_path):
    resolved = os.path.realpath(os.path.expanduser(palace_path))
    return hashlib.sha256(os.path.normcase(resolved).encode()).hexdigest()[:16]


@pytest.mark.parametrize(
    "setup",
    [
        "none",
        "xdg",
        "xdg_relative",
        "xdg_tilde",
        "override",
        "override_tilde",
        "legacy_config",
        "legacy_palace",
        "legacy_empty",
    ],
)
def test_config_dir_matches_the_old_resolution(home, monkeypatch, tmp_path, setup):
    legacy = home / ".mempalace"
    if setup == "xdg":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    elif setup == "xdg_relative":
        monkeypatch.setenv("XDG_CONFIG_HOME", "relative/xdg")
    elif setup == "xdg_tilde":
        monkeypatch.setenv("XDG_CONFIG_HOME", "~/xdg")
    elif setup == "override":
        monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path / "override"))
    elif setup == "override_tilde":
        monkeypatch.setenv("MEMPALACE_CONFIG_DIR", "~/alt")
    elif setup == "legacy_config":
        legacy.mkdir()
        (legacy / "config.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    elif setup == "legacy_palace":
        (legacy / "palace").mkdir(parents=True)
        (legacy / "palace" / "chroma.sqlite3").write_bytes(b"")
    elif setup == "legacy_empty":
        (legacy / "palace").mkdir(parents=True)
    assert paths.config_dir() == _old_config_dir()


def _touch(directory, *names):
    for name in names:
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}", encoding="utf-8")


STORE = "palace/chroma.sqlite3"
XDG_SETTINGS = ("config.json", "people_map.json")


@pytest.mark.parametrize("name", XDG_SETTINGS)
@pytest.mark.parametrize("xdg_env", [None, "xdg"])
def test_a_store_in_the_legacy_palace_leaves_the_config_directory_alone(
    home, monkeypatch, tmp_path, name, xdg_env
):
    """The first write to ``~/.mempalace/palace`` must not change which config is read."""
    xdg = home / ".config" / "mempalace"
    if xdg_env:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / xdg_env))
        xdg = tmp_path / xdg_env / "mempalace"
    _touch(xdg, name)
    assert paths.config_dir() == xdg
    _touch(home / ".mempalace", STORE)
    assert paths.config_dir() == xdg


@pytest.mark.parametrize("legacy_file", ["config.json", "people_map.json"])
def test_legacy_settings_win_over_xdg_settings(home, legacy_file):
    _touch(home / ".mempalace", legacy_file)
    _touch(home / ".config" / "mempalace", *XDG_SETTINGS)
    assert paths.config_dir() == home / ".mempalace"


def test_a_legacy_palace_wins_over_an_xdg_directory_without_settings(home):
    _touch(home / ".mempalace", STORE)
    _touch(home / ".config" / "mempalace", "wal/write_log.jsonl", STORE)
    (home / ".config" / "mempalace" / "config.json").mkdir()
    assert paths.config_dir() == home / ".mempalace"


def config_layouts(root, xdg_base=".config"):
    """One home under ``root`` for every mix of the files that decide the config directory.

    Yields ``(home, legacy_files, xdg_files)``. The shell and Node copies of the resolver run on
    the same homes in their own test modules.
    """
    legacy_files = ("config.json", "people_map.json", STORE)
    xdg_files = XDG_SETTINGS + (STORE,)
    picks = itertools.product([False, True], repeat=len(legacy_files) + len(xdg_files))
    for i, pick in enumerate(picks):
        home = root / f"home{i}"
        in_legacy = [n for n, on in zip(legacy_files, pick) if on]
        in_xdg = [n for n, on in zip(xdg_files, pick[len(legacy_files) :]) if on]
        home.mkdir(parents=True)
        _touch(home / ".mempalace", *in_legacy)
        _touch(home / xdg_base / "mempalace", *in_xdg)
        yield home, in_legacy, in_xdg


@pytest.mark.parametrize("env", ["none", "xdg", "override", "override_is_xdg"])
def test_no_layout_moves_the_default_palace(home, monkeypatch, tmp_path, env):
    """Only which config is read may differ from the old order, and only in one layout."""
    base = "xdg" if env == "xdg" else ".config"
    moved = 0
    for case, in_legacy, in_xdg in config_layouts(tmp_path / "cases", base):
        monkeypatch.setenv("HOME", str(case))
        monkeypatch.setenv("USERPROFILE", str(case))
        xdg = case / base / "mempalace"
        if env == "xdg":
            monkeypatch.setenv("XDG_CONFIG_HOME", str(case / "xdg"))
        elif env == "override":
            monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(case / "override"))
        elif env == "override_is_xdg":
            monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(xdg))

        old = _old_config_dir()
        layout = (env, in_legacy, in_xdg)
        assert MempalaceConfig().palace_path == str(old / "palace"), layout
        settings_in_xdg = any(n in XDG_SETTINGS for n in in_xdg)
        if env in ("none", "xdg") and in_legacy == [STORE] and settings_in_xdg:
            moved += 1
            assert paths.config_dir() == xdg, layout
        else:
            assert paths.config_dir() == old, layout
    assert moved == (2 * (2 ** len(XDG_SETTINGS) - 1) if env in ("none", "xdg") else 0)


def test_settings_in_xdg_still_apply_after_the_first_write(home):
    xdg = home / ".config" / "mempalace"
    xdg.mkdir(parents=True)
    (xdg / "config.json").write_text(
        json.dumps({"collection_name": "mine", "hooks": {"auto_save": False}}), encoding="utf-8"
    )
    before = MempalaceConfig(palace_path=paths.default_palace_path())
    _touch(home / ".mempalace", STORE)
    after = MempalaceConfig()
    assert (before.collection_name, after.collection_name) == ("mine", "mine")
    assert (before.hooks_auto_save, after.hooks_auto_save) == (False, False)
    assert Path(after.palace_path) == Path(paths.default_palace_path())


def test_a_palace_path_in_xdg_settings_survives_a_legacy_store(home, tmp_path):
    xdg = home / ".config" / "mempalace"
    xdg.mkdir(parents=True)
    chosen = str(tmp_path / "chosen")
    (xdg / "config.json").write_text(json.dumps({"palace_path": chosen}), encoding="utf-8")
    _touch(home / ".mempalace", STORE)
    assert MempalaceConfig().palace_path == chosen


def test_an_explicit_config_directory_keeps_its_own_palace(home):
    xdg = home / ".config" / "mempalace"
    _touch(xdg, "config.json")
    _touch(home / ".mempalace", STORE)
    assert MempalaceConfig(config_dir=xdg).palace_path == str(xdg / "palace")


def test_state_paths_match_the_old_expressions(home):
    assert paths.state_home() == Path.home() / ".mempalace"
    assert paths.state_path("hook_state") == Path.home() / ".mempalace" / "hook_state"
    assert paths.state_path("server", "k") == Path.home() / ".mempalace" / "server" / "k"
    assert (
        paths.state_path("watch", "a.json", home=str(home))
        == Path(str(home)) / ".mempalace" / "watch" / "a.json"
    )
    assert paths.lock_dir() == os.path.join(os.path.expanduser("~"), ".mempalace", "locks")
    assert str(paths.state_path("known_entities.json")) == os.path.join(
        os.path.expanduser("~"), ".mempalace", "known_entities.json"
    )
    assert paths.default_palace_path() == os.path.expanduser("~/.mempalace/palace")
    assert paths.state_str("knowledge_graph.sqlite3") == os.path.expanduser(
        "~/.mempalace/knowledge_graph.sqlite3"
    )
    assert paths.state_str("identity.txt") == os.path.expanduser("~/.mempalace/identity.txt")
    assert paths.display_state_path("palace") == "~/.mempalace/palace"


@pytest.mark.parametrize(
    "raw", ["~/palace", "relative/palace", "MixedCase/Palace", "/tmp/../tmp/palace"]
)
def test_palace_keys_match_the_old_derivations(home, raw):
    assert paths.palace_key(raw) == _old_daemon_key(raw)
    assert paths.palace_key(raw, length=16) == _old_lock_key(raw)


def _path_literal_violations(source):
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if value == paths.DIRNAME or value.startswith(
                ("~/.mempalace", "~\\.mempalace", ".mempalace/")
            ):
                hits.append((node.lineno, value))
    return hits


def test_no_hand_built_mempalace_paths_outside_paths_module():
    offenders = []
    for path in sorted(MEMPALACE.rglob("*.py")):
        if path.name == "paths.py" and path.parent == MEMPALACE:
            continue
        for lineno, value in _path_literal_violations(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(MEMPALACE.parent)}:{lineno}: {value!r}")
    assert not offenders, "build MemPalace paths through mempalace.paths:\n" + "\n".join(offenders)
