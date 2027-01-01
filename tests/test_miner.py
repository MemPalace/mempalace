import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

import chromadb
import pytest
import yaml

from mempalace.config import normalize_wing_name, wing_aliases
from mempalace.miner import (
    PHP_EXTENSIONS,
    READABLE_EXTENSIONS,
    _project_wing,
    detect_room,
    load_config,
    mine,
    process_file,
    scan_project,
    status,
)
from mempalace.palace import (
    CONVO_CHUNKER_VERSION,
    GENERAL_EXTRACTOR_VERSION,
    NORMALIZE_VERSION,
    file_already_mined,
    prefetch_mined_set,
)


def write_file(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def scanned_files(project_root: Path, **kwargs):
    files = scan_project(str(project_root), **kwargs)
    return sorted(path.relative_to(project_root).as_posix() for path in files)


def test_php_ecosystem_extensions_are_readable():
    assert PHP_EXTENSIONS <= READABLE_EXTENSIONS


def test_scan_project_includes_php_ecosystem_files(tmp_path):
    expected = []
    for index, extension in enumerate(sorted(PHP_EXTENSIONS)):
        filename = f"example_{index}{extension}"
        write_file(tmp_path / filename, "<?php echo 'verbatim';\n")
        expected.append(filename)

    # Extension matching is deliberately case-insensitive.
    write_file(tmp_path / "uppercase.PHP", "<?php echo 'uppercase';\n")
    expected.append("uppercase.PHP")

    assert scanned_files(tmp_path) == sorted(expected)


def test_project_mining():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        os.makedirs(project_root / "backend")

        write_file(
            project_root / "backend" / "app.py",
            "def main():\n    print('hello world')\n" * 20,
        )
        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [
                        {"name": "backend", "description": "Backend code"},
                        {"name": "general", "description": "General"},
                    ],
                },
                f,
            )

        palace_path = project_root / "palace"
        mine(str(project_root), str(palace_path))

        client = chromadb.PersistentClient(path=str(palace_path))
        col = client.get_collection("mempalace_drawers")
        assert col.count() > 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_computes_hallways_for_wing_post_mine(monkeypatch):
    """After mine() completes (non-dry-run), compute_hallways_for_wing must be
    called once with the wing name and the live collection.

    This is the integration test for the hallway primitive — without this
    call, the hallway module is dead code (no miner triggers it). Mirrors
    the existing tunnel-computation integration pattern at miner.py:1241.
    """

    from mempalace import miner as miner_mod

    hallway_calls = []

    def fake_compute(wing, col=None, min_count=2, config=None, max_wing_drawers=None):
        hallway_calls.append(
            {
                "wing": wing,
                "col": col,
                "min_count": min_count,
                "config": config,
                "max_wing_drawers": max_wing_drawers,
            }
        )
        return []  # no hallways materialized — that's not what we're testing

    # Patch at the call site (mempalace.miner.compute_hallways_for_wing) so
    # the integration in mine() routes through our stub.
    monkeypatch.setattr(miner_mod, "compute_hallways_for_wing", fake_compute)

    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        os.makedirs(project_root / "backend")
        write_file(
            project_root / "backend" / "app.py",
            "def main():\n    print('hello world')\n" * 20,
        )
        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [{"name": "backend", "description": "Backend code"}],
                },
                f,
            )

        palace_path = project_root / "palace"
        mine(str(project_root), str(palace_path))

        # Must have been called exactly once, with our wing name + a live
        # collection. We don't pin min_count — the integration may pick a
        # default that differs from the function's own default.
        assert len(hallway_calls) == 1, (
            f"expected compute_hallways_for_wing to be called once, got {len(hallway_calls)}"
        )
        call = hallway_calls[0]
        assert call["wing"] == "test_project"
        assert call["col"] is not None, (
            "must pass the live collection so hallways can query drawers"
        )
        assert call["config"].palace_path == str(palace_path)
        # A mine's recompute is capped by wing size (see test_hallways_auto_cap).
        assert call["max_wing_drawers"] == call["config"].hallway_auto_max_wing_drawers
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_hallway_failure_does_not_crash_mine(monkeypatch, capsys):
    """If compute_hallways_for_wing raises, the mine must still complete.

    Mirrors the try/except wrap around the existing tunnel-computation block
    at miner.py:1244-1249. Hallway computation is a derived analytic, not
    load-bearing for the drawer write itself.
    """
    from mempalace import miner as miner_mod

    # Takes every argument the miner passes, so the mine meets the simulated
    # failure rather than a TypeError from a stale stub signature.
    def angry_compute(wing, col=None, min_count=2, config=None, max_wing_drawers=None):
        raise RuntimeError("simulated hallway-compute explosion")

    monkeypatch.setattr(miner_mod, "compute_hallways_for_wing", angry_compute)

    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        os.makedirs(project_root / "backend")
        write_file(
            project_root / "backend" / "app.py",
            "def main():\n    print('hello world')\n" * 20,
        )
        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [{"name": "backend", "description": "Backend code"}],
                },
                f,
            )

        palace_path = project_root / "palace"
        # Must NOT raise — the failure has to be caught + logged but not propagated.
        mine(str(project_root), str(palace_path))

        # The mine reported the simulated failure itself.
        err = capsys.readouterr().err
        assert "hallway computation skipped — simulated hallway-compute explosion" in err

        # Drawer-write side of the mine still committed.
        client = chromadb.PersistentClient(path=str(palace_path))
        col = client.get_collection("mempalace_drawers")
        assert col.count() > 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_computes_entity_tunnels_for_wing_post_mine(monkeypatch):
    """After mine() completes (non-dry-run), ``_compute_entity_tunnels_for_wing``
    must be called once with the wing name from mempalace.yaml.

    Without this call the entity-tunnel feature is dead code — no miner
    triggers it, no entity tunnels ever land in ~/.mempalace/tunnels.json.
    Mirrors the existing hallway- and topic-tunnel integration tests in
    this file.
    """
    from mempalace import miner as miner_mod

    entity_tunnel_calls = []

    def fake_compute(wing, config=None):
        entity_tunnel_calls.append({"wing": wing, "config": config})
        return 0  # no tunnels — that's not what we're testing here

    # Patch at the call site (mempalace.miner._compute_entity_tunnels_for_wing)
    # so the integration in mine() routes through our stub.
    monkeypatch.setattr(miner_mod, "_compute_entity_tunnels_for_wing", fake_compute)

    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        os.makedirs(project_root / "backend")
        write_file(
            project_root / "backend" / "app.py",
            "def main():\n    print('hello world')\n" * 20,
        )
        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [{"name": "backend", "description": "Backend code"}],
                },
                f,
            )

        palace_path = project_root / "palace"
        mine(str(project_root), str(palace_path))

        assert len(entity_tunnel_calls) == 1, (
            f"expected _compute_entity_tunnels_for_wing to be called once, "
            f"got {len(entity_tunnel_calls)}"
        )
        assert entity_tunnel_calls[0]["wing"] == "test_project"
        assert entity_tunnel_calls[0]["config"].palace_path == str(palace_path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_entity_tunnel_failure_does_not_crash_mine(monkeypatch):
    """If ``_compute_entity_tunnels_for_wing`` raises, the mine must still
    complete and the drawer write must remain committed.

    Mirrors the try/except wrap around the existing tunnel- and hallway-
    computation blocks. Entity tunnel computation is a derived analytic,
    not load-bearing for the drawer write itself.
    """
    from mempalace import miner as miner_mod

    def angry_compute(wing, config=None):
        raise RuntimeError("simulated entity-tunnel-compute explosion")

    monkeypatch.setattr(miner_mod, "_compute_entity_tunnels_for_wing", angry_compute)

    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        os.makedirs(project_root / "backend")
        write_file(
            project_root / "backend" / "app.py",
            "def main():\n    print('hello world')\n" * 20,
        )
        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [{"name": "backend", "description": "Backend code"}],
                },
                f,
            )

        palace_path = project_root / "palace"
        # Must NOT raise — the failure has to be caught + logged but not propagated.
        mine(str(project_root), str(palace_path))

        # Drawer-write side of the mine still committed.
        client = chromadb.PersistentClient(path=str(palace_path))
        col = client.get_collection("mempalace_drawers")
        assert col.count() > 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


class TestMinerEntityTunnelsToggle:
    """The ``entity_tunnels`` knob gates automatic derivation in the miner
    only (regression for #2950).

    Setup mirrors ``tests/test_palace_graph_tunnels.py``: tunnel storage is
    redirected to a scratch file, the collection lookup is neutralised, and
    the hallway store is stubbed with two wings sharing three entities —
    the shape the real ``entity_strength_records()`` returns.
    """

    def _use_tmp_tunnel_file(self, monkeypatch, tmp_path):
        """Redirect tunnel storage to a scratch file; neutralise the
        collection lookup so endpoint validation takes the allow branch.
        Mirrors the helper in ``tests/test_palace_graph_tunnels.py``."""
        import mempalace.palace_graph as palace_graph

        tunnel_file = tmp_path / "tunnels.json"
        monkeypatch.setattr(palace_graph, "_get_tunnel_file", lambda *a, **kw: str(tunnel_file))
        monkeypatch.setattr(
            palace_graph,
            "_legacy_tunnel_file",
            lambda: str(tmp_path / "legacy-tunnels.json"),
        )
        monkeypatch.setattr(palace_graph, "_get_collection", lambda *a, **kw: None)
        return tunnel_file

    def _stub_shared_entities(self, monkeypatch):
        """Two wings sharing three entities; returns a list recording each
        call so tests can prove the hallway store was (not) read."""
        from mempalace import hallways as hallways_mod

        calls = []
        records = [
            {"wing": wing, "entity_a": name, "co_occurrence_count": 3}
            for name in ("Ben", "Aya", "Igor")
            for wing in ("wing_a", "wing_b")
        ]

        def fake_records(config=None):
            calls.append(config)
            return list(records)

        monkeypatch.setattr(hallways_mod, "entity_strength_records", fake_records)
        return calls

    def _config(self, tmp_path, monkeypatch, value):
        """A MempalaceConfig reading ``entity_tunnels`` from a scratch
        config.json, with the env override cleared."""
        import json

        from mempalace.config import MempalaceConfig

        monkeypatch.delenv("MEMPALACE_ENTITY_TUNNELS", raising=False)
        cfgdir = tmp_path / "cfg"
        cfgdir.mkdir(exist_ok=True)
        (cfgdir / "config.json").write_text(json.dumps({"entity_tunnels": value}), encoding="utf-8")
        return MempalaceConfig(config_dir=cfgdir)

    def test_disabled_returns_zero_without_reading_hallways(self, tmp_path, monkeypatch):
        """Disabled: no hallway scan runs, nothing is derived, nothing is
        written — the gate sits before the scan, not after it."""
        import mempalace.palace_graph as palace_graph
        from mempalace.miner import _compute_entity_tunnels_for_wing

        self._use_tmp_tunnel_file(monkeypatch, tmp_path)
        calls = self._stub_shared_entities(monkeypatch)
        cfg = self._config(tmp_path, monkeypatch, False)

        assert _compute_entity_tunnels_for_wing("wing_a", config=cfg) == 0
        assert calls == []
        assert palace_graph.list_tunnels() == []

    def test_enabled_creates_three_tunnels_for_three_shared_entities(self, tmp_path, monkeypatch):
        """Enabled (default): two wings sharing three entities produce
        exactly three ``kind="entity"`` tunnels — the #2950 repro."""
        import mempalace.palace_graph as palace_graph
        from mempalace.miner import _compute_entity_tunnels_for_wing

        self._use_tmp_tunnel_file(monkeypatch, tmp_path)
        self._stub_shared_entities(monkeypatch)
        cfg = self._config(tmp_path, monkeypatch, True)

        assert _compute_entity_tunnels_for_wing("wing_a", config=cfg) == 3
        stored = palace_graph.list_tunnels()
        entity = [t for t in stored if t.get("kind") == "entity"]
        assert len(entity) == 3
        assert {t["source"]["room"] for t in entity} == {
            "entity:Ben",
            "entity:Aya",
            "entity:Igor",
        }

    def test_disabled_leaves_existing_tunnels_untouched(self, tmp_path, monkeypatch):
        """Disabling stops NEW tunnels only: previously derived tunnels stay
        readable, and a recompute while disabled adds nothing. No implicit
        prune — and ``tunnels prune --yes`` would only remove generic,
        dangling or duplicate tunnels anyway."""
        import mempalace.palace_graph as palace_graph
        from mempalace.miner import _compute_entity_tunnels_for_wing

        self._use_tmp_tunnel_file(monkeypatch, tmp_path)
        self._stub_shared_entities(monkeypatch)

        enabled = self._config(tmp_path, monkeypatch, True)
        assert _compute_entity_tunnels_for_wing("wing_a", config=enabled) == 3
        assert len(palace_graph.list_tunnels()) == 3

        disabled = self._config(tmp_path, monkeypatch, False)
        assert _compute_entity_tunnels_for_wing("wing_a", config=disabled) == 0
        assert _compute_entity_tunnels_for_wing("wing_a", config=disabled) == 0
        assert len(palace_graph.list_tunnels()) == 3

    def test_explicit_entity_tunnels_for_wing_ignores_miner_toggle(self, tmp_path, monkeypatch):
        """The gate is miner-only: explicit ``palace_graph.
        entity_tunnels_for_wing`` still derives tunnels when the miner knob
        is off, and so does ``tunnels_tool.apply_proposal`` — the actual
        ``tunnels propose --yes`` path, which never reads the setting."""
        import mempalace.palace_graph as palace_graph
        from mempalace.tunnels_tool import apply_proposal

        self._use_tmp_tunnel_file(monkeypatch, tmp_path)
        cfg = self._config(tmp_path, monkeypatch, False)
        records = [
            {"wing": wing, "entity_a": name, "co_occurrence_count": 3}
            for name in ("Ben", "Aya", "Igor")
            for wing in ("wing_a", "wing_b")
        ]

        created = palace_graph.entity_tunnels_for_wing("wing_a", records, config=cfg)
        assert len(created) == 3

        plan = {
            "tunnels": [
                {"entity": "Zed", "wing_a": "wing_a", "wing_b": "wing_b"},
            ]
        }
        assert apply_proposal(plan, config=cfg) == 1
        assert any(t["source"]["room"] == "entity:Zed" for t in palace_graph.list_tunnels())


def test_load_config_uses_defaults_when_yaml_missing():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        config = load_config(str(project_root))

        assert isinstance(config, dict)
        assert "wing" in config
        assert "rooms" in config
        # The default wing is the normalized dirname, not the raw name: temp
        # dir names can contain leading/trailing '_' (tempfile's alphabet
        # includes it), which normalize_wing_name strips. Comparing to the raw
        # name was flaky across platforms (it only passed when the random name
        # had no separators).
        assert config["wing"] == normalize_wing_name(project_root.name)
    finally:
        shutil.rmtree(tmpdir)


def test_load_config_no_yaml_normalizes_hyphenated_wing():
    """Fallback wing name is normalized so it matches topics_by_wing keys.

    Regression for the no-yaml branch of #1194: ``cmd_init`` writes
    ``topics_by_wing`` under the normalized slug, so the miner's
    fallback wing must use the same normalization or the tunnel lookup
    misses every key for hyphenated dirnames.
    """
    parent = tempfile.mkdtemp()
    try:
        project_root = Path(parent) / "my-cool-app"
        project_root.mkdir()
        config = load_config(str(project_root))
        assert config["wing"] == "my_cool_app"
    finally:
        shutil.rmtree(parent)


# --- project config filename resolution (#2676) -----------------------------


@pytest.mark.parametrize("name", ["mempalace.yml", "mempal.yml"])
def test_load_config_reads_yml_spelling(tmp_path, name):
    """A project whose only config is ``*.yml`` is read, not ignored (#2676)."""
    write_file(tmp_path / name, "wing: from_yml\nrooms:\n  - name: backend\n")
    config = load_config(str(tmp_path))
    assert config["wing"] == "from_yml"
    assert config["rooms"] == [{"name": "backend"}]


@pytest.mark.parametrize(
    "present, winner",
    [
        (["mempalace.yaml", "mempalace.yml"], "mempalace.yaml"),
        (["mempalace.yml", "mempal.yaml"], "mempalace.yml"),
        (["mempal.yaml", "mempal.yml"], "mempal.yaml"),
        (["mempalace.yaml", "mempalace.yml", "mempal.yaml", "mempal.yml"], "mempalace.yaml"),
    ],
)
def test_load_config_resolution_order_and_shadow_warning(tmp_path, capsys, present, winner):
    """Order is mempalace.yaml, mempalace.yml, mempal.yaml, mempal.yml; the
    shadowed files are named on stderr instead of being silently skipped."""
    from mempalace.miner import PROJECT_CONFIG_FILENAMES, find_project_config

    for name in present:
        write_file(tmp_path / name, f"wing: {name.replace('.', '_')}\nrooms: []\n")
    assert PROJECT_CONFIG_FILENAMES == (
        "mempalace.yaml",
        "mempalace.yml",
        "mempal.yaml",
        "mempal.yml",
    )
    assert find_project_config(tmp_path) == tmp_path.resolve() / winner
    capsys.readouterr()

    config = load_config(str(tmp_path))

    assert config["wing"] == winner.replace(".", "_")
    err = capsys.readouterr().err
    assert f"using {winner}" in err
    for name in present:
        if name != winner:
            assert name in err


def _write_rooms(project, rooms):
    write_file(project / "mempalace.yaml", yaml.safe_dump({"wing": "w", "rooms": rooms}))


@pytest.mark.parametrize("name", ["general", "Backend API", "release-3.6.0", "résumé", "日本語"])
def test_load_config_keeps_valid_room_names_exactly(tmp_path, capsys, name):
    _write_rooms(tmp_path, [{"name": name, "keywords": ["k"]}])
    assert load_config(str(tmp_path))["rooms"] == [{"name": name, "keywords": ["k"]}]
    assert "Invalid room name" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("notes\n## Palace is busy\nx", "notes-palace-is-busy-x"),
        ("c++", "c"),
        ("notes&ideas", "notes-ideas"),
        ("../../etc", "etc"),
        (2024, "2024"),
    ],
)
def test_load_config_turns_a_rejected_room_name_into_its_slug(tmp_path, capsys, name, slug):
    _write_rooms(tmp_path, [{"name": name, "keywords": ["k"]}])
    assert load_config(str(tmp_path))["rooms"] == [
        {"name": slug, "keywords": ["k"], "match_name": str(name)}
    ]
    assert f"using '{slug}'" in capsys.readouterr().err


def _route(project, rooms, relative, content="hello world"):
    _write_rooms(project, rooms)
    return detect_room(project / relative, content, load_config(str(project))["rooms"], project)


@pytest.mark.parametrize(
    ("room", "relative", "content", "expected"),
    [
        ({"name": "c++"}, "c++/a.md", "hello world", "c"),
        ({"name": "c++"}, "c++.md", "hello world", "c"),
        ({"name": "c++", "keywords": ["c++"]}, "c++.md", "hello world", "c"),
        ({"name": "c++"}, "a.md", "written in c++", "c"),
        ({"name": "notes&ideas"}, "a.md", "see notes&ideas", "notes-ideas"),
    ],
)
def test_a_slugged_room_routes_by_its_config_spelling(tmp_path, room, relative, content, expected):
    assert _route(tmp_path, [room], relative, content) == expected


def test_a_slug_never_routes_a_file(tmp_path):
    """``c`` as a content keyword would claim nearly every file."""
    assert _route(tmp_path, [{"name": "c++"}], "a.md", "cc cc cc") == "general"
    assert _route(tmp_path, [{"name": "c++"}], "c/a.md") == "general"


@pytest.mark.parametrize("room", [{"name": "+++"}, {"name": None}, {"keywords": ["k"]}, "plain"])
def test_load_config_skips_a_room_with_no_usable_name(tmp_path, capsys, room):
    _write_rooms(tmp_path, [room, {"name": "kept"}])
    assert load_config(str(tmp_path))["rooms"] == [{"name": "kept"}]
    assert "skipping that room" in capsys.readouterr().err


@pytest.mark.parametrize("name", [["a", "b"], {"a": 1}])
def test_load_config_never_turns_a_structured_room_name_into_text(tmp_path, capsys, name):
    """Yaml aliases can make the text form of a structure exponentially large."""
    _write_rooms(tmp_path, [{"name": name}, {"name": "kept"}])
    assert load_config(str(tmp_path))["rooms"] == [{"name": "kept"}]
    assert f"of type {type(name).__name__}" in capsys.readouterr().err


def test_room_name_warning_stays_on_one_short_ascii_line(tmp_path, capsys):
    """The console may not encode the name, and it must not print a forged line."""
    _write_rooms(tmp_path, [{"name": "日本語\n## forged" + "x" * 5000}])
    load_config(str(tmp_path))
    err = capsys.readouterr().err
    assert err.isascii()
    assert len(err.strip().splitlines()) == 1
    assert len(err) < 300


