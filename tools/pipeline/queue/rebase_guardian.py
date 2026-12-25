"""Rebase & Conflict Guardian: monitors queue and PRs for merge conflicts and performs clean rebases."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Optional

from tools.pipeline.core.github_client import GitHubClient

logger = logging.getLogger("tools.pipeline.rebase_guardian")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


class RebaseGuardian:
    """Detects and resolves merge conflicts against latest develop."""

    def __init__(self, github_client: Optional[GitHubClient] = None, repo_root: Path = REPO_ROOT):
        self.github = github_client or GitHubClient()
        self.repo_root = repo_root

    def check_pr_mergeability(self, pr_id: int) -> tuple[bool, str]:
        """Check if PR can be merged cleanly into develop.

        Returns (is_clean, merge_state_status).
        """
        pr_data = self.github.get_pr(pr_id)
        mergeable = pr_data.get("mergeable", "UNKNOWN")
        state_status = pr_data.get("mergeStateStatus", "UNKNOWN")

        if mergeable == "UNKNOWN" or state_status == "UNKNOWN":
            import time

            time.sleep(1.0)
            pr_data = self.github.get_pr(pr_id)
            mergeable = pr_data.get("mergeable", "UNKNOWN")
            state_status = pr_data.get("mergeStateStatus", "UNKNOWN")

        has_conflicts = mergeable == "CONFLICTING" or state_status in ["DIRTY"]
        is_clean = (not has_conflicts) and (
            mergeable == "MERGEABLE"
            or state_status in ["CLEAN", "UNSTABLE", "BLOCKED", "HAS_HOOKS"]
        )
        return is_clean, state_status

    def rebase_pr_locally(self, pr_id: int, head_ref: str) -> tuple[bool, str]:
        """Attempt a git merge-tree or clean rebase in memory / dry-run."""
        fetch_cmd = ["git", "fetch", "origin", f"pull/{pr_id}/head:pr-{pr_id}-rebase"]
        p_fetch = subprocess.run(fetch_cmd, cwd=str(self.repo_root), capture_output=True, text=True)
        if p_fetch.returncode != 0:
            return False, f"Failed to fetch PR head: {p_fetch.stderr.strip()}"

        tree_cmd = ["git", "merge-tree", "origin/develop", f"pr-{pr_id}-rebase"]
        p_tree = subprocess.run(tree_cmd, cwd=str(self.repo_root), capture_output=True, text=True)

        # Clean up local ref
        subprocess.run(
            ["git", "branch", "-D", f"pr-{pr_id}-rebase"],
            cwd=str(self.repo_root),
            capture_output=True,
        )

        if p_tree.returncode == 0 and "CONFLICT" not in p_tree.stdout:
            return True, "Rebase would apply cleanly without conflicts."
        return False, "Rebase has merge conflicts with current develop."
