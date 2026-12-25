"""Tests for mempalace.project_scanner."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mempalace.project_scanner import (
    PersonInfo,
    ProjectInfo,
    _collect_manifest_names,
    _dedupe_people,
    _folder_terms,
    _git_user_identity,
    _global_git_identity,
    _is_bot,
    _looks_like_real_name,
    _merge_detected,
    _parse_cargo,
    _parse_gomod,
    _parse_gradle,
    _parse_package_json,
    _parse_pom,
    _parse_pyproject,
    _run_git,
    _UnionFind,
    discover_entities,
    find_git_repos,
    scan,
    to_detected_dict,
)

# Keep only a small portability-focused allowlist for git subprocesses in tests.
GIT_ENV_ALLOWLIST = ("HOME", "SystemRoot", "ComSpec", "TMPDIR", "TEMP", "TMP")
GIT_EXECUTABLE = shutil.which("git")


def _gitdir_marker(path: Path) -> str:
    return f"gitdir: {path}\n"


# ── manifest parsers ────────────────────────────────────────────────────


def test_parse_package_json(tmp_path):
    f = tmp_path / "package.json"
    f.write_text(json.dumps({"name": "my-package", "version": "1.0.0"}))
    assert _parse_package_json(f) == "my-package"


def test_parse_package_json_missing_name(tmp_path):
    f = tmp_path / "package.json"
    f.write_text(json.dumps({"version": "1.0.0"}))
    assert _parse_package_json(f) is None


def test_parse_package_json_malformed(tmp_path):
    f = tmp_path / "package.json"
    f.write_text("{ not valid json")
    assert _parse_package_json(f) is None


def test_parse_pyproject_pep621(tmp_path):
    f = tmp_path / "pyproject.toml"
    f.write_text('[project]\nname = "my-py-package"\n')
    assert _parse_pyproject(f) == "my-py-package"


def test_parse_pyproject_poetry(tmp_path):
    f = tmp_path / "pyproject.toml"
    f.write_text('[tool.poetry]\nname = "poetry-pkg"\n')
    assert _parse_pyproject(f) == "poetry-pkg"


def test_parse_cargo(tmp_path):
    f = tmp_path / "Cargo.toml"
    f.write_text('[package]\nname = "rust-crate"\nversion = "0.1.0"\n')
    assert _parse_cargo(f) == "rust-crate"


def test_parse_gomod(tmp_path):
    f = tmp_path / "go.mod"
    f.write_text("module github.com/user/my-go-mod\n\ngo 1.21\n")
    assert _parse_gomod(f) == "my-go-mod"


def test_parse_pom_direct_artifact_id_with_namespace(tmp_path):
    f = tmp_path / "pom.xml"
    f.write_text(
        """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <parent>
    <groupId>com.example</groupId>
    <artifactId>parent-artifact</artifactId>
    <version>1.0.0</version>
  </parent>
  <groupId>com.example</groupId>
  <artifactId>child-artifact</artifactId>