@pytest.mark.parametrize("body", ["wing: w\n", "wing: w\nrooms:\n", "wing: w\nrooms: nope\n"])
def test_load_config_leaves_a_rooms_key_that_is_not_a_list(tmp_path, body):
    write_file(tmp_path / "mempalace.yaml", body)
    assert load_config(str(tmp_path)) == yaml.safe_load(body)


def test_mine_files_everything_when_room_names_are_bad(tmp_path):
    """Bad names never cost a file: one lands in the slug room, one in general."""
    from mempalace import palace

    project = tmp_path / "proj"
    body = "A line long enough for the miner to keep as a drawer.\n" * 5
    write_file(project / "c++" / "a.md", body)
    write_file(project / "b.md", "alpha " + body)
    _write_rooms(
        project,
        [{"name": "c++", "keywords": ["c++"]}, {"name": "+++", "keywords": ["alpha"]}],
    )
    palace_path = str(tmp_path / "palace")

    mine(str(project), palace_path)

    metas = palace.get_collection(palace_path).get(include=["metadatas"])["metadatas"]
    rooms = {Path(m["source_file"]).name: m["room"] for m in metas if m.get("source_file")}
    assert rooms == {"a.md": "c", "b.md": "general"}


def test_load_config_single_config_is_quiet(tmp_path, capsys):
    write_file(tmp_path / "mempalace.yml", "wing: solo\nrooms: []\n")
    assert load_config(str(tmp_path))["wing"] == "solo"
    assert capsys.readouterr().err == ""


def test_project_config_filenames_are_never_mined_as_content():
    from mempalace.miner import PROJECT_CONFIG_FILENAMES, SKIP_FILENAMES

    assert set(PROJECT_CONFIG_FILENAMES) <= SKIP_FILENAMES


def test_mine_honors_mempalace_yml_wing_and_excludes(monkeypatch, tmp_path):
    """End to end through mine(): wing, rooms and exclude_patterns come from
    mempalace.yml. Before #2676 the file was ignored, the wing fell back to
    the directory name and the excluded file was mined."""
    import mempalace.miner as miner_mod

    project_root = (tmp_path / "proj").resolve()
    write_file(project_root / "src" / "app.py", "print('app')\n" * 20)
    write_file(project_root / "secret" / "keys.md", "# do not mine\n" * 20)
    write_file(
        project_root / "mempalace.yml",
        "wing: yml_wing\nrooms:\n  - name: general\n    description: General\n"
        "exclude_patterns:\n  - secret/\n",
    )

    seen = []
    real_process_file = miner_mod.process_file

    def capture(filepath, **kwargs):
        seen.append((filepath.relative_to(project_root).as_posix(), kwargs["wing"]))
        return real_process_file(filepath, **kwargs)

    monkeypatch.setattr(miner_mod, "process_file", capture)
    mine(str(project_root), str(tmp_path / "palace"), dry_run=True)

    assert seen == [("src/app.py", "yml_wing")]


def test_scan_project_skips_mempalace_generated_files():
    with tempfile.TemporaryDirectory() as tmpdir:
        project_root = Path(tmpdir).resolve()
        write_file(project_root / "entities.json", '{"people": [], "projects": []}')
        write_file(project_root / "mempalace.yaml", "wing: test\nrooms: []\n")
        write_file(project_root / "notes.md", "real user content\n" * 10)

        assert scanned_files(project_root) == ["notes.md"]


def test_scan_project_includes_swift_files():
    with tempfile.TemporaryDirectory() as tmpdir:
        project_root = Path(tmpdir).resolve()
        write_file(
            project_root / "Sources" / "App.swift",
            "struct App {}\n" * 20,
        )
        assert scanned_files(project_root) == ["Sources/App.swift"]


def test_scan_project_includes_kotlin_files():
    with tempfile.TemporaryDirectory() as tmpdir:
        project_root = Path(tmpdir).resolve()
        write_file(
            project_root / "src" / "Main.kt",
            "fun main() {}\n" * 20,
        )
        write_file(
            project_root / "settings.gradle.kts",
            'rootProject.name = "demo"\n' * 20,
        )
        assert scanned_files(project_root) == [
            "settings.gradle.kts",
            "src/Main.kt",
        ]


def test_scan_project_includes_latex_files():
    with tempfile.TemporaryDirectory() as tmpdir:
        project_root = Path(tmpdir).resolve()
        write_file(
            project_root / "main.tex",
            "\\documentclass{article}\n\\begin{document}\nHello, world.\n\\end{document}\n" * 20,
        )
        write_file(
            project_root / "refs.bib",
            "@article{lamport1986, author={Leslie Lamport}, title={LaTeX}, year={1986}}\n" * 20,
        )
        assert scanned_files(project_root) == ["main.tex", "refs.bib"]


def test_scan_project_respects_gitignore():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "ignored.py\ngenerated/\n")
        write_file(project_root / "src" / "app.py", "print('hello')\n" * 20)
        write_file(project_root / "ignored.py", "print('ignore me')\n" * 20)
        write_file(project_root / "generated" / "artifact.py", "print('artifact')\n" * 20)

        assert scanned_files(project_root) == ["src/app.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_respects_nested_gitignore():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "*.log\n")
        write_file(project_root / "subrepo" / ".gitignore", "tasks/\n")
        write_file(project_root / "subrepo" / "src" / "main.py", "print('main')\n" * 20)
        write_file(project_root / "subrepo" / "tasks" / "task.py", "print('task')\n" * 20)
        write_file(project_root / "subrepo" / "debug.log", "debug\n" * 20)

        assert scanned_files(project_root) == ["subrepo/src/main.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_allows_nested_gitignore_override():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "*.csv\n")
        write_file(project_root / "subrepo" / ".gitignore", "!keep.csv\n")
        write_file(project_root / "drop.csv", "a,b,c\n" * 20)
        write_file(project_root / "subrepo" / "keep.csv", "a,b,c\n" * 20)

        assert scanned_files(project_root) == ["subrepo/keep.csv"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_allows_gitignore_negation_when_parent_dir_is_visible():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "generated/*\n!generated/keep.py\n")
        write_file(project_root / "generated" / "drop.py", "print('drop')\n" * 20)
        write_file(project_root / "generated" / "keep.py", "print('keep')\n" * 20)

        assert scanned_files(project_root) == ["generated/keep.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_does_not_reinclude_file_from_ignored_directory():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "generated/\n!generated/keep.py\n")
        write_file(project_root / "generated" / "drop.py", "print('drop')\n" * 20)
        write_file(project_root / "generated" / "keep.py", "print('keep')\n" * 20)

        assert scanned_files(project_root) == []
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_can_disable_gitignore():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "data/\n")
        write_file(project_root / "data" / "stuff.csv", "a,b,c\n" * 20)

        assert scanned_files(project_root, respect_gitignore=False) == ["data/stuff.csv"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_can_include_ignored_directory():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "docs/\n")
        write_file(project_root / "docs" / "guide.md", "# Guide\n" * 20)

        assert scanned_files(project_root, include_ignored=["docs"]) == ["docs/guide.md"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_can_include_specific_ignored_file():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "generated/\n")
        write_file(project_root / "generated" / "drop.py", "print('drop')\n" * 20)
        write_file(project_root / "generated" / "keep.py", "print('keep')\n" * 20)

        assert scanned_files(project_root, include_ignored=["generated/keep.py"]) == [
            "generated/keep.py"
        ]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_can_include_exact_file_without_known_extension():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".gitignore", "README\n")
        write_file(project_root / "README", "hello\n" * 20)

        assert scanned_files(project_root, include_ignored=["README"]) == ["README"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_include_override_beats_skip_dirs():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".pytest_cache" / "cache.py", "print('cache')\n" * 20)

        assert scanned_files(
            project_root,
            respect_gitignore=False,
            include_ignored=[".pytest_cache"],
        ) == [".pytest_cache/cache.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_skip_dirs_still_apply_without_override():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / ".pytest_cache" / "cache.py", "print('cache')\n" * 20)
        write_file(project_root / "main.py", "print('main')\n" * 20)

        assert scanned_files(project_root, respect_gitignore=False) == ["main.py"]
    finally:
        shutil.rmtree(tmpdir)


def _write_repo_exclude(project_root, *lines):
    """Write a ``.git/info/exclude`` file with the given gitignore-style lines."""
    exclude_path = project_root / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    exclude_path.write_text(
        "".join(line + "\n" if not line.endswith("\n") else line for line in lines),
        encoding="utf-8",
    )


def test_scan_project_honours_repo_git_info_exclude_for_worktree():
    # #2599: a worktree listed in .git/info/exclude must NOT be mined as a
    # second copy of the source tree. We use `wt-a/` as the worktree dir name
    # (NOT in SKIP_DIRS and NOT under .claude/) so the RED evidence is
    # attributed specifically to the .git/info/exclude matcher, not to
    # should_skip_dir. Before the fix this FAILS (wt-a/ is scanned in);
    # after the fix it PASSES (the repo-level exclude matcher prunes it).
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / "src" / "main.py", "print('main')\n" * 20)
        # A worktree copy lives outside the .claude layout and not in
        # SKIP_DIRS, so only the exclude matcher can drop it.
        write_file(project_root / "wt-a" / "src" / "main.py", "print('worktree main')\n" * 20)
        # User kept the checked-in .gitignore pristine; the local exclusion lives
        # in .git/info/exclude (anchored at the project root).
        _write_repo_exclude(
            project_root, "# worktrees are local copies, never mine them\n", "wt-a/\n"
        )

        assert scanned_files(project_root) == ["src/main.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_honours_repo_git_info_exclude_even_without_dot_gitignore():
    # The exclude file must be honoured in isolation — no .gitignore present at
    # all. This isolates the .git/info/exclude code path from .gitignore.
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / "app.py", "print('app')\n" * 20)
        write_file(project_root / "tmp_build" / "artifact.py", "print('build')\n" * 20)
        _write_repo_exclude(project_root, "tmp_build/\n")

        assert scanned_files(project_root) == ["app.py"]
    finally:
        shutil.rmtree(tmpdir)


@pytest.mark.parametrize("relative_gitdir", [False, True])
@pytest.mark.parametrize("relative_common", [False, True])
def test_scan_project_reads_linked_worktree_common_excludes(
    tmp_path, relative_gitdir, relative_common
):
    project = (tmp_path / "linked").resolve()
    common = (tmp_path / "main" / ".git").resolve()
    admin = common / "worktrees" / "linked"
    project.mkdir()
    admin.mkdir(parents=True)
    (common / "info").mkdir()
    (common / "info" / "exclude").write_text("/local-only/\n", encoding="utf-8")
    gitdir = os.path.relpath(admin, project) if relative_gitdir else str(admin)
    commondir = os.path.relpath(common, admin) if relative_common else str(common)
    (project / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (admin / "commondir").write_text(commondir + "\n", encoding="utf-8")
    write_file(project / "main.py", "print('source')\n" * 10)
    write_file(project / "local-only" / "copy.py", "print('duplicate')\n" * 10)

    assert scanned_files(project) == ["main.py"]
    assert scanned_files(project, respect_gitignore=False) == ["local-only/copy.py", "main.py"]


def test_root_gitignore_negation_overrides_common_exclude(tmp_path):
    project = tmp_path.resolve()
    _write_repo_exclude(project, "*.md")
    write_file(project / ".gitignore", "!keep.md\n")
    write_file(project / "keep.md", "keep this source\n" * 10)
    write_file(project / "omit.md", "local-only source\n" * 10)
    assert scanned_files(project) == ["keep.md"]


def test_repo_exclude_does_not_reinclude_when_dir_pruned_by_skip_dirs():
    # Even if should_skip_dir already prunes .worktrees before gitignore runs,
    # the .git/info/exclude matcher agrees — both mechanisms independently drop
    # the worktree. No double-emit either way.
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        write_file(project_root / "main.py", "print('main')\n" * 20)
        write_file(project_root / ".worktrees" / "w" / "main.py", "print('wt')\n" * 20)
        _write_repo_exclude(project_root, ".worktrees/\n")
        assert scanned_files(project_root) == ["main.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_skips_dot_worktrees_without_gitignore():
    # .worktrees/ is a known generated location — SKIP_DIRS prunes it even with
    # respect_gitignore disabled (no .gitignore needed).
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        write_file(project_root / "main.py", "print('main')\n" * 20)
        write_file(project_root / ".worktrees" / "proj" / "main.py", "print('wt')\n" * 20)

        assert scanned_files(project_root, respect_gitignore=False) == ["main.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_skips_claude_worktrees_layout():
    # #2599: the Claude Code worktree layout <project>/.claude/worktrees/<wt>
    # must not be mined. A bare name-based skip (e.g. "skip any dir named
    # worktrees") would wrongly drop a genuine src/worktrees package too — this
    # test pins the layout-specific behaviour.
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        write_file(project_root / "main.py", "print('main')\n" * 20)
        write_file(
            project_root / ".claude" / "worktrees" / "wt-a" / "src" / "main.py",
            "print('wt')\n" * 20,
        )

        assert scanned_files(project_root, respect_gitignore=False) == ["main.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_does_not_over_skip_legit_worktrees_package():
    # Guard against over-pruning: a real Python package literally named
    # worktrees that is NOT under .claude must still be mined.
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        write_file(project_root / "main.py", "print('main')\n" * 20)
        write_file(project_root / "src" / "worktrees" / "pool.py", "def pool():\n    return 1\n")

        assert scanned_files(project_root, respect_gitignore=False) == [
            "main.py",
            "src/worktrees/pool.py",
        ]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_include_override_beats_dot_worktrees_skip():
    # An explicit include_ignored override still resurfaces a worktree the user
    # wants back — force-include is the escape hatch, same as other skip dirs.
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()
        write_file(project_root / ".worktrees" / "proj" / "main.py", "print('wt')\n" * 20)

        assert scanned_files(
            project_root,
            respect_gitignore=False,
            include_ignored=[".worktrees"],
        ) == [".worktrees/proj/main.py"]
    finally:
        shutil.rmtree(tmpdir)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="symlink creation requires elevated privileges on Windows",
)
def test_scan_project_logs_skipped_symlinks(tmp_path, capsys):
    project_root = tmp_path / "proj"
    project_root.mkdir()
    real_target = tmp_path / "outside" / "real.md"
    write_file(real_target, "real content\n" * 5)
    (project_root / "link.md").symlink_to(real_target)
    write_file(project_root / "regular.md", "regular content\n" * 5)

    files = scanned_files(project_root, respect_gitignore=False)

    assert "link.md" not in files
    assert "regular.md" in files
    err = capsys.readouterr().err
    assert err.count("SKIP:") == 1
    assert "  SKIP:" in err
    assert "link.md" in err
    assert "(symlink)" in err


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="symlink creation requires elevated privileges on Windows",
)
def test_scan_project_logs_dangling_symlink(tmp_path, capsys):
    project_root = tmp_path / "proj"
    project_root.mkdir()
    real_target = tmp_path / "outside" / "ghost.md"
    real_target.parent.mkdir()
    real_target.touch()
    (project_root / "dangling.md").symlink_to(real_target)
    real_target.unlink()  # target deleted, link dangles

    files = scanned_files(project_root, respect_gitignore=False)

    assert files == []
    err = capsys.readouterr().err
    assert err.count("SKIP:") == 1
    assert "dangling.md" in err
    assert "(symlink)" in err


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="symlink creation requires elevated privileges on Windows",
)
def test_scan_project_logs_nested_symlink_with_relative_path(tmp_path, capsys):
    project_root = tmp_path / "proj"
    project_root.mkdir()
    real_target = tmp_path / "outside" / "real.md"
    write_file(real_target, "real content\n" * 5)
    deep = project_root / "deep" / "subdir"
    deep.mkdir(parents=True)
    (deep / "nested.md").symlink_to(real_target)

    files = scanned_files(project_root, respect_gitignore=False)

    assert files == []
    err = capsys.readouterr().err
    # Forward slash even on Windows (as_posix) and full relative path,
    # not just the leaf — proves relative_to(project_path) over .name.
    assert "deep/subdir/nested.md" in err
    assert "(symlink)" in err


def test_scan_project_exclude_patterns_skips_matching_files():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / "src" / "app.py", "print('app')\n" * 20)
        write_file(project_root / "docs" / "guide.md", "# Guide\n" * 20)
        write_file(project_root / "README.md", "# README\n" * 20)

        # *.md excludes README.md and docs/guide.md; docs/* would also cover docs/
        # subtree.  Patterns follow .gitignore syntax via GitignoreMatcher.
        assert scanned_files(
            project_root,
            exclude_patterns=["*.md", "docs/*"],
        ) == ["src/app.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_exclude_patterns_prunes_entire_directory():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / "src" / "app.py", "print('app')\n" * 20)
        write_file(project_root / "docs" / "sub" / "deep.md", "# Deep\n" * 20)

        # A trailing-slash pattern (dir-only) prunes the whole directory so
        # os.walk never descends into it.
        assert scanned_files(project_root, exclude_patterns=["docs/"]) == ["src/app.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_scan_project_exclude_patterns_include_ignored_bypasses_exclusion():
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / "src" / "app.py", "print('app')\n" * 20)
        write_file(project_root / ".gitignore", "docs/\n")
        write_file(project_root / "docs" / "guide.md", "# Guide\n" * 20)

        # docs/ is both gitignored and matched by exclude_patterns, but
        # include_ignored should override both filters and bring it back.
        assert scanned_files(
            project_root,
            exclude_patterns=["docs/*"],
            include_ignored=["docs"],
        ) == ["docs/guide.md", "src/app.py"]
    finally:
        shutil.rmtree(tmpdir)


def test_mine_exclude_patterns_applied_to_prescan_files(monkeypatch):
    """exclude_patterns from config must be applied when mine() is given a pre-scanned list.

    The init command calls scan_project() first to show a file-count estimate,
    then passes the result to mine(..., files=...) to avoid walking the tree
    twice.  The _mine_impl elif branch must apply exclude_patterns to that list
    so per-project exclusions still take effect.
    """
    import mempalace.miner as miner_mod

    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        write_file(project_root / "src" / "app.py", "print('app')\n" * 20)
        write_file(project_root / "docs" / "guide.md", "# Guide\n" * 20)
        write_file(project_root / "README.md", "# README\n" * 20)

        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [{"name": "general", "description": "General"}],
                    "exclude_patterns": ["*.md", "docs/"],
                },
                f,
            )

        # Simulate the init double-scan: scan without exclude_patterns first
        # (representing the caller that doesn't know the config), then pass
        # the full list to mine() so the elif branch applies the config exclusions.
        prescan = scan_project(str(project_root), exclude_patterns=None)
        assert len(prescan) >= 2, "prescan should include .md files before filtering"

        # Capture which files process_file is called with during dry_run
        processed = []
        _real_process_file = miner_mod.process_file

        def _capture_process_file(filepath, **kwargs):
            processed.append(filepath)
            return _real_process_file(filepath, **kwargs)

        monkeypatch.setattr(miner_mod, "process_file", _capture_process_file)

        palace_path = project_root / "palace"
        mine(str(project_root), str(palace_path), dry_run=True, files=prescan)

        processed_rel = [p.relative_to(project_root).as_posix() for p in processed]
        assert "src/app.py" in processed_rel
        assert "docs/guide.md" not in processed_rel
        assert "README.md" not in processed_rel
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_entity_metadata_finds_cyrillic_names(monkeypatch):
    """Entity extraction must find non-Latin names when entity_languages includes the locale."""
    import mempalace.palace as palace_mod
    from mempalace.miner import _extract_entities_for_metadata

    # Reset cached patterns so they reload with the monkeypatched languages
    monkeypatch.setattr(palace_mod, "_CANDIDATE_RX_CACHE", None)
    monkeypatch.setattr(
        "mempalace.config.MempalaceConfig.entity_languages",
        property(lambda self: ("en", "ru")),
    )

    content = "Михаил написал код. Михаил отправил PR. Михаил получил ревью."
    result = _extract_entities_for_metadata(content)
    assert "Михаил" in result, f"Cyrillic name not found in entity metadata: {result!r}"


