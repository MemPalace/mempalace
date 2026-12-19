"""GitHub CLI interface wrapper with dry-run protection and error resilience."""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

logger = logging.getLogger("tools.pipeline.github")


class GitHubClient:
    """Wrapper around the GitHub CLI (`gh`) for pipeline operations."""

    def __init__(self, repo: str = "MemPalace/mempalace", dry_run: bool = True):
        self.repo = repo
        self.dry_run = dry_run

    def _run_gh(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "api":
            cmd = ["gh", *args]
        else:
            cmd = ["gh", *args, "--repo", self.repo]
        logger.debug("Executing gh command: %s", " ".join(cmd))
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"gh command failed (exit {proc.returncode}): {proc.stderr.strip()}")
        return proc

    def get_open_issues(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch open issues excluding pull requests."""
        proc = self._run_gh(
            [
                "issue",
                "list",
                "--limit",
                str(limit),
                "--state",
                "open",
                "--json",
                "number,title,author,labels,body,createdAt,comments",
            ]
        )
        return json.loads(proc.stdout)

    def get_issue(self, issue_id: int) -> dict[str, Any]:
        """Fetch details of a single issue."""
        proc = self._run_gh(
            [
                "issue",
                "view",
                str(issue_id),
                "--json",
                "number,title,author,labels,body,createdAt,comments",
            ]
        )
        return json.loads(proc.stdout)

    def get_open_prs(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch open pull requests."""
        proc = self._run_gh(
            [
                "pr",
                "list",
                "--limit",
                str(limit),
                "--state",
                "open",
                "--json",
                "number,title,author,headRefName,baseRefName,createdAt,labels,mergeable,mergeStateStatus",
            ]
        )
        return json.loads(proc.stdout)

    def get_pr(self, pr_id: int) -> dict[str, Any]:
        """Fetch details of a single pull request."""
        proc = self._run_gh(
            [
                "pr",
                "view",
                str(pr_id),
                "--json",
                "number,title,author,headRefName,headRefOid,baseRefName,headRepositoryOwner,body,labels,files,statusCheckRollup,reviews,commits,reviewDecision,mergeable,mergeStateStatus",
            ]
        )
        return json.loads(proc.stdout)

    def get_pr_diff(self, pr_id: int) -> str:
        """Fetch raw diff of a pull request."""
        proc = self._run_gh(["pr", "diff", str(pr_id)])
        return proc.stdout

    def get_pr_files(self, pr_id: int) -> list[str]:
        """Return list of file paths touched by PR."""
        pr_data = self.get_pr(pr_id)
        return [f["path"] for f in pr_data.get("files", [])]

    def post_issue_comment(self, issue_id: int, body: str) -> bool:
        """Post a comment on an issue (no-op in dry-run mode)."""
        if self.dry_run:
            logger.info("[DRY-RUN] Would post comment to Issue #%d:\n%s", issue_id, body)
            return True
        proc = self._run_gh(["issue", "comment", str(issue_id), "--body", body], check=False)
        return proc.returncode == 0

    def post_pr_review(self, pr_id: int, event: str, body: str) -> bool:
        """Submit a formal review on a PR: event in {'APPROVE', 'REQUEST_CHANGES', 'COMMENT'}."""
        if self.dry_run:
            logger.info("[DRY-RUN] Would post PR #%d review (event=%s):\n%s", pr_id, event, body)
            return True
        proc = self._run_gh(
            ["pr", "review", str(pr_id), f"--{event.lower()}", "--body", body], check=False
        )
        return proc.returncode == 0