</project>
"""
    )
    assert _parse_pom(f) == "child-artifact"


def test_parse_pom_missing_or_malformed_artifact_id(tmp_path):
    missing = tmp_path / "missing-pom.xml"
    missing.write_text("<project><modelVersion>4.0.0</modelVersion></project>")
    malformed = tmp_path / "bad-pom.xml"
    malformed.write_text("<project><artifactId>broken")

    assert _parse_pom(missing) is None
    assert _parse_pom(malformed) is None


def test_parse_pom_ignores_non_string_child_tags(tmp_path, monkeypatch):
    class FakeChild:
        tag = object()
        text = "ignored"

    class ArtifactChild:
        tag = "artifactId"
        text = "safe-artifact"

    class FakeTree:
        def getroot(self):
            return [FakeChild(), ArtifactChild()]

    monkeypatch.setattr("mempalace.project_scanner.ET.parse", lambda _path: FakeTree())

    assert _parse_pom(tmp_path / "pom.xml") == "safe-artifact"


def test_parse_gradle_build_reads_sibling_settings(tmp_path):
    (tmp_path / "settings.gradle").write_text('rootProject.name = "settings-name"\n')
    f = tmp_path / "build.gradle"
    f.write_text("plugins { id 'java' }\n")

    assert _parse_gradle(f) == "settings-name"


def test_parse_gradle_kotlin_set_syntax(tmp_path):
    f = tmp_path / "settings.gradle.kts"
    f.write_text('rootProject.name.set("kotlin-settings-name")\n')

    assert _parse_gradle(f) == "kotlin-settings-name"


def test_parse_gradle_falls_back_to_directory_name(tmp_path):
    project = tmp_path / "gradle-dir-name"
    project.mkdir()
    f = project / "build.gradle.kts"
    f.write_text("plugins { java }\n")

    assert _parse_gradle(f) == "gradle-dir-name"


# ── bot filtering ───────────────────────────────────────────────────────


def test_is_bot_catches_github_actions():
    assert _is_bot("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")


def test_is_bot_catches_dependabot():
    assert _is_bot("dependabot[bot]", "dependabot@github.com")


def test_is_bot_catches_pr_bot():
    assert _is_bot("Comfy Org PR Bot", "prbot@example.com")


def test_is_bot_does_not_flag_github_privacy_email():
    # Real humans use ...@users.noreply.github.com when privacy is enabled.
    # Must NOT be filtered.
    assert not _is_bot("Igor Lins e Silva", "123456+igorls@users.noreply.github.com")


def test_is_bot_does_not_flag_robot_person_name():
    # "Robot" as a surname should not trigger the \bbot$ pattern
    # since \b requires a boundary before 'bot'.
    assert not _is_bot("Sarah Robot", "sarah@example.com")


def test_looks_like_real_name_accepts_human():
    assert _looks_like_real_name("Igor Lins e Silva")
    assert _looks_like_real_name("Jane Doe")


def test_looks_like_real_name_rejects_handles():
    assert not _looks_like_real_name("666ghj")
    assert not _looks_like_real_name("comfyanonymous")
    assert not _looks_like_real_name("bensig")
    assert not _looks_like_real_name("")
    assert not _looks_like_real_name("no_spaces_handle")


# ── union-find dedup ────────────────────────────────────────────────────


def test_unionfind_merges_shared_email():
    commits = [
        ("Milla J", "shared@example.com", "repo1"),
        ("MSL", "shared@example.com", "repo1"),
        ("Milla J", "other@example.com", "repo1"),
    ]
    people = _dedupe_people(commits)
    # All three commits collapse into one "Milla J" person (MSL is filtered
    # as display name because it lacks a space but its commits still count).
    assert "Milla J" in people
    assert people["Milla J"].total_commits == 3
    assert "MSL" not in people


def test_unionfind_keeps_distinct_people_separate():
    commits = [
        ("Alice Example", "alice@example.com", "r"),
        ("Bob Sample", "bob@sample.org", "r"),
    ]
    people = _dedupe_people(commits)
    assert "Alice Example" in people
    assert "Bob Sample" in people


def test_unionfind_merges_shared_name():
    """Same display name, two different emails, same person."""
    commits = [
        ("Jane Doe", "jane@work.com", "r"),
        ("Jane Doe", "jane@personal.com", "r"),
    ]
    people = _dedupe_people(commits)
    assert people["Jane Doe"].total_commits == 2
    assert len(people["Jane Doe"].emails) == 2


# ── project_info / person_info ─────────────────────────────────────────


def test_project_info_confidence_is_mine():
    p = ProjectInfo(name="x", repo_root=Path("."), is_mine=True)
    assert p.confidence == 0.99


def test_project_info_confidence_no_git():
    p = ProjectInfo(name="x", repo_root=Path("."), has_git=False, manifest="package.json")
    assert p.confidence > 0.8


def test_person_info_signal_pluralization():
    p = PersonInfo(name="x", total_commits=1, repos={"a"})
    assert "1 commit across 1 repo" == p.to_signal()
    p2 = PersonInfo(name="y", total_commits=5, repos={"a", "b"})
    assert "5 commits across 2 repos" == p2.to_signal()


# ── find_git_repos ──────────────────────────────────────────────────────


def test_find_git_repos_detects_root_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    repos = find_git_repos(tmp_path)
    assert tmp_path in repos


def test_find_git_repos_detects_nested(tmp_path):
    sub = tmp_path / "subproject"
    sub.mkdir()
    (sub / ".git").mkdir()
    repos = find_git_repos(tmp_path)
    assert sub in repos


def test_find_git_repos_skips_nested_inside_repo(tmp_path):
    """If root is a repo, nested repos are still discovered as separate roots."""
    (tmp_path / ".git").mkdir()
    deep = tmp_path / "a" / "b" / "nested-repo"
    deep.mkdir(parents=True)
    (deep / ".git").mkdir()
    repos = find_git_repos(tmp_path)
    assert tmp_path in repos
    assert deep in repos


def test_find_git_repos_detects_git_file_markers(tmp_path):
    (tmp_path / ".git").write_text(_gitdir_marker(tmp_path.parent / "root.git"))
    sub = tmp_path / "subproject"
    sub.mkdir()
    (sub / ".git").write_text(_gitdir_marker(tmp_path.parent / "sub.git"))
    repos = find_git_repos(tmp_path)
    assert tmp_path in repos
    assert sub in repos


def test_find_git_repos_empty_dir(tmp_path):
    assert find_git_repos(tmp_path) == []


# ── git subprocess decoding ─────────────────────────────────────────────


def test_run_git_decodes_utf8_regardless_of_locale(monkeypatch):
    """git emits UTF-8; decoding must not depend on the locale codepage.

    With bare text=True, Python decodes the pipe with the ANSI codepage on
    Windows (e.g. cp1254 on Turkish systems). A name like "Gürkan ŞANLI"
    ("Ş" = 0xc5 0x9e; 0x9e is undefined in cp1254) crashed the stdout
    reader thread and left stdout=None, aborting `mempalace init`.
    """
    captured = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="ok\n")

    monkeypatch.setattr("mempalace.project_scanner.subprocess.run", fake_run)
    assert _run_git(Path("."), "config", "user.name") == "ok\n"
    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"


def test_run_git_returns_empty_string_when_stdout_is_none(monkeypatch):
    """A missing stdout must surface as "" — callers chain .strip() on it."""
    monkeypatch.setattr(
        "mempalace.project_scanner.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=None),
    )
    assert _run_git(Path("."), "config", "user.name") == ""


def test_global_git_identity_decodes_utf8_regardless_of_locale(monkeypatch):
    captured = []

    def fake_run(cmd, **kwargs):
        captured.append(kwargs)
        stdout = "Gürkan ŞANLI\n" if "user.name" in cmd else "gurkan@example.com\n"
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr("mempalace.project_scanner.subprocess.run", fake_run)
    assert _global_git_identity() == ("Gürkan ŞANLI", "gurkan@example.com")
    assert all(k["encoding"] == "utf-8" and k["errors"] == "replace" for k in captured)


# ── scan ────────────────────────────────────────────────────────────────


def _require_git() -> None:
    if GIT_EXECUTABLE is None:
        pytest.skip("git executable not available")


def _git_test_env(name: str, email: str) -> dict[str, str]:
    env = {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }
    for key in GIT_ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def _git(*args: str) -> list[str]:
    _require_git()
    assert GIT_EXECUTABLE is not None
    return [GIT_EXECUTABLE, *args]


def _git_commit(
    path: Path, filename: str, content: str, message: str, name: str, email: str
) -> None:
    _require_git()
    env = _git_test_env(name, email)
    (path / filename).write_text(content)
    subprocess.run(_git("add", filename), cwd=path, check=True, env=env)
    subprocess.run(_git("commit", "-q", "-m", message), cwd=path, check=True, env=env)


def _init_git_repo(path: Path, name: str = "Jane Doe", email: str = "jane@example.com"):
    """Helper: init a git repo with one commit."""
    _require_git()
    subprocess.run(_git("init", "-q"), cwd=path, check=True)
    subprocess.run(_git("config", "user.name", name), cwd=path, check=True)
    subprocess.run(_git("config", "user.email", email), cwd=path, check=True)
    subprocess.run(_git("config", "commit.gpgsign", "false"), cwd=path, check=True)
    _git_commit(path, "README.md", "hello", "initial", name, email)


def test_scan_project_from_package_json(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "my-app"}))
    _init_git_repo(tmp_path)
    projects, people = scan(tmp_path)
    assert len(projects) == 1
    assert projects[0].name == "my-app"
    assert projects[0].is_mine is True


def test_scan_project_from_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "pyproj"\n')
    _init_git_repo(tmp_path)
    projects, _ = scan(tmp_path)
    assert any(p.name == "pyproj" for p in projects)


def test_scan_project_from_maven_pom(tmp_path):
    (tmp_path / "pom.xml").write_text(
        """<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.example</groupId>
  <artifactId>maven-app</artifactId>