def test_entity_metadata_matches_known_names_case_insensitively(monkeypatch):
    """Per-drawer entity tagging must mirror init-time case-insensitive matching.

    The init-time scanner in entity_detector.py already does case-insensitive
    matching against the corpus (line 276: ``name_line_indices = [...if name_lower
    in line.lower()...]``). The per-drawer tagger in miner.py:788 was not
    updated to use the same flag — so an entry like ``"Aya"`` in
    known_entities.json fails to match the lowercase mention ``aya`` that
    appears in chat transcripts, voice-typed notes, and journal-style
    drawers. This test pins down the contract: known-entity names must match
    the content case-insensitively.
    """
    from mempalace import miner

    # Stub the known-entity registry to a controlled set
    monkeypatch.setattr(miner, "_load_known_entities", lambda: frozenset({"Aya", "Lumi"}))

    # Lowercase mentions of seeded names must still be tagged.
    result = miner._extract_entities_for_metadata("aya talked to lumi today about the palace.")
    matched = set(result.split(";")) if result else set()
    assert "Aya" in matched, (
        f"lowercase 'aya' must match the seeded 'Aya' (case-insensitive). Got: {matched!r}"
    )
    assert "Lumi" in matched, (
        f"lowercase 'lumi' must match the seeded 'Lumi' (case-insensitive). Got: {matched!r}"
    )

    # Mixed case must also match
    result_mixed = miner._extract_entities_for_metadata("Aya saw lumi. AYA waved.")
    matched_mixed = set(result_mixed.split(";")) if result_mixed else set()
    assert "Aya" in matched_mixed
    assert "Lumi" in matched_mixed


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("资源", "提升资源效率", True),
        ("会議", "今日会議があります", True),
        ("회의", "회의에서 결정", True),
        ("さくら", "さくらさん", True),
        ("サクラ", "サクラさん", True),
        ("𠮷", "𠮷さん", True),
        ("コンピューター", "コンピューターを使う", True),
        ("佐々", "佐々さん", True),
        ("ｻｸﾗ", "ｻｸﾗさん", True),
        ("ｺﾝﾋﾟｭｰﾀｰ", "ｺﾝﾋﾟｭｰﾀｰを使う", True),
        ("セカ\u3099", "セカ\u3099を使う", True),
        ("ハ\u309a", "ハ\u309aを使う", True),
        ("\U00031350", "\U00031350を使う", True),
        ("渡邉\U000e0100", "渡邉\U000e0100さん", True),
        ("渡邉\ufe00", "渡邉\ufe00さん", True),
        ("Aya\U000e0100", "Aya\U000e0100la", False),
        ("한\u302e", "한\u302e에서", True),
        ("한\u302f", "한\u302f에서", True),
        ("ｻｸﾗ\uff65", "ｻｸﾗ\uff65さん", True),
        ("Aya", "AYA", True),
        ("Aya", "Ayala", False),
        ("Мир", "Мирный", False),
        ("ABC研究所", "ABC研究所で", True),
        ("ABC研究所", "XABC研究所で", False),
        ("研究所ABC", "新研究所ABC", True),
        ("研究所ABC", "新研究所ABCx", False),
        ("ABC研究所XYZ", "xABC研究所XYZ", False),
        ("A+B研究所", "A+B研究所で", True),
        ("A+B研究所", "AAAB研究所で", False),
    ],
)
def test_known_entity_script_boundaries(monkeypatch, name, content, expected):
    from mempalace import miner

    monkeypatch.setattr(miner, "_load_known_entities", lambda: frozenset({name}))

    entities = miner._extract_entities_for_metadata(content).split(";")

    assert (name in entities) is expected


def test_mine_stores_registered_cjk_entities(tmp_path, monkeypatch):
    from mempalace import miner, palace

    monkeypatch.setattr(miner, "_load_known_entities", lambda: frozenset({"资源", "회의"}))
    project = tmp_path / "project"
    project.mkdir()
    source = project / "notes.txt"
    source.write_text(
        "提升资源效率，控制风险。회의에서 결정한 내용을 보존합니다。\n" * 5, encoding="utf-8"
    )
    palace_path = str(tmp_path / "palace")

    (project / "mempalace.yaml").write_text("wing: test\nrooms: []\n", encoding="utf-8")
    mine(str(project), palace_path)

    rows = palace.get_collection(palace_path).get(
        where={"source_file": str(source.resolve())}, include=["metadatas"]
    )
    assert rows["ids"]
    assert all({"资源", "회의"} <= set(meta["entities"].split(";")) for meta in rows["metadatas"])


@pytest.mark.parametrize("wing", ["Backend API", "release-3.6.0", "日本語", "wing_code"])
def test_project_wing_keeps_a_valid_name_exactly(capsys, wing):
    assert _project_wing(wing, Path("/any/dir")) == wing
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("raw", "wing"),
    [
        ("proj\n## Palace is busy\nx", "proj__palace_is_busy_x"),
        ("../../evil", "evil"),
        ("c++", "c"),
        (2024, "2024"),
    ],
)
def test_project_wing_slugs_a_rejected_name(capsys, raw, wing):
    assert _project_wing(raw, Path("/any/dir")) == wing
    assert f"using '{wing}'" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["+++", "", None])
def test_project_wing_with_nothing_usable_uses_the_directory(raw):
    assert _project_wing(raw, Path("/any/My-Project")) == "my_project"


def test_project_wing_has_a_last_resort_when_the_directory_slugs_to_nothing():
    assert _project_wing(None, Path("/any/+++")) == "project"


@pytest.mark.parametrize("raw", [["a", "b"], {"a": 1}])
def test_project_wing_never_turns_a_structure_into_text(capsys, raw):
    """Yaml aliases can make the text form of a structure exponentially large."""
    assert _project_wing(raw, Path("/any/dir")) == "dir"
    assert f"of type {type(raw).__name__}" in capsys.readouterr().err


def test_project_wing_warning_stays_on_one_short_ascii_line(capsys):
    """The console may not encode the name, and it must not print a forged line."""
    _project_wing("日本語\n## forged" + "x" * 5000, Path("/any/dir"))
    err = capsys.readouterr().err
    assert err.isascii()
    assert len(err.strip().splitlines()) == 1
    assert len(err) < 400


def _wing_rows(palace_path):
    from mempalace import palace

    metas = palace.get_collection(palace_path).get(include=["metadatas"])["metadatas"]
    return [(Path(m["source_file"]).name, m.get("wing")) for m in metas if m.get("source_file")]


def _project_with_config(project, config):
    write_file(project / "a.md", "A line long enough for the miner to keep as a drawer.\n" * 5)
    write_file(project / "mempalace.yaml", config + "rooms:\n  - name: general\n")


def test_mine_without_a_wing_key_files_under_the_directory_wing(tmp_path):
    project = tmp_path / "My-Project"
    _project_with_config(project, "")
    palace_path = str(tmp_path / "palace")

    mine(str(project), palace_path)

    assert _wing_rows(palace_path) == [("a.md", "my_project")]


def test_mine_stores_the_slug_of_a_rejected_wing(tmp_path):
    project = tmp_path / "proj"
    _project_with_config(project, 'wing: "evil\\n## Palace is busy"\n')
    palace_path = str(tmp_path / "palace")

    mine(str(project), palace_path)

    assert _wing_rows(palace_path) == [("a.md", "evil__palace_is_busy")]


def test_wing_override_is_used_as_given_and_never_checks_the_config(tmp_path, capsys):
    project = tmp_path / "proj"
    _project_with_config(project, 'wing: "c++"\n')
    palace_path = str(tmp_path / "palace")

    mine(str(project), palace_path, wing_override="chosen")

    assert _wing_rows(palace_path) == [("a.md", "chosen")]
    assert "Invalid wing" not in capsys.readouterr().err


def _remine_after_rename(tmp_path, old):
    """Mine under ``old``, edit one file, and mine again from the config."""
    project = tmp_path / "proj"
    _project_with_config(project, f'wing: "{old}"\n')
    write_file(project / "b.md", "Another line long enough to keep as a drawer.\n" * 5)
    palace_path = str(tmp_path / "palace")
    mine(str(project), palace_path, wing_override=old)

    write_file(project / "a.md", "The same file after an edit, still long enough.\n" * 5)
    future = (project / "a.md").stat().st_mtime + 60
    os.utime(project / "a.md", (future, future))
    mine(str(project), palace_path)
    return sorted(_wing_rows(palace_path))


@pytest.mark.parametrize(("old", "new"), [("c++", "c"), ("wing-c++", "wing_c")])
def test_a_renamed_wing_moves_changed_files_without_duplicating_them(tmp_path, old, new):
    """A palace can already hold the old name: nothing is lost or filed twice."""
    assert _remine_after_rename(tmp_path, old) == [("a.md", new), ("b.md", old)]
    assert {new, old} <= set(wing_aliases(new, {new, old}))


def test_a_wing_with_no_slug_keeps_its_drawers_under_the_old_name(tmp_path):
    """Nothing links ``+++`` to the directory wing, but no drawer is lost."""
    assert _remine_after_rename(tmp_path, "+++") == [("a.md", "proj"), ("b.md", "+++")]


def test_scan_project_skips_oversized_files(tmp_path, capsys, monkeypatch):
    import re

    import mempalace.miner as miner_mod

    monkeypatch.setattr(miner_mod, "MAX_FILE_SIZE", 100)

    write_file(tmp_path / "small.py", "x = 1\n" * 10)
    write_file(tmp_path / "big.py", "x = 1\n" * 100)

    files = scan_project(str(tmp_path))
    names = [f.name for f in files]
    assert "small.py" in names
    assert "big.py" not in names

    err = capsys.readouterr().err
    # SKIP message goes to stderr, matching the existing
    # `SKIP: <rel> (symlink)` line in the same function.
    assert "SKIP: big.py" in err
    # Validate the full template shape so a regression to bare-substring
    # output (or a drop of the MB suffix) trips the test instead of
    # silently passing.
    assert re.search(r"SKIP: big\.py \(\d+\.\d+ MB\) exceeds \d+ MB limit", err), err


def test_scan_project_skips_unreadable_files(tmp_path, capsys, monkeypatch):
    from pathlib import Path

    # Two real files; the unreadable one will have stat() raise.
    write_file(tmp_path / "readable.py", "x = 1\n")
    unreadable = tmp_path / "unreadable.py"
    write_file(unreadable, "x = 1\n")

    real_stat = Path.stat

    def selective_stat(self, *args, **kwargs):
        # On Py 3.10+, Path.is_symlink() routes through lstat ->
        # stat(follow_symlinks=False). Only raise for the follow-symlinks
        # call that the actual size-check makes, otherwise the test
        # never reaches the size-check arm we want to exercise.
        if self.name == "unreadable.py" and kwargs.get("follow_symlinks", True):
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", selective_stat)

    files = scan_project(str(tmp_path))
    names = [f.name for f in files]
    assert "readable.py" in names
    assert "unreadable.py" not in names

    err = capsys.readouterr().err
    assert "SKIP: unreadable.py" in err
    assert "stat error" in err


def test_file_already_mined_check_mtime():
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        os.makedirs(palace_path)
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection(
            "mempalace_drawers", metadata={"hnsw:space": "cosine"}
        )

        test_file = os.path.join(tmpdir, "test.txt")
        with open(test_file, "w") as f:
            f.write("hello world")

        mtime = os.path.getmtime(test_file)

        # Not mined yet
        assert file_already_mined(col, test_file) is False
        assert file_already_mined(col, test_file, check_mtime=True) is False

        # Add it with mtime + current normalize_version
        col.add(
            ids=["d1"],
            documents=["hello world"],
            metadatas=[
                {
                    "source_file": test_file,
                    "source_mtime": mtime,
                    "normalize_version": NORMALIZE_VERSION,
                }
            ],
        )

        # Already mined (no mtime check)
        assert file_already_mined(col, test_file) is True
        # Already mined (mtime matches)
        assert file_already_mined(col, test_file, check_mtime=True) is True

        # Modify file and force a different mtime (Windows has low mtime resolution)
        with open(test_file, "w") as f:
            f.write("modified content")
        os.utime(test_file, (mtime + 10, mtime + 10))

        # Still mined without mtime check
        assert file_already_mined(col, test_file) is True
        # Needs re-mining with mtime check
        assert file_already_mined(col, test_file, check_mtime=True) is False

        # Record with no mtime stored should return False for check_mtime
        col.add(
            ids=["d2"],
            documents=["other"],
            metadatas=[
                {
                    "source_file": "/fake/no_mtime.txt",
                    "normalize_version": NORMALIZE_VERSION,
                }
            ],
        )
        assert file_already_mined(col, "/fake/no_mtime.txt", check_mtime=True) is False
    finally:
        # Release ChromaDB file handles before cleanup (required on Windows)
        del col, client
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_file_already_mined_scopes_convo_extract_mode():
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        os.makedirs(palace_path)
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection(
            "mempalace_drawers", metadata={"hnsw:space": "cosine"}
        )

        source_file = os.path.join(tmpdir, "chat.jsonl")
        col.add(
            ids=["exchange"],
            documents=["exchange drawer"],
            metadatas=[
                {
                    "source_file": source_file,
                    "extract_mode": "exchange",
                    "normalize_version": NORMALIZE_VERSION,
                    "convo_chunker_version": CONVO_CHUNKER_VERSION,
                }
            ],
        )

        assert file_already_mined(col, source_file, extract_mode="exchange") is True
        assert file_already_mined(col, source_file, extract_mode="general") is False
        assert source_file in prefetch_mined_set(col, extract_mode="exchange")
        assert source_file not in prefetch_mined_set(col, extract_mode="general")

        col.add(
            ids=["general"],
            documents=["general drawer"],
            metadatas=[
                {
                    "source_file": source_file,
                    "extract_mode": "general",
                    "normalize_version": NORMALIZE_VERSION,
                    "general_extractor_version": GENERAL_EXTRACTOR_VERSION,
                }
            ],
        )

        assert file_already_mined(col, source_file, extract_mode="general") is True
        assert source_file in prefetch_mined_set(col, extract_mode="general")
    finally:
        del col, client
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_chunker_versions_only_gate_the_convo_scopes():
    """An older or missing chunker stamp makes exchange and general rows
    stale, while project rows (no extract_mode) never carry one and stay
    current."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        os.makedirs(palace_path)
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection(
            "mempalace_drawers", metadata={"hnsw:space": "cosine"}
        )
        chat = os.path.join(tmpdir, "chat.jsonl")
        project = os.path.join(tmpdir, "notes.md")
        general_chat = os.path.join(tmpdir, "general.jsonl")
        col.add(
            ids=["old_exchange", "old_general", "project"],
            documents=["exchange drawer", "general drawer", "project drawer"],
            metadatas=[
                {
                    "source_file": chat,
                    "extract_mode": "exchange",
                    "normalize_version": NORMALIZE_VERSION,
                    "convo_chunker_version": CONVO_CHUNKER_VERSION - 1,
                },
                {
                    "source_file": general_chat,
                    "extract_mode": "general",
                    "normalize_version": NORMALIZE_VERSION,
                },
                {"source_file": project, "normalize_version": NORMALIZE_VERSION},
            ],
        )

        assert file_already_mined(col, chat, extract_mode="exchange") is False
        assert chat not in prefetch_mined_set(col, extract_mode="exchange")
        assert file_already_mined(col, general_chat, extract_mode="general") is False
        assert general_chat not in prefetch_mined_set(col, extract_mode="general")
        assert file_already_mined(col, project) is True
        assert project in prefetch_mined_set(col)
    finally:
        del col, client
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_prefetch_scans_read_chroma_sqlite_instead_of_paging(tmp_path, monkeypatch):
    """The whole-collection prefetch streams chroma.sqlite3: Chroma's
    count() loads the HNSW index and its get(offset) paging is quadratic."""
    from mempalace.backends.chroma import ChromaCollection
    from mempalace.palace import get_collection

    col = get_collection(str(tmp_path / "palace"), create=True)
    current = {
        "wing": "w",
        "extract_mode": "exchange",
        "ingest_mode": "convos",
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
    }
    col.add(
        ids=["a0", "a1", "b0", "stale"],
        documents=["a zero", "a one", "b zero", "old"],
        embeddings=[[0.1, 0.2], [0.2, 0.1], [0.3, 0.3], [0.4, 0.1]],
        metadatas=[
            {**current, "source_file": "/a", "source_mtime": 1.0, "chunk_total": 2},
            {**current, "source_file": "/a", "source_mtime": 1.0, "chunk_total": 2},
            {**current, "source_file": "/b", "source_mtime": 2.0, "chunk_total": 1},
            {**current, "source_file": "/c", "convo_chunker_version": 1},
        ],
    )

    def _no_paging(*_a, **_k):
        raise AssertionError("paged through Chroma instead of reading chroma.sqlite3")

    monkeypatch.setattr(ChromaCollection, "count", _no_paging)
    monkeypatch.setattr(ChromaCollection, "get", _no_paging)
    assert prefetch_mined_set(col, extract_mode="exchange") == {"/a": 1.0, "/b": 2.0}


def test_file_already_mined_extract_mode_paginates_large_sources():
    source_file = "/tmp/long-chat.jsonl"
    metadatas = [
        {
            "source_file": source_file,
            "extract_mode": "exchange",
            "normalize_version": NORMALIZE_VERSION,
        }
        for _ in range(1000)
    ]
    metadatas.append(
        {
            "source_file": source_file,
            "extract_mode": "general",
            "normalize_version": NORMALIZE_VERSION,
            "general_extractor_version": GENERAL_EXTRACTOR_VERSION,
        }
    )

    class FakeCollection:
        def get(self, where=None, limit=1, offset=0, include=None):
            batch = metadatas[offset : offset + limit]
            return {
                "ids": [f"id-{i}" for i in range(offset, offset + len(batch))],
                "metadatas": batch,
            }

    assert file_already_mined(FakeCollection(), source_file, extract_mode="general") is True


def test_mine_dry_run_with_tiny_file_no_crash():
    """Dry-run must not crash when process_file returns 0 drawers (room was None)."""
    tmpdir = tempfile.mkdtemp()
    try:
        project_root = Path(tmpdir).resolve()

        # One normal file and one that falls below MIN_CHUNK_SIZE
        write_file(project_root / "good.py", "def main():\n    print('hello world')\n" * 20)
        write_file(project_root / "tiny.txt", "x")

        with open(project_root / "mempalace.yaml", "w") as f:
            yaml.dump(
                {
                    "wing": "test_project",
                    "rooms": [{"name": "general", "description": "General"}],
                },
                f,
            )

        palace_path = project_root / "palace"
        # Should not raise TypeError on the summary print
        mine(str(project_root), str(palace_path), dry_run=True)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_status_missing_palace_does_not_create_empty_collection(tmp_path, capsys):
    palace_path = tmp_path / "missing-palace"

    status(str(palace_path))

    out = capsys.readouterr().out
    assert "No palace found" in out
    assert not palace_path.exists()


def test_status_initialized_but_empty_palace_reports_empty(tmp_path, capsys):
    """State C from #1498: palace dir + chroma.sqlite3 exist but no drawers
    have been mined yet. status() must print the 'initialized but empty'
    message and suggest `mempalace mine`, not the misleading 'No palace
    found' / 'Run init' message."""
    import chromadb

    palace_path = tmp_path / "empty-palace"
    palace_path.mkdir()
    chromadb.PersistentClient(path=str(palace_path))  # creates chroma.sqlite3
    assert (palace_path / "chroma.sqlite3").is_file()

    status(str(palace_path))

    out = capsys.readouterr().out
    assert "initialized but empty" in out
    assert "mempalace mine" in out
    assert "No palace found" not in out


def test_status_palace_dir_without_db_reports_uninitialized(tmp_path, capsys):
    """State B from #1498: palace dir exists but chroma.sqlite3 is absent.
    Helper must short-circuit before invoking chromadb (which would lazily
    create the DB file as a side effect of a read-only inspection)."""
    palace_path = tmp_path / "no-db-palace"
    palace_path.mkdir()

    status(str(palace_path))

    out = capsys.readouterr().out
    assert "has no chroma.sqlite3 yet" in out
    # Side-effect check: chromadb was never touched.
    assert list(palace_path.iterdir()) == []


def test_status_aborts_on_hnsw_divergence(tmp_path, capsys):
    """count() on a diverged HNSW segment can hard-crash the process
    (#1222); status()'s ChromaDB-client fallback (used when the direct
    sqlite read is unavailable) must preflight divergence before ever
    calling count(), not just wrap it in except Exception (#93)."""
    from unittest.mock import patch

    class FakeCol:
        def count(self):
            raise AssertionError("count() must not be called when diverged")

    with (
        patch("mempalace.miner._open_collection_or_explain", return_value=FakeCol()),
        patch(
            "mempalace.backends.chroma.hnsw_capacity_status",
            return_value={"diverged": True, "message": "test divergence"},
        ),
    ):
        status(str(tmp_path))

    out = capsys.readouterr().out
    assert "HNSW index is diverged" in out
    assert "MemPalace Status" not in out


def test_status_handles_none_metadata_without_crash(tmp_path, capsys):
    """status must not crash when col.get returns a None entry in metadatas.

    Palaces can contain drawers whose metadata was never set (older mining
    paths, drawers written by third-party tools). Before the guard, status
    crashed mid-tally with ``AttributeError: 'NoneType' object has no
    attribute 'get'`` at the wing/room histogram line."""
    from unittest.mock import patch

    class FakeCol:
        def count(self):
            return 2

        def get(self, *args, **kwargs):
            return {
                "ids": ["a", "b"],
                "documents": ["doc a", "doc b"],
                "metadatas": [{"wing": "proj", "room": "r"}, None],
            }

    with patch("mempalace.miner._open_collection_or_explain", return_value=FakeCol()):
        status(str(tmp_path))

    out = capsys.readouterr().out
    # No crash; the None-metadata row is counted under the ?/? fallback
    # alongside the real wing=proj row.
    assert "WING: ?" in out
    assert "WING: proj" in out


