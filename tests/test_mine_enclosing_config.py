"""A mine of a folder inside a project goes by the project's ``mempalace.yaml``.

``mine repo/docs`` read a config only in ``docs`` itself. Without one there it filed the folder in
a wing ``docs``, room ``general``, and mined what the project's ``exclude_patterns`` leave out. A
later mine of ``repo`` skipped those files as already filed, so they stayed there.
"""

import os
import sqlite3
from pathlib import Path

import pytest

from mempalace import miner
from mempalace.miner import mine, scan_project
from mempalace.project_config import enclosing_config_dir

ROOMS = "rooms:\n- name: docs\n- name: src\n- name: general\n"
TEXT = "The heron counted nine boats before the tide went out again. " * 10


def _write(path, text=TEXT):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout below the home folder, with a config that names the wing ``store``."""
    home = (tmp_path / "home").resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    repo = home / "work" / "repo"
    _write(repo / "docs" / "guide.md")
    _write(repo / "docs" / "drafts" / "next.md")
    _write(repo / "src" / "main.md")
    _write(repo / "mempalace.yaml", f"wing: store\n{ROOMS}")
    (repo / ".git").mkdir()
    return repo


@pytest.fixture
def filed(monkeypatch, tmp_path, repo):
    """Dry-run a mine and return ``{path in the repo: (wing, room)}``."""
    seen = {}
    real = miner.process_file

    def process_file(filepath, **kwargs):
        result = real(filepath, **kwargs)
        seen[filepath.relative_to(repo).as_posix()] = (kwargs["wing"], result[1])
        return result

    monkeypatch.setattr(miner, "process_file", process_file)

    def run(folder, **kwargs):
        seen.clear()
        mine(str(folder), str(tmp_path / "palace"), dry_run=True, **kwargs)
        return dict(seen)

    return run


def _patterns(repo, *patterns):
    lines = "".join(f"- '{p}'\n" for p in patterns)
    _write(repo / "mempalace.yaml", f"wing: store\n{ROOMS}exclude_patterns:\n{lines}")


def test_folder_is_filed_as_a_mine_of_the_project_files_it(repo, filed):
    whole = filed(repo)
    assert whole["docs/guide.md"] == whole["docs/drafts/next.md"] == ("store", "docs")
    docs = {path: where for path, where in whole.items() if path.startswith("docs/")}
    assert filed(repo / "docs") == docs
    assert filed(repo / "docs" / "drafts") == {"docs/drafts/next.md": ("store", "docs")}


def test_config_without_a_wing_names_it_after_its_own_folder(repo, filed):
    _write(repo / "mempalace.yaml", ROOMS)
    assert filed(repo / "docs")["docs/guide.md"] == ("repo", "docs")


def test_config_of_the_folder_itself_comes_first(repo, filed):
    _write(repo / "docs" / "mempalace.yaml", "wing: manual\nrooms:\n- name: guide\n")
    assert filed(repo / "docs")["docs/guide.md"] == ("manual", "guide")
    assert filed(repo / "docs" / "drafts")["docs/drafts/next.md"][0] == "manual"


def test_wing_override_changes_only_the_wing(repo, filed):
    _patterns(repo, "docs/drafts/")
    assert filed(repo / "docs", wing_override="ideas") == {"docs/guide.md": ("ideas", "docs")}


def test_folder_in_no_project_keeps_its_own_name(repo, filed):
    (repo / "mempalace.yaml").unlink()
    assert filed(repo / "docs")["docs/guide.md"] == ("docs", "general")


# ── exclude_patterns ────────────────────────────────────────────────────


@pytest.mark.parametrize("prescanned", [False, True])
@pytest.mark.parametrize(
    "pattern, left",
    [
        ("docs/drafts/", {"docs/guide.md"}),
        ("/docs/guide.md", {"docs/drafts/next.md"}),
        ("next.md", {"docs/guide.md"}),
        ("/guide.md", {"docs/guide.md", "docs/drafts/next.md"}),  # anchored at the project
        ("src/", {"docs/guide.md", "docs/drafts/next.md"}),
    ],
)
def test_patterns_of_the_project_apply_from_its_folder(repo, filed, pattern, left, prescanned):
    _patterns(repo, pattern)
    kwargs = {"files": scan_project(str(repo / "docs"))} if prescanned else {}
    assert set(filed(repo / "docs", **kwargs)) == left


@pytest.mark.parametrize("pattern", ["docs/", "docs", "/docs/", "docs/*", "docs/**", "d*s/"])
def test_folder_the_project_leaves_out_is_mined_on_its_own(repo, filed, pattern):
    """As a monorepo that excludes ``packages/foo/`` because ``foo`` has a wing of its own."""
    _patterns(repo, pattern)
    assert set(filed(repo)) == {"src/main.md"}
    own = {"docs/guide.md": ("docs", "general"), "docs/drafts/next.md": ("docs", "general")}
    assert filed(repo / "docs") == own
    assert filed(repo / "docs" / "drafts") == {"docs/drafts/next.md": ("drafts", "general")}


@pytest.mark.parametrize("patterns", [("docs/*", "!docs/guide.md"), ("*.md", "!guide.md")])
def test_folder_the_project_takes_a_part_of_is_not_left_out(repo, filed, patterns):
    _patterns(repo, *patterns)
    part = {"docs/guide.md": ("store", "docs")}
    whole = filed(repo)
    assert {path: where for path, where in whole.items() if path.startswith("docs/")} == part
    assert filed(repo / "docs") == part


def test_pattern_for_the_files_a_folder_holds_does_not_leave_the_folder_out(repo, filed):
    _patterns(repo, "next.md")
    assert filed(repo / "docs" / "drafts") == {}


@pytest.mark.parametrize(
    "folder, patterns",
    [("docs", ("docs/", "!docs/guide.md")), ("docs/drafts", ("docs/", "!docs/drafts/"))],
)
def test_exception_inside_a_folder_the_project_never_enters_changes_nothing(
    repo, filed, folder, patterns
):
    _patterns(repo, *patterns)
    assert set(filed(repo)) == {"src/main.md"}
    wing = folder.rpartition("/")[2]
    assert set(filed(repo / folder).values()) == {(wing, "general")}


# ── which config ────────────────────────────────────────────────────────


def test_search_for_a_config_stops_at_the_checkout(repo):
    _write(repo.parent / "mempalace.yaml", "wing: work\n")
    assert enclosing_config_dir(repo / "docs") == repo
    (repo / "mempalace.yaml").unlink()
    assert enclosing_config_dir(repo / "docs") == repo / "docs"
    assert enclosing_config_dir(repo) == repo


def test_git_file_of_a_worktree_or_submodule_is_a_checkout_too(repo):
    _write(repo / "docs" / ".git", "gitdir: elsewhere\n")
    assert enclosing_config_dir(repo / "docs") == repo / "docs"
    assert enclosing_config_dir(repo / "docs" / "drafts") == repo / "docs" / "drafts"


def test_without_a_checkout_it_stops_below_the_home_folder(repo):
    (repo / ".git").rmdir()
    assert enclosing_config_dir(repo / "docs") == repo
    (repo / "mempalace.yaml").unlink()
    _write(Path.home() / "mempalace.yaml", "wing: home\n")
    assert enclosing_config_dir(repo / "docs") == repo / "docs"
    assert enclosing_config_dir(Path.home()) == Path.home()


def test_outside_the_home_folder_only_a_checkout_is_searched(tmp_path, repo):
    """A config anyone can write, as in ``/tmp``, does not speak for the folders beside it."""
    shared = (tmp_path / "shared").resolve()
    _write(shared / "mempalace.yaml", "wing: anyone\n")
    (shared / "docs").mkdir()
    assert enclosing_config_dir(shared / "docs") == shared / "docs"
    (shared / ".git").mkdir()
    assert enclosing_config_dir(shared / "docs") == shared


# ── what is printed and stored ──────────────────────────────────────────


def test_header_names_the_config_when_it_is_not_the_folders_own(repo, filed, capsys):
    filed(repo / "docs")
    assert f"  Config:  {repo / 'mempalace.yaml'}\n" in capsys.readouterr().out
    filed(repo)
    assert "Config:" not in capsys.readouterr().out


def test_mine_of_a_folder_then_of_the_project(repo, tmp_path):
    palace = tmp_path / "palace"
    for folder in (repo / "docs", repo):
        mine(str(folder), str(palace))
    db = sqlite3.connect(palace / "chroma.sqlite3")
    try:
        rows = {}
        for number, key, value in db.execute(
            "SELECT id, key, string_value FROM embedding_metadata"
        ):
            rows.setdefault(number, {})[key] = value
    finally:
        db.close()
    stored = {
        (os.path.basename(row["source_file"]), row["wing"], row["room"])
        for row in rows.values()
        if row.get("source_file")
    }
    assert stored == {
        ("guide.md", "store", "docs"),
        ("next.md", "store", "docs"),
        ("main.md", "store", "src"),
    }