</project>
"""
    )
    _init_git_repo(tmp_path)
    projects, _ = scan(tmp_path)

    assert projects[0].name == "maven-app"
    assert projects[0].manifest == "pom.xml"


def test_scan_project_from_gradle_settings_without_git(tmp_path):
    (tmp_path / "settings.gradle.kts").write_text('rootProject.name = "gradle-root"\n')
    (tmp_path / "build.gradle.kts").write_text("plugins { java }\n")
    projects, people = scan(tmp_path)

    assert len(projects) == 1
    assert projects[0].name == "gradle-root"
    assert projects[0].manifest == "settings.gradle.kts"
    assert projects[0].has_git is False
    assert people == []


def test_scan_gradle_subproject_without_git_keeps_manifest_dir(tmp_path):
    (tmp_path / "settings.gradle").write_text('rootProject.name = "gradle-root"\n')
    app = tmp_path / "app"
    app.mkdir()
    (app / "build.gradle").write_text("plugins { id 'java' }\n")

    projects, _ = scan(tmp_path)
    by_name = {p.name: p for p in projects}

    assert by_name["gradle-root"].repo_root == tmp_path
    assert by_name["app"].manifest == "build.gradle"
    assert by_name["app"].repo_root == app


def test_scan_includes_java_subprojects_inside_mixed_git_repo(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "web-root"}))
    service = tmp_path / "service"
    service.mkdir()
    (service / "pom.xml").write_text(
        """<project>
  <modelVersion>4.0.0</modelVersion>
  <artifactId>java-service</artifactId>