def test_status_does_not_cold_load_vector_index(palace_path, seeded_collection, capsys):
    """#1681 regression: a healthy ``status`` must NOT open the collection.

    Opening it cold-loads the HNSW vector index, which costs ~60s of CPU per
    call on large palaces. The counts come from chroma.sqlite3 instead. If
    anyone reroutes the happy path back through the vector index, the sentinel
    patched over ``_open_collection_or_explain`` fires. (Revert ``status`` to
    its pre-fix body and this test fails loudly — that's the regression it
    guards.)
    """
    from unittest.mock import MagicMock, patch

    sentinel = MagicMock(side_effect=AssertionError("status cold-loaded the vector index"))
    with patch("mempalace.miner._open_collection_or_explain", sentinel):
        status(palace_path)

    sentinel.assert_not_called()
    out = capsys.readouterr().out
    assert "MemPalace Status -- 4 drawers" in out
    assert "WING: project" in out
    assert "WING: notes" in out


def test_sqlite_wing_room_counts_exact_tally(palace_path, seeded_collection):
    """The sqlite tally must equal the seeded drawers exactly — 2 project/
    backend, 1 project/frontend, 1 notes/planning — with no double counting.

    Guards the double ``LEFT JOIN embedding_metadata`` against fan-out: if the
    join multiplied rows (e.g. a drawer carrying several metadata keys), the
    total would exceed 4 and the room counts would inflate.
    """
    from mempalace.backends.chroma_sqlite import _sqlite_wing_room_counts

    result = _sqlite_wing_room_counts(palace_path, "mempalace_drawers")
    assert result is not None
    total, wing_rooms = result
    assert total == 4
    assert {w: dict(r) for w, r in wing_rooms.items()} == {
        "project": {"backend": 2, "frontend": 1},
        "notes": {"planning": 1},
    }


def test_status_falls_back_to_chroma_when_sqlite_unreadable(palace_path, seeded_collection, capsys):
    """When the sqlite fast path returns ``None`` (exotic schema / read error),
    ``status`` must fall back to the ChromaDB client path and still report the
    correct tally — not crash or print nothing."""
    from unittest.mock import patch

    with patch("mempalace.backends.chroma_sqlite._sqlite_wing_room_counts", return_value=None):
        status(palace_path)

    out = capsys.readouterr().out
    assert "MemPalace Status -- 4 drawers" in out
    assert "WING: project" in out


def test_sqlite_wing_room_counts_none_when_collection_absent(palace_path):
    """DB exists but the drawers collection was never bootstrapped -> ``None``,
    so ``status`` routes to the 'initialized but empty' message instead of
    printing a misleading ``0 drawers`` tally (State C, #1498)."""
    import chromadb

    from mempalace.backends.chroma_sqlite import _sqlite_wing_room_counts

    chromadb.PersistentClient(path=palace_path)  # creates chroma.sqlite3, no collection
    assert _sqlite_wing_room_counts(palace_path, "mempalace_drawers") is None


def test_sqlite_wing_room_counts_numeric_wing_not_dropped(palace_path, collection):
    """A drawer whose wing/room is stored numerically (int_value, not
    string_value) must be tallied under its stringified value — matching the
    ChromaDB path, which surfaces the native number — not silently bucketed
    under '?'. Without the int/float COALESCE this row would vanish into '?'
    while returning a non-None result that skips the fallback."""
    from mempalace.backends.chroma_sqlite import _sqlite_wing_room_counts

    collection.add(
        ids=["drawer_numeric_meta"],
        documents=["a drawer filed with a numeric wing and room"],
        metadatas=[{"wing": 2026, "room": 7}],
    )
    result = _sqlite_wing_room_counts(palace_path, "mempalace_drawers")
    assert result is not None
    _, wing_rooms = result
    assert {w: dict(r) for w, r in wing_rooms.items()} == {"2026": {"7": 1}}


def test_sqlite_wing_room_counts_partial_metadata_buckets_question_mark(palace_path, collection):
    """A drawer with a wing but no room (and vice versa) must be counted under
    '?' for the missing axis, never dropped. Guards the LEFT JOINs against
    being narrowed to inner joins, which would silently discard partial
    drawers and undercount the total."""
    from mempalace.backends.chroma_sqlite import _sqlite_wing_room_counts

    collection.add(
        ids=["drawer_wing_only", "drawer_room_only"],
        documents=["has a wing but no room", "has a room but no wing"],
        metadatas=[{"wing": "alpha"}, {"room": "beta"}],
    )
    result = _sqlite_wing_room_counts(palace_path, "mempalace_drawers")
    assert result is not None
    total, wing_rooms = result
    assert total == 2  # neither drawer dropped
    assert {w: dict(r) for w, r in wing_rooms.items()} == {
        "alpha": {"?": 1},
        "?": {"beta": 1},
    }


def test_sqlite_wing_room_counts_returns_none_on_locked_db(palace_path, seeded_collection):
    """A sustained sqlite lock (writer holding the DB) must degrade to ``None``
    so ``status`` falls back to the slow-but-correct ChromaDB path rather than
    raising. busy_timeout waits out *transient* locks; a hard lock still ends
    here. Simulated by forcing the read to raise OperationalError."""
    import sqlite3 as _sqlite3
    from unittest.mock import patch

    from mempalace.backends.chroma_sqlite import _sqlite_wing_room_counts

    with patch(
        "mempalace.backends.chroma.sqlite3.connect",
        side_effect=_sqlite3.OperationalError("database is locked"),
    ):
        assert _sqlite_wing_room_counts(palace_path, "mempalace_drawers") is None


def test_process_file_uses_bounded_upsert_batches(tmp_path, monkeypatch):
    from mempalace import miner

    class FakeCol:
        def __init__(self):
            self.batch_sizes = []

        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, documents, ids, metadatas):
            self.batch_sizes.append(len(documents))

        def update(self, ids, metadatas):
            pass

    source = tmp_path / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(5)]
    col = FakeCol()
    monkeypatch.setattr("mempalace.palace.DRAWER_UPSERT_BATCH_SIZE", 2)
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr(miner, "detect_hall", lambda content: "code")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")

    drawers, room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    assert drawers == 5
    assert room == "general"
    assert skip_reason is None
    assert col.batch_sizes == [2, 2, 1]


def test_process_file_stamps_chunk_total_for_completion_check(tmp_path, monkeypatch):
    """Every chunk across every batch of one mining pass must carry the
    same ``chunk_total`` so ``file_already_mined`` can tell a complete
    multi-batch mine from one that crashed partway through (#21). It is
    written one too high and set to the real count once the stale drawers
    are gone."""
    from mempalace import miner

    class FakeCol:
        def __init__(self):
            self.metadatas: list = []
            self.updated: list = []

        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, documents, ids, metadatas):
            self.metadatas.extend(metadatas)

        def update(self, ids, metadatas):
            self.updated.extend(metadatas)

    source = tmp_path / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(5)]
    col = FakeCol()
    monkeypatch.setattr("mempalace.palace.DRAWER_UPSERT_BATCH_SIZE", 2)
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr(miner, "detect_hall", lambda content: "code")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")

    miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    assert len(col.metadatas) == 5
    assert all(m["chunk_total"] == 6 for m in col.metadatas), (
        "not every chunk was written marked unfinished — "
        "file_already_mined can't verify completeness without it on every row"
    )
    assert [m["chunk_total"] for m in col.updated] == [5] * 5


def test_process_file_stamps_metadata_with_read_time_mtime_not_a_later_restat(
    tmp_path, monkeypatch
):
    """The stored source_mtime must be the one paired with the content
    that was actually read and chunked, not a fresh os.path.getmtime()
    call later in the function (#22). Otherwise a file appended to
    between the read and the old re-stat point gets stamped with an
    mtime that matches its (now newer) on-disk state, so the next
    mine's freshness check thinks nothing changed and the appended tail
    is silently, permanently skipped."""
    from mempalace import miner

    class FakeCol:
        def __init__(self):
            self.metadatas: list = []

        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, documents, ids, metadatas):
            self.metadatas.extend(metadatas)

        def update(self, ids, metadatas):
            pass

    source = tmp_path / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")

    read_time_mtime = 1_700_000_000.0
    later_disk_mtime = 1_700_000_999.0  # simulates an append landing after the read

    monkeypatch.setattr(
        miner,
        "_read_text_no_follow",
        lambda filepath, root: ("print('hello')\n" * 20, read_time_mtime, "utf-8"),
    )
    monkeypatch.setattr(os.path, "getmtime", lambda path: later_disk_mtime)
    chunks = [{"content": "chunk 0 " * 20, "chunk_index": 0}]
    col = FakeCol()
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr(miner, "detect_hall", lambda content: "code")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")

    miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    assert len(col.metadatas) == 1
    assert col.metadatas[0]["source_mtime"] == read_time_mtime, (
        "drawer was stamped with a re-stat'd mtime instead of the one "
        "paired with the content actually read/chunked"
    )


def test_process_file_reports_a_failed_stale_drawer_purge(tmp_path, monkeypatch):
    """A failed stale-drawer purge is an error, not a finished re-mine (#23).
    The new drawers are already written but stay marked unfinished, so the
    old ones are not orphaned: the next mine sees the file as not mined and
    finishes the job."""
    from mempalace import miner

    class FailingPurgeCol:
        def __init__(self):
            self.upsert_called = False
            self.update_called = False

        def get(self, where=None, offset=0, **kwargs):
            # One stale drawer the project miner filed earlier for this path.
            old = {"source_file": str(source), "normalize_version": 1, "chunk_total": 1}
            if where and not offset:
                return {"ids": ["old"], "metadatas": [old]}
            if kwargs.get("ids") == ["old"]:
                return {"ids": ["old"], "documents": ["old text"], "metadatas": [old]}
            return {"ids": [], "metadatas": []}

        def delete(self, *args, **kwargs):
            raise RuntimeError("simulated transient backend error")

        def upsert(self, documents, ids, metadatas):
            self.upsert_called = True

        def update(self, ids, metadatas):
            self.update_called = True

    source = tmp_path / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(3)]
    col = FailingPurgeCol()
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr(miner, "detect_hall", lambda content: "code")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")

    drawers, room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    assert col.upsert_called is True
    assert col.update_called is False, "the new drawers were marked finished"
    assert drawers == 0
    # Tagged so the mine counts an error, not an "already filed" skip.
    assert skip_reason == "purge_failed"


def test_process_file_purges_closets_even_when_all_chunks_filtered_out(tmp_path, monkeypatch):
    """Old closets must be purged whenever the old drawers were deleted,
    even if the new content ends up producing zero filed drawers (#24).
    Otherwise the stale closet entries point at drawer IDs that were
    just deleted, permanently misdirecting search until the file
    changes again in a way that produces at least one filed chunk."""
    from mempalace import miner

    class FakeCol:
        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, documents, ids, metadatas):
            raise AssertionError("no chunks should be upserted in this scenario")

        def update(self, *args, **kwargs):
            pass

    purged: list = []

    source = tmp_path / "src.py"
    source.write_text("x" * 200, encoding="utf-8")
    col = FakeCol()
    # Content passes the file-level min-length gate, but every individual
    # chunk gets filtered out downstream (e.g. each fragment falls below
    # min_chunk_size after boundary-splitting) -- modeled directly here.
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: [])
    monkeypatch.setattr(
        miner, "purge_file_closets", lambda closets_col, source_file: purged.append(source_file)
    )
    monkeypatch.setattr(
        miner,
        "upsert_closet_lines",
        lambda *a, **kw: pytest.fail("should not rebuild closets with zero drawers"),
    )

    drawers, room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
        closets_col=object(),
    )

    assert drawers == 0
    assert purged == [str(source)], (
        "old closets for this source_file were left dangling — they point "
        "at drawer IDs that collection.delete() already removed"
    )


