"""``mempalace sync`` follows the project's ``exclude_patterns``, as the mine does.

A file excluded after it was mined stays in search until its drawers go.
Every test here also guards the other side: a config that cannot be read, or
that belongs to another project, removes nothing.
"""

import os
from pathlib import Path

import chromadb
import pytest

from mempalace.miner import load_config, scan_project
from mempalace.source_identity import source_directory_identity
from mempalace.sync import sync_palace

CONFIG = "wing: demo\nrooms:\n  - name: general\n    description: General\n"


def _write(path: Path, text: str = "some text\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _configure(folder: Path, *patterns: str, wing: str = "demo") -> None:
    lines = [f"wing: {wing}", "exclude_patterns:", *(f"  - '{p}'" for p in patterns)]
    _write(folder / "mempalace.yaml", "\n".join(lines) + "\n")


def _meta(source, wing="demo", **extra) -> dict:
    """A drawer as the project miner files it."""
    return {
        "wing": wing,
        "room": "general",
        "source_file": str(source),
        "chunk_index": 0,
        "normalize_version": 1,
        **extra,
    }


def _seed(palace_path, metas: list) -> None:
    client = chromadb.PersistentClient(path=palace_path)
    col = client.get_or_create_collection("mempalace_drawers", metadata={"hnsw:space": "cosine"})
    col.add(
        ids=[f"drawer_{i}" for i in range(len(metas))],
        documents=[f"doc {i}" for i in range(len(metas))],
        embeddings=[[float(i + 1), 0.0, 0.0] for i in range(len(metas))],
        metadatas=metas,
    )


def _sources_left(palace_path) -> set:
    client = chromadb.PersistentClient(path=palace_path)
    col = client.get_collection("mempalace_drawers")
    return {meta["source_file"] for meta in col.get(include=["metadatas"])["metadatas"]}


@pytest.fixture
def repo(tmp_path) -> Path:
    folder = (tmp_path / "repo").resolve()
    folder.mkdir()
    return folder


def test_a_file_excluded_after_the_mine_is_reported_then_removed(repo, palace_path):
    kept = _write(repo / "src" / "app.py")
    secret = _write(repo / "secret" / "deep" / "keys.md")
    _configure(repo, "secret/")
    _seed(palace_path, [_meta(kept), _meta(secret), _meta(secret, chunk_index=1)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert (report["excluded"], report["kept"], report["gitignored"]) == (2, 1, 0)
    assert report["by_source"] == {str(secret): 2}
    assert report["reason_by_source"] == {str(secret): "excluded"}
    assert report["notes"] == []
    assert _sources_left(palace_path) == {str(kept), str(secret)}

    report = sync_palace(palace_path, project_dirs=[str(repo)], dry_run=False)

    assert report["removed_drawers"] == 2
    assert _sources_left(palace_path) == {str(kept)}


@pytest.mark.parametrize(
    "patterns",
    [
        ["docs/"],
        ["docs"],
        ["/docs/"],
        ["docs/api/"],
        ["docs/*"],
        ["**/api/"],
        ["*.md", "!README.md"],
        ["src/docs/"],
        ["docs\\api\\"],
        ["*.nothing"],
    ],
)
def test_sync_removes_exactly_what_the_mine_leaves_out(repo, palace_path, patterns):
    for name in ("README.md", "docs/a.md", "docs/api/b.md", "src/docs/c.md", "src/d.py"):
        _write(repo / name)
    _configure(repo, *patterns)
    before = {str(path) for path in scan_project(str(repo))}
    after = {str(path) for path in scan_project(str(repo), exclude_patterns=patterns)}
    _seed(palace_path, [_meta(source) for source in sorted(before)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert set(report["by_source"]) == before - after


def test_a_source_the_patterns_name_as_an_exception_is_kept(repo, palace_path):
    wanted = _write(repo / "docs" / "keep.md")
    _write(repo / "docs" / "drop.md")
    _configure(repo, "docs/", "!docs/keep.md")
    _seed(palace_path, [_meta(wanted), _meta(repo / "docs" / "drop.md")])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert list(report["by_source"]) == [str(repo / "docs" / "drop.md")]


@pytest.mark.skipif(os.name != "nt", reason="both separators name one file only on Windows")
def test_either_windows_separator_in_the_stored_path_matches(repo, palace_path):
    secret = _write(repo / "secret" / "keys.md")
    _configure(repo, "secret/")
    spellings = [str(secret), secret.as_posix()]
    _seed(palace_path, [_meta(spelling) for spelling in spellings])

    report = sync_palace(palace_path, project_dirs=[repo.as_posix()])

    assert set(report["by_source"]) == set(spellings)


@pytest.mark.parametrize(
    "config",
    [
        b"wing: [unclosed\nexclude_patterns:\n  - secret/\n",
        b"exclude_patterns:\n  - secret/\n  - caf\xe9/\n",
        b"- secret/\n",
        b"wing: demo\nexclude_patterns:\n  secret/: true\n",
        b"wing: demo\nexclude_patterns:\n  - secret/\n  - {a: b}\n",
        b"wing: demo\nexclude_patterns: true\n",
    ],
    ids=["bad-yaml", "not-utf8", "not-a-mapping", "patterns-mapping", "bad-entry", "bool"],
)
def test_a_config_that_cannot_be_used_removes_nothing_and_says_so(repo, palace_path, config):
    secret = _write(repo / "secret" / "keys.md")
    (repo / "mempalace.yaml").write_bytes(config)
    _seed(palace_path, [_meta(secret)])

    report = sync_palace(palace_path, project_dirs=[str(repo)], dry_run=False)

    assert (report["excluded"], report["kept"], report["removed_drawers"]) == (0, 1, 0)
    assert len(report["notes"]) == 1
    assert str(repo / "mempalace.yaml") in report["notes"][0]
    assert "were not applied" in report["notes"][0]


def test_an_unusable_config_below_the_root_keeps_what_is_under_it(repo, palace_path):
    """Whose project ``sub`` is cannot be read, so the root's rule waits."""
    inside = _write(repo / "sub" / "a.md")
    _configure(repo, "*.md")
    _write(repo / "sub" / "mempalace.yaml", "wing: [unclosed\n")
    _seed(palace_path, [_meta(inside)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert (report["excluded"], report["kept"], len(report["notes"])) == (0, 1, 1)


@pytest.mark.parametrize("config", [None, "", CONFIG, CONFIG + "exclude_patterns:\n"])
def test_no_patterns_means_no_change(repo, palace_path, config):
    source = _write(repo / "a.md")
    if config is not None:
        _write(repo / "mempalace.yaml", config)
    _seed(palace_path, [_meta(source)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert (report["excluded"], report["kept"], report["notes"]) == (0, 1, [])


def test_a_missing_project_folder_removes_nothing(repo, palace_path):
    _seed(palace_path, [_meta(repo / "gone" / "secret" / "keys.md")])

    report = sync_palace(palace_path, project_dirs=[str(repo / "gone")], dry_run=False)

    assert (report["unresolved"], report["removed_drawers"], report["notes"]) == (1, 0, [])


def test_a_subproject_mined_as_its_own_wing_is_not_removed(repo, palace_path):
    """A monorepo excludes ``sub`` because ``sub`` is mined on its own. The
    drawers the root mine filed there go; the subproject's stay."""
    old = _write(repo / "sub" / "old.md")
    own = _write(repo / "sub" / "own.md")
    _configure(repo, "sub/")
    _write(repo / "sub" / "mempalace.yaml", "wing: sub\n")
    _seed(palace_path, [_meta(old), _meta(own, wing="sub")])

    report = sync_palace(palace_path, project_dirs=[str(repo)], dry_run=False)

    assert list(report["by_source"]) == [str(old)]
    assert _sources_left(palace_path) == {str(own)}
    # Kept, and named: it does match a pattern.
    assert len(report["notes"]) == 1
    assert "wing 'sub'" in report["notes"][0]
    assert str(own) in report["notes"][0]


def test_two_projects_sharing_a_wing_must_both_exclude_the_file(repo, palace_path):
    source = _write(repo / "sub" / "own.md")
    _configure(repo, "sub/")
    _write(repo / "sub" / "mempalace.yaml", "wing: demo\n")
    _seed(palace_path, [_meta(source)])

    assert sync_palace(palace_path, project_dirs=[str(repo)])["excluded"] == 0

    _configure(repo / "sub", "own.md")

    assert sync_palace(palace_path, project_dirs=[str(repo)])["excluded"] == 1


def test_a_subproject_config_excludes_from_the_repository_root(repo, palace_path):
    """Sync detects the repository as the root; the mined folder is below it."""
    (repo / ".git").mkdir()
    secret = _write(repo / "sub" / "secret" / "keys.md")
    outside = _write(repo / "secret" / "other.md")
    _configure(repo / "sub", "/secret/", wing="sub")
    _seed(palace_path, [_meta(secret, wing="sub"), _meta(outside, wing="sub")])

    report = sync_palace(palace_path)

    assert list(report["by_source"]) == [str(secret)]


@pytest.mark.parametrize("marker", [".gitignore", ".git/HEAD"])
@pytest.mark.parametrize("named", [None, "web"])
def test_a_config_above_the_root_still_excludes(repo, palace_path, marker, named):
    """A nested ``.gitignore`` or checkout, and a folder named by hand, make a
    root below the mined folder. The mine of the repository leaves the file
    out either way."""
    (repo / ".git").mkdir()
    _write(repo / "web" / marker, "dist/\n")
    kept = _write(repo / "web" / "app.md")
    secret = _write(repo / "web" / "private" / "k.md")
    _configure(repo, "web/private/")
    _seed(palace_path, [_meta(kept), _meta(secret)])

    report = sync_palace(palace_path, project_dirs=named and [str(repo / named)])

    assert (report["excluded"], report["kept"], report["notes"]) == (1, 1, [])
    assert list(report["by_source"]) == [str(secret)]


@pytest.mark.parametrize("named", [None, "web"])
def test_a_nested_project_is_kept_from_the_config_above_it(repo, palace_path, named):
    (repo / ".git").mkdir()
    _write(repo / "web" / ".gitignore", "dist/\n")
    _write(repo / "web" / "mempalace.yaml", "wing: web\n")
    own = _write(repo / "web" / "own.md")
    _configure(repo, "web/")
    _seed(palace_path, [_meta(own, wing="web")])

    report = sync_palace(palace_path, project_dirs=named and [str(repo / named)])

    assert (report["excluded"], report["kept"]) == (0, 1)
    assert len(report["notes"]) == 1
    assert str(own) in report["notes"][0]


def test_an_unusable_config_above_the_root_keeps_what_is_under_it(repo, palace_path):
    _write(repo / "mempalace.yaml", "wing: [unclosed\n")
    inside = _write(repo / "web" / "a.md")
    _configure(repo / "web", "a.md")
    _write(repo / "web" / ".gitignore", "dist/\n")
    _seed(palace_path, [_meta(inside)])

    report = sync_palace(palace_path)

    assert (report["excluded"], report["kept"], len(report["notes"])) == (0, 1, 1)
    assert str(repo / "mempalace.yaml") in report["notes"][0]


def test_unquoted_dates_and_numbers_are_patterns_as_in_the_mine(repo, palace_path):
    for name in ("2024-01-01/a.md", "1.5/b.md", "7/c.md", "d.md"):
        _write(repo / name)
    before = {str(path) for path in scan_project(str(repo))}
    _write(repo / "mempalace.yaml", "wing: demo\nexclude_patterns: [2024-01-01, 1.5, 7]\n")
    patterns = load_config(str(repo))["exclude_patterns"]
    after = {str(path) for path in scan_project(str(repo), exclude_patterns=patterns)}
    _seed(palace_path, [_meta(source) for source in sorted(before)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert len(before - after) == 3
    assert set(report["by_source"]) == before - after


def test_the_note_names_the_entry_that_is_not_a_pattern(repo, palace_path):
    source = _write(repo / "a.md")
    _write(repo / "mempalace.yaml", "wing: demo\nexclude_patterns: [a.md, {b: c}]\n")
    _seed(palace_path, [_meta(source)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert report["kept"] == 1
    assert "entry 2 of exclude_patterns is a dict, not a string" in report["notes"][0]


def test_a_config_without_a_wing_means_the_folders_own(repo, palace_path, capsys):
    secret = _write(repo / "secret" / "keys.md")
    _write(repo / "mempalace.yaml", "exclude_patterns: [secret/]\n")
    _seed(palace_path, [_meta(secret, wing="repo")])

    assert sync_palace(palace_path, project_dirs=[str(repo)])["excluded"] == 1
    assert "Invalid wing" not in capsys.readouterr().err


def test_a_wing_spelled_the_old_way_is_still_the_projects(repo, palace_path):
    secret = _write(repo / "secret" / "keys.md")
    _configure(repo, "secret/", wing="my-app")
    _seed(palace_path, [_meta(secret, wing="my_app")])

    assert sync_palace(palace_path, project_dirs=[str(repo)])["excluded"] == 1


def test_only_drawers_of_the_project_mine_are_removed(repo, palace_path):
    """``exclude_patterns`` is a setting of the project mine: conversations
    and extracted documents were never filed under it."""
    source = _write(repo / "secret" / "talk.md")
    _configure(repo, "secret/")
    others = [_meta(source, ingest_mode=mode) for mode in ("convos", "extract", "sweep")]
    _seed(palace_path, [*others, _meta(source)])

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert (report["excluded"], report["kept"]) == (1, 3)


def test_a_rule_read_in_another_directory_keeps_the_drawer(repo, palace_path):
    """As for ``.gitignore``: the drawer's directory has to be the one mined."""
    secret = _write(repo / "secret" / "keys.md")
    identity = source_directory_identity(secret)
    if not identity:
        pytest.skip("this filesystem reports no directory identity")
    _configure(repo, "secret/")
    _seed(
        palace_path,
        [
            _meta(secret, source_dir_ino=identity),
            _meta(secret, source_dir_ino=str(int(identity) + 1)),
        ],
    )

    report = sync_palace(palace_path, project_dirs=[str(repo)])

    assert (report["excluded"], report["unresolved"]) == (1, 1)


@pytest.fixture
def mcp_server_loaded():
    """Import it before ``capsys`` starts: ``run_sync`` imports it lazily, and
    that import rebinds ``sys.stdout``."""
    import mempalace.mcp_server  # noqa: F401


def _print_direct(palace, repo, monkeypatch):
    import sys

    from mempalace.cli import main

    monkeypatch.setattr(sys, "argv", ["mempalace", "--palace", palace, "sync", repo])
    main()


def _print_daemon(palace, repo, monkeypatch):
    from mempalace.service import run_sync

    assert run_sync({"palace_path": palace, "dir": repo, "dry_run": True})["success"]


def _print_hub(palace, repo, monkeypatch):
    from mempalace.cli import _print_hub_sync_report

    _print_hub_sync_report(sync_palace(palace, project_dirs=[repo]), dry_run=True)


@pytest.mark.parametrize("route", [_print_direct, _print_daemon, _print_hub])
def test_every_route_prints_the_count_the_reason_and_the_notes(
    mcp_server_loaded, route, repo, palace_path, monkeypatch, capsys
):
    secret = _write(repo / "secret" / "keys.md")
    other = _write(repo / "secret" / "other.md")
    _configure(repo, "secret/")
    _seed(palace_path, [_meta(secret), _meta(other, wing="elsewhere")])

    route(palace_path, str(repo), monkeypatch)

    out = capsys.readouterr().out
    assert "  Excluded:       1  (would remove: exclude_patterns)" in out
    assert f"    {secret}  (1)  excluded" in out
    assert "  Note: 1 drawer(s) in wing 'elsewhere' match" in out
    assert "Re-run with --apply" in out