</project>
"""
    )
    worker = tmp_path / "worker"
    worker.mkdir()
    (worker / "build.gradle.kts").write_text("plugins { java }\n")
    _init_git_repo(tmp_path)

    projects, _ = scan(tmp_path)
    by_name = {p.name: p for p in projects}

    assert by_name["web-root"].manifest == "package.json"
    assert by_name["java-service"].manifest == "pom.xml"
    assert by_name["java-service"].repo_root == service
    assert by_name["worker"].manifest == "build.gradle.kts"
    assert by_name["worker"].repo_root == worker


def test_scan_git_repo_without_root_manifest_keeps_java_subproject_dir(tmp_path):
    service = tmp_path / "service"
    service.mkdir()
    (service / "pom.xml").write_text(
        """<project>
  <modelVersion>4.0.0</modelVersion>
  <artifactId>java-service</artifactId>
</project>
"""
    )
    _init_git_repo(tmp_path)

    projects, _ = scan(tmp_path)
    by_name = {p.name: p for p in projects}

    assert by_name[tmp_path.name].manifest is None
    assert by_name[tmp_path.name].repo_root == tmp_path
    assert by_name["java-service"].manifest == "pom.xml"
    assert by_name["java-service"].repo_root == service


def test_scan_prefers_root_manifest_with_explicit_priority(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "package-name"}))
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "pyproject-name"\n')
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "package.json").write_text(json.dumps({"name": "nested-name"}))
    _init_git_repo(tmp_path)
    projects, _ = scan(tmp_path)
    assert projects[0].name == "pyproject-name"


def test_scan_fallback_to_dir_name_when_no_manifest(tmp_path):
    repo = tmp_path / "my-repo-name"
    repo.mkdir()
    _init_git_repo(repo)
    projects, _ = scan(tmp_path)
    assert any(p.name == "my-repo-name" for p in projects)


def test_scan_manifest_only_no_git(tmp_path):
    """A dir with a manifest but no git still produces a project."""
    (tmp_path / "package.json").write_text(json.dumps({"name": "manifest-only"}))
    projects, people = scan(tmp_path)
    assert len(projects) == 1
    assert projects[0].name == "manifest-only"
    assert projects[0].has_git is False
    assert people == []


def test_collect_manifest_names_stops_at_git_file_boundary(tmp_path):
    (tmp_path / ".git").write_text(_gitdir_marker(tmp_path.parent / "root.git"))
    (tmp_path / "package.json").write_text(json.dumps({"name": "root-name"}))
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".git").write_text(_gitdir_marker(tmp_path.parent / "nested.git"))
    (nested / "package.json").write_text(json.dumps({"name": "nested-name"}))
    manifests = _collect_manifest_names(tmp_path)
    assert [name for _file, name, _dir in manifests] == ["root-name"]


def test_scan_excludes_bot_commits_from_totals(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "my-app"}))
    _init_git_repo(tmp_path, name="Jane Doe", email="jane@example.com")
    _git_commit(
        tmp_path,
        "bot.txt",
        "generated",
        "bot update",
        "github-actions[bot]",
        "41898282+github-actions[bot]@users.noreply.github.com",
    )
    projects, people = scan(tmp_path)
    assert projects[0].total_commits == 1
    assert projects[0].user_commits == 1
    assert [person.name for person in people] == ["Jane Doe"]


def test_git_user_identity_preserves_non_ascii_name(tmp_path):
    """Regression: reading `git config user.name` crashed on cp1254 locales."""
    _init_git_repo(tmp_path, name="Gürkan ŞANLI", email="gurkan@example.com")
    assert _git_user_identity(tmp_path) == ("Gürkan ŞANLI", "gurkan@example.com")


def test_scan_preserves_non_ascii_git_identity(tmp_path):
    """End-to-end: a non-ASCII identity survives both git subprocess paths.

    Exercises `git config user.name` (identity) and `git log --format=%aN|%aE`
    (authors) through a real git repo. On a non-UTF-8 Windows codepage the
    unfixed code either crashed outright (cp1254) or mojibake'd the name
    (cp1252), so the equality below catches both failure modes.
    """
    (tmp_path / "package.json").write_text(json.dumps({"name": "utf8-app"}))
    _init_git_repo(tmp_path, name="Gürkan ŞANLI", email="gurkan@example.com")
    projects, people = scan(tmp_path)
    assert [person.name for person in people] == ["Gürkan ŞANLI"]
    assert projects[0].total_commits == 1


def test_scan_empty_dir(tmp_path):
    projects, people = scan(tmp_path)
    assert projects == []
    assert people == []


def test_scan_returns_empty_for_nonexistent(tmp_path):
    missing = tmp_path / "does-not-exist"
    projects, people = scan(missing)
    assert projects == []
    assert people == []


# ── to_detected_dict ────────────────────────────────────────────────────


def test_to_detected_dict_shape():
    projects = [ProjectInfo(name="p", repo_root=Path("."), is_mine=True, manifest="package.json")]
    people = [PersonInfo(name="Jane Doe", total_commits=5, repos={"r"})]
    d = to_detected_dict(projects, people)
    # ``topics`` is the LLM-refine bucket for cross-wing tunnel signal —
    # always present even when empty so callers can rely on the shape.
    assert set(d.keys()) == {"people", "projects", "topics", "uncertain"}
    assert d["projects"][0]["name"] == "p"
    assert d["projects"][0]["type"] == "project"
    assert d["people"][0]["name"] == "Jane Doe"
    assert d["people"][0]["type"] == "person"
    assert d["topics"] == []
    assert d["uncertain"] == []


# ── merge ───────────────────────────────────────────────────────────────


def test_merge_primary_wins_case_insensitive():
    primary = {
        "people": [],
        "projects": [
            {
                "name": "mempalace",
                "type": "project",
                "confidence": 0.99,
                "frequency": 10,
                "signals": ["pyproject.toml"],
            }
        ],
        "uncertain": [],
    }
    secondary = {
        "people": [],
        "projects": [],
        "uncertain": [
            {
                "name": "MemPalace",
                "type": "uncertain",
                "confidence": 0.4,
                "frequency": 6,
                "signals": ["regex"],
            }
        ],
    }
    merged = _merge_detected(primary, secondary)
    # `MemPalace` (uncertain) is deduped against `mempalace` (project) case-insensitively
    assert len(merged["projects"]) == 1
    assert len(merged["uncertain"]) == 0


def test_merge_drops_secondary_uncertain_when_requested():
    primary = {"people": [], "projects": [], "uncertain": []}
    secondary = {
        "people": [],
        "projects": [],
        "uncertain": [
            {"name": "Foo", "type": "uncertain", "confidence": 0.4, "frequency": 3, "signals": []}
        ],
    }
    merged = _merge_detected(primary, secondary, drop_secondary_uncertain=True)
    assert merged["uncertain"] == []


def test_merge_keeps_distinct_names():
    primary = {
        "people": [
            {
                "name": "Alice Smith",
                "type": "person",
                "confidence": 0.9,
                "frequency": 10,
                "signals": [],
            }
        ],
        "projects": [],
        "uncertain": [],
    }
    secondary = {
        "people": [
            {
                "name": "Bob Jones",
                "type": "person",
                "confidence": 0.7,
                "frequency": 3,
                "signals": [],
            }
        ],
        "projects": [],
        "uncertain": [],
    }
    merged = _merge_detected(primary, secondary)
    assert len(merged["people"]) == 2


# ── discover_entities ──────────────────────────────────────────────────


def test_discover_entities_falls_back_to_prose_when_no_git(tmp_path):
    """If no manifests or git, regex detector on prose is the only source."""
    notes = tmp_path / "notes.md"
    notes.write_text(
        "Riley said hello. Riley asked about it. Riley laughed. "
        "Hey Riley, thanks for the help. Riley pushed the change. "
        "Riley decided to go."
    )
    d = discover_entities(str(tmp_path))
    # Prose-only fallback kicks in — Riley appears with person signals
    all_names = [e["name"] for cat in d.values() for e in cat]
    assert "Riley" in all_names


def test_discover_entities_prefers_real_signal_over_prose(tmp_path):
    """When manifest exists, its name wins even if prose has noisy candidates."""
    (tmp_path / "package.json").write_text(json.dumps({"name": "realproj"}))
    _init_git_repo(tmp_path)
    (tmp_path / "doc.md").write_text(
        "Something. Another. Whatever. Context. Context. Context. Context. "
        "realproj. realproj. realproj. realproj."
    )
    d = discover_entities(str(tmp_path))
    proj_names = [e["name"] for e in d["projects"]]
    assert "realproj" in proj_names


def test_discover_entities_keeps_uncertain_for_llm_when_real_signal(tmp_path):
    """With --llm, regex-uncertain prose candidates should reach refinement."""
    (tmp_path / "package.json").write_text(json.dumps({"name": "realproj"}))
    _init_git_repo(tmp_path)
    (tmp_path / "doc.md").write_text("Noise appeared. Noise repeated. Noise again.")

    class FakeProvider:
        def __init__(self):
            self.prompts = []

        def classify(self, _system, user, json_mode=True):
            self.prompts.append(user)
            return SimpleNamespace(
                text='{"classifications": [{"name": "Noise", "label": "COMMON_WORD"}]}'
            )

    provider = FakeProvider()
    d = discover_entities(str(tmp_path), llm_provider=provider, show_progress=False)

    assert len(provider.prompts) == 1
    assert "Noise" in provider.prompts[0]
    assert "Noise" not in [e["name"] for cat in d.values() for e in cat]


def test_discover_entities_keeps_llm_only_project_uncertain_when_real_signal(tmp_path):
    """Repo roots should not auto-promote LLM-only tools/topics into projects."""
    (tmp_path / "package.json").write_text(json.dumps({"name": "realproj"}))
    _init_git_repo(tmp_path)
    (tmp_path / "doc.md").write_text("Terraform shipped. Terraform changed. Terraform runs.")

    class FakeProvider:
        def classify(self, _system, _user, json_mode=True):
            return SimpleNamespace(
                text='{"classifications": [{"name": "Terraform", "label": "PROJECT"}]}'
            )

    d = discover_entities(str(tmp_path), llm_provider=FakeProvider(), show_progress=False)

    assert "realproj" in [e["name"] for e in d["projects"]]
    assert "Terraform" not in [e["name"] for e in d["projects"]]
    assert "Terraform" in [e["name"] for e in d["uncertain"]]


def test_discover_entities_collapses_case_variants_between_manifest_and_convo(tmp_path):
    """A project named `myproj` in a manifest and `MyProj` as a Claude Code
    cwd must collapse into one entry. Matches the case-insensitive dedup
    used by `_merge_detected` and `miner.add_to_known_entities`."""
    root = tmp_path / "projects_root"
    root.mkdir()

    # Entry 1: a git+manifest project named lowercase `myproj`
    repo = root / "-home-u-src-myproj"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "myproj"}))
    _init_git_repo(repo)

    # Entry 2: same root ALSO looks like a Claude Code `.claude/projects/` dir;
    # the convo_scanner inside will resolve `cwd` to `/home/u/src/MyProj`
    # (CamelCase variant of the same project).
    session = repo / "abc.jsonl"
    session.write_text(json.dumps({"type": "user", "cwd": "/home/u/src/MyProj"}) + "\n")

    d = discover_entities(str(root))

    project_names = [e["name"] for e in d["projects"]]
    # One entry, not two. First-seen casing ("myproj" from the manifest scan)
    # is the winner since it was seeded first.
    assert len(project_names) == 1
    assert project_names[0].lower() == "myproj"


# ── programming words are not the user's projects (#348) ───────────────


def _write_tree(root: Path, files: dict) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _found_names(root: Path) -> set:
    detected = discover_entities(str(root))
    return {e["name"] for entries in detected.values() for e in entries}


RUST_SOURCE = """use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// Files that Harbor has indexed.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CodeMap { files: Vec<String>, index: HashMap<String, Vec<String>> }

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Entry { path: String, tags: Vec<String>, seen: HashMap<String, u8> }

