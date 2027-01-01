"""Post-merge attribution & closure helper for subsumed PRs in a merged Integration Train PR.

Reads a merged Train PR's commits (`Source-PR: #<N>` trailers), verifies the Train PR is
actually `MERGED`, looks up each subsumed PR's current state and GitHub author, and posts
a respectful attribution comment linking the exact landed commit SHA on `develop` before
closing the source PR. Defaults to `dry_run=True` so nothing mutates GitHub unexpectedly.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger("tools.pipeline.close_subsumed")

SOURCE_PR_RE = re.compile(r"(?m)^Source-PR:\s*#(\d+)\s*$")


@dataclass
class SubsumedPREntry:
    pr_number: int
    commit_sha: str
    author: str
    state: str
    comment: str
    action: str  # "closed" | "dry_run" | "already_closed" | "error"
    error: str = ""


@dataclass
class CloseSubsumedReport:
    train_pr: int
    train_state: str
    base_branch: str
    dry_run: bool
    entries: list[SubsumedPREntry] = field(default_factory=list)


def extract_subsumed_commits(commits: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Extract ordered `(source_pr_number, commit_oid)` pairs from PR commit metadata."""
    found: list[tuple[int, str]] = []
    seen: set[int] = set()
    for c in commits:
        oid = str(c.get("oid") or "").strip()
        body = "\n".join(
            part
            for part in (
                str(c.get("messageHeadline") or ""),
                str(c.get("messageBody") or ""),
                str(c.get("message") or ""),
            )
            if part
        )
        m = SOURCE_PR_RE.search(body)
        if not m or not oid:
            continue
        pr_num = int(m.group(1))
        if pr_num not in seen:
            seen.add(pr_num)
            found.append((pr_num, oid))
    return found


def build_attribution_comment(
    *,
    repo: str,
    base_branch: str,
    train_pr: int,
    commit_sha: str,
    author: str,
    note: str = "",
) -> str:
    """Format the contributor attribution comment linking the exact landed commit SHA."""
    short_sha = commit_sha[:8]
    commit_url = f"https://github.com/{repo}/commit/{commit_sha}"
    greeting = f"Thanks @{author}!" if author else "Thanks!"
    extra = f" ({note})" if note else ""
    return (
        f"{greeting} This PR has landed on `{base_branch}` in commit "
        f"[`{short_sha}`]({commit_url}) as part of integration batch #{train_pr}{extra}, "
        "preserving your `Co-authored-by:` git attribution.\n\n"
        f"Closing this PR as merged via #{train_pr}."
    )


def _run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _landed_commits(run_gh: Any, repo: str, merge_oid: str) -> dict[int, str]:
    """Map each source PR to the commit carrying its trailer in the merged history.

    Walks the first page of history from the Train PR's merge commit. Returns an
    empty map when the lookup fails, so callers fall back to the merge commit.
    """
    if not merge_oid:
        return {}
    proc = run_gh(["api", f"repos/{repo}/commits?sha={merge_oid}&per_page=100"])
    if proc.returncode != 0:
        logger.warning("Could not list history from %s: %s", merge_oid[:8], proc.stderr.strip())
        return {}
    try:
        history = json.loads(proc.stdout)
    except ValueError:
        return {}
    landed: dict[int, str] = {}
    for entry in history if isinstance(history, list) else []:
        sha = str(entry.get("sha") or "").strip()
        message = str((entry.get("commit") or {}).get("message") or "")
        # A squash commit carries every trailer; it is the merge commit itself.
        for match in SOURCE_PR_RE.finditer(message):
            landed.setdefault(int(match.group(1)), sha)
    return landed


def close_subsumed_prs(
    train_pr: int,
    *,
    repo: str = "MemPalace/mempalace",
    dry_run: bool = True,
    force: bool = False,
    notes_by_pr: Optional[dict[int, str]] = None,
    gh_runner: Any = None,
) -> CloseSubsumedReport:
    """Inspect a merged Train PR and close its subsumed source PRs with commit attribution."""
    run_gh = gh_runner or _run_gh
    view = run_gh(
        [
            "pr",
            "view",
            str(train_pr),
            "--repo",
            repo,
            "--json",
            "state,baseRefName,commits,mergeCommit",
        ]
    )
    if view.returncode != 0:
        raise RuntimeError(f"Failed inspecting Train PR #{train_pr}: {view.stderr.strip()}")

    data = json.loads(view.stdout)
    state = str(data.get("state") or "").upper()
    base_branch = str(data.get("baseRefName") or "develop")
    if state != "MERGED" and not force:
        raise RuntimeError(
            f"Refusing to close subsumed PRs: Train PR #{train_pr} is '{state}', not 'MERGED'. "
            "Pass --force to override."
        )

    pairs = extract_subsumed_commits(data.get("commits") or [])
    if state == "MERGED":
        merge_oid = str((data.get("mergeCommit") or {}).get("oid") or "").strip()
        landed = _landed_commits(run_gh, repo, merge_oid)
        # A rebase merge rewrites every SHA and a squash merge folds them into one
        # commit, so cite what is reachable from the base branch, not the PR branch.
        pairs = [(pr_num, landed.get(pr_num) or merge_oid or sha) for pr_num, sha in pairs]
    report = CloseSubsumedReport(
        train_pr=train_pr,
        train_state=state,
        base_branch=base_branch,
        dry_run=dry_run,
    )
    notes = notes_by_pr or {}

    for pr_num, commit_sha in pairs:
        pr_info = run_gh(["pr", "view", str(pr_num), "--repo", repo, "--json", "state,author"])
        if pr_info.returncode != 0:
            report.entries.append(
                SubsumedPREntry(
                    pr_number=pr_num,
                    commit_sha=commit_sha,
                    author="",
                    state="UNKNOWN",
                    comment="",
                    action="error",
                    error=pr_info.stderr.strip()[:200],
                )
            )
            continue

        pdata = json.loads(pr_info.stdout)
        pr_state = str(pdata.get("state") or "").upper()
        author = str((pdata.get("author") or {}).get("login") or "")
        comment = build_attribution_comment(
            repo=repo,
            base_branch=base_branch,
            train_pr=train_pr,
            commit_sha=commit_sha,
            author=author,
            note=notes.get(pr_num, ""),
        )

        if pr_state != "OPEN":
            report.entries.append(
                SubsumedPREntry(
                    pr_number=pr_num,
                    commit_sha=commit_sha,
                    author=author,
                    state=pr_state,
                    comment=comment,
                    action="already_closed",
                )
            )
            continue

        if dry_run:
            report.entries.append(
                SubsumedPREntry(
                    pr_number=pr_num,
                    commit_sha=commit_sha,
                    author=author,
                    state=pr_state,
                    comment=comment,
                    action="dry_run",
                )
            )
            continue

        close_proc = run_gh(["pr", "close", str(pr_num), "--repo", repo, "--comment", comment])
        if close_proc.returncode == 0:
            report.entries.append(
                SubsumedPREntry(
                    pr_number=pr_num,
                    commit_sha=commit_sha,
                    author=author,
                    state="CLOSED",
                    comment=comment,
                    action="closed",
                )
            )
        else:
            report.entries.append(
                SubsumedPREntry(
                    pr_number=pr_num,
                    commit_sha=commit_sha,
                    author=author,
                    state=pr_state,
                    comment=comment,
                    action="error",
                    error=close_proc.stderr.strip()[:200],
                )
            )

    return report