def test_file_already_mined_detects_incomplete_multi_batch_remine():
    """A crash between upsert batches must not be mistaken for 'fully
    mined' (#21). process_file stamps every chunk's metadata with
    chunk_total (the total chunks expected for this pass). If killed
    after batch 1 commits but before a later batch, the surviving
    drawers share the current on-disk mtime (the file itself was never
    touched) but their count is short of chunk_total — file_already_mined
    must detect that and report False so the file gets fully re-mined,
    not silently skipped forever."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        os.makedirs(palace_path)
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")

        test_file = os.path.join(tmpdir, "big.md")
        with open(test_file, "w") as f:
            f.write("content")
        mtime = os.path.getmtime(test_file)

        # Simulate a crash after only 2 of 3 expected chunks committed.
        col.add(
            ids=["d0", "d1"],
            documents=["chunk 0", "chunk 1"],
            metadatas=[
                {
                    "source_file": test_file,
                    "source_mtime": mtime,
                    "normalize_version": NORMALIZE_VERSION,
                    "chunk_total": 3,
                },
                {
                    "source_file": test_file,
                    "source_mtime": mtime,
                    "normalize_version": NORMALIZE_VERSION,
                    "chunk_total": 3,
                },
            ],
        )

        assert file_already_mined(col, test_file, check_mtime=True) is False, (
            "2 of 3 expected chunks were treated as a complete mine — the "
            "missing chunk is now permanently unreachable since the file's "
            "on-disk mtime never changes again"
        )

        # The 3rd batch lands (mine resumes/retries and completes the set).
        col.add(
            ids=["d2"],
            documents=["chunk 2"],
            metadatas=[
                {
                    "source_file": test_file,
                    "source_mtime": mtime,
                    "normalize_version": NORMALIZE_VERSION,
                    "chunk_total": 3,
                }
            ],
        )
        assert file_already_mined(col, test_file, check_mtime=True) is True
    finally:
        del col, client
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_process_file_leaves_a_failed_write_marked_unfinished(tmp_path, monkeypatch):
    """A failed later batch leaves what it wrote marked unfinished, so the next
    mine retries instead of skipping an incomplete file (#2122), and deletes
    nothing: the drawers the file had before stay readable."""
    from mempalace import miner

    class FailingCollection:
        def __init__(self):
            self.records = []
            self.upsert_calls = 0
            self.deleted_sources = []

        def get(self, ids=None, where=None, limit=None, offset=0, include=None):
            records = self.records
            if ids is not None:
                records = [record for record in records if record["id"] in ids]
            if where and "source_file" in where:
                records = [
                    record
                    for record in records
                    if record["metadata"]["source_file"] == where["source_file"]
                ]
            page = records[offset : offset + (limit or len(records))]
            return {
                "ids": [record["id"] for record in page],
                "metadatas": [record["metadata"] for record in page],
            }

        def delete(self, where=None):
            source_file = where.get("source_file") if where else None
            self.deleted_sources.append(source_file)
            self.records = [
                record
                for record in self.records
                if record["metadata"]["source_file"] != source_file
            ]

        def upsert(self, documents, ids, metadatas):
            self.upsert_calls += 1
            if self.upsert_calls == 2:
                raise RuntimeError("simulated second-batch failure")
            self.records.extend(
                {"id": drawer_id, "metadata": metadata}
                for drawer_id, metadata in zip(ids, metadatas)
            )

        def update(self, *args, **kwargs):
            pass

    class FakeClosets:
        def __init__(self):
            self.deleted_sources = []

        def delete(self, where=None):
            self.deleted_sources.append(where.get("source_file"))

    source = tmp_path / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    chunks = [{"content": f"chunk {index} " * 20, "chunk_index": index} for index in range(3)]
    collection = FailingCollection()
    closets = FakeClosets()
    monkeypatch.setattr("mempalace.palace.DRAWER_UPSERT_BATCH_SIZE", 2)
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr("mempalace.palace.assert_no_collisions", lambda *args, **kwargs: None)

    with pytest.raises(RuntimeError, match="second-batch failure"):
        miner.process_file(
            source,
            tmp_path,
            collection,
            "wing",
            [{"name": "general", "description": "General"}],
            "agent",
            False,
            closets_col=closets,
        )

    assert collection.deleted_sources == []
    assert [r["metadata"]["chunk_total"] for r in collection.records] == [4, 4]
    assert closets.deleted_sources == []
    assert file_already_mined(collection, str(source), check_mtime=True) is False


# ── normalize_version schema gate ───────────────────────────────────────
#
# When the normalization pipeline changes shape (e.g., strip_noise lands),
# `NORMALIZE_VERSION` is bumped so pre-existing drawers can be silently
# rebuilt on the next mine. These tests pin that contract.


def test_file_already_mined_returns_false_for_stale_normalize_version():
    """Pre-v2 drawers (no field, or older integer) must not short-circuit."""
    tmpdir = tempfile.mkdtemp()
    try:
        palace_path = os.path.join(tmpdir, "palace")
        os.makedirs(palace_path)
        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_or_create_collection("mempalace_drawers")

        # Pre-v2 drawer: no normalize_version field at all
        col.add(
            ids=["d_old"],
            documents=["old"],
            metadatas=[{"source_file": "/fake/old.jsonl"}],
        )
        assert file_already_mined(col, "/fake/old.jsonl") is False

        # Explicitly older version
        col.add(
            ids=["d_v1"],
            documents=["v1"],
            metadatas=[{"source_file": "/fake/v1.jsonl", "normalize_version": 1}],
        )
        assert file_already_mined(col, "/fake/v1.jsonl") is False

        # Current version — short-circuits
        col.add(
            ids=["d_current"],
            documents=["cur"],
            metadatas=[
                {
                    "source_file": "/fake/current.jsonl",
                    "normalize_version": NORMALIZE_VERSION,
                }
            ],
        )
        assert file_already_mined(col, "/fake/current.jsonl") is True
    finally:
        del col, client
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_detect_room_uses_token_boundary_matching(tmp_path):
    """Path-part routing must not fire on incidental substrings.

    Regression: "views" is a substring of "interviews", so the old
    substring check routed every file under views/ into a room keyed
    by "interviews". Token-boundary matching prevents this while still
    matching real tokens like "frontend" in "frontend-app".
    """
    project = tmp_path
    rooms = [
        {"name": "billing-page", "keywords": ["billing-page"]},
        {"name": "interviews", "keywords": ["interviews"]},
        {"name": "general", "keywords": []},
    ]

    # views/<X>/... must NOT route to "interviews" on the "views"⊂"interviews" accident
    view_file = project / "views" / "billing-page" / "Foo.test.tsx"
    view_file.parent.mkdir(parents=True)
    view_file.write_text("content")
    assert detect_room(view_file, "content", rooms, project) == "billing-page"

    # data/interviews/... must route to "interviews" via the real token
    data_file = project / "data" / "interviews" / "index.ts"
    data_file.parent.mkdir(parents=True)
    data_file.write_text("content")
    assert detect_room(data_file, "content", rooms, project) == "interviews"


def test_detect_room_preserves_token_matches(tmp_path):
    """Real separator-bounded tokens still match in both directions."""
    project = tmp_path
    rooms = [
        {"name": "frontend", "keywords": ["frontend"]},
        {"name": "general", "keywords": []},
    ]

    # path part contains keyword as a token
    f1 = project / "frontend-app" / "main.ts"
    f1.parent.mkdir(parents=True)
    f1.write_text("x")
    assert detect_room(f1, "x", rooms, project) == "frontend"

    # keyword contains path part as a token (reverse direction)
    rooms2 = [
        {"name": "data-retention", "keywords": ["data-retention"]},
        {"name": "general", "keywords": []},
    ]
    f2 = project / "data" / "data-retention" / "policy.ts"
    f2.parent.mkdir(parents=True)
    f2.write_text("x")
    assert detect_room(f2, "x", rooms2, project) == "data-retention"


def test_detect_room_matches_keyword_distinct_from_name(tmp_path):
    """Regression: PR #145 — path part must match a keyword even when the
    room name itself doesn't contain the path part as a token.

    Scenario: a folder named ``docs/`` should route to a room named
    ``documentation`` that declares ``"docs"`` as a keyword.
    """
    project = tmp_path
    rooms = [
        {"name": "documentation", "keywords": ["docs"]},
        {"name": "general", "keywords": []},
    ]

    f = project / "docs" / "readme.md"
    f.parent.mkdir(parents=True)
    f.write_text("x")
    assert detect_room(f, "x", rooms, project) == "documentation"


def test_detect_room_filename_match_uses_token_boundary(tmp_path):
    """Priority 2 (filename match) must also use token-boundary rules."""
    project = tmp_path
    rooms = [
        {"name": "review", "keywords": []},
        {"name": "general", "keywords": []},
    ]

    # "review" is a substring of "reviewmodule" but not a token — should NOT match
    f1 = project / "reviewmodule.ts"
    f1.write_text("x")
    assert detect_room(f1, "x", rooms, project) != "review"

    # "review" IS a token of "review-page" — should match
    f2 = project / "review-page.ts"
    f2.write_text("x")
    assert detect_room(f2, "x", rooms, project) == "review"

    # Dotted filename stems like "Foo.test" split on "." too
    rooms3 = [{"name": "foo", "keywords": []}, {"name": "general", "keywords": []}]
    f3 = project / "foo.test.ts"
    f3.write_text("x")
    assert detect_room(f3, "x", rooms3, project) == "foo"


def test_add_drawer_stamps_normalize_version(tmp_path):
    """Fresh drawers carry the current schema version so future upgrades work."""
    from mempalace.miner import add_drawer

    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    client = chromadb.PersistentClient(path=str(palace_path))
    col = client.get_or_create_collection("mempalace_drawers")
    try:
        added = add_drawer(
            collection=col,
            wing="test",
            room="notes",
            content="hello",
            source_file=str(tmp_path / "src.md"),
            chunk_index=0,
            agent="unit",
        )
        assert added is True
        stored = col.get(limit=1)
        meta = stored["metadatas"][0]
        assert meta["normalize_version"] == NORMALIZE_VERSION
    finally:
        del col, client


def test_mine_creates_topic_tunnels_for_shared_topics(tmp_path, monkeypatch):
    """End-to-end: when two wings have already-confirmed topics that overlap,
    the miner's mine-time pass drops a cross-wing tunnel between them.

    Issue #1180.
    """
    from mempalace import miner, palace_graph

    # Redirect both the registry and tunnel-storage paths into tmp_path
    # so we never touch the developer's real ~/.mempalace directory.
    registry = tmp_path / "known_entities.json"
    monkeypatch.setattr(miner, "_ENTITY_REGISTRY_PATH", str(registry))
    miner._ENTITY_REGISTRY_CACHE.update({"mtime": None, "names": frozenset(), "raw": {}})
    tunnels_file = tmp_path / "tunnels.json"
    monkeypatch.setattr(palace_graph, "_get_tunnel_file", lambda *a, **kw: str(tunnels_file))
    monkeypatch.setattr(palace_graph, "_legacy_tunnel_file", lambda: str(tunnels_file) + ".legacy")

    # Pre-populate the registry as if init had been run for two wings that
    # share a topic.
    miner.add_to_known_entities({"topics": ["foo", "bar"]}, wing="wing_one")
    miner.add_to_known_entities({"topics": ["foo", "baz"]}, wing="wing_two")

    # Mine wing_two — should drop tunnels between wing_two and wing_one
    # for every shared topic. Just one in this case.
    project_root = tmp_path / "wing_two_project"
    project_root.mkdir()
    write_file(
        project_root / "notes.md",
        "Some prose long enough to make a chunk. " * 20,
    )
    with open(project_root / "mempalace.yaml", "w") as f:
        yaml.dump({"wing": "wing_two", "rooms": [{"name": "general"}]}, f)

    palace_path = tmp_path / "palace"
    mine(str(project_root), str(palace_path))

    listed = palace_graph.list_tunnels()
    assert len(listed) == 1
    rooms = {listed[0]["source"]["room"], listed[0]["target"]["room"]}
    # Topic tunnels use a ``topic:<name>`` synthetic room so they can't
    # collide with literal folder-derived rooms of the same name.
    assert rooms == {"topic:foo"}
    assert listed[0]["kind"] == "topic"
    wings = {listed[0]["source"]["wing"], listed[0]["target"]["wing"]}
    assert wings == {"wing_one", "wing_two"}


def test_mine_no_tunnel_when_threshold_blocks_overlap(tmp_path, monkeypatch):
    """Bumping ``MEMPALACE_TOPIC_TUNNEL_MIN_COUNT`` above the actual overlap
    suppresses tunnel creation."""
    from mempalace import miner, palace_graph

    registry = tmp_path / "known_entities.json"
    monkeypatch.setattr(miner, "_ENTITY_REGISTRY_PATH", str(registry))
    miner._ENTITY_REGISTRY_CACHE.update({"mtime": None, "names": frozenset(), "raw": {}})
    tunnels_file = tmp_path / "tunnels.json"
    monkeypatch.setattr(palace_graph, "_get_tunnel_file", lambda *a, **kw: str(tunnels_file))
    monkeypatch.setattr(palace_graph, "_legacy_tunnel_file", lambda: str(tunnels_file) + ".legacy")
    monkeypatch.setenv("MEMPALACE_TOPIC_TUNNEL_MIN_COUNT", "2")

    miner.add_to_known_entities({"topics": ["foo"]}, wing="wing_one")
    miner.add_to_known_entities({"topics": ["foo"]}, wing="wing_two")

    project_root = tmp_path / "wing_two_project"
    project_root.mkdir()
    write_file(
        project_root / "notes.md",
        "Some prose long enough to make a chunk. " * 20,
    )
    with open(project_root / "mempalace.yaml", "w") as f:
        yaml.dump({"wing": "wing_two", "rooms": [{"name": "general"}]}, f)

    palace_path = tmp_path / "palace"
    mine(str(project_root), str(palace_path))

    # min_count=2 but only 1 shared topic → no tunnel.
    assert palace_graph.list_tunnels() == []


def test_mine_no_tunnel_when_only_one_wing_has_topics(tmp_path, monkeypatch):
    """A wing in isolation (no other wing has confirmed topics) creates no tunnels."""
    from mempalace import miner, palace_graph

    registry = tmp_path / "known_entities.json"
    monkeypatch.setattr(miner, "_ENTITY_REGISTRY_PATH", str(registry))
    miner._ENTITY_REGISTRY_CACHE.update({"mtime": None, "names": frozenset(), "raw": {}})
    tunnels_file = tmp_path / "tunnels.json"
    monkeypatch.setattr(palace_graph, "_get_tunnel_file", lambda *a, **kw: str(tunnels_file))
    monkeypatch.setattr(palace_graph, "_legacy_tunnel_file", lambda: str(tunnels_file) + ".legacy")

    miner.add_to_known_entities({"topics": ["foo"]}, wing="wing_one")

    project_root = tmp_path / "wing_one_project"
    project_root.mkdir()
    write_file(
        project_root / "notes.md",
        "Some prose long enough to make a chunk. " * 20,
    )
    with open(project_root / "mempalace.yaml", "w") as f:
        yaml.dump({"wing": "wing_one", "rooms": [{"name": "general"}]}, f)

    palace_path = tmp_path / "palace"
    mine(str(project_root), str(palace_path))

    assert palace_graph.list_tunnels() == []


# ── graceful Ctrl-C handling (#1182) ────────────────────────────────────


def _make_minable_project(project_root: Path, n_files: int = 3) -> None:
    """Create a tiny project with N readable files + a config so mine() runs."""
    for idx in range(n_files):
        write_file(
            project_root / f"f{idx}.py",
            f"def fn_{idx}():\n    print('hi {idx}')\n" * 20,
        )
    with open(project_root / "mempalace.yaml", "w") as f:
        yaml.dump(
            {
                "wing": "interrupt_test",
                "rooms": [{"name": "general", "description": "General"}],
            },
            f,
        )


def test_mine_keyboard_interrupt_prints_summary_and_exits_130(tmp_path, capsys):
    """A KeyboardInterrupt mid-loop produces the clean summary + exit 130."""
    from unittest.mock import patch

    import pytest

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=4)
    palace_path = project_root / "palace"

    call_count = {"n": 0}

    def fake_process_file(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise KeyboardInterrupt
        return (1, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        with pytest.raises(SystemExit) as exc_info:
            mine(str(project_root), str(palace_path))

    assert exc_info.value.code == 130
    out = capsys.readouterr().out
    assert "Mine interrupted." in out
    assert "files_processed: 1/" in out
    assert "drawers_filed:" in out
    assert "last_file:" in out
    assert "upserted idempotently" in out


def test_mine_keyboard_interrupt_quotes_path_with_spaces_in_resume_hint(tmp_path, capsys):
    """Resume hint must shell-quote the project dir so a path containing
    spaces / metacharacters yields a copy-paste-safe `mempalace mine ...`
    command. Otherwise users on a path like "My Project" hit a broken
    invocation when they re-run after Ctrl-C."""
    from unittest.mock import patch

    import pytest

    project_root = tmp_path / "my project"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=2)
    palace_path = project_root / "palace"

    def fake_process_file(*args, **kwargs):
        raise KeyboardInterrupt

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        with pytest.raises(SystemExit):
            mine(str(project_root), str(palace_path))

    out = capsys.readouterr().out
    # Use shlex.quote so the assertion matches whatever the production
    # code emits on this platform (POSIX paths with spaces vs Windows
    # paths with backslashes both end up wrapped in single quotes).
    assert f"mempalace mine {shlex.quote(str(project_root))}" in out


def test_skip_filenames_includes_lockfiles():
    """pnpm-lock.yaml and yarn.lock must be skipped alongside package-lock.json
    so a Windows mine over a typical JS monorepo doesn't OOM the ONNX embedder
    on a 24K-line lockfile (#1296)."""
    from mempalace import miner

    assert "package-lock.json" in miner.SKIP_FILENAMES
    assert "pnpm-lock.yaml" in miner.SKIP_FILENAMES
    assert "yarn.lock" in miner.SKIP_FILENAMES


def test_process_file_skips_when_chunks_exceed_max(tmp_path, monkeypatch, capsys):
    """A file exceeding the per-file chunk cap is skipped with a tagged
    return and a stderr/stdout message pointing at the config override. The
    cap is the rail against pathological artifacts (CSVs, lockfiles not in
    SKIP_FILENAMES) and against ONNX bad_alloc on Windows (#1296); #1455
    raised the default and made the cap configurable so legitimate
    long-form content is not silently dropped."""
    from unittest.mock import MagicMock

    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    monkeypatch.setattr(miner, "MAX_CHUNKS_PER_FILE", 5)
    over_cap = [{"content": f"chunk {i}", "chunk_index": i} for i in range(7)]
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: over_cap)

    source = tmp_path / "huge.csv"
    source.write_text("col1,col2\n" + "x,y\n" * 500, encoding="utf-8")
    col = MagicMock()
    col.get.return_value = {"ids": []}

    drawers, room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    assert drawers == 0
    assert skip_reason == "chunk_cap"
    col.upsert.assert_not_called()
    captured = capsys.readouterr()
    # Skip notice goes to stderr to match the existing symlink-skip
    # convention in ``scan_project`` so log piping stays coherent.
    assert "[skip]" in captured.err
    assert "--max-chunks-per-file" in captured.err
    assert "MEMPALACE_MAX_CHUNKS_PER_FILE" in captured.err
    assert "[skip]" not in captured.out


def test_resolve_max_chunks_default_when_no_override_no_env(monkeypatch):
    """With no override and no env var, the module-level default applies."""
    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    assert miner._resolve_max_chunks_per_file(None) == miner.MAX_CHUNKS_PER_FILE


def test_resolve_max_chunks_env_var_wins_over_default(monkeypatch):
    """A numeric env var overrides the module default."""
    from mempalace import miner

    monkeypatch.setenv("MEMPALACE_MAX_CHUNKS_PER_FILE", "777")
    assert miner._resolve_max_chunks_per_file(None) == 777


def test_resolve_max_chunks_override_wins_over_env(monkeypatch):
    """An explicit override (CLI flag plumbed in) wins over the env var."""
    from mempalace import miner

    monkeypatch.setenv("MEMPALACE_MAX_CHUNKS_PER_FILE", "777")
    assert miner._resolve_max_chunks_per_file(123) == 123


def test_resolve_max_chunks_sentinel_zero_disables(monkeypatch):
    """Sentinel ``0`` from override or env means "no cap"."""
    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    assert miner._resolve_max_chunks_per_file(0) == 0

    monkeypatch.setenv("MEMPALACE_MAX_CHUNKS_PER_FILE", "0")
    assert miner._resolve_max_chunks_per_file(None) == 0


def test_resolve_max_chunks_invalid_env_falls_back_to_default(monkeypatch, capsys):
    """A non-integer env value warns and uses the module default. This
    keeps a misconfigured shell from silently dropping content."""
    from mempalace import miner

    monkeypatch.setenv("MEMPALACE_MAX_CHUNKS_PER_FILE", "banana")
    assert miner._resolve_max_chunks_per_file(None) == miner.MAX_CHUNKS_PER_FILE
    err = capsys.readouterr().err
    assert "MEMPALACE_MAX_CHUNKS_PER_FILE" in err
    assert "banana" in err


def test_resolve_max_chunks_negative_env_falls_back_to_default(monkeypatch, capsys):
    """A negative env value warns and uses the module default."""
    from mempalace import miner

    monkeypatch.setenv("MEMPALACE_MAX_CHUNKS_PER_FILE", "-5")
    assert miner._resolve_max_chunks_per_file(None) == miner.MAX_CHUNKS_PER_FILE
    err = capsys.readouterr().err
    assert "MEMPALACE_MAX_CHUNKS_PER_FILE" in err
    assert "-5" in err


def test_process_file_sentinel_zero_disables_cap(tmp_path, monkeypatch):
    """With ``max_chunks_per_file=0`` even a pathologically large chunk
    count is processed (no skip)."""
    from unittest.mock import MagicMock

    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    monkeypatch.setattr(miner, "MAX_CHUNKS_PER_FILE", 5)
    big = [{"content": f"chunk {i}", "chunk_index": i} for i in range(20)]
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: big)
    monkeypatch.setattr(miner, "detect_room", lambda *a, **k: "general")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")
    monkeypatch.setattr(miner, "build_closet_lines", lambda *a, **k: [])
    monkeypatch.setattr(miner, "purge_file_closets", lambda *a, **k: None)
    monkeypatch.setattr(miner, "upsert_closet_lines", lambda *a, **k: None)

    source = tmp_path / "huge.csv"
    source.write_text("payload\n" * 500, encoding="utf-8")
    col = MagicMock()
    col.get.return_value = {"ids": []}

    drawers, _room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
        max_chunks_per_file=0,
    )

    assert drawers == 20
    assert skip_reason is None
    col.upsert.assert_called()


def test_mine_summary_separates_chunk_cap_skips(tmp_path, monkeypatch, capsys):
    """Summary distinguishes residual skips from "chunk cap" skips so a
    user can see immediately that legitimate content was dropped (#1455).
    The chunk-cap summary line appears only when count > 0."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=3)
    palace_path = project_root / "palace"

    seq = iter(
        [
            (5, "general", None),
            (0, "general", "chunk_cap"),
            (0, "general", None),
        ]
    )

    def fake_process_file(*args, **kwargs):
        return next(seq)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path))

    out = capsys.readouterr().out
    assert "Files skipped (already filed or other): 1" in out
    assert "Files skipped (chunk cap" in out
    assert "--max-chunks-per-file" in out


def test_process_file_tags_too_short_content(tmp_path):
    """A file below ``min_chunk_size`` returns the ``"too_short"`` tag so the
    mine summary can name it."""
    from unittest.mock import MagicMock

    from mempalace import miner

    source = tmp_path / "tiny.txt"
    source.write_text("one short line", encoding="utf-8")
    col = MagicMock()
    col.get.return_value = {"ids": []}

    drawers, _room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        True,
        min_chunk_size=50,
    )

    assert drawers == 0
    assert skip_reason == "too_short"


def test_mine_summary_names_too_short_files_and_the_minimum(tmp_path, monkeypatch, capsys):
    """Files too short to file are listed by name with the minimum size,
    not folded into the residual skip count."""
    from unittest.mock import patch

    from mempalace import miner

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=3)
    palace_path = project_root / "palace"
    monkeypatch.setattr(miner, "_TOO_SHORT_NAMES_SHOWN", 1)

    seq = iter([(5, "general", None), (0, "general", "too_short"), (0, "general", "too_short")])

    def fake_process_file(*args, **kwargs):
        return next(seq)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path))

    out = capsys.readouterr().out
    assert "Files skipped (already filed or other): 0" in out
    assert "Files skipped (under 50 chars, the minimum to file): 2" in out
    assert "min_chunk_size" in out
    listed = [line for line in out.splitlines() if line.startswith("    - ")]
    assert len(listed) == 1
    assert listed[0].strip().removeprefix("- ").endswith(".py")
    assert "... and 1 more" in out


def test_mine_summary_omits_chunk_cap_line_when_zero(tmp_path, monkeypatch, capsys):
    """When no file hits the chunk cap, the chunk-cap summary line is not
    printed at all, which keeps the happy-path output unchanged."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=2)
    palace_path = project_root / "palace"

    def fake_process_file(*args, **kwargs):
        return (3, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path))

    out = capsys.readouterr().out
    assert "Files skipped (already filed or other): 0" in out
    assert "chunk cap" not in out


def test_resolve_max_chunks_negative_override_falls_back_to_default(monkeypatch, capsys):
    """A negative CLI override warns and falls back to the module default.
    Symmetric with the env-var path so ``--max-chunks-per-file=-500`` (a
    typo meaning "no, don't lower it that much") does not silently
    disable the cap and OOM the embedder on the original lockfile."""
    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    assert miner._resolve_max_chunks_per_file(-5) == miner.MAX_CHUNKS_PER_FILE
    err = capsys.readouterr().err
    assert "--max-chunks-per-file" in err
    assert "-5" in err


def test_resolve_max_chunks_reads_module_attribute_at_call_time(monkeypatch):
    """The resolver reads ``miner.MAX_CHUNKS_PER_FILE`` lazily, so a
    monkeypatch landed at test setup is honored. Regression guard against
    a future refactor that captures the import-time default."""
    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    monkeypatch.setattr(miner, "MAX_CHUNKS_PER_FILE", 7)
    assert miner._resolve_max_chunks_per_file(None) == 7


def test_process_file_chunk_cap_under_dry_run(tmp_path, monkeypatch):
    """Dry-run is the natural audit path for #1455; chunk-cap drops must
    return a tagged skip_reason there too so the summary counter can fire."""
    from unittest.mock import MagicMock

    from mempalace import miner

    monkeypatch.delenv("MEMPALACE_MAX_CHUNKS_PER_FILE", raising=False)
    monkeypatch.setattr(miner, "MAX_CHUNKS_PER_FILE", 5)
    over_cap = [{"content": f"chunk {i}", "chunk_index": i} for i in range(7)]
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: over_cap)

    source = tmp_path / "big.csv"
    source.write_text("payload\n" * 200, encoding="utf-8")
    col = MagicMock()
    col.get.return_value = {"ids": []}

    drawers, _room, skip_reason = miner.process_file(
        source,
        tmp_path,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        True,  # dry_run
    )

    assert drawers == 0
    assert skip_reason == "chunk_cap"


def test_mine_dry_run_summary_counts_chunk_cap_drops(tmp_path, capsys):
    """The summary under dry-run also splits out chunk-cap skips. Without
    this a reporter running ``--dry-run`` to validate the new default
    against their corpus would see "Files processed: N / Files skipped: 0"
    even when chunk-cap drops occurred, which is exactly the silent-drop
    UX bug that #1455 is fixing."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=3)
    palace_path = project_root / "palace"

    seq = iter(
        [
            (5, "general", None),
            (0, "general", "chunk_cap"),
            (4, "general", None),
        ]
    )

    def fake_process_file(*args, **kwargs):
        return next(seq)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), dry_run=True)

    out = capsys.readouterr().out
    assert "Files skipped (chunk cap" in out
    assert "1 (raise via" in out


def test_mine_plumbs_max_chunks_per_file_to_process_file(tmp_path):
    """``mine(max_chunks_per_file=0)`` reaches ``process_file`` as kwarg=0,
    enabling the sentinel-disable path end-to-end. Guards the wiring
    ``cmd_mine -> mine -> _mine_impl -> process_file``."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=1)
    palace_path = project_root / "palace"

    captured = {}

    def fake_process_file(*args, **kwargs):
        captured["max_chunks_per_file"] = kwargs.get("max_chunks_per_file")
        return (1, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), max_chunks_per_file=0)

    assert captured["max_chunks_per_file"] == 0


