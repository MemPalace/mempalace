#!/usr/bin/env python3
"""Compute the CI execution plan (inner vs. outer loop + AST-impacted tests).

Stdlib-only (plus ``tools.pipeline.core.ast_index``, which is also stdlib-only),
so the GitHub Actions ``plan`` job runs in seconds before any virtualenv sync.

Policy:
  - Outer loop (``mode=full``): runs on pushes to ``develop``/``main``,
    scheduled nightly runs, ``workflow_dispatch`` (default), PRs targeting
    ``main``, ``train/*`` branches, PRs carrying ``full-ci`` / ``ci:full``,
    or whenever the changed-file diff cannot be computed safely.
  - Inner loop (``mode=fast``): runs on ordinary PRs targeting ``develop`` (or
    stacked feature branches). Uses path gating and ``RepoASTIndex`` reverse
    import traversal to run only impacted tests on Linux 3.13, plus Rust,
    Milvus, or Windows jobs only when relevant files change.
  - Skip (``mode=skip``): pure docs/website/media/workflow-metadata PRs that
    touch no tested files skip the heavy test matrices (``lint`` still runs).
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.pipeline.core.ast_index import RepoASTIndex  # noqa: E402

ALL_LINUX_VERSIONS = ["3.10", "3.11", "3.13"]
FAST_LINUX_VERSIONS = ["3.13"]
ALL_RUST_OSES = ["ubuntu-latest", "windows-latest", "macos-latest"]

FULL_CI_LABELS = frozenset({"full-ci", "ci:full", "ci-full"})

# Production modules with at least this many direct reverse importers act as
# facade hubs (e.g. cli/__init__.py, mcp_server/__init__.py, palace/__init__.py).
# For inner-loop PR speed, edits to a leaf module do not broadcast *through* a
# facade hub into unrelated subsystems; edits inside the hub package itself
# still select the hub's direct test importers.
HUB_REVERSE_IMPORTER_THRESHOLD = 35
MAX_REVERSE_WALK_DEPTH = 2

# Files whose changes modify the CI pipeline itself: always validate the full
# outer-loop matrix (all OSes, Python versions, Rust, and Milvus).
OUTER_LOOP_FILES = frozenset(
    {
        ".github/workflows/ci.yml",
        "scripts/ci_select.py",
    }
)

# Files whose edits can affect almost every test or the CI harness itself.
FULL_PYTHON_ESCALATION_FILES = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        ".pre-commit-config.yaml",
        "tests/conftest.py",
        "tests/coverage_gate.py",
        "mempalace/__init__.py",
        "mempalace/config.py",
        "mempalace/version.py",
    }
)

# Files that are never exercised by pytest, Rust, or Milvus jobs.
PURE_SKIP_FILES = frozenset(
    {
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "ROADMAP.md",
        "SECURITY.md",
        "LICENSE",
        "CODE_OF_CONDUCT.md",
        "CLAUDE.md",
        "AGENTS.md",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".dockerignore",
        "Dockerfile",
        "Dockerfile.gpu",
        "docker-compose.yml",
        "docker-compose.gpu.yml",
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/workflows/deploy-docs.yml",
        ".github/workflows/docker-publish.yml",
        ".github/workflows/publish.yml",
        ".github/workflows/release-native.yml",
        ".github/workflows/bump-plugin-version.yml.disabled",
        "scripts/docker-smoke.sh",
    }
)

PURE_SKIP_PREFIXES = (
    "docs/",
    "landing/",
    "assets/",
    "motion/",
    "examples/",
    ".github/ISSUE_TEMPLATE/",
    ".devcontainer/",
)

# Files inspected by tests/test_readme_claims.py via regex/text parsing rather
# than Python imports.
README_CLAIM_SOURCE_FILES = frozenset(
    {
        "README.md",
        "mempalace/mcp_server/schemas.py",
        "mempalace/mcp_light_server.py",
        "mempalace/cli/parser.py",
        "mempalace/instructions_cli.py",
    }
)

RUST_CORE_FILES = frozenset(
    {
        "Cargo.toml",
        "Cargo.lock",
        "mempalace/backends/rust_exact.py",
        "mempalace/backends/sqlite_exact.py",
        "mempalace/backends/base.py",
        "mempalace/backends/__init__.py",
        "tests/test_rust_exact_backend.py",
        "tests/test_backend_conformance.py",
        "tests/test_sqlite_exact_backend.py",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
    }
)

MILVUS_SHARED_FILES = frozenset(
    {
        "mempalace/backends/base.py",
        "mempalace/backends/__init__.py",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        ".github/coverage-milvus.toml",
    }
)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str = "M"  # Git diff status letter: A, M, D, R, C, ...


@dataclass
class CIPlan:
    mode: str  # "full" | "fast" | "skip"
    reason: str
    run_python: bool
    python_scope: str  # "full" | "impacted" | "none"
    linux_versions: list[str]
    run_windows: bool
    run_macos: bool
    run_rust: bool
    rust_os: list[str]
    run_milvus: bool
    impacted_tests: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    comment_only_files: list[str] = field(default_factory=list)

    def to_github_outputs(self) -> dict[str, str]:
        # GitHub Actions evaluates strategy.matrix expressions even when a
        # job's `if:` skips the job, and rejects empty JSON arrays. Keep the
        # emitted matrix arrays non-empty while gating execution on run_*.
        return {
            "mode": self.mode,
            "reason": self.reason,
            "run_python": _bool_str(self.run_python),
            "python_scope": self.python_scope,
            "linux_versions": json.dumps(self.linux_versions or FAST_LINUX_VERSIONS),
            "run_windows": _bool_str(self.run_windows),
            "run_macos": _bool_str(self.run_macos),
            "run_rust": _bool_str(self.run_rust),
            "rust_os": json.dumps(self.rust_os or ["ubuntu-latest"]),
            "run_milvus": _bool_str(self.run_milvus),
            "impacted_count": str(len(self.impacted_tests)),
            "impacted_tests_json": json.dumps(self.impacted_tests),
        }

    def render_summary(self) -> str:
        lines = [
            "### CI Execution Plan",
            "",
            f"- **Mode:** `{self.mode}` ({self.reason})",
            f"- **Changed files:** {len(self.changed_files)}",
            f"- **Python (`test-linux`):** `{self.python_scope}` on `{', '.join(self.linux_versions) or 'none'}`",
            f"- **Windows (`test-windows`):** `{'run' if self.run_windows else 'skip'}`",
            f"- **macOS (`test-macos`):** `{'run' if self.run_macos else 'skip'}`",
            f"- **Rust (`test-rust`):** `{', '.join(self.rust_os) if self.run_rust else 'skip'}`",
            f"- **Milvus (`test-milvus`):** `{'run' if self.run_milvus else 'skip'}`",
        ]
        if self.comment_only_files:
            shown = ", ".join(f"`{p}`" for p in self.comment_only_files[:10])
            extra = (
                f" (+{len(self.comment_only_files) - 10} more)"
                if len(self.comment_only_files) > 10
                else ""
            )
            lines.append(f"- **Comment/format-only Python edits:** {shown}{extra}")
        if self.python_scope == "impacted":
            lines.append(f"- **Selected impacted test modules ({len(self.impacted_tests)}):**")
            for path in self.impacted_tests[:30]:
                lines.append(f"  - `{path}`")
            if len(self.impacted_tests) > 30:
                lines.append(f"  - *(+{len(self.impacted_tests) - 30} more)*")
        lines.append("")
        return "\n".join(lines)


def _bool_str(value: bool) -> str:
    return "true" if value else "false"


def _norm(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _full_plan(reason: str, changed_files: Optional[list[str]] = None) -> CIPlan:
    return CIPlan(
        mode="full",
        reason=reason,
        run_python=True,
        python_scope="full",
        linux_versions=list(ALL_LINUX_VERSIONS),
        run_windows=True,
        run_macos=True,
        run_rust=True,
        rust_os=list(ALL_RUST_OSES),
        run_milvus=True,
        impacted_tests=[],
        changed_files=list(changed_files or []),
    )


def _is_pure_skip(path: str) -> bool:
    if path in PURE_SKIP_FILES:
        return True
    if path.startswith(PURE_SKIP_PREFIXES):
        return True
    if path.startswith("website/"):
        # website/guide/*.md and website/reference/*.md are checked by
        # tests/test_readme_claims.py; all other website assets/deps are not.
        return not (
            path.endswith(".md")
            and (path.startswith("website/guide/") or path.startswith("website/reference/"))
        )
    return False


def _is_rust_only_path(path: str) -> bool:
    return path.startswith("crates/") or path in {"Cargo.toml", "Cargo.lock"}


def _triggers_rust(path: str) -> bool:
    return path.startswith("crates/") or path in RUST_CORE_FILES


def _triggers_milvus(path: str) -> bool:
    return "milvus" in path.lower() or path in MILVUS_SHARED_FILES


def _triggers_windows_fast(path: str) -> bool:
    low = path.lower()
    return (
        "windows" in low
        or "win32" in low
        or "powershell" in low
        or path == "tests/coverage_gate.py"
        or path.startswith("hooks/")
        or path.startswith(".claude-plugin/hooks/")
    )


def _existing_globs(repo_root: Path, patterns: Iterable[str]) -> set[str]:
    found: set[str] = set()
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return found
    all_tests = [
        p.relative_to(repo_root).as_posix()
        for p in tests_dir.rglob("test_*.py")
        if "benchmarks" not in p.parts
    ]
    for pattern in patterns:
        for rel in all_tests:
            if fnmatch.fnmatch(rel, pattern):
                found.add(rel)
    return found


def _asset_tests_for_path(repo_root: Path, path: str) -> Optional[set[str]]:
    """Map non-Python repository assets to the test files that validate them.

    Returns ``None`` if ``path`` is not a recognized non-Python asset.
    """
    if path == "README.md":
        return _existing_globs(
            repo_root, ("tests/test_readme_claims.py", "tests/test_version_guard.py")
        )
    if path.startswith(("website/guide/", "website/reference/")) and path.endswith(".md"):
        return _existing_globs(repo_root, ("tests/test_readme_claims.py",))
    if path.startswith("hooks/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_*hook*.py",
                "tests/test_claude_plugin_*.py",
                "tests/test_codex_plugin_layout.py",
                "tests/test_no_pr_history.py",
            ),
        )
    if path.startswith("plugins/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_antigravity_*.py",
                "tests/test_audit_skill_wiring.py",
                "tests/test_hermes_integration.py",
            ),
        )
    if path.startswith("integrations/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_antigravity_plugin_manifest.py",
                "tests/test_hermes_integration.py",
                "tests/test_version_guard.py",
                "tests/test_readme_claims.py",
            ),
        )
    if path.startswith("skills/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_audit_skill_wiring.py",
                "tests/test_claude_marketplace_skills.py",
                "tests/test_cursor_plugin_manifest.py",
                "tests/test_antigravity_hooks_install.py",
                "tests/test_antigravity_plugin_manifest.py",
                "tests/test_hooks_cli.py",
                "tests/test_readme_claims.py",
            ),
        )
    if path.startswith(".claude-plugin/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_claude_*.py",
                "tests/test_audit_skill_wiring.py",
                "tests/test_hook_resolver.py",
                "tests/test_hooks_*.py",
                "tests/test_readme_claims.py",
                "tests/test_version_guard.py",
            ),
        )
    if path.startswith(".codex-plugin/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_codex_*.py",
                "tests/test_audit_skill_wiring.py",
                "tests/test_hook_resolver.py",
                "tests/test_readme_claims.py",
                "tests/test_version_guard.py",
            ),
        )
    if path.startswith(".cursor-plugin/"):
        return _existing_globs(
            repo_root,
            ("tests/test_cursor_*.py", "tests/test_readme_claims.py"),
        )
    if path.startswith(".dsh-plugin/"):
        return _existing_globs(
            repo_root,
            (
                "tests/test_dsh_plugin.py",
                "tests/test_readme_claims.py",
                "tests/test_version_guard.py",
            ),
        )
    if path == ".github/workflows/version-guard.yml":
        return _existing_globs(repo_root, ("tests/test_version_guard.py",))
    if path == ".github/coverage-milvus.toml":
        return _existing_globs(repo_root, ("tests/test_coverage_gate.py",))
    return None


def _run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _commit_exists(repo_root: Path, rev: str) -> bool:
    if not rev or rev == "0" * 40:
        return False
    return _run_git(repo_root, ["cat-file", "-e", f"{rev}^{{commit}}"]).returncode == 0


def _resolve_base_commit(repo_root: Path, base_sha: str, head_sha: str) -> Optional[str]:
    """Return a commit reachable in the local clone representing the diff base."""
    if base_sha and _commit_exists(repo_root, base_sha):
        return base_sha

    # GitHub pull_request checkouts land on the synthetic merge commit whose
    # first parent is the base branch tip. With fetch-depth >= 2 it is local.
    parents = _run_git(repo_root, ["rev-list", "--parents", "-n", "1", head_sha or "HEAD"])
    if parents.returncode == 0:
        tokens = parents.stdout.strip().split()
        if len(tokens) >= 3:  # merge commit: <head> <parent1> <parent2>
            if not base_sha or tokens[1].startswith(base_sha) or base_sha.startswith(tokens[1]):
                return tokens[1]

    if base_sha and base_sha != "0" * 40:
        fetched = _run_git(repo_root, ["fetch", "--no-tags", "--depth=1", "origin", base_sha])
        if fetched.returncode == 0 and _commit_exists(repo_root, base_sha):
            return base_sha

    return None


def detect_changed_files(
    repo_root: Path,
    *,
    base_sha: str = "",
    head_sha: str = "HEAD",
) -> tuple[Optional[list[ChangedFile]], Optional[str]]:
    """Return ``(changed_files, resolved_base_sha)`` or ``(None, None)`` on error."""
    resolved_base = _resolve_base_commit(repo_root, base_sha, head_sha)
    if not resolved_base:
        return None, None

    proc = _run_git(
        repo_root,
        ["diff", "--name-status", "--find-renames", resolved_base, head_sha or "HEAD"],
    )
    if proc.returncode != 0:
        return None, None

    items: list[ChangedFile] = []
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t")
        status_code = parts[0].strip()
        letter = status_code[:1].upper()
        if letter in {"R", "C"} and len(parts) >= 3:
            # Record both old (deleted) and new (added) paths so removals
            # still escalate when a tracked module moves.
            items.append(ChangedFile(path=_norm(parts[1]), status="D"))
            items.append(ChangedFile(path=_norm(parts[2]), status="A"))
        elif len(parts) >= 2:
            items.append(ChangedFile(path=_norm(parts[1]), status=letter or "M"))
    return items, resolved_base


def is_comment_or_whitespace_only_py_edit(
    repo_root: Path,
    path: str,
    base_sha: Optional[str],
) -> bool:
    """True when ``path`` parses to the exact same AST as ``base_sha``.

    Docstrings are ``ast.Constant`` expressions inside the AST, so changing a
    docstring returns ``False`` and still runs impacted tests. Only pure
    ``#`` comment or formatting/whitespace changes produce an identical dump.
    """
    if not base_sha or not path.endswith(".py"):
        return False
    current_file = repo_root / path
    if not current_file.is_file():
        return False
    base_proc = _run_git(repo_root, ["show", f"{base_sha}:{path}"])
    if base_proc.returncode != 0:
        return False
    try:
        before = ast.parse(base_proc.stdout, filename=path)
        after = ast.parse(current_file.read_text(encoding="utf-8"), filename=path)
    except (SyntaxError, UnicodeDecodeError, OSError):
        return False
    return ast.dump(before, include_attributes=False) == ast.dump(after, include_attributes=False)


def _hub_modules(idx: RepoASTIndex, threshold: int = HUB_REVERSE_IMPORTER_THRESHOLD) -> set[str]:
    return {
        path
        for path, importers in idx.reverse_importers.items()
        if not path.startswith("tests/") and len(importers) >= threshold
    }


def _select_impacted_tests(
    idx: RepoASTIndex,
    path: str,
    *,
    hubs: set[str],
    max_depth: int = MAX_REVERSE_WALK_DEPTH,
) -> set[str]:
    """Select tests impacted by ``path`` without broadcasting across facade hubs.

    - Direct test edits select themselves plus any sibling test files that
      import them (e.g. shared test helper fixtures).
    - Leaf production edits walk up to ``max_depth`` hops of non-hub reverse
      importers and stop at high-fanout facade hubs instead of fanning out to
      unrelated commands/tools.
    - Direct edits to a hub or a fragment inside a hub package select that
      hub's direct test importers.
    - Filename stem matches (``test_<stem>`` / ``*_<stem>*``) are always added.
    """
    selected: set[str] = set()
    if path.startswith("tests/benchmarks/"):
        return selected

    if (
        path.startswith("tests/")
        and Path(path).name.startswith("test_")
        and path.endswith(".py")
        and (idx.repo_root / path).is_file()
    ):
        selected.add(path)

    pending: list[tuple[str, int]] = [(path, 0)]
    visited: set[str] = {path}
    while pending:
        cur, depth = pending.pop(0)
        for imp in idx.reverse_importers.get(cur, set()):
            if imp in visited or imp.startswith("tests/benchmarks/"):
                continue
            visited.add(imp)
            if imp in idx.test_files:
                selected.add(imp)
                if depth == 0:
                    pending.append((imp, depth + 1))
            elif imp in hubs:
                cur_pkg = Path(cur).parent.as_posix()
                imp_pkg = Path(imp).parent.as_posix()
                if cur_pkg == imp_pkg and depth == 0:
                    for tf in idx.reverse_importers.get(imp, set()):
                        if tf in idx.test_files:
                            selected.add(tf)
            elif depth < max_depth:
                pending.append((imp, depth + 1))

    stem = Path(path).stem
    if stem and stem != "__init__":
        for tf in idx.test_files:
            tf_stem = Path(tf).stem
            if tf_stem == f"test_{stem}" or f"_{stem}" in tf_stem:
                selected.add(tf)

    return selected


# Escalate to the full Linux 3.13 suite whenever the impacted selection reaches
# this many test modules (~32% of the suite), because running the full suite
# with coverage is cleaner than passing a huge partial list.
MAX_IMPACTED_TEST_FILES = 120


def _outer_loop_reason(
    *,
    event: str,
    base_ref: str,
    head_ref: str,
    norm_labels: set[str],
    force_full: bool,
    changed_files: Optional[list[ChangedFile]],
) -> Optional[str]:
    if force_full:
        return "force-full requested"
    if event == "schedule":
        return "scheduled outer-loop sweep"
    if event == "push":
        return f"push to {base_ref or head_ref or 'protected branch'}"
    if event == "workflow_dispatch":
        return "manual workflow_dispatch"
    if base_ref == "main":
        return "pull_request targeting main (required checks + release gate)"
    if head_ref.startswith("train/"):
        return f"integration train branch ({head_ref})"
    if norm_labels & FULL_CI_LABELS:
        matched = ", ".join(sorted(norm_labels & FULL_CI_LABELS))
        return f"PR label requested full CI ({matched})"
    if changed_files is None:
        return "unable to determine changed files; failing safe to full matrix"
    for cf in changed_files:
        if cf.path in OUTER_LOOP_FILES:
            return f"CI workflow/planner file changed ({cf.path})"
    return None


def _fast_full_python_plan(
    *,
    reason: str,
    run_windows: bool,
    run_rust: bool,
    run_milvus: bool,
    file_paths: list[str],
    comment_only_files: list[str],
) -> CIPlan:
    return CIPlan(
        mode="fast",
        reason=reason,
        run_python=True,
        python_scope="full",
        linux_versions=list(FAST_LINUX_VERSIONS),
        run_windows=run_windows,
        run_macos=False,
        run_rust=run_rust,
        rust_os=list(ALL_RUST_OSES) if run_rust else [],
        run_milvus=run_milvus,
        impacted_tests=[],
        changed_files=file_paths,
        comment_only_files=comment_only_files,
    )


def _select_for_python_file(
    *,
    repo_root: Path,
    cf: ChangedFile,
    base_sha: Optional[str],
    get_index,
) -> tuple[set[str], Optional[str], bool]:
    """Return ``(tests, escalation_reason, is_comment_only)`` for one ``.py`` file."""
    path = cf.path
    if cf.status == "D" and path.startswith(("mempalace/", "tools/")):
        return set(), f"module deleted/renamed: {path}", False

    if cf.status == "M" and is_comment_or_whitespace_only_py_edit(repo_root, path, base_sha):
        hygiene: set[str] = set()
        if path.startswith("mempalace/"):
            hygiene.update(_existing_globs(repo_root, ("tests/test_no_pr_history.py",)))
        elif (
            path.startswith("tests/")
            and Path(path).name.startswith("test_")
            and (repo_root / path).is_file()
        ):
            hygiene.add(path)
        return hygiene, None, True

    if path.startswith("benchmarks/"):
        stem = Path(path).stem
        short = stem.removeprefix("bench_")
        return (
            _existing_globs(repo_root, (f"tests/test_{stem}.py", f"tests/test_*{short}*.py")),
            None,
            False,
        )

    if path.startswith("scripts/"):
        if path == "scripts/check_versions.py":
            return _existing_globs(repo_root, ("tests/test_version_guard.py",)), None, False
        stem = Path(path).stem
        matches = _existing_globs(repo_root, (f"tests/test_{stem}.py", f"tests/test_*{stem}*.py"))
        if matches:
            return matches, None, False
        return set(), f"unmapped script changed: {path}", False

    repo_idx, hubs = get_index()
    selected = _select_impacted_tests(repo_idx, path, hubs=hubs)
    if path.startswith("mempalace/"):
        selected.update(_existing_globs(repo_root, ("tests/test_no_pr_history.py",)))
    if path in README_CLAIM_SOURCE_FILES:
        selected.update(_existing_globs(repo_root, ("tests/test_readme_claims.py",)))
    return selected, None, False


def build_ci_plan(
    *,
    repo_root: Path = REPO_ROOT,
    event: str = "pull_request",
    base_ref: str = "develop",
    head_ref: str = "",
    labels: Iterable[str] = (),
    force_full: bool = False,
    changed_files: Optional[list[ChangedFile]] = None,
    base_sha: Optional[str] = None,
    ast_index: Optional[RepoASTIndex] = None,
    max_impacted_files: int = MAX_IMPACTED_TEST_FILES,
    hub_threshold: int = HUB_REVERSE_IMPORTER_THRESHOLD,
) -> CIPlan:
    """Decide which CI jobs and pytest targets must run for an event."""
    norm_labels = {lbl.strip().lower() for lbl in labels if lbl.strip()}
    file_paths = [cf.path for cf in changed_files] if changed_files is not None else []

    outer_reason = _outer_loop_reason(
        event=event,
        base_ref=base_ref,
        head_ref=head_ref,
        norm_labels=norm_labels,
        force_full=force_full,
        changed_files=changed_files,
    )
    if outer_reason is not None:
        return _full_plan(outer_reason, file_paths)

    assert changed_files is not None
    if not changed_files:
        return CIPlan(
            mode="skip",
            reason="no changed files detected",
            run_python=False,
            python_scope="none",
            linux_versions=[],
            run_windows=False,
            run_macos=False,
            run_rust=False,
            rust_os=[],
            run_milvus=False,
            changed_files=[],
        )

    run_rust = any(_triggers_rust(cf.path) for cf in changed_files)
    run_milvus = any(_triggers_milvus(cf.path) for cf in changed_files)
    run_windows = any(_triggers_windows_fast(cf.path) for cf in changed_files)

    selected_tests: set[str] = set()
    comment_only_files: list[str] = []
    escalate_reasons: list[str] = []
    saw_non_skip_python_work = False

    idx: Optional[RepoASTIndex] = ast_index
    cached_hubs: Optional[set[str]] = None

    def _get_index() -> tuple[RepoASTIndex, set[str]]:
        nonlocal idx, cached_hubs
        if idx is None:
            idx = RepoASTIndex(repo_root=repo_root).build()
        else:
            idx.ensure_built()
        if cached_hubs is None:
            cached_hubs = _hub_modules(idx, threshold=hub_threshold)
        return idx, cached_hubs

    for cf in changed_files:
        path = cf.path
        if _is_pure_skip(path) or _is_rust_only_path(path) or path.startswith("tests/benchmarks/"):
            continue
        saw_non_skip_python_work = True

        if path in FULL_PYTHON_ESCALATION_FILES:
            escalate_reasons.append(f"shared config/harness file changed: {path}")
            continue

        asset_tests = _asset_tests_for_path(repo_root, path)
        if asset_tests is not None:
            selected_tests.update(asset_tests)
            continue

        if path.endswith(".py") and path.startswith(
            ("mempalace/", "tests/", "tools/", "scripts/", "benchmarks/")
        ):
            tests, esc, comment_only = _select_for_python_file(
                repo_root=repo_root, cf=cf, base_sha=base_sha, get_index=_get_index
            )
            selected_tests.update(tests)
            if esc:
                escalate_reasons.append(esc)
            if comment_only:
                comment_only_files.append(path)
            continue

        escalate_reasons.append(f"unclassified file changed: {path}")

    final_tests = sorted(
        t
        for t in selected_tests
        if not t.startswith("tests/benchmarks/") and (repo_root / t).is_file()
    )

    if escalate_reasons:
        return _fast_full_python_plan(
            reason=f"inner loop escalated to full Linux 3.13 ({escalate_reasons[0]})",
            run_windows=run_windows,
            run_rust=run_rust,
            run_milvus=run_milvus,
            file_paths=file_paths,
            comment_only_files=comment_only_files,
        )

    if len(final_tests) > max_impacted_files:
        return _fast_full_python_plan(
            reason=(
                f"inner loop escalated to full Linux 3.13 "
                f"({len(final_tests)} impacted modules > threshold {max_impacted_files})"
            ),
            run_windows=run_windows,
            run_rust=run_rust,
            run_milvus=run_milvus,
            file_paths=file_paths,
            comment_only_files=comment_only_files,
        )

    only_benchmarks = all(
        cf.path.startswith("benchmarks/") for cf in changed_files if not _is_pure_skip(cf.path)
    )
    if (
        saw_non_skip_python_work
        and not final_tests
        and not comment_only_files
        and not only_benchmarks
    ):
        return _fast_full_python_plan(
            reason="inner loop escalated to full Linux 3.13 (no static test mapping found)",
            run_windows=run_windows,
            run_rust=run_rust,
            run_milvus=run_milvus,
            file_paths=file_paths,
            comment_only_files=comment_only_files,
        )

    run_python = bool(final_tests)
    if not run_python and not run_rust and not run_milvus and not run_windows:
        reason = (
            "comment/format-only edits with no affected tests"
            if comment_only_files
            else "docs/website/non-code changes only"
        )
        return CIPlan(
            mode="skip",
            reason=reason,
            run_python=False,
            python_scope="none",
            linux_versions=[],
            run_windows=False,
            run_macos=False,
            run_rust=False,
            rust_os=[],
            run_milvus=False,
            impacted_tests=[],
            changed_files=file_paths,
            comment_only_files=comment_only_files,
        )

    if not run_python and run_rust:
        reason = "Rust-only PR (native matrix covers core, CLI, and PyO3 bindings)"
    elif comment_only_files and len(comment_only_files) == sum(
        1 for cf in changed_files if not _is_pure_skip(cf.path)
    ):
        reason = f"comment/format-only Python PR ({len(final_tests)} hygiene test(s))"
    else:
        reason = f"inner loop PR ({len(final_tests)} AST-impacted test module(s))"

    return CIPlan(
        mode="fast",
        reason=reason,
        run_python=run_python,
        python_scope="impacted" if run_python else "none",
        linux_versions=list(FAST_LINUX_VERSIONS) if run_python else [],
        run_windows=run_windows,
        run_macos=False,
        run_rust=run_rust,
        rust_os=list(ALL_RUST_OSES) if run_rust else [],
        run_milvus=run_milvus,
        impacted_tests=final_tests,
        changed_files=file_paths,
        comment_only_files=comment_only_files,
    )


def _write_github_output(path: Path, outputs: dict[str, str]) -> None:
    lines: list[str] = []
    for key, value in outputs.items():
        if "\n" in value:
            delimiter = "EOF_CI_SELECT"
            lines.append(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")
        else:
            lines.append(f"{key}={value}\n")
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compute MemPalace CI execution plan.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--event", default="pull_request")
    parser.add_argument("--base-ref", default="develop")
    parser.add_argument("--head-ref", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--head-sha", default="HEAD")
    parser.add_argument("--labels", default="", help="Comma-separated PR label names.")
    parser.add_argument("--force-full", action="store_true")
    parser.add_argument(
        "--changed-file",
        action="append",
        dest="changed_files",
        help="Explicit changed file path (repeatable; skips git diff).",
    )
    parser.add_argument("--github-output", type=Path, default=None)
    parser.add_argument("--github-summary", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    labels = [part.strip() for part in args.labels.split(",") if part.strip()]

    resolved_base: Optional[str] = None
    if args.changed_files is not None:
        changed: Optional[list[ChangedFile]] = [
            ChangedFile(path=_norm(p), status="M") for p in args.changed_files
        ]
    elif (
        args.force_full
        or args.event in {"push", "schedule", "workflow_dispatch"}
        or args.base_ref == "main"
        or args.head_ref.startswith("train/")
        or ({lbl.lower() for lbl in labels} & FULL_CI_LABELS)
    ):
        changed = []
    else:
        changed, resolved_base = detect_changed_files(
            args.repo_root, base_sha=args.base_sha, head_sha=args.head_sha
        )

    plan = build_ci_plan(
        repo_root=args.repo_root,
        event=args.event,
        base_ref=args.base_ref,
        head_ref=args.head_ref,
        labels=labels,
        force_full=args.force_full,
        changed_files=changed,
        base_sha=resolved_base,
    )

    if args.github_output is not None:
        _write_github_output(args.github_output, plan.to_github_outputs())
    if args.github_summary is not None:
        with args.github_summary.open("a", encoding="utf-8") as handle:
            handle.write(plan.render_summary())

    if args.as_json:
        print(json.dumps(plan.to_github_outputs(), indent=2))
    else:
        print(plan.render_summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
