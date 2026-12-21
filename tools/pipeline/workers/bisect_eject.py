"""Poison-pill commit ejection utility for atomic-commit Subsystem Train branches.

Supports ejecting one or multiple commits in a single atomic cherry-pick replay,
accepting either commit SHAs or PR selectors (`#3013` / `3013`) matched against
commit subjects/trailers (`Source-PR: #3013` or `(#3013)`).
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


@dataclass
class EjectResult:
    branch: str
    base_ref: str
    ejected_commits: list[str]
    new_head: str
    remaining_commits: list[str]

    @property
    def ejected_commit(self) -> str:
        """Backward-compatible single-commit accessor."""
        return self.ejected_commits[0] if self.ejected_commits else ""


def _resolve_target_shas(
    root: Path,
    branch: str,
    base_ref: str,
    selectors: list[str],
) -> tuple[list[str], set[str]]:
    def _git(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(root),
        )

    rev_list = _git(["rev-list", "--reverse", f"{base_ref}..{branch}"])
    if rev_list.returncode != 0:
        raise RuntimeError(
            f"Failed listing commits for {base_ref}..{branch}: {rev_list.stderr.strip()}"
        )
    commits = [c.strip() for c in rev_list.stdout.splitlines() if c.strip()]
    commit_set = set(commits)

    to_drop: set[str] = set()
    for raw in selectors:
        sel = raw.strip()
        if not sel:
            continue
        # PR number selector: "#3013" or purely numeric 1..6 digits (when not a hex commit prefix)
        pr_match = re.fullmatch(r"#(\d{1,6})", sel)
        if pr_match or (sel.isdigit() and len(sel) <= 6):
            pr_num = pr_match.group(1) if pr_match else sel
            matched = []
            for sha in commits:
                msg = _git(["show", "-s", "--format=%B", sha]).stdout
                if re.search(rf"(?:Source-PR:\s*#{pr_num}\b|\(#{pr_num}\))", msg):
                    matched.append(sha)
            if matched:
                to_drop.update(matched)
                continue

        resolved = _git(["rev-parse", sel]).stdout.strip()
        if resolved in commit_set:
            to_drop.add(resolved)
            continue

        raise ValueError(f"Selector '{sel}' did not match any commit in {base_ref}..{branch}")

    return commits, to_drop


def eject_commits_from_branch(
    branch: str,
    bad_selectors: list[str],
    *,
    base_ref: str = "origin/develop",
    repo_root: Path = REPO_ROOT,
) -> EjectResult:
    """Drop one or more commits (by SHA or `#PR`) from `branch` in one atomic replay."""
    root = Path(repo_root)

    def _git(args: list[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(cwd or root),
        )

    commits, to_drop = _resolve_target_shas(root, branch, base_ref, bad_selectors)
    keep = [c for c in commits if c not in to_drop]
    ejected_ordered = [c for c in commits if c in to_drop]

    worktree = root / ".worktrees" / f"eject-{branch.replace('/', '-')}"
    if worktree.exists():
        _git(["worktree", "remove", "--force", str(worktree)])

    tmp_branch = f"{branch}-ejected-tmp"
    add_p = _git(["worktree", "add", "-B", tmp_branch, str(worktree), base_ref])
    if add_p.returncode != 0:
        raise RuntimeError(f"Failed creating eject worktree: {add_p.stderr.strip()}")

    try:
        replayed: list[str] = []
        for sha in keep:
            cp = _git(["cherry-pick", sha], cwd=worktree)
            if cp.returncode != 0:
                _git(["cherry-pick", "--abort"], cwd=worktree)
                raise RuntimeError(
                    f"Cherry-pick conflict while replaying {sha[:8]}: {cp.stderr.strip()[:200]}"
                )
            replayed.append(_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip())

        new_head = _git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
        upd = _git(["branch", "-f", branch, new_head])
        if upd.returncode != 0:
            raise RuntimeError(f"Failed updating branch {branch}: {upd.stderr.strip()}")

        return EjectResult(
            branch=branch,
            base_ref=base_ref,
            ejected_commits=ejected_ordered,
            new_head=new_head,
            remaining_commits=replayed,
        )
    finally:
        _git(["worktree", "remove", "--force", str(worktree)])
        _git(["branch", "-D", tmp_branch])


def eject_commit_from_branch(
    branch: str,
    bad_commit: str,
    *,
    base_ref: str = "origin/develop",
    repo_root: Path = REPO_ROOT,
) -> EjectResult:
    """Single-commit wrapper around `eject_commits_from_branch`."""
    return eject_commits_from_branch(branch, [bad_commit], base_ref=base_ref, repo_root=repo_root)