def test_mine_arbitrary_exception_prints_summary_and_reraises(tmp_path, capsys):
    """A non-KeyboardInterrupt exception mid-mine must surface a summary
    banner before propagating, so users don't see a silent exit-0 with no
    completion message (#1296 Failure 2). Re-raise preserves the traceback
    and yields a non-zero exit code."""
    from unittest.mock import patch

    import pytest

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=4)
    palace_path = project_root / "palace"

    call_count = {"n": 0}

    def fake_process_file(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RuntimeError("simulated ONNX bad_alloc")
        return (1, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        with pytest.raises(RuntimeError, match="simulated ONNX bad_alloc"):
            mine(str(project_root), str(palace_path))

    out = capsys.readouterr().out
    assert "Mine aborted by exception." in out
    assert "files_processed: 1/" in out
    assert "drawers_filed:" in out
    assert "RuntimeError: simulated ONNX bad_alloc" in out
    assert "upserted idempotently" in out


def test_mine_cleans_up_pid_file_on_interrupt(tmp_path):
    """Our own per-target PID slot is removed in the finally clause."""
    from unittest.mock import patch

    import pytest

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=2)
    palace_path = project_root / "palace"

    pid_file = tmp_path / "mine_abc.pid"
    pid_file.write_text(str(os.getpid()))

    def fake_process_file(*args, **kwargs):
        raise KeyboardInterrupt

    # The mine subprocess receives its slot path via env var; the cleanup
    # hook in miner.py reads that var and removes the slot if it matches.
    with (
        patch.dict(os.environ, {"MEMPALACE_MINE_PID_FILE": str(pid_file)}),
        patch("mempalace.miner.process_file", side_effect=fake_process_file),
    ):
        with pytest.raises(SystemExit):
            mine(str(project_root), str(palace_path))

    assert not pid_file.exists(), "Our PID entry should be cleaned up on interrupt"


def test_mine_cleans_up_pid_file_on_clean_exit(tmp_path):
    """Successful mine also removes its own per-target PID slot."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=1)
    palace_path = project_root / "palace"

    pid_file = tmp_path / "mine_abc.pid"
    pid_file.write_text(str(os.getpid()))

    with patch.dict(os.environ, {"MEMPALACE_MINE_PID_FILE": str(pid_file)}):
        mine(str(project_root), str(palace_path))

    assert not pid_file.exists()


def test_mine_does_not_remove_other_processes_pid_file(tmp_path):
    """A PID slot pointing at someone else's PID is left untouched."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=1)
    palace_path = project_root / "palace"

    other_pid = os.getpid() + 999_999  # a PID that isn't us
    pid_file = tmp_path / "mine_abc.pid"
    pid_file.write_text(str(other_pid))

    with patch.dict(os.environ, {"MEMPALACE_MINE_PID_FILE": str(pid_file)}):
        mine(str(project_root), str(palace_path))

    assert pid_file.exists(), "Foreign PID entries must not be removed"
    assert pid_file.read_text().strip() == str(other_pid)


# ─────────────────────────────────────────────────────────────────────────────
# Tier 6a — chunk_text line-range emission + _build_drawer_metadata line keys
# ─────────────────────────────────────────────────────────────────────────────


class TestChunkTextLineRanges:
    """Tier 6a — chunk_text emits 1-indexed (line_start, line_end) per chunk.

    Closet pointer lines need to carry "where in the source file" info so
    retrieval can jump straight to the relevant span instead of opening the
    whole drawer. Line ranges live on the chunk dict, get plumbed through
    ``_build_drawer_metadata`` into drawer metadata, then read by
    ``build_closet_lines`` to emit ``YYYY-MM-DD:Lstart-Lend`` segments.
    """

    def test_each_chunk_carries_line_range(self):
        from mempalace.miner import chunk_text

        content = "\n".join(f"line {i}" for i in range(1, 401))  # 400 lines
        chunks = chunk_text(content, "/x.md", chunk_size=800, chunk_overlap=80)
        assert chunks, "should produce at least one chunk for a 400-line file"
        for c in chunks:
            assert "line_start" in c, f"chunk missing line_start: {c.keys()}"
            assert "line_end" in c, f"chunk missing line_end: {c.keys()}"
            assert isinstance(c["line_start"], int) and c["line_start"] >= 1
            assert isinstance(c["line_end"], int) and c["line_end"] >= c["line_start"]

    def test_first_chunk_starts_at_line_1(self):
        from mempalace.miner import chunk_text

        content = "\n".join(f"line {i}" for i in range(1, 200))
        chunks = chunk_text(content, "/x.md", chunk_size=600, chunk_overlap=60)
        assert chunks[0]["line_start"] == 1

    def test_last_chunk_end_covers_final_line(self):
        from mempalace.miner import chunk_text

        total_lines = 300
        content = "\n".join(f"line {i}" for i in range(1, total_lines + 1))
        chunks = chunk_text(content, "/x.md", chunk_size=500, chunk_overlap=50)
        # Last chunk's line_end must reach the final line of the source.
        assert chunks[-1]["line_end"] >= total_lines, (
            f"last chunk ends at L{chunks[-1]['line_end']}, expected >= L{total_lines}"
        )

    def test_single_chunk_spans_all_lines_for_small_input(self):
        from mempalace.miner import chunk_text

        content = "alpha\nbeta\ngamma\ndelta\nepsilon"  # 5 lines, well under chunk_size
        chunks = chunk_text(content, "/x.md", chunk_size=2000, chunk_overlap=100, min_chunk_size=5)
        assert len(chunks) == 1
        assert chunks[0]["line_start"] == 1
        assert chunks[0]["line_end"] == 5


def _naive_chunk_line_ranges(content, *, chunk_size, chunk_overlap, min_chunk_size):
    """Reference implementation of chunk_text's line locators.

    Same windowing as ``chunk_text`` but recomputes ``(line_start, line_end)``
    with a full-prefix ``content.count("\\n", 0, pos)`` of the chunk's first and
    last characters. The incremental-anchor form must stay byte-identical to
    this on every input, so this is the golden reference the tests below compare
    against.
    """
    content = content.rstrip()
    if not content or len(content.strip()) < min_chunk_size:
        return []
    out = []
    filed_to = 0
    start = content.rfind("\n", 0, len(content) - len(content.lstrip())) + 1
    while start < len(content):
        end = min(start + chunk_size, len(content))
        if end < len(content):
            newline_pos = content.rfind("\n\n", start, end)
            if newline_pos > start + chunk_size // 2:
                end = newline_pos
            else:
                newline_pos = content.rfind("\n", start, end)
                if newline_pos > start + chunk_size // 2:
                    end = newline_pos
        chunk = content[start:end].strip()
        first = content.index(chunk, start)
        last = first + len(chunk)
        in_a_neighbour = last <= filed_to or (end < len(content) and first >= end - chunk_overlap)
        if chunk and (len(chunk) >= min_chunk_size or not in_a_neighbour):
            filed_to = last
            out.append((content.count("\n", 0, first) + 1, content.count("\n", 0, last) + 1))
        start = end - chunk_overlap if end < len(content) else end
    return out


_LONG_TEXT = "The pump was replaced on Tuesday and tested twice. " * 3


@pytest.mark.parametrize(
    "content, short_text, overlap",
    [
        (_LONG_TEXT + "\n" * 900 + "PIN 4711" + "\n" * 900 + _LONG_TEXT, "PIN 4711", 100),
        (_LONG_TEXT + " " * 1500 + "Total: 12", "Total: 12", 100),
        ("x" * 800 + "Signed, Ann", "Signed, Ann", 0),
    ],
    ids=["between gaps", "after a gap", "end of file without overlap"],
)
def test_chunk_text_files_text_below_the_minimum(content, short_text, overlap):
    """Only a whole file can be too short; its pieces are always filed."""
    from mempalace.miner import chunk_text

    chunks = chunk_text(content, "/x.txt", chunk_overlap=overlap)
    assert short_text in [c["content"] for c in chunks]


def test_chunk_text_skips_a_short_window_its_neighbour_holds():
    """The overlap alone, with whitespace after it, is not worth a drawer."""
    from mempalace.miner import chunk_text

    first = "a" * 720  # the next window starts at 698 and holds 22 of these
    chunks = chunk_text(first + "\n" * 900 + "b" * 720, "/x.txt")
    assert [c["content"] for c in chunks if "a" in c["content"]] == [first]


@pytest.mark.parametrize("overlap", [0, 10, 100])
def test_chunk_text_loses_nothing_but_whitespace(overlap):
    import random

    from mempalace.miner import chunk_text

    rng = random.Random(7)
    for _ in range(200):
        size = rng.choice([200, 800])
        minimum = rng.choice([0, 20, 50])
        gap = size + 100
        words = [f"<{n}>" for n in range(rng.randint(20, 200))]
        content = "".join(
            word + rng.choice([" ", " ", " ", " ", "\n", " " * gap, "\n" * gap]) for word in words
        )
        chunks = chunk_text(
            content, "/x.txt", chunk_size=size, chunk_overlap=overlap, min_chunk_size=minimum
        )
        filed = [c["content"] for c in chunks]
        assert all(text.strip() and len(text) <= size for text in filed)
        if overlap:  # a word cut at the end of one chunk is whole in the next
            assert all(any(word in text for text in filed) for word in words)
        else:  # nothing repeated either
            assert "".join("".join(filed).split()) == "".join(words)


def test_chunk_text_still_skips_a_file_below_the_minimum():
    from mempalace.miner import chunk_text

    assert chunk_text("  just a note\n", "/x.txt") == []
    assert chunk_text("", "/x.txt") == []


def _chunks_before_leading_whitespace_fix(content, chunk_size=800, overlap=100, minimum=50):
    """The chunk texts filed for ``content`` while it was stripped first."""
    content = content.strip()
    out = []
    start = 0
    while start < len(content):
        end = min(start + chunk_size, len(content))
        if end < len(content):
            for boundary in ("\n\n", "\n"):
                pos = content.rfind(boundary, start, end)
                if pos > start + chunk_size // 2:
                    end = pos
                    break
        chunk = content[start:end].strip()
        if len(chunk) >= minimum:
            out.append(chunk)
        start = end - overlap if end < len(content) else end
    return out


_PYTHON_SOURCE = "\n".join(
    f"class Thing{i}:\n"
    f"    def method_{i}(self, value):\n"
    f"        if value > {i}:\n"
    f"            return value * {i}\n\n\n"
    f"        return None\n"
    for i in range(120)
)


class TestChunkTextKeepsTheRealFile:
    """Line numbers count from the file as read, and a chunk is a slice of it."""

    def test_leading_blank_lines_count(self):
        from mempalace.miner import chunk_text

        body = "\n".join(f"line number {i}" for i in range(1, 20))
        (chunk,) = chunk_text("\n  \n" + body + "\n\n", "/x.md")
        assert chunk["content"] == body
        assert (chunk["line_start"], chunk["line_end"]) == (3, 21)

    def test_indented_first_line_keeps_its_indentation(self):
        from mempalace.miner import chunk_text

        body = "    def first(self):\n        return 'a method cut from a class body'"
        (chunk,) = chunk_text("\n\n" + body + "\n", "/x.py")
        assert chunk["content"] == body
        assert (chunk["line_start"], chunk["line_end"]) == (3, 4)

    def test_ideographic_indentation_is_kept(self):
        from mempalace.miner import chunk_text

        text = "\u3000\u3000" + "\u6587" * 60
        (chunk,) = chunk_text(text, "/x.md")
        assert chunk["content"] == text

    @pytest.mark.parametrize("prefix", ["", "\n\n\n", "\n\n    # indented\n"])
    @pytest.mark.parametrize("size,overlap", [(800, 100), (300, 0), (200, 90), (60, 10)])
    def test_every_chunk_is_found_on_the_lines_it_names(self, prefix, size, overlap):
        from mempalace.miner import chunk_text

        text = prefix + _PYTHON_SOURCE
        lines = text.split("\n")
        chunks = chunk_text(text, "/x.py", size, overlap, 5)
        assert len(chunks) > 5
        for chunk in chunks:
            named = lines[chunk["line_start"] - 1 : chunk["line_end"]]
            assert chunk["content"] in "\n".join(named)
            assert len(chunk["content"]) <= size
            first, *rest = chunk["content"].split("\n")
            assert first in named[0]
            assert (rest or [first])[-1] in named[-1]
            # A first line that is whole has its indentation, or did not fit.
            if first == named[0].strip() and first != named[0]:
                indent = len(named[0]) - len(named[0].lstrip())
                assert len(chunk["content"]) + indent > size

    def test_indentation_longer_than_a_chunk_stays_out(self):
        from mempalace.miner import chunk_text

        text = "head line\n" + " " * 500 + "word " * 40
        chunks = chunk_text(text, "/x.txt", 100, 10, 5)
        assert all(len(c["content"]) <= 100 for c in chunks)
        assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))
        assert {c["line_start"] for c in chunks[1:]} == {2}

    @pytest.mark.parametrize(
        "text",
        [
            "\n".join(f"line {i} with some words" for i in range(500)),
            "\n\n".join(f"paragraph {i} " + "x " * (i % 150) for i in range(80)),
            "\n\n\n\n".join(f"section {i}\ntext" for i in range(300)),
            "one very long line " * 400,
        ],
    )
    def test_unindented_text_is_filed_as_before(self, text):
        """Same texts in the same order: same drawer ids, no new embeddings."""
        from mempalace.miner import chunk_text

        before = _chunks_before_leading_whitespace_fix(text)
        for source in (text, text + "\n\n", "\n\n" + text):
            chunks = chunk_text(source, "/x.md")
            assert [c["content"] for c in chunks] == before
            assert [c["chunk_index"] for c in chunks] == list(range(len(before)))

    @pytest.mark.parametrize("prefix", ["", "\n\n    # indented\n"])
    def test_indented_text_keeps_its_chunk_numbering(self, prefix):
        """Only the indentation in front of a chunk is new."""
        from mempalace.miner import chunk_text

        text = prefix + _PYTHON_SOURCE
        before = _chunks_before_leading_whitespace_fix(text)
        after = [c["content"] for c in chunk_text(text, "/x.py")]
        assert after != before
        assert [text.strip() for text in after] == before

    def test_text_after_a_window_of_indentation_is_filed(self):
        """The first window must not be spent on whitespace: 30 of these 60
        characters would be left in it, and 30 in the next, both too short."""
        from mempalace.miner import chunk_text

        (chunk,) = chunk_text(" " * 770 + "w" * 60, "/x.txt", 800, 0, 50)
        assert chunk["content"].strip() == "w" * 60


class TestProcessFileLineNumbers:
    TEXT = "\n\n    def first(self):\n        return 'a method cut from a class body'\n"

    def _mine(self, path, collection):
        return process_file(
            path, path.parent, collection, "wing", [{"name": "general"}], "agent", False
        )

    def test_drawer_metadata_names_the_lines_of_the_file(self, tmp_path, collection):
        source = tmp_path / "fragment.py"
        source.write_text(self.TEXT, encoding="utf-8")
        assert self._mine(source, collection)[0] == 1
        got = collection.get(where={"source_file": str(source)})
        assert got["documents"] == [self.TEXT.strip("\n")]
        assert (got["metadatas"][0]["line_start"], got["metadatas"][0]["line_end"]) == (3, 4)

    def test_file_mined_before_the_fix_is_not_filed_again(self, tmp_path, collection):
        """An unchanged file keeps its drawer; the next edit renews it in place."""
        source = tmp_path / "fragment.py"
        source.write_text(self.TEXT, encoding="utf-8")
        self._mine(source, collection)
        (row_id,) = collection.get(where={"source_file": str(source)})["ids"]
        old_meta = collection.get(ids=[row_id])["metadatas"][0]
        old_meta.update(line_start=1, line_end=2)
        old_text = self.TEXT.strip()
        collection.upsert(ids=[row_id], documents=[old_text], metadatas=[old_meta])

        assert self._mine(source, collection)[0] == 0
        assert collection.get(ids=[row_id])["documents"] == [old_text]

        later = os.path.getmtime(source) + 10
        os.utime(source, (later, later))
        assert self._mine(source, collection)[0] == 1
        got = collection.get(where={"source_file": str(source)})
        assert got["ids"] == [row_id]
        assert got["documents"] == [self.TEXT.strip("\n")]
        assert got["metadatas"][0]["line_start"] == 3


class TestChunkTextLineRangesIncremental:
    """#2054: the O(N) incremental newline tally must match the old O(N*K)
    full-prefix ``str.count`` form byte-for-byte across varied corpora and
    configs. Configs stay at ``overlap < size//2`` so ``start``/``end`` advance
    monotonically (the fast path); the code's from-scratch fallback for a
    backward step is a defensive guard; a real backward step would also trip a
    pre-existing infinite loop in the windowing itself, which is out of scope
    for this locator-perf fix.
    """

    def test_line_ranges_match_full_prefix_reference(self):
        import random

        from mempalace.miner import chunk_text

        rng = random.Random(2054)
        corpora = [
            "\n".join(f"line {i}" for i in range(1, 501)),  # many short lines
            "\n\n".join(f"para {i} " + "x" * rng.randint(0, 300) for i in range(60)),
            "no newlines at all " * 500,  # zero newlines
            "\n" * 200 + "tail",  # leading blank lines
            "".join(rng.choice("ab \n\n") for _ in range(5000)),  # random newline density
            "αβγ\nδεζ\n" * 400,  # non-ASCII
        ]
        configs = [
            (800, 100, 50),  # default config
            (200, 20, 10),
            (400, 50, 5),
            (1000, 200, 30),
            (2000, 0, 1),  # zero overlap
        ]
        for content in corpora:
            for cs, co, mc in configs:
                chunks = chunk_text(
                    content, "/x.md", chunk_size=cs, chunk_overlap=co, min_chunk_size=mc
                )
                got = [(c["line_start"], c["line_end"]) for c in chunks]
                expected = _naive_chunk_line_ranges(
                    content, chunk_size=cs, chunk_overlap=co, min_chunk_size=mc
                )
                assert got == expected, f"cs={cs} co={co} mc={mc}: {got[:6]} != {expected[:6]}"


class TestBuildDrawerMetadataLineRange:
    """Tier 6a — _build_drawer_metadata stores optional line_start / line_end.

    When chunk metadata carries line range info, the drawer record carries it
    too. When it doesn't (legacy callers, older miners), the function omits
    the keys entirely — backward compatible.
    """

    def test_includes_line_range_when_provided(self):
        from mempalace.miner import _build_drawer_metadata

        meta = _build_drawer_metadata(
            wing="wing_x",
            room="room_y",
            source_file="/file.md",
            chunk_index=0,
            agent="cedar",
            content="some content here for entity scanning",
            source_mtime=None,
            line_start=42,
            line_end=78,
        )
        assert meta.get("line_start") == 42
        assert meta.get("line_end") == 78

    def test_omits_line_range_when_not_provided(self):
        from mempalace.miner import _build_drawer_metadata

        meta = _build_drawer_metadata(
            wing="wing_x",
            room="room_y",
            source_file="/file.md",
            chunk_index=0,
            agent="cedar",
            content="some content",
            source_mtime=None,
        )
        assert "line_start" not in meta
        assert "line_end" not in meta


# ─────────────────────────────────────────────────────────────────────────────
# Tier 6a content-date extraction — hierarchy: filename → frontmatter →
# content body → filesystem mtime → fallback to filed_at
# ─────────────────────────────────────────────────────────────────────────────


