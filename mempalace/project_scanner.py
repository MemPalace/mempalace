"""
project_scanner.py — Detect projects and people from real signal.

For a codebase with build manifests or git history, this beats regex-based
entity detection by a wide margin: the project's own name is already written
down in package.json / pyproject.toml / Cargo.toml / go.mod / pom.xml /
Gradle manifests, and the people who worked on it are in `git log`.

This module is used as the primary signal in `mempalace init`. The regex
detector in entity_detector.py stays as a fallback for prose-only folders
(notes, research, writing).

Public:
    scan(root) -> (projects, people)
    to_detected_dict(projects, people) -> {people: [...], projects: [...], uncertain: []}
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import paths

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    try:
        import tomli as tomllib  # Python 3.9/3.10 backport
    except ImportError:
        tomllib = None  # type: ignore


SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".next",
    "coverage",
    ".terraform",
    "vendor",
    "target",
    paths.DIRNAME,
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}

MAX_DEPTH = 6
MAX_COMMITS_PER_REPO = 1000
GIT_TIMEOUT = 10


# ==================== DATACLASSES ====================


@dataclass
class ProjectInfo:
    name: str
    repo_root: Path
    manifest: Optional[str] = None
    has_git: bool = False
    total_commits: int = 0
    user_commits: int = 0
    is_mine: bool = False

    @property
    def confidence(self) -> float:
        if self.is_mine:
            return 0.99
        if self.has_git and self.total_commits > 0:
            return 0.7
        return 0.85  # manifest-only, no git

    def to_signal(self) -> str:
        parts: list[str] = []
        if self.manifest:
            parts.append(self.manifest)
        if self.has_git:
            if self.is_mine and self.user_commits:
                parts.append(f"{self.user_commits} of your commits")
            elif self.user_commits:
                parts.append(f"{self.user_commits}/{self.total_commits} yours")
            else:
                parts.append(f"{self.total_commits} commits (none by you)")
        return ", ".join(parts) or "repo"


@dataclass
class PersonInfo:
    name: str
    total_commits: int = 0
    emails: set[str] = field(default_factory=set)
    repos: set[str] = field(default_factory=set)

    @property
    def confidence(self) -> float:
        if self.total_commits >= 100 or len(self.repos) >= 3:
            return 0.99
        if self.total_commits >= 20:
            return 0.85
        return 0.65

    def to_signal(self) -> str:
        r = len(self.repos)
        return f"{self.total_commits} commit{'s' if self.total_commits != 1 else ''} across {r} repo{'s' if r != 1 else ''}"


# ==================== MANIFEST PARSING ====================


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _read_package_json(path: Path) -> dict:
    try:
        return _as_dict(json.loads(path.read_text(encoding="utf-8", errors="replace")))
    except (ValueError, OSError, RecursionError):
        return {}


def _parse_package_json(path: Path) -> Optional[str]:
    name = _read_package_json(path).get("name")
    return name if isinstance(name, str) and name else None


def _parse_toml(path: Path) -> dict:
    if tomllib is None:
        return {}
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError, RecursionError):  # not TOML, not UTF-8, nested too deep
        return {}


def _parse_pyproject(path: Path) -> Optional[str]:
    data = _parse_toml(path)
    name = _as_dict(data.get("project")).get("name")
    if isinstance(name, str) and name:
        return name
    name = _as_dict(_as_dict(data.get("tool")).get("poetry")).get("name")
    return name if isinstance(name, str) and name else None


def _parse_cargo(path: Path) -> Optional[str]:
    data = _parse_toml(path)
    name = _as_dict(data.get("package")).get("name")
    return name if isinstance(name, str) and name else None


def _parse_gomod(path: Path) -> Optional[str]:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("module "):
                mod = line.split(None, 1)[1].strip()
                return mod.split("/")[-1] or None
    except OSError:
        return None
    return None


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_pom(path: Path) -> Optional[str]:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError, ValueError, LookupError):  # the last two: encoding
        return None
    for child in root:
        if isinstance(child.tag, str) and _xml_local_name(child.tag) == "artifactId":
            name = (child.text or "").strip()
            return name or None
    return None


_GRADLE_ROOT_PROJECT_NAME_PATTERNS = [
    re.compile(r"""(?m)^\s*rootProject\.name\s*=\s*(["'])(?P<name>[^"']+)\1"""),
    re.compile(r"""(?m)^\s*rootProject\.name\.set\(\s*(["'])(?P<name>[^"']+)\1\s*\)"""),
]


def _parse_gradle_root_project_name(path: Path) -> Optional[str]:
    try:
        # Reached two ways: with the walk-vetted manifest path, and from
        # ``_parse_gradle`` with a ``settings.gradle`` sibling it builds next
        # to a vetted ``build.gradle`` — that one no walk ever saw. Opening a
        # FIFO for reading blocks in the kernel until a writer appears;
        # ``is_file()`` stats instead. It goes inside this ``try``, which
        # already absorbs the PermissionError an unsearchable parent raises.
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for pattern in _GRADLE_ROOT_PROJECT_NAME_PATTERNS:
        match = pattern.search(text)
        if match:
            name = match.group("name").strip()
            return name or None
    return None


def _parse_gradle(path: Path) -> Optional[str]:
    if path.name.startswith("build.gradle"):
        for settings_name in ("settings.gradle.kts", "settings.gradle"):
            name = _parse_gradle_root_project_name(path.with_name(settings_name))
            if name:
                return name
    name = _parse_gradle_root_project_name(path)
    if name:
        return name
    return path.parent.name or None


MANIFEST_PRIORITY = {
    "pyproject.toml": 0,
    "package.json": 1,
    "Cargo.toml": 2,
    "go.mod": 3,
    "pom.xml": 4,
    "settings.gradle": 5,
    "settings.gradle.kts": 6,
    "build.gradle": 7,
    "build.gradle.kts": 8,
}
# Sentinel so unknown manifests always sort after the known manifest types above.
UNKNOWN_MANIFEST_PRIORITY = max(MANIFEST_PRIORITY.values()) + 1
MANIFEST_PARSERS = {
    "package.json": _parse_package_json,
    "pyproject.toml": _parse_pyproject,
    "Cargo.toml": _parse_cargo,
    "go.mod": _parse_gomod,
    "pom.xml": _parse_pom,
    "settings.gradle": _parse_gradle,
    "settings.gradle.kts": _parse_gradle,
    "build.gradle": _parse_gradle,
    "build.gradle.kts": _parse_gradle,
}
JAVA_MANIFESTS = {
    "pom.xml",
    "settings.gradle",
    "settings.gradle.kts",
    "build.gradle",
    "build.gradle.kts",
}


# ==================== DEPENDENCIES ====================


def _is_registry_version(spec) -> Optional[bool]:
    """Whether a dependency is fetched from a package registry.

    False for one that comes from a path, a workspace, a git repo or a URL: it
    may be the user's own project. None when ``spec`` does not say, like
    Cargo's ``workspace = true``.
    """
    if isinstance(spec, dict):  # Cargo.toml, Poetry
        if {"path", "file", "git", "url"} & spec.keys():
            return False
        return True if "version" in spec else None
    if not isinstance(spec, str):
        return None
    return spec.startswith(("npm:", "catalog:", "patch:")) or not re.search(r"[:/]", spec)


def _dependency_origins(tables) -> list[tuple[str, Optional[bool]]]:
    return [
        (name, _is_registry_version(spec))
        for table in tables
        for name, spec in _as_dict(table).items()
    ]


def _npm_dependencies(path: Path) -> list[tuple[str, Optional[bool]]]:
    data = _read_package_json(path)
    return _dependency_origins(
        data.get(key) for key in ("dependencies", "devDependencies", "peerDependencies")
    )


def _cargo_dependencies(path: Path) -> list[tuple[str, Optional[bool]]]:
    data = _parse_toml(path)
    sections = [data, data.get("workspace"), *_as_dict(data.get("target")).values()]
    tables = [
        _as_dict(section).get(key)
        for section in sections
        for key in ("dependencies", "dev-dependencies", "build-dependencies")
    ]
    # ``[patch.crates-io]`` swaps a registry crate for a local one.
    return _dependency_origins([*tables, *_as_dict(data.get("patch")).values()])


def _python_dependencies(path: Path) -> list[tuple[str, Optional[bool]]]:
    data = _parse_toml(path)
    project, tool = _as_dict(data.get("project")), _as_dict(data.get("tool"))
    requirement_lists = [
        project.get("dependencies"),
        *_as_dict(project.get("optional-dependencies")).values(),
        *_as_dict(data.get("dependency-groups")).values(),
    ]
    origins = []
    for requirements in requirement_lists:
        for requirement in requirements if isinstance(requirements, list) else ():
            name = re.match(r"\s*([\w.-]+)", requirement) if isinstance(requirement, str) else None
            if name:
                origins.append((name[1], "@" not in requirement))  # "name @ url"

    poetry = _as_dict(tool.get("poetry"))
    groups = [poetry, *_as_dict(poetry.get("group")).values()]
    origins += _dependency_origins(_as_dict(group).get("dependencies") for group in groups)

    # uv keeps the path or git location of a dependency in a table of its own.
    # ``index`` there names another registry.
    for name, source in _as_dict(_as_dict(tool.get("uv")).get("sources")).items():
        for entry in source if isinstance(source, list) else [source]:
            if {"path", "git", "url", "workspace"} & _as_dict(entry).keys():
                origins.append((name, False))
    return origins


DEPENDENCY_PARSERS = {
    "package.json": _npm_dependencies,
    "Cargo.toml": _cargo_dependencies,
    "pyproject.toml": _python_dependencies,
}


def _folder_terms(root: Path) -> tuple[set[str], set[str], set[str]]:
    """Return ``(own project names, dependency names, path names)`` found
    under ``root``, as ``entity_detector.term_key`` keys.

    Own and dependency names come from every manifest. A name that any
    manifest takes from a path, a workspace, a git repo or a URL is not a
    dependency, whatever version another table or manifest gives it. A scoped
    npm package is known by its scope (``@angular/core`` is Angular), except
    for a scope the user publishes under. Path names are those of files,
    without their suffixes, and directories.
    """
    from mempalace.entity_detector import term_key

    own: set[str] = set()
    registry: set[str] = set()
    local: set[str] = set()
    paths: set[str] = set()
    for dirpath, dirs, files in _walk(root):
        paths.update(term_key(entry.split(".")[0]) for entry in (*dirs, *files))
        for fname in files:
            path = dirpath / fname
            # ``isfile`` first: opening a FIFO would block (see
            # ``_collect_manifest_names``).
            if fname not in MANIFEST_PARSERS or not os.path.isfile(path):
                continue
            name = MANIFEST_PARSERS[fname](path)
            if name:
                own.update(term_key(part) for part in (name, *name.split("/")))
            if fname in DEPENDENCY_PARSERS:
                for name, from_registry in DEPENDENCY_PARSERS[fname](path):
                    if from_registry is not None:
                        names = registry if from_registry else local
                        names.add(term_key(name.split("/")[0]))
    return own, registry - local - own, paths


# ==================== GIT HELPERS ====================


def _run_git(cwd: Path, *args: str, timeout: int = GIT_TIMEOUT) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            # git emits UTF-8 on every platform, but bare text=True decodes
            # with the locale codepage (e.g. cp1254 on Turkish Windows), which
            # crashes the stdout reader thread on non-ASCII names ("Ş" is
            # 0xc5 0x9e in UTF-8; 0x9e is undefined in cp1254) and silently
            # leaves r.stdout as None. Decode explicitly; errors="replace"
            # keeps legacy-encoded history from aborting a whole scan.
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return (r.stdout or "") if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_user_identity(repo: Path) -> tuple[str, str]:
    """Return (name, email) for this repo, falling back to global config."""
    name = _run_git(repo, "config", "user.name", timeout=2).strip()
    email = _run_git(repo, "config", "user.email", timeout=2).strip()
    return name, email


def _global_git_identity() -> tuple[str, str]:
    try:
        n = subprocess.run(
            ["git", "config", "--global", "user.name"],
            capture_output=True,
            text=True,
            # Same UTF-8 rationale as _run_git above.
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        ).stdout.strip()
        e = subprocess.run(
            ["git", "config", "--global", "user.email"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        ).stdout.strip()
        return n, e
    except (OSError, subprocess.SubprocessError):
        return "", ""


def _git_authors(repo: Path) -> list[tuple[str, str]]:
    out = _run_git(
        repo,
        "log",
        f"--max-count={MAX_COMMITS_PER_REPO}",
        "--format=%aN|%aE",
    )
    result = []
    for line in out.splitlines():
        if "|" in line:
            name, email = line.split("|", 1)
            result.append((name.strip(), email.strip()))
    return result


# ==================== BOT / NAME FILTERING ====================


_BOT_NAME_PATTERNS = [
    r"\[bot\]",
    r"^dependabot",
    r"^renovate",
    r"^github-actions",
    r"^actions-user",
    r"-bot$",
    r"\bbot$",  # catches "PR Bot", "Release Bot", etc. Not "robot" (no \b)
    r"^bot-",
    r"^snyk",
    r"^greenkeeper",
    r"^semantic-release",
    r"^allcontributors",
    r"-autoroll$",
    r"^auto-format",
    r"^pre-commit-ci",
]
_BOT_EMAIL_PATTERNS = [
    # `@users.noreply.github.com` is GitHub's privacy-protected human email —
    # do NOT filter it. Real bots identify themselves via the display name
    # (usually containing "[bot]"), which is caught by _BOT_NAME_PATTERNS.
    r"bot@",
    r"-bot@",
    r"\[bot\]@",
]

_BOT_RE_NAMES = [re.compile(p) for p in _BOT_NAME_PATTERNS]
_BOT_RE_EMAILS = [re.compile(p) for p in _BOT_EMAIL_PATTERNS]


def _is_bot(name: str, email: str) -> bool:
    ln, le = name.lower(), email.lower()
    return any(rx.search(ln) for rx in _BOT_RE_NAMES) or any(rx.search(le) for rx in _BOT_RE_EMAILS)


def _looks_like_real_name(name: str) -> bool:
    """Heuristic: a human's name has a space and at least two title-cased parts.

    Filters out handles (lowercase, digits, one-token usernames).
    """
    if not name or " " not in name:
        return False
    parts = name.split()
    if len(parts) < 2:
        return False
    # First and last parts must start with an uppercase letter
    return parts[0][:1].isupper() and parts[-1][:1].isupper()


# ==================== DIRECTORY WALK ====================


def _walk(root: Path, max_depth: int = MAX_DEPTH):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        rel = Path(dirpath).relative_to(root)
        depth = 0 if rel == Path(".") else len(rel.parts)
        if depth > max_depth:
            dirs.clear()
            continue
        yield Path(dirpath), dirs, files


def _has_git_marker(path: Path) -> bool:
    git_path = path / ".git"
    return git_path.is_dir() or git_path.is_file()


def _manifest_sort_key(entry: tuple[str, str, Path], repo_root: Path) -> tuple[int, int, str]:
    """Sort manifests by shallowest path first, then known manifest priority,
    then lexicographic path for deterministic tie-breaking.
    """
    manifest_file, _project_name, manifest_dir = entry
    try:
        rel = manifest_dir.relative_to(repo_root)
        depth = len(rel.parts)
        rel_str = rel.as_posix()
    except ValueError:
        depth = MAX_DEPTH + 1
        rel_str = manifest_dir.as_posix()
    return (depth, MANIFEST_PRIORITY.get(manifest_file, UNKNOWN_MANIFEST_PRIORITY), rel_str)


def find_git_repos(root: Path, max_depth: int = MAX_DEPTH) -> list[Path]:
    """Return git repo roots under `root` (including root itself if it's a repo)."""
    root = root.resolve()
    repos: list[Path] = []
    if _has_git_marker(root):
        # Root is a repo — still walk for nested repos (submodules, etc.)
        repos.append(root)
    for dirpath, dirs, _ in _walk(root, max_depth):
        if dirpath == root:
            continue
        if _has_git_marker(dirpath):
            repos.append(dirpath)
            dirs.clear()  # don't descend into this repo's contents from here
    return repos


def _collect_manifest_names(repo_root: Path) -> list[tuple[str, str, Path]]:
    """Return (manifest_filename, project_name, dirpath) within a repo.

    Does not descend into nested git repos.
    """
    found: list[tuple[str, str, Path]] = []
    for dirpath, dirs, files in _walk(repo_root):
        if dirpath != repo_root and _has_git_marker(dirpath):
            dirs.clear()
            continue
        for fname in files:
            parser = MANIFEST_PARSERS.get(fname)
            if not parser:
                continue
            manifest_path = dirpath / fname
            # Every parser below opens the path. A FIFO named
            # ``package.json`` would park that open in the kernel until a
            # writer appears; ``is_file()`` stats instead and never blocks.
            # ``os.path.isfile`` rather than ``Path.is_file``: each parser
            # swallows OSError itself, so the gate must swallow it too — an
            # unsearchable directory used to yield "no name", not a traceback.
            if not os.path.isfile(manifest_path):
                continue
            name = parser(manifest_path)
            if name:
                found.append((fname, name, dirpath))
    return sorted(found, key=lambda entry: _manifest_sort_key(entry, repo_root))


# ==================== MAIN SCAN ====================


class _UnionFind:
    """Minimal union-find for (name, email) identity resolution."""

    def __init__(self) -> None:
        self.parent: dict = {}

    def find(self, x):
        if x not in self.parent:
            self.parent[x] = x
            return x
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _dedupe_people(
    all_commits: list[tuple[str, str, str]],
) -> dict[str, PersonInfo]:
    """Group commits by identity. Two commits are the same person if they
    share a name OR an email. Display name = most frequent non-bot variant.

    ``all_commits`` is a list of (name, email, repo_str) triples from every repo.
    """
    uf = _UnionFind()
    for name, email, _repo in all_commits:
        uf.union(("name", name), ("email", email) if email else ("name", name))

    # Aggregate by component root
    component_commits: dict = {}
    for name, email, repo in all_commits:
        key = uf.find(("name", name))
        entry = component_commits.setdefault(
            key, {"name_counts": {}, "emails": set(), "repos": set(), "total": 0}
        )
        entry["name_counts"][name] = entry["name_counts"].get(name, 0) + 1
        if email:
            entry["emails"].add(email)
        entry["repos"].add(repo)
        entry["total"] += 1

    # Pick display name per component: the most-frequent variant that looks
    # like a real name; fall back to most-frequent overall.
    people: dict[str, PersonInfo] = {}
    for _key, entry in component_commits.items():
        candidates = sorted(entry["name_counts"].items(), key=lambda x: -x[1])
        display = next(
            (n for n, _ in candidates if _looks_like_real_name(n)),
            candidates[0][0],
        )
        if not _looks_like_real_name(display):
            continue  # Skip handles and single-token names
        # If we already have this display (rare — distinct components with the
        # same chosen display), merge into the existing entry.
        existing = people.get(display)
        if existing:
            existing.total_commits += entry["total"]
            existing.emails.update(entry["emails"])
            existing.repos.update(entry["repos"])
        else:
            people[display] = PersonInfo(
                name=display,
                total_commits=entry["total"],
                emails=set(entry["emails"]),
                repos=set(entry["repos"]),
            )
    return people


def scan(root: str | os.PathLike) -> tuple[list[ProjectInfo], list[PersonInfo]]:
    """Scan `root` for projects and people. Returns (projects, people) sorted."""
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        return [], []

    repos = find_git_repos(root_path)

    # Identify current user from first repo's git config, fall back to global
    me_name, me_email = "", ""
    if repos:
        me_name, me_email = _git_user_identity(repos[0])
    if not me_name and not me_email:
        me_name, me_email = _global_git_identity()

    projects: dict[str, ProjectInfo] = {}
    all_commits: list[tuple[str, str, str]] = []

    for repo in repos:
        manifests = _collect_manifest_names(repo)
        root_manifest = next((entry for entry in manifests if entry[2] == repo), None)
        if root_manifest:
            manifest_file, proj_name, _ = root_manifest
        else:
            manifest_file, proj_name = None, repo.name
        extra_manifests = [entry for entry in manifests if entry != root_manifest]

        authors = _git_authors(repo)
        non_bot_authors = [(name, email) for name, email in authors if not _is_bot(name, email)]
        total_commits = len(non_bot_authors)
        user_commits = 0
        author_counts: dict[str, int] = {}
        for name, email in non_bot_authors:
            author_counts[name] = author_counts.get(name, 0) + 1
            all_commits.append((name, email, str(repo)))
            if (me_name and name == me_name) or (me_email and email == me_email):
                user_commits += 1

        is_mine = False
        if user_commits > 0:
            sorted_authors = sorted(author_counts.items(), key=lambda x: -x[1])
            top5 = {n for n, _ in sorted_authors[:5]}
            if me_name and me_name in top5:
                is_mine = True
            elif total_commits and user_commits / total_commits >= 0.10:
                is_mine = True
            elif user_commits >= 20:
                is_mine = True

        proj = ProjectInfo(
            name=proj_name,
            repo_root=repo,
            manifest=manifest_file,
            has_git=True,
            total_commits=total_commits,
            user_commits=user_commits,
            is_mine=is_mine,
        )
        existing = projects.get(proj_name)
        if existing is None or proj.user_commits > existing.user_commits:
            projects[proj_name] = proj

        for extra_manifest, extra_name, extra_dir in extra_manifests:
            if extra_manifest not in JAVA_MANIFESTS:
                continue
            existing = projects.get(extra_name)
            if existing is not None and (
                existing.manifest is not None or existing.repo_root != repo
            ):
                continue
            projects[extra_name] = ProjectInfo(
                name=extra_name,
                repo_root=extra_dir,
                manifest=extra_manifest,
                has_git=True,
                total_commits=total_commits,
                user_commits=user_commits,
                is_mine=is_mine,
            )

    people = _dedupe_people(all_commits)

    # Handle case: root has manifests but no git repo anywhere
    if not repos:
        manifests = _collect_manifest_names(root_path)
        for manifest_file, proj_name, dirpath in manifests:
            if proj_name in projects:
                continue
            projects[proj_name] = ProjectInfo(
                name=proj_name,
                repo_root=dirpath,
                manifest=manifest_file,
                has_git=False,
            )

    project_list = sorted(
        projects.values(),
        key=lambda p: (not p.is_mine, -p.user_commits, -p.total_commits, p.name),
    )
    people_list = sorted(people.values(), key=lambda p: -p.total_commits)

    return project_list, people_list


# ==================== ADAPTER ====================


def to_detected_dict(
    projects: list[ProjectInfo],
    people: list[PersonInfo],
    project_cap: int = 15,
    people_cap: int = 15,
) -> dict:
    """Convert scan results into the dict shape produced by entity_detector.detect_entities."""
    proj_entries = [
        {
            "name": p.name,
            "type": "project",
            "confidence": round(p.confidence, 2),
            "frequency": p.user_commits or p.total_commits,
            "signals": [p.to_signal()],
        }
        for p in projects[:project_cap]
    ]
    people_entries = [
        {
            "name": p.name,
            "type": "person",
            "confidence": round(p.confidence, 2),
            "frequency": p.total_commits,
            "signals": [p.to_signal()],
        }
        for p in people[:people_cap]
    ]
    return {
        "people": people_entries,
        "projects": proj_entries,
        "topics": [],
        "uncertain": [],
    }


# ==================== MERGE WITH REGEX DETECTOR ====================


def _merge_detected(primary: dict, secondary: dict, drop_secondary_uncertain: bool = False) -> dict:
    """Merge two detected dicts. Primary entries win on name conflict.

    Dedup is case-insensitive so "mempalace" (manifest name) absorbs "MemPalace"
    (docs/prose reference) instead of surfacing both.

    If ``drop_secondary_uncertain`` is True, the secondary's uncertain bucket is
    dropped entirely — useful when the primary signal is strong (real repo
    found) and we'd rather not ask the user to adjudicate prose-regex noise.
    """
    seen = {e["name"].lower() for cat in primary.values() for e in cat}
    merged = {k: list(v) for k, v in primary.items()}
    for cat_key in ("people", "projects", "topics", "uncertain"):
        if cat_key == "uncertain" and drop_secondary_uncertain:
            continue
        for e in secondary.get(cat_key, []):
            if e["name"].lower() in seen:
                continue
            merged.setdefault(cat_key, []).append(e)
            seen.add(e["name"].lower())
    return merged


def _code_terms(root: Path, projects: list[ProjectInfo]) -> dict:
    """``detect_entities`` arguments that tell programming words from own projects.

    The user's own names are the ones manifests, repos and the folder itself
    carry, plus the projects confirmed in an earlier ``init``.
    """
    from mempalace.entity_detector import term_key
    from mempalace.miner import _load_known_entities_raw

    own, dependencies, paths = _folder_terms(root)
    names = [root.name, *(_load_known_entities_raw().get("projects") or [])]
    for project in projects:
        names += [project.name, project.repo_root.name]
    own.update(term_key(str(name)) for name in names)
    return {
        "dependencies": frozenset(dependencies),
        "own_names": frozenset(own),
        "paths": frozenset(paths),
    }


def discover_entities(
    project_dir: str | os.PathLike,
    languages: tuple = ("en",),
    prose_file_cap: int = 10,
    project_cap: int = 15,
    people_cap: int = 15,
    llm_provider: object = None,
    show_progress: bool = True,
    corpus_origin: dict | None = None,
) -> dict:
    """Top-level entity discovery: real signals first, prose detection second.

    Returns the same dict shape as ``entity_detector.detect_entities`` so it
    plugs into ``confirm_entities`` unchanged.

    Order of signal preference:
      1. Package manifests (package.json, pyproject.toml, Cargo.toml, go.mod,
         pom.xml, Gradle manifests) → canonical project names
      2. Git commit authors → real people with real commit counts
      3. Claude Code conversation dirs (~/.claude/projects/) → per-session
         project names (pulled from each session's ``cwd`` metadata)
      4. Regex entity detection on prose files → supplementary names only
         mentioned in docs/notes (not code). Without an LLM, the libraries,
         languages and types a code folder uses are left out
      5. Optional LLM refinement pass — reclassifies ambiguous candidates
         using the caller-supplied provider
      6. Optional corpus-origin persona filter — when the corpus is
         identified as AI-dialogue, candidates whose name matches an
         agent_persona_name are moved to an ``agent_personas`` bucket
         instead of being reported as people.

    Passing ``llm_provider`` enables phase-2 refinement. The caller is
    responsible for constructing the provider (``llm_client.get_provider``)
    and confirming availability. Refinement is blocking-interactive:
    progress prints to stderr; Ctrl-C returns partial results.

    Passing ``corpus_origin`` enables corpus-origin persona reclassification.
    The expected shape is the dict written by ``mempalace init`` to
    ``<palace>/.mempalace/origin.json`` (see ``corpus_origin.py``).
    """
    projects, people = scan(project_dir)

    # If the target is a Claude Code conversations root, extract per-project
    # entries from there too. Same ProjectInfo shape, so dedup logic works.
    from mempalace.convo_scanner import is_claude_projects_root, scan_claude_projects

    root_path = Path(project_dir).expanduser().resolve()
    if is_claude_projects_root(root_path):
        convo_projects = scan_claude_projects(root_path)
        # Dedup by name against the git-manifest list, preferring entries
        # with more user_commits as signal strength. Keyed case-insensitively
        # so a `pyproject.toml` name like `mempalace` and a Claude Code
        # `cwd` variant like `MemPalace` collapse into one entry — matches
        # the case-insensitive dedup used in `_merge_detected` and
        # `miner.add_to_known_entities`.
        by_name: dict[str, ProjectInfo] = {p.name.lower(): p for p in projects}
        for cp in convo_projects:
            key = cp.name.lower()
            existing = by_name.get(key)
            if existing is None or cp.user_commits > existing.user_commits:
                by_name[key] = cp
        projects = sorted(
            by_name.values(),
            key=lambda p: (not p.is_mine, -p.user_commits, -p.total_commits, p.name),
        )

    real_signal = to_detected_dict(projects, people, project_cap=project_cap, people_cap=people_cap)

    # Secondary pass: prose-only extraction catches names mentioned in docs
    # that never made a commit (e.g. a stakeholder or family member in notes).
    from mempalace.entity_detector import detect_entities, scan_for_detection

    prose_files = scan_for_detection(str(project_dir), max_files=prose_file_cap)
    # The LLM files frameworks and languages as topics, so it still sees them.
    code_terms = _code_terms(root_path, projects) if prose_files and llm_provider is None else {}
    prose_detected = (
        detect_entities(prose_files, languages=languages, **code_terms)
        if prose_files
        else {"people": [], "projects": [], "topics": [], "uncertain": []}
    )

    # Without LLM refinement, suppress regex "uncertain" noise when real
    # manifest/git signal exists. With LLM refinement enabled, keep those
    # candidates so the model can promote real entities or drop common words.
    has_real_signal = bool(projects) or bool(people)
    merged = _merge_detected(
        real_signal,
        prose_detected,
        drop_secondary_uncertain=has_real_signal and llm_provider is None,
    )

    # Optional LLM refinement pass (when an llm_provider was supplied).
    if llm_provider is not None:
        from mempalace.llm_refine import collect_corpus_text, refine_entities

        corpus = collect_corpus_text(str(project_dir))
        result = refine_entities(
            merged,
            corpus,
            llm_provider,
            show_progress=show_progress,
            allow_project_promotions=not has_real_signal,
            corpus_origin=corpus_origin,
        )
        if show_progress:
            status_bits = []
            if result.cancelled:
                status_bits.append("cancelled")
            if result.reclassified:
                status_bits.append(f"reclassified {result.reclassified}")
            if result.dropped:
                status_bits.append(f"dropped {result.dropped}")
            if result.errors:
                status_bits.append(f"{len(result.errors)} batch error(s)")
            if status_bits:
                import sys as _sys

                print(f"  LLM refine: {', '.join(status_bits)}", file=_sys.stderr)
        merged = result.merged

    # Corpus-origin persona reclassification — applied last so it sweeps
    # candidates contributed by every upstream source (manifests, git authors,
    # prose, LLM refinement). Idempotent: no corpus_origin → exact v3.3.3 shape.
    if corpus_origin is not None:
        from mempalace.entity_detector import _apply_corpus_origin

        merged = _apply_corpus_origin(merged, corpus_origin)

    return merged


# ==================== CLI ====================


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else "."
    projs, ppl = scan(target)
    print(f"=== PROJECTS ({len(projs)}) ===")
    for p in projs[:30]:
        mark = "★" if p.is_mine else " "
        print(f"  {mark} {p.name:35} conf={p.confidence:.2f}  {p.to_signal()}")
    print()
    print(f"=== PEOPLE ({len(ppl)}) ===")
    for p in ppl[:30]:
        print(f"    {p.name:30} conf={p.confidence:.2f}  {p.to_signal()}")