#[derive(Clone, Serialize, Deserialize)]
pub struct Page { map: HashMap<String, u8> }

impl CodeMap { fn new() -> CodeMap { CodeMap { files: Vec::new() } } }
"""
STACK_README = (
    "Built with Rust, React and Tauri. Needs React-18, Tauri-2.0 and Rust-1.80.\n"
    "Rust does the scanning. React draws the window. Tauri glues both.\n"
    "We ship Harbor next. Harbor v2 is the back end. Deploy Harbor first.\n"
)


def test_discover_entities_drops_types_that_only_code_uses(tmp_path):
    _write_tree(
        tmp_path,
        {
            "main.rs": RUST_SOURCE,
            "README.md": "Harbor maps a code base. Harbor is fast. Try Harbor.\n",
        },
    )

    names = _found_names(tmp_path)

    assert names.isdisjoint({"String", "Vec", "HashMap", "Clone", "Serialize", "Deserialize"})
    # Harbor is written about; CodeMap is a type this folder defines itself.
    assert {"Harbor", "CodeMap"} <= names


def test_discover_entities_drops_declared_dependencies_and_languages(tmp_path):
    _write_tree(
        tmp_path,
        {
            "README.md": STACK_README,
            "package.json": json.dumps({"name": "desk", "dependencies": {"react": "^18"}}),
            "src-tauri/Cargo.toml": '[package]\nname = "desk"\n[dependencies]\ntauri = "2"\n',
        },
    )

    assert _found_names(tmp_path) == {"desk", "Harbor"}


DEPENDS_ON_TAURI = '[package]\nname = "app"\n[dependencies]\ntauri = "2"\n'


@pytest.mark.parametrize(
    "files",
    [
        {"crates/tauri/Cargo.toml": '[package]\nname = "tauri"\n', "Cargo.toml": DEPENDS_ON_TAURI},
        {
            "core/package.json": json.dumps({"name": "@tauri/core"}),
            "package.json": json.dumps({"name": "app", "dependencies": {"@tauri/ui": "2"}}),
        },
        # Not from a registry: the dependency may be the user's own code.
        {"Cargo.toml": DEPENDS_ON_TAURI.replace('"2"', '{ path = "../tauri" }')},
        {"package.json": json.dumps({"name": "app", "dependencies": {"tauri": "workspace:*"}})},
        {"pyproject.toml": '[project]\nname = "app"\ndependencies = ["tauri @ file:///t"]\n'},
        # The same, with a plain version in another table or manifest.
        {"Cargo.toml": DEPENDS_ON_TAURI + '[patch.crates-io]\ntauri = { path = "../tauri" }\n'},
        {
            "Cargo.toml": '[workspace.dependencies]\ntauri = { path = "t", version = "2" }\n',
            "app/Cargo.toml": DEPENDS_ON_TAURI,
        },
        {
            "pyproject.toml": '[project]\nname = "app"\ndependencies = ["Tau_ri"]\n'
            "[tool.uv.sources]\ntau-ri = { workspace = true }\n"
        },
    ],
)
def test_discover_entities_keeps_own_project_named_like_a_dependency(tmp_path, files):
    _write_tree(tmp_path, {**files, "README.md": STACK_README})

    assert "tauri" in {name.lower() for name in _found_names(tmp_path)}


def test_discover_entities_keeps_a_project_named_after_its_folder(tmp_path):
    root = tmp_path / "Rust"
    _write_tree(root, {"README.md": STACK_README})

    assert "Rust" in _found_names(root)


def test_discover_entities_keeps_a_confirmed_project(tmp_path, monkeypatch):
    from mempalace import miner

    monkeypatch.setattr(miner, "_ENTITY_REGISTRY_PATH", str(tmp_path / "known_entities.json"))
    root = tmp_path / "notes"
    _write_tree(root, {"README.md": STACK_README})
    assert "Rust" not in _found_names(root)

    miner.add_to_known_entities({"people": [], "projects": ["Rust"]})

    assert "Rust" in _found_names(root)


def test_discover_entities_keeps_a_person_named_like_a_dependency(tmp_path):
    _write_tree(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "app"\ndependencies = ["dana>=13"]\n',
            "notes.md": "Ask Dana. Dana said she knows. Dana wrote it, she did.\n",
        },
    )

    assert [e["name"] for e in discover_entities(str(tmp_path))["people"]] == ["Dana"]


def test_discover_entities_leaves_technology_words_to_the_llm(tmp_path):
    """The model files them as topics, which link wings to each other."""
    _write_tree(
        tmp_path,
        {
            "README.md": STACK_README,
            "package.json": json.dumps({"name": "desk", "dependencies": {"react": "^18"}}),
        },
    )

    class FakeProvider:
        def classify(self, _system, _user, json_mode=True):
            return SimpleNamespace(
                text='{"classifications": [{"name": "React", "label": "TOPIC"},'
                ' {"name": "Rust", "label": "TOPIC"}]}'
            )

    d = discover_entities(str(tmp_path), llm_provider=FakeProvider(), show_progress=False)

    assert {e["name"] for e in d["topics"]} == {"React", "Rust"}


def test_registry_dependencies_reads_every_supported_manifest(tmp_path):
    _write_tree(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "name": "@acme/shop",
                    "dependencies": {
                        "@angular/core": "17",
                        "@acme/ui": "1.0",
                        "lib-a": "github:me/lib-a",
                        "socket.io": "npm:socket.io@4",
                    },
                    "devDependencies": {"vite": "~5", "lodash": "patch:lodash@npm%3A4#p"},
                }
            ),
            "Cargo.toml": '[workspace.dependencies]\nserde = { version = "1" }\n'
            '[target."cfg(unix)".dependencies]\nnix = "0.29"\n'
            '[dev-dependencies]\nlocal = { git = "https://example.com/local" }\n',
            "pyproject.toml": '[project]\nname = "x"\ndependencies = ["Django>=5", "mine", "torch"]\n'
            "[project.optional-dependencies]\nweb = [\"flask[async]>=3 ; python_version > '3'\"]\n"
            '[dependency-groups]\ndev = ["pytest", {include-group = "web"}]\n'
            '[tool.poetry.dependencies]\npython = "^3.12"\ncelery = "*"\n'
            '[tool.poetry.group.dev.dependencies]\nblack = "24"\n'
            '[tool.uv.sources]\nmine = { path = "../mine" }\ntorch = { index = "cpu" }\n',
            "broken/package.json": '{"dependencies": ["react"]}',
        },
    )

    own, dependencies, paths = _folder_terms(tmp_path)

    assert {"acme", "shop", "x"} <= own
    assert paths == {"package", "cargo", "pyproject", "broken"}
    assert dependencies == {
        *("angular", "socketio", "vite", "lodash", "serde", "nix"),
        *("django", "flask", "pytest", "python", "celery", "black", "torch"),
    }


@pytest.mark.parametrize(
    "files",
    [
        {
            "main.py": "from harbor.core import Harbor\nHarbor()\nHarbor()\n",
            "harbor/core.py": "# padding\n" * 600 + "class Harbor:\n    pass\n",
        },
        {
            "package.json": json.dumps({"name": "web"}),
            "main.js": "import Harbor from './Harbor.js';\nnew Harbor();\nHarbor.start();\n",
            "Harbor.js": "// padding\n" * 600 + "export default class Harbor {}\n",
        },
        {
            "package.json": json.dumps({"name": "web"}),
            "App.js": "<h1>Welcome to Harbor</h1><p>Deploy Harbor v2</p><p>Install Harbor-2.0</p>\n",
        },
    ],
    ids=["local-package", "relative-import", "jsx-text"],
)
def test_discover_entities_keeps_a_project_found_only_in_code(tmp_path, files):
    _write_tree(tmp_path, files)

    assert "Harbor" in {e["name"] for e in discover_entities(str(tmp_path))["projects"]}


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("package.json", b"[]"),
        ("package.json", b'{"version": ' + b"9" * 5000 + b"}"),
        ("pyproject.toml", b'name = "\xff"\n'),
        pytest.param("package.json", b"[" * 200_000, id="deep json"),
        pytest.param("pyproject.toml", b"a = " + b"[" * 20_000, id="deep toml"),
        ("pyproject.toml", b"project = 1\ntool = 1\n"),
        ("pyproject.toml", b"[tool]\npoetry = 1\n"),
        ("Cargo.toml", b"package = 1\n"),
        ("pom.xml", b'<?xml version="1.0" encoding="utf-99"?><project/>'),
        ("pom.xml", b'<?xml version="1.0" encoding="shift_jis"?><project>\x83\x65</project>'),
    ],
)
def test_discover_entities_survives_an_unreadable_manifest_outside_a_repo(
    tmp_path, filename, content
):
    _write_tree(tmp_path, {"app/package.json": json.dumps({"name": "app"}), "README.md": "Hi.\n"})
    _init_git_repo(tmp_path / "app")
    (tmp_path / "loose").mkdir()
    (tmp_path / "loose" / filename).write_bytes(content)

    assert "app" in _found_names(tmp_path)


# ── _UnionFind basics ──────────────────────────────────────────────────


def test_unionfind_find_creates_singleton():
    uf = _UnionFind()
    assert uf.find("x") == "x"


def test_unionfind_union_merges():
    uf = _UnionFind()
    uf.union("a", "b")
    assert uf.find("a") == uf.find("b")


def test_unionfind_transitive():
    uf = _UnionFind()
    uf.union("a", "b")
    uf.union("b", "c")
    assert uf.find("a") == uf.find("c")