class TestExtractContentDate:
    """Content-date extraction returns ISO 'YYYY-MM-DD' or None.

    Priority order (first match wins):
      1. Filename patterns (via dateutil fuzzy parse on the stem)
      2. YAML frontmatter date / created / published field
      3. Content body, first ~10 lines:
         - ISO substrings, Claude preambles, natural-language dates
         - Locale auto-disambiguation when slash-separated dates appear
      4. Filesystem mtime
      5. None (caller falls back to filed_at)
    """

    def test_filename_iso_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "2024-11-08.md"
        f.write_text("body content with no date inside")
        assert _extract_content_date(str(f), f.read_text()) == "2024-11-08"

    def test_filename_natural_language_with_ordinal_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "April-6th-2011-notes.md"
        f.write_text("body content")
        assert _extract_content_date(str(f), f.read_text()) == "2011-04-06"

    def test_filename_compact_dash_format_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "Nov-8-2024.md"
        f.write_text("body content")
        assert _extract_content_date(str(f), f.read_text()) == "2024-11-08"

    def test_yaml_frontmatter_date_field_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = (
            "---\ntitle: Some Notes\ndate: 2024-11-08\ntags: [diary]\n---\n\nBody content here.\n"
        )
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2024-11-08"

    def test_yaml_frontmatter_created_field_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "---\ncreated: 2023-07-15\n---\n\nbody\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2023-07-15"

    def test_claude_session_preamble_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "transcript.md"
        content = "Session resumed from compact on 2024-11-08\nUser: hey lumi\nLumi: hi aya\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2024-11-08"

    def test_iso_date_in_first_line_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "# Notes from 2024-11-08\n\nWe talked about brands of dog food.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2024-11-08"

    def test_natural_language_date_in_content_extracts(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "Notes from November 8, 2024 — what we talked about today.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2024-11-08"

    def test_ambiguous_slash_date_locks_dd_mm_when_day_over_12_appears(self, tmp_path):
        """04/11/22 + 25/03/21 in the same file → locale locks to DD/MM."""
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        # 25/03/21 cannot be MM/DD (no month 25) → file locale must be DD/MM
        # Therefore 04/11/22 → 4 November 2022 → "2022-11-04"
        content = "Started writing on 04/11/22.\nEarlier notes from 25/03/21 referenced.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2022-11-04"

    def test_ambiguous_slash_date_defaults_to_mm_dd_without_disambiguator(self, tmp_path):
        """04/11/22 with no day-over-12 disambiguator → default to US MM/DD/YY → 2022-04-11."""
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "Note from 04/11/22 about something.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2022-04-11"

    def test_filename_wins_over_content_date(self, tmp_path):
        """Priority: filename pattern fires before content scan."""
        from mempalace.miner import _extract_content_date

        f = tmp_path / "2020-01-01.md"
        content = "but the content says 2024-11-08 inside\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2020-01-01"

    def test_frontmatter_wins_over_content_body(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = (
            "---\ndate: 2020-01-01\n---\n\nBody talks about 2024-11-08 but frontmatter is older.\n"
        )
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2020-01-01"

    def test_mtime_fallback_when_no_dates_found(self, tmp_path):
        """When filename / frontmatter / content all yield nothing, fall back to mtime."""
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        f.write_text("just a sentence with no date markers at all\n")
        # Set mtime to a known value (2023-07-15 12:00 UTC)
        import os

        target = 1689422400.0  # 2023-07-15 12:00 UTC
        os.utime(str(f), (target, target))
        result = _extract_content_date(str(f), f.read_text())
        assert result == "2023-07-15", f"expected mtime fallback, got {result!r}"

    def test_returns_none_when_nothing_extractable_and_file_missing(self):
        """Graceful when source_file path doesn't exist (e.g., test fixtures)."""
        from mempalace.miner import _extract_content_date

        # No filename pattern, no content dates, no real file → None
        result = _extract_content_date("/nonexistent/untitled.md", "just plain text\n")
        assert result is None

    def test_returns_none_for_empty_content_and_missing_file(self):
        from mempalace.miner import _extract_content_date

        result = _extract_content_date("/nonexistent/untitled.md", "")
        assert result is None

    # ── Negative cases — verbatim from Igor's PR #1584 review ──────────────
    # Per Igor (2026-05-22 11:18 UTC): dateutil.parser.parse(fuzzy=True)
    # hallucinates dates on benign inputs. These tests pin the fix: junk
    # filenames and digit-bearing-but-not-date content must NOT yield a
    # fabricated date. Each input here returned a confident wrong date
    # before the fix; each must return None after.

    def test_no_hallucination_junk_filename_with_trailing_digit(self):
        """Filename like 'tmp_random_file_5' returned '2026-05-05' before fix."""
        from mempalace.miner import _extract_content_date

        # /nonexistent ensures mtime fallback returns None (so any non-None
        # result would be a hallucinated date, not a real mtime).
        result = _extract_content_date("/nonexistent/tmp_random_file_5.md", "")
        assert result is None, f"junk filename hallucinated date {result!r}"

    def test_no_hallucination_untitled_with_index(self):
        """Filename like 'untitled-1' returned '2026-05-01' before fix."""
        from mempalace.miner import _extract_content_date

        result = _extract_content_date("/nonexistent/untitled-1.md", "")
        assert result is None, f"untitled-N hallucinated date {result!r}"

    def test_no_hallucination_filename_year_only(self):
        """Filename like 'notes.2024.md' returned '2024-05-22' before fix
        (year extracted, month+day fabricated from today).
        """
        from mempalace.miner import _extract_content_date

        result = _extract_content_date("/nonexistent/notes.2024.md", "")
        assert result is None, (
            f"year-only filename hallucinated date {result!r}; "
            "year + month-name OR year-month-day required"
        )

    def test_no_hallucination_filename_year_and_month_only(self):
        """Filename like '2024-06.md' returned '2024-06-22' before fix
        (year+month extracted, day fabricated from today).

        A filename must carry a complete year+month+day OR a recognizable
        month-name token to be accepted as a content date — partial
        year-month with day padded from today is hallucination.
        """
        from mempalace.miner import _extract_content_date

        result = _extract_content_date("/nonexistent/2024-06.md", "")
        assert result is None, f"year-month-only filename hallucinated date {result!r}"

    def test_no_hallucination_content_with_issue_number(self):
        """Content 'Bug fix for issue 42 in module 7' returned '2042-07-22'
        before fix.
        """
        from mempalace.miner import _extract_content_date

        content = "Bug fix for issue 42 in module 7\n\nMore body text here.\n"
        result = _extract_content_date("/nonexistent/issue.md", content)
        assert result is None, f"issue-number content hallucinated date {result!r}"

    def test_no_hallucination_content_with_count(self):
        """Content 'Tested with 1000 drawers' returned '1000-05-22' before fix
        (year 1000 AD!).
        """
        from mempalace.miner import _extract_content_date

        content = "Tested with 1000 drawers in this configuration.\n"
        result = _extract_content_date("/nonexistent/test.md", content)
        assert result is None, f"count-in-content hallucinated date {result!r}"

    def test_no_hallucination_content_with_version_number(self):
        """Content 'Version 3.3.6 released' returned '2006-03-03' before fix."""
        from mempalace.miner import _extract_content_date

        content = "Version 3.3.6 released today with new features.\n"
        result = _extract_content_date("/nonexistent/release.md", content)
        assert result is None, f"version-number content hallucinated date {result!r}"

    # ── Two-digit year boundary (per Igor smaller-item #4) ─────────────────
    # The stdlib convention is 70-99 → 19xx, 00-69 → 20xx. Pin the boundary.

    def test_two_digit_year_69_is_2069(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        # 25/03/69 — day > 12 forces DD/MM, then 69 → 2069
        content = "Plan from 25/03/69 timeline.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2069-03-25"

    def test_two_digit_year_70_is_1970(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "Note from 25/03/70.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "1970-03-25"

    def test_two_digit_year_99_is_1999(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "Reference from 25/12/99 archives.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "1999-12-25"

    def test_two_digit_year_00_is_2000(self, tmp_path):
        from mempalace.miner import _extract_content_date

        f = tmp_path / "untitled.md"
        content = "Y2K reference: 25/01/00.\n"
        f.write_text(content)
        assert _extract_content_date(str(f), content) == "2000-01-25"


def test_file_already_mined_handles_multiple_groups_under_one_source_file(tmp_path):
    """Under the additive-mining model, a single ``source_file`` can have
    multiple ``parent_drawer_id`` groups in the palace — one per mining pass
    — each with its own stored ``source_mtime``. ``file_already_mined`` must
    return True if ANY group's stored mtime matches the file's current
    mtime, regardless of which group ChromaDB's ``get(..., limit=1)`` happens
    to return first.

    Current code uses ``collection.get(where={"source_file": X}, limit=1)``
    which has undefined ordering across multiple matching rows. When ChromaDB
    returns a stale group (older mining pass with a different stored mtime),
    the function returns False, the additive miner concludes the file changed,
    and writes yet another duplicate group for a file that has not actually
    changed. Steady state: duplicate groups accumulate without bound.

    This test pins the failure space deterministically using a MockCollection
    that always returns the stale group on limit=1 (worst-case ordering). A
    correct implementation iterates all groups via the paginated pattern
    already used in the ``extract_mode is not None`` branch.

    Issue: follow-up to PR #1628 (the every-bare-source_file-query audit).
    """
    # Create a real file with known mtime.
    test_file = tmp_path / "doc.md"
    test_file.write_text("content that hasn't changed since the latest mine.")
    current_mtime = os.path.getmtime(str(test_file))

    # Build a MockCollection that simulates two parent_drawer_id groups
    # under the same source_file with DIFFERENT stored mtimes:
    #   group_A: stale, source_mtime = current_mtime - 100  (older pass)
    #   group_B: current, source_mtime = current_mtime      (latest pass)
    # The mock returns group_A for limit=1 calls (worst-case ordering) and
    # returns BOTH groups for the paginated limit=1000 calls (what the fix
    # must use).
    stale_meta = {
        "source_file": str(test_file),
        "chunk_index": 0,
        "parent_drawer_id": "drawer_group_A",
        "source_mtime": current_mtime - 100.0,
        "normalize_version": NORMALIZE_VERSION,
    }
    current_meta = {
        "source_file": str(test_file),
        "chunk_index": 0,
        "parent_drawer_id": "drawer_group_B",
        "source_mtime": current_mtime,
        "normalize_version": NORMALIZE_VERSION,
    }

    class MockCollection:
        """Simulates the ChromaDB get() contract for two parent_drawer_id
        groups sharing one source_file. Returns the STALE group when called
        with limit=1 (the worst-case-ordering shape that triggers the bug).
        Returns BOTH groups (paginated) when called with limit=1000 — what
        a correctly-iterating implementation must do."""

        def get(self, where=None, limit=None, offset=0, include=None):
            if limit == 1:
                return {"ids": ["a_0"], "metadatas": [stale_meta]}
            if offset == 0:
                return {"ids": ["a_0", "b_0"], "metadatas": [stale_meta, current_meta]}
            return {"ids": [], "metadatas": []}

    col = MockCollection()

    # EXPECTED: file_already_mined returns True because at least one stored
    # group's mtime matches the current file mtime.
    # CURRENT BUG: returns False because limit=1 grabs the stale group.
    assert file_already_mined(col, str(test_file), check_mtime=True) is True, (
        "file_already_mined returned False even though a group with matching "
        "mtime exists. The limit=1 query picked the stale group; the function "
        "must iterate all groups for the source_file (mirroring the existing "
        "paginated pattern in the extract_mode-is-set branch)."
    )


# ── --limit skips already-mined files (#1535) ──────────────────────────


def test_mine_limit_skips_already_mined_files(tmp_path, capsys):
    """--limit N should count only NEW work, not already-mined skips (#1535)."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=10)
    palace_path = project_root / "palace"

    call_count = 0

    def fake_process_file(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count <= 8:
            return (0, "general", None)
        return (3, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), limit=5)

    out = capsys.readouterr().out
    assert "Drawers filed: 6" in out
    assert call_count == 10


def test_mine_limit_stops_after_n_new_files(tmp_path, capsys):
    """--limit 3 on 5 unmined files mines exactly 3 and stops."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=5)
    palace_path = project_root / "palace"

    call_count = 0

    def fake_process_file(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return (2, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), limit=3)

    assert call_count == 3
    out = capsys.readouterr().out
    assert "Drawers filed: 6" in out


def test_mine_limit_zero_mines_all(tmp_path, capsys):
    """--limit 0 (default) processes every file."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=4)
    palace_path = project_root / "palace"

    call_count = 0

    def fake_process_file(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return (1, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), limit=0)

    assert call_count == 4
    out = capsys.readouterr().out
    assert "Drawers filed: 4" in out


def test_mine_limit_dry_run(tmp_path, capsys):
    """--dry-run --limit N counts new files toward the limit."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=5)
    palace_path = project_root / "palace"

    call_count = 0

    def fake_process_file(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return (2, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), limit=3, dry_run=True)

    assert call_count == 3


def test_mine_limit_summary_counts(tmp_path, capsys):
    """Summary arithmetic is correct when limit causes early exit."""
    from unittest.mock import patch

    project_root = tmp_path / "proj"
    project_root.mkdir()
    _make_minable_project(project_root, n_files=8)
    palace_path = project_root / "palace"

    call_idx = 0

    def fake_process_file(*args, **kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx % 2 == 0:
            return (0, "general", None)
        return (3, "general", None)

    with patch("mempalace.miner.process_file", side_effect=fake_process_file):
        mine(str(project_root), str(palace_path), limit=2)

    out = capsys.readouterr().out
    assert "Files processed: 2" in out
    assert "Drawers filed: 6" in out
    assert "(limit: 2 new)" in out


def test_process_file_records_the_directory_it_mined_from(tmp_path, monkeypatch):
    """Every drawer carries the inode of the directory its source was read
    from, which is the directory ``sync`` asks about later. Without it, sync
    cannot tell a witness in that directory from a witness on a volume
    mounted there since (#2320)."""
    from mempalace import miner, source_identity as si

    class FakeCol:
        def __init__(self):
            self.metadatas: list = []

        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, documents, ids, metadatas):
            self.metadatas.extend(metadatas)

        def update(self, *args, **kwargs):
            pass

    project = tmp_path / "proj"
    (project / "sub").mkdir(parents=True)
    source = project / "sub" / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(3)]
    col = FakeCol()
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr(miner, "detect_hall", lambda content: "code")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")

    miner.process_file(
        source,
        project,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    recorded = si.directory_identity(source.parent)
    assert recorded is not None
    # The directory the file lives in, not the root of the mine: that is the
    # directory sync stats when it forms the verdict.
    assert recorded != si.directory_identity(project)
    assert col.metadatas, "nothing was filed"
    assert all(m["source_dir_ino"] == recorded for m in col.metadatas), col.metadatas
    # Nothing was written into the tree the README promises stays untouched.
    assert sorted(p.name for p in project.iterdir()) == ["sub"]
    assert sorted(p.name for p in source.parent.iterdir()) == ["src.py"]


def test_recording_the_directory_writes_nothing_into_the_project(tmp_path):
    """Taking the identity is a ``stat``, so neither pass leaves a mark.

    ``README.md`` promises mining never writes to the source tree, and both of
    its container recipes mount the source read-only, so a marker file would
    have made this unusable there. A dry run and a real one are both checked,
    and the real one has to come back with the identity actually recorded, or
    this would pass against a tree where nothing takes it.
    """
    from mempalace import miner, source_identity as si

    project = tmp_path / "proj"
    project.mkdir()
    source = project / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    before = sorted(p.name for p in project.iterdir())

    class FakeCol:
        def __init__(self):
            self.metadatas: list = []

        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, ids=None, documents=None, metadatas=None, **kwargs):
            self.metadatas.extend(metadatas or [])

        def update(self, *args, **kwargs):
            pass

    def run(dry_run):
        col = FakeCol()
        miner.process_file(
            source,
            project,
            col,
            "wing",
            [{"name": "general", "description": "General"}],
            "agent",
            dry_run,
        )
        assert sorted(p.name for p in project.iterdir()) == before, "the mine wrote into the source"
        return col

    assert not run(dry_run=True).metadatas, "a dry run filed a drawer"

    expected = si.directory_identity(project)
    assert expected is not None, "the filesystem reports no inode to record"
    filed = run(dry_run=False).metadatas
    assert filed, "the real pass filed nothing, so it proves nothing about the stamp"
    assert all(m.get("source_dir_ino") == expected for m in filed), filed


def test_a_directory_that_cannot_be_statted_still_mines(tmp_path, monkeypatch):
    """A directory that answers no inode records no identity and files its
    drawers anyway; those are then decided by corroboration alone, as before."""
    from mempalace import miner

    class FakeCol:
        def __init__(self):
            self.metadatas: list = []

        def get(self, *args, **kwargs):
            return {"ids": []}

        def delete(self, *args, **kwargs):
            pass

        def upsert(self, documents, ids, metadatas):
            self.metadatas.extend(metadatas)

        def update(self, *args, **kwargs):
            pass

    project = tmp_path / "proj"
    project.mkdir()
    source = project / "src.py"
    source.write_text("print('hello')\n" * 20, encoding="utf-8")
    chunks = [{"content": "chunk " * 40, "chunk_index": 0}]
    col = FakeCol()
    monkeypatch.setattr(miner, "chunk_text", lambda content, source_file, **kwargs: chunks)
    monkeypatch.setattr(miner, "detect_hall", lambda content: "code")
    monkeypatch.setattr(miner, "_extract_entities_for_metadata", lambda content: "")
    monkeypatch.setattr(miner, "source_directory_identity", lambda *a, **k: None)

    miner.process_file(
        source,
        project,
        col,
        "wing",
        [{"name": "general", "description": "General"}],
        "agent",
        False,
    )

    assert col.metadatas, "a directory with no identity stopped the mine"
    assert all("source_dir_ino" not in m for m in col.metadatas), col.metadatas


def test_project_mine_reaches_a_yield_point_before_each_file(tmp_path):
    from mempalace.palace import mine_yield_hook

    project_root = tmp_path / "proj"
    for n in range(3):
        write_file(project_root / "backend" / f"mod{n}.py", f"def f{n}():\n    return {n}\n" * 20)
    with open(project_root / "mempalace.yaml", "w") as f:
        yaml.dump({"wing": "proj", "rooms": [{"name": "backend", "description": "code"}]}, f)
    calls: list = []
    with mine_yield_hook(lambda: calls.append(1)):
        mine(str(project_root), str(tmp_path / "palace"))
    assert len(calls) == 3


def test_metadata_scan_reads_a_schema_without_bool_value():
    """Older chromadb schemas predate bool_value; the scan reads the columns
    the table has instead of failing on the missing one."""
    import sqlite3

    from mempalace.backends.chroma_sqlite import _sqlite_iter_metadata

    with sqlite3.connect(":memory:") as conn:
        conn.executescript(
            """
            CREATE TABLE collections (id TEXT, name TEXT);
            CREATE TABLE segments (id TEXT, collection TEXT, scope TEXT);
            CREATE TABLE embeddings (id INTEGER PRIMARY KEY, segment_id TEXT);
            CREATE TABLE embedding_metadata
              (id INTEGER, key TEXT, string_value TEXT, int_value INTEGER, float_value REAL);
            INSERT INTO collections VALUES ('c', 'drawers');
            INSERT INTO segments VALUES ('s', 'c', 'METADATA');
            INSERT INTO embeddings VALUES (1, 's');
            INSERT INTO embedding_metadata VALUES (1, 'source_file', '/old.md', NULL, NULL);
            INSERT INTO embedding_metadata VALUES (1, 'chunk_total', NULL, 3, NULL);
            """
        )
        rows = list(_sqlite_iter_metadata(conn, "drawers", ["source_file", "chunk_total"], None))
    assert rows == [{"source_file": "/old.md", "chunk_total": 3}]


def _mined_rows_palace(tmp_path):
    from mempalace.palace import get_collection

    col = get_collection(str(tmp_path / "palace"), create=True)
    current = {
        "wing": "w",
        "extract_mode": "exchange",
        "ingest_mode": "convos",
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
    }
    col.add(
        ids=["a", "b"],
        documents=["a", "b"],
        embeddings=[[0.1, 0.2], [0.2, 0.1]],
        metadatas=[
            {**current, "source_file": "/a", "source_mtime": 1.0},
            {**current, "source_file": "/b", "source_mtime": 2.0},
        ],
    )
    return col


def test_prefetch_discards_a_failed_fast_scan_and_pages_instead(tmp_path, monkeypatch):
    """A fast scan that fails after some rows must not leave a partial
    registry: it reads as "not mined"."""
    from mempalace.backends.chroma import ChromaCollection

    col = _mined_rows_palace(tmp_path)
    real = ChromaCollection.iter_metadata

    def breaks_after_one_row(self, keys=None, *, require_key=None):
        rows = real(self, keys, require_key=require_key)

        def gen():
            try:
                yield next(rows)
                raise sqlite3.OperationalError("injected mid-scan failure")
            finally:
                # Release the SQLite reader before Chroma's fallback needs to write.
                rows.close()

        return gen()

    import sqlite3

    monkeypatch.setattr(ChromaCollection, "iter_metadata", breaks_after_one_row)
    assert prefetch_mined_set(col, extract_mode="exchange") == {"/a": 1.0, "/b": 2.0}


def test_prefetch_raises_when_no_complete_scan_is_possible(tmp_path, monkeypatch):
    import sqlite3

    import mempalace.palace as palace_pkg
    from mempalace.palace import MinedSetUnavailable

    col = _mined_rows_palace(tmp_path)

    def broken(*_a, **_k):
        yield {"source_file": "/a"}
        raise sqlite3.OperationalError("injected failure")

    monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", broken)
    monkeypatch.setattr(palace_pkg, "_paged_metadata", broken)
    with pytest.raises(MinedSetUnavailable):
        prefetch_mined_set(col, extract_mode="exchange")


def _prefetch_cases_palace(tmp_path):
    """One file per case, with the drawers each case stores for it."""
    from mempalace.palace import get_collection

    col = get_collection(str(tmp_path / "palace"), create=True)
    paths = {}
    for name in (
        "complete",
        "legacy",
        "sentinel",
        "two_groups",
        "drift",
        "changed",
        "partial",
        "stale_version",
        "no_mtime",
        "old_sentinel",
        "mixed_totals",
        "text_total",
        "missing",
    ):
        path = tmp_path / "src" / f"{name}.md"
        write_file(path, f"{name} content")
        paths[name] = str(path)
    mtime = {name: os.path.getmtime(path) for name, path in paths.items()}
    current = {"normalize_version": NORMALIZE_VERSION}

    def drawers(name, n, **meta):
        return [{**current, "source_file": paths[name], **meta} for _ in range(n)]

    rows = [
        *drawers("complete", 2, source_mtime=mtime["complete"], chunk_total=2),
        *drawers("legacy", 1, source_mtime=mtime["legacy"]),
        # The convo miner's registry row: no chunk_total, trusted on its own.
        *drawers(
            "sentinel",
            1,
            source_mtime=mtime["sentinel"],
            room="_registry",
            ingest_mode="registry",
            extract_mode="exchange",
        ),
        # An older complete pass next to the current one (additive mining).
        *drawers("two_groups", 1, source_mtime=mtime["two_groups"] - 50, chunk_total=1),
        *drawers("two_groups", 3, source_mtime=mtime["two_groups"], chunk_total=3),
        *drawers("drift", 1, source_mtime=mtime["drift"] + 0.0005, chunk_total=1),
        *drawers("changed", 1, source_mtime=mtime["changed"] - 10, chunk_total=1),
        # A crash between upsert batches: 2 of 3 chunks.
        *drawers("partial", 2, source_mtime=mtime["partial"], chunk_total=3),
        {
            "normalize_version": NORMALIZE_VERSION - 1,
            "source_file": paths["stale_version"],
            "source_mtime": mtime["stale_version"],
            "chunk_total": 1,
        },
        *drawers("no_mtime", 1, chunk_total=1),
        *drawers(
            "old_sentinel",
            1,
            source_mtime=mtime["old_sentinel"] - 10,
            room="_registry",
            ingest_mode="registry",
        ),
        # Two drawers naming different totals: the largest one decides, so
        # 2 drawers short of 3 is a partial pass.
        *drawers("mixed_totals", 1, source_mtime=mtime["mixed_totals"], chunk_total=2),
        *drawers("mixed_totals", 1, source_mtime=mtime["mixed_totals"], chunk_total=3),
        # A total that is not a number cannot prove completeness -> not mined.
        *drawers("text_total", 1, source_mtime=mtime["text_total"], chunk_total="one"),
    ]
    col.add(
        ids=[f"d{i}" for i in range(len(rows))],
        documents=[f"doc {i}" for i in range(len(rows))],
        embeddings=[[0.1 * (i % 7), 0.2] for i in range(len(rows))],
        metadatas=rows,
    )
    return col, paths


def test_prefetch_complete_mtimes_never_skips_a_file_the_per_file_check_would_mine(tmp_path):
    from mempalace.miner import _prefetched_as_mined
    from mempalace.palace import prefetch_complete_mtimes

    col, paths = _prefetch_cases_palace(tmp_path)
    mined_mtimes = prefetch_complete_mtimes(col, list(paths.values()))

    fast = {name for name, path in paths.items() if _prefetched_as_mined(path, mined_mtimes)}
    per_file = {
        name
        for name, path in paths.items()
        if file_already_mined(col, path, check_mtime=True, owner="project")
    }
    # The convo miner's registry row ("sentinel") does not prove the project
    # miner indexed the file.
    assert fast == {"complete", "legacy", "two_groups", "drift"}
    assert per_file == fast

    # Sources outside this mine's file list are not tracked.
    assert set(prefetch_complete_mtimes(col, [paths["complete"]])) == {paths["complete"]}

    # A file edited since it was filed is no longer proven mined.
    os.utime(paths["complete"], (0, os.path.getmtime(paths["complete"]) + 5))
    assert not _prefetched_as_mined(paths["complete"], mined_mtimes)
    assert file_already_mined(col, paths["complete"], check_mtime=True) is False


def test_prefetch_complete_mtimes_scopes_qdrant_metadata_scan(monkeypatch):
    import mempalace.palace as palace_pkg
    from mempalace.backends.qdrant import QdrantCollection
    from mempalace.palace import prefetch_complete_mtimes

    captured = {}

    def fake_fast(collection, keys, require_key=None, equals=None):
        captured["equals"] = equals
        return iter(())

    monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", fake_fast)
    col = object.__new__(QdrantCollection)

    assert prefetch_complete_mtimes(col, ["/p/a", "/p/b"]) == {}
    assert captured["equals"] == {"source_file": {"/p/a", "/p/b"}}


def test_prefetch_complete_mtimes_caps_the_qdrant_scope(monkeypatch):
    # Past the cap the mine covers so much of the palace that one unscoped
    # scan beats a scroll per match.any batch.
    import mempalace.palace as palace_pkg
    from mempalace.backends.qdrant import QdrantCollection
    from mempalace.palace import prefetch_complete_mtimes

    captured = []

    def fake_fast(collection, keys, require_key=None, equals=None):
        captured.append(equals)
        return iter(())

    monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", fake_fast)
    col = object.__new__(QdrantCollection)
    cap = palace_pkg._QDRANT_SCOPE_MAX_FILES
    assert cap <= 50000

    at_cap = [f"/p/f{i}" for i in range(cap)]
    assert prefetch_complete_mtimes(col, at_cap) == {}
    assert captured[-1] == {"source_file": set(at_cap)}

    assert prefetch_complete_mtimes(col, at_cap + ["/p/one-more"]) == {}
    assert captured[-1] is None


def test_prefetch_complete_mtimes_does_not_load_the_qdrant_backend(monkeypatch):
    # A palace on another backend never imports backends.qdrant for the
    # prefetch: a None entry makes any such import raise ImportError.
    import sys

    import mempalace.palace as palace_pkg
    from mempalace.palace import prefetch_complete_mtimes

    captured = {}

    def fake_fast(collection, keys, require_key=None, equals=None):
        captured["equals"] = equals
        return iter(())

    monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", fake_fast)
    monkeypatch.setitem(sys.modules, "mempalace.backends.qdrant", None)

    assert prefetch_complete_mtimes(object(), ["/p/a"]) == {}
    assert captured["equals"] is None


def test_prefetch_complete_mtimes_gives_up_without_a_complete_sqlite_scan(tmp_path, monkeypatch):
    import sqlite3

    import mempalace.palace as palace_pkg
    from mempalace.backends.chroma import ChromaCollection
    from mempalace.palace import prefetch_complete_mtimes

    col, paths = _prefetch_cases_palace(tmp_path)

    def breaks_after_one_row(self, keys=None, *, require_key=None):
        def gen():
            yield {"source_file": paths["complete"], "normalize_version": NORMALIZE_VERSION}
            raise sqlite3.OperationalError("injected failure")

        return gen()

    monkeypatch.setattr(ChromaCollection, "iter_metadata", breaks_after_one_row)
    assert prefetch_complete_mtimes(col, list(paths.values())) is None

    # A backend without the sqlite stream keeps the per-file check.
    monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", lambda *_a, **_k: None)
    assert prefetch_complete_mtimes(col, list(paths.values())) is None


def test_mine_skips_prefetched_files_without_a_per_file_query(tmp_path, monkeypatch):
    import mempalace.miner as miner_mod
    import mempalace.palace as palace_pkg

    project_root = tmp_path / "proj"
    _make_minable_project(project_root, n_files=3)
    palace_path = str(tmp_path / "palace")
    mine(str(project_root), palace_path)

    asked = []
    real_check = miner_mod.file_already_mined

    def recording_check(collection, source_file, **kwargs):
        asked.append(Path(source_file).name)
        return real_check(collection, source_file, **kwargs)

    monkeypatch.setattr(miner_mod, "file_already_mined", recording_check)

    # Nothing changed: every file is skipped from the prefetched map.
    mine(str(project_root), palace_path)
    assert asked == []

    # An edited file falls through to the per-file check and is re-mined;
    # the unchanged ones are still skipped without a query.
    edited = project_root / "f1.py"
    os.utime(edited, (0, os.path.getmtime(edited) + 5))
    mine(str(project_root), palace_path)
    assert asked == ["f1.py", "f1.py"]  # the pre-lock check and the in-lock re-check
    assert real_check(palace_pkg.get_collection(palace_path), str(edited), check_mtime=True)

    # Without the sqlite stream every file takes the per-file check, and
    # is still skipped.
    asked.clear()
    monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", lambda *_a, **_k: None)
    mine(str(project_root), palace_path)
    assert sorted(asked) == ["f0.py", "f1.py", "f2.py"]


class _UnreadableCollection:
    def get(self, **kwargs):
        raise RuntimeError("palace read failed")


def test_file_already_mined_raises_when_the_palace_cannot_be_read(tmp_path):
    from mempalace.palace import MinedSetUnavailable

    src = tmp_path / "a.md"
    write_file(src, "content")
    for check_mtime in (False, True):
        with pytest.raises(MinedSetUnavailable):
            file_already_mined(_UnreadableCollection(), str(src), check_mtime=check_mtime)


def test_file_already_mined_reads_a_partial_pass_as_unfinished_without_mtime(tmp_path):
    from mempalace.palace import get_collection

    col = get_collection(str(tmp_path / "palace"), create=True)
    src = str(tmp_path / "a.md")
    col.add(
        ids=["a0", "a1"],
        documents=["one", "two"],
        embeddings=[[0.1, 0.2], [0.2, 0.1]],
        metadatas=[{"source_file": src, "normalize_version": NORMALIZE_VERSION, "chunk_total": 3}]
        * 2,
    )
    assert file_already_mined(col, src) is False


def test_mine_aborts_when_the_mined_set_cannot_be_read(tmp_path, monkeypatch):
    import mempalace.miner as miner_mod
    from mempalace.palace import MinedSetUnavailable, get_collection

    project_root = tmp_path / "proj"
    _make_minable_project(project_root, n_files=2)
    palace_path = str(tmp_path / "palace")
    mine(str(project_root), palace_path)
    col = get_collection(palace_path)
    before = sorted(col.get(include=["metadatas"])["ids"])

    # A backend without Chroma's sqlite stream asks per file, and the palace
    # read fails underneath it.
    monkeypatch.setattr(miner_mod, "prefetch_complete_mtimes", lambda *_a, **_k: None)
    real_get = type(col).get

    def failing_get(self, *args, **kwargs):
        if "source_file" in (kwargs.get("where") or {}):
            raise RuntimeError("palace read failed")
        return real_get(self, *args, **kwargs)

    monkeypatch.setattr(type(col), "get", failing_get)
    with pytest.raises(MinedSetUnavailable):
        mine(str(project_root), palace_path)

    monkeypatch.setattr(type(col), "get", real_get)
    assert sorted(get_collection(palace_path).get(include=["metadatas"])["ids"]) == before


class _RowsCollection:
    """Pages stored metadata rows in a fixed order, as a backend would."""

    def __init__(self, rows):
        self.rows = rows

    def count(self):
        return len(self.rows)

    def get(self, where=None, limit=1000, offset=0, include=None):
        src = (where or {}).get("source_file")
        rows = [r for r in self.rows if src is None or r["source_file"] == src]
        page = rows[offset : offset + limit]
        return {"ids": [str(offset + i) for i in range(len(page))], "metadatas": page}


def _exchange_rows(src, *totals):
    rows = []
    for total in totals:
        meta = {
            "source_file": src,
            "source_mtime": 1.0,
            "normalize_version": NORMALIZE_VERSION,
            "extract_mode": "exchange",
            "convo_chunker_version": CONVO_CHUNKER_VERSION,
        }
        if total is not None:
            meta["chunk_total"] = total
        rows.append(meta)
    return rows


@pytest.mark.parametrize("totals", [(2, 3), (3, 2)])
def test_prefetch_mined_set_reads_mixed_totals_the_same_in_any_order(totals):
    # Two drawers naming totals 2 and 3 are a partial pass, whichever comes back first.
    col = _RowsCollection(_exchange_rows("s.jsonl", *totals))
    assert prefetch_mined_set(col, extract_mode="exchange") == {}


def test_prefetch_mined_set_leaves_an_unprovable_source_to_the_per_file_check():
    col = _RowsCollection(_exchange_rows("s.jsonl", "one"))
    assert prefetch_mined_set(col, extract_mode="exchange") == {}
    assert file_already_mined(col, "s.jsonl", extract_mode="exchange") is False


def test_a_legacy_numeric_string_total_reads_as_a_number():
    # Rows written before typed metadata may hold "1" for chunk_total; both
    # checks read it as 1 instead of re-mining the file forever.
    col = _RowsCollection(_exchange_rows("s.jsonl", "1"))
    assert prefetch_mined_set(col, extract_mode="exchange") == {"s.jsonl": 1.0}
    assert file_already_mined(col, "s.jsonl", extract_mode="exchange") is True


@pytest.mark.parametrize("totals", [(None, "x"), ("x", None)])
def test_file_already_mined_answers_the_same_in_any_row_order(totals):
    # An untracked row next to one whose total cannot be compared proves nothing.
    col = _RowsCollection(_exchange_rows("s.jsonl", *totals))
    assert file_already_mined(col, "s.jsonl", extract_mode="exchange") is False


class _Killed(BaseException):
    """Stands in for the process dying: nothing in the mine catches it."""


def test_mine_killed_before_its_closets_rebuilds_them_on_the_next_run(tmp_path, monkeypatch):
    """A mine killed after a file's drawers are written but before its closet
    exists must leave the file unfinished, so the next mine builds the closet
    instead of skipping a file it thinks is done."""
    import mempalace.miner as miner_mod
    from mempalace.palace import get_closets_collection, get_collection

    project = tmp_path / "proj"
    project.mkdir()
    write_file(
        project / "notes.md",
        "# Field notes\n\n" + "The heron waited by the reed bed until the tide turned.\n" * 20,
    )
    with open(project / "mempalace.yaml", "w") as f:
        yaml.dump({"wing": "proj", "rooms": [{"name": "general", "description": "All"}]}, f)
    palace = str(tmp_path / "palace")

    def killed(*_args):
        raise _Killed()

    with monkeypatch.context() as crash_patch:
        crash_patch.setattr(miner_mod, "purge_file_closets", killed)
        with pytest.raises(_Killed):
            mine(str(project), palace)
        original = get_collection(palace).get(include=["documents"])
        assert original.ids, "the drawers were written before the kill"

    mine(str(project), palace)
    after = get_collection(palace).get(include=["documents"])
    assert sorted(after.ids) == sorted(original.ids)
    assert get_closets_collection(palace).count() > 0


def test_scan_project_mines_content_dirs_named_env_or_venv(tmp_path):
    # #3163: env/<stage>/ is a common Terraform/Ansible layout and venv/ can be
    # an ordinary folder. Without a pyvenv.cfg or conda-meta/ they are content.
    project_root = tmp_path.resolve()
    write_file(project_root / "README.md", "# project\n" * 20)
    write_file(project_root / "env" / "prod" / "README.md", "# prod stage\n" * 20)
    write_file(project_root / "venv" / "scripts" / "deploy.sh", "echo deploy\n" * 20)

    assert scanned_files(project_root, respect_gitignore=False) == [
        "README.md",
        "env/prod/README.md",
        "venv/scripts/deploy.sh",
    ]


def test_scan_project_skips_python_environments_by_content(tmp_path):
    # #3163: a virtualenv (PEP 405 pyvenv.cfg) or conda env (conda-meta/) is
    # skipped whatever its name, including the default env/venv names.
    project_root = tmp_path.resolve()
    write_file(project_root / "README.md", "# project\n" * 20)
    for name in ("env", "venv", ".venv", "env2", ".env-py312"):
        write_file(project_root / name / "pyvenv.cfg", "home = /usr/bin\n")
        write_file(project_root / name / "bin" / "python", "synthetic interpreter\n")
        (project_root / name / "lib" / "python3.12" / "site-packages").mkdir(
            parents=True, exist_ok=True
        )
        write_file(project_root / name / "lib" / "site.py", "print('site')\n" * 20)
    write_file(project_root / "condaenv" / "conda-meta" / "history", "==> init <==\n")
    write_file(project_root / "condaenv" / "lib" / "site.py", "print('site')\n" * 20)

    assert scanned_files(project_root, respect_gitignore=False) == ["README.md"]


def test_scan_project_skips_legacy_virtualenvs_without_pyvenv_cfg(tmp_path):
    # virtualenv < 20 wrote no pyvenv.cfg. Its POSIX (bin/activate +
    # lib/pythonX.Y/site-packages) and Windows (Scripts/activate +
    # Lib/site-packages) layouts are still environments, whatever the name.
    project_root = tmp_path.resolve()
    write_file(project_root / "README.md", "# project\n" * 20)
    for name in ("env", "venv", "py27env"):
        write_file(project_root / name / "bin" / "activate", "# activate\n")
        write_file(
            project_root / name / "lib" / "python2.7" / "site-packages" / "six.py",
            "print('six')\n" * 20,
        )
    write_file(project_root / "winenv" / "Scripts" / "activate", "# activate\n")
    write_file(
        project_root / "winenv" / "Lib" / "site-packages" / "six.py",
        "print('six')\n" * 20,
    )

    assert scanned_files(project_root, respect_gitignore=False) == ["README.md"]


def test_scan_project_mines_half_of_a_legacy_virtualenv_layout(tmp_path):
    # An activate script alone, or a vendored site-packages alone, is project
    # content: only both together mark a legacy virtualenv.
    project_root = tmp_path.resolve()
    write_file(project_root / "env" / "bin" / "activate", "# activate\n")
    write_file(project_root / "env" / "bin" / "deploy.sh", "echo stage\n" * 20)
    write_file(
        project_root / "vendor" / "lib" / "python3.12" / "site-packages" / "patched.py",
        "print('patched')\n" * 20,
    )

    assert scanned_files(project_root, respect_gitignore=False) == [
        "env/bin/deploy.sh",
        "vendor/lib/python3.12/site-packages/patched.py",
    ]


def test_scan_project_mines_a_folder_holding_an_in_place_virtualenv(tmp_path):
    # ``virtualenv .`` (old tutorials) or ``python -m venv .`` run inside a
    # source folder puts the environment next to the user's own files. Only
    # the environment's internals are pruned; app.py and models.py still mine.
    project_root = tmp_path.resolve()
    write_file(project_root / "README.md", "# project\n" * 20)
    legacy = project_root / "backend"
    write_file(legacy / "bin" / "activate", "# activate\n")
    write_file(legacy / "lib" / "python2.7" / "site-packages" / "six.py", "print('six')\n" * 20)
    write_file(legacy / "include" / "python2.7" / "Python.h", "/* h */\n" * 20)
    write_file(legacy / "app.py", "print('app')\n" * 20)
    write_file(legacy / "models.py", "print('models')\n" * 20)
    modern = project_root / "service"
    write_file(modern / "pyvenv.cfg", "home = /usr/bin\n")
    write_file(modern / "bin" / "python", "synthetic interpreter\n")
    write_file(modern / "lib" / "python3.12" / "site-packages" / "six.py", "print('six')\n" * 20)
    write_file(modern / "Scripts" / "activate.ps1", "# activate\n" * 20)
    write_file(modern / "server.py", "print('server')\n" * 20)

    assert scanned_files(project_root, respect_gitignore=False) == [
        "README.md",
        "backend/app.py",
        "backend/models.py",
        "service/server.py",
    ]


def test_scan_project_prunes_internals_when_the_project_root_is_a_virtualenv(tmp_path):
    # The mine root itself can be the in-place environment; its own files mine
    # and its site-packages does not.
    project_root = tmp_path.resolve()
    write_file(project_root / "pyvenv.cfg", "home = /usr/bin\n")
    write_file(project_root / "bin" / "python", "synthetic interpreter\n")
    write_file(project_root / "lib" / "python3.12" / "site-packages" / "six.py", "x = 1\n" * 20)
    write_file(project_root / "bin" / "activate.sh", "# activate\n" * 20)
    write_file(project_root / "app.py", "print('app')\n" * 20)

    assert scanned_files(project_root, respect_gitignore=False) == ["app.py"]


def test_scan_project_skips_dedicated_virtualenv_with_package_data(tmp_path):
    # share/, etc/ and the uv/virtualenv marker files are written by the
    # environment itself, so they do not make it look like a source folder.
    project_root = tmp_path.resolve()
    write_file(project_root / "README.md", "# project\n" * 20)
    env = project_root / "tools-env"
    write_file(env / "pyvenv.cfg", "home = /usr/bin\n")
    write_file(env / "bin" / "python", "synthetic interpreter\n")
    (env / "lib" / "python3.12" / "site-packages").mkdir(parents=True, exist_ok=True)
    write_file(env / "CACHEDIR.TAG", "Signature: 8a477f597d28d172789f06886806bc55\n")
    write_file(env / ".gitignore", "*\n")
    write_file(env / "share" / "jupyter" / "kernel.json", "{}\n" * 20)
    write_file(env / "etc" / "jupyter" / "config.json", "{}\n" * 20)

    assert scanned_files(project_root, respect_gitignore=False) == ["README.md"]


def test_scan_project_survives_a_directory_it_cannot_inspect(tmp_path, monkeypatch):
    # Path.is_file raises PermissionError (it only swallows ENOENT-like errors)
    # for a file inside a folder the user cannot search. The environment probe
    # must treat that as "not an environment" instead of aborting the scan.
    project_root = tmp_path.resolve()
    write_file(project_root / "README.md", "# project\n" * 20)
    locked = project_root / "locked"
    locked.mkdir()
    real_is_file = Path.is_file

    def is_file(self, *args, **kwargs):
        if self.parent == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert scanned_files(project_root, respect_gitignore=False) == ["README.md"]


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions and a non-root user",
)
def test_scan_project_skips_an_unreadable_directory(tmp_path):
    # A mode-000 folder (another user's docker volume, lost+found) is walked
    # past, as os.walk always did, instead of failing the whole mine.
    project_root = tmp_path.resolve()
    write_file(project_root / "a.md", "# readable\n" * 20)
    locked = project_root / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        files = scanned_files(project_root, respect_gitignore=False)
    finally:
        locked.chmod(0o700)
    assert files == ["a.md"]
