"""Bulk GitHub GraphQL backlog sync + local SQLite cache + batched PR ref fetch.

Replaces 1-by-1 `gh pr view` calls with paginated GraphQL bulk queries (10-15 calls
for the entire 464 PR + 306 issue backlog) and caches everything locally in SQLite
alongside local git PR head refs (`refs/remotes/pr/<n>`) for zero-API analysis.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tools.pipeline.core.models import (
    BacklogIssue,
    BacklogPR,
    GateStatus,
    PRStaticAnalysis,
    RiskTier,
    TriageLinkResult,
)

logger = logging.getLogger("tools.pipeline.backlog_sync")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_DB_PATH = REPO_ROOT / ".review-logs" / "backlog_state.sqlite"

OPEN_PRS_GRAPHQL = """
query($owner: String!, $name: String!, $cursor: String, $pageSize: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: $pageSize, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        body
        isDraft
        createdAt
        updatedAt
        additions
        deletions
        changedFiles
        headRefName
        headRefOid
        baseRefName
        mergeable
        mergeStateStatus
        reviewDecision
        author {
          login
        }
        labels(first: 15) {
          nodes {
            name
          }
        }
        files(first: 50) {
          nodes {
            path
          }
        }
        closingIssuesReferences(first: 10) {
          nodes {
            number
          }
        }
        latestReviews(first: 8) {
          nodes {
            author {
              login
            }
            state
            submittedAt
            body
          }
        }
        commits(last: 1) {
          nodes {
            commit {
              author {
                name
                email
              }
              statusCheckRollup {
                state
                contexts(first: 15) {
                  nodes {
                    __typename
                    ... on CheckRun {
                      name
                      conclusion
                      status
                    }
                    ... on StatusContext {
                      context
                      state
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

OPEN_ISSUES_GRAPHQL = """
query($owner: String!, $name: String!, $cursor: String, $pageSize: Int!) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: $pageSize, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        body
        createdAt
        updatedAt
        author {
          login
        }
        labels(first: 20) {
          nodes {
            name
          }
        }
        comments {
          totalCount
        }
      }
    }
  }
}
"""


@dataclass
class SyncSummary:
    repo: str
    develop_sha: str
    pr_count: int
    issue_count: int
    refs_fetched: int
    refs_skipped_cached: int
    refs_failed: int
    synced_at: str


class BacklogStore:
    """SQLite-backed local cache for open PRs, issues, static analysis, and triage."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Commit/roll back each operation and always release its database handle."""
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS prs (
                    number INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    author TEXT NOT NULL,
                    author_name TEXT NOT NULL DEFAULT '',
                    author_email TEXT NOT NULL DEFAULT '',
                    head_ref TEXT NOT NULL,
                    head_oid TEXT NOT NULL,
                    base_ref TEXT NOT NULL,
                    is_draft INTEGER NOT NULL DEFAULT 0,
                    mergeable TEXT NOT NULL DEFAULT '',
                    merge_state_status TEXT NOT NULL DEFAULT '',
                    review_decision TEXT NOT NULL DEFAULT '',
                    additions INTEGER NOT NULL DEFAULT 0,
                    deletions INTEGER NOT NULL DEFAULT 0,
                    changed_files_count INTEGER NOT NULL DEFAULT 0,
                    files_json TEXT NOT NULL DEFAULT '[]',
                    labels_json TEXT NOT NULL DEFAULT '[]',
                    reviews_json TEXT NOT NULL DEFAULT '[]',
                    status_checks_json TEXT NOT NULL DEFAULT '[]',
                    closing_issues_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS issues (
                    number INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    author TEXT NOT NULL,
                    labels_json TEXT NOT NULL DEFAULT '[]',
                    comments_count INTEGER NOT NULL DEFAULT 0,
                    linked_prs_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS pr_static_analysis (
                    pr_number INTEGER PRIMARY KEY,
                    head_oid TEXT NOT NULL,
                    develop_sha TEXT NOT NULL,
                    merge_tree_status TEXT NOT NULL,
                    merge_tree_oid TEXT NOT NULL DEFAULT '',
                    conflict_files_json TEXT NOT NULL DEFAULT '[]',
                    subsystem TEXT NOT NULL DEFAULT 'other',
                    risk_tier TEXT NOT NULL DEFAULT 'MEDIUM',
                    ruff_ok INTEGER NOT NULL DEFAULT 1,
                    ruff_findings_json TEXT NOT NULL DEFAULT '[]',
                    ast_ok INTEGER NOT NULL DEFAULT 1,
                    ast_findings_json TEXT NOT NULL DEFAULT '[]',
                    security_ok INTEGER NOT NULL DEFAULT 1,
                    security_findings_json TEXT NOT NULL DEFAULT '[]',
                    version_ok INTEGER NOT NULL DEFAULT 1,
                    impacted_tests_json TEXT NOT NULL DEFAULT '[]',
                    gate_status TEXT NOT NULL DEFAULT 'CLEAN',
                    gate_reasons_json TEXT NOT NULL DEFAULT '[]',
                    analyzed_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS triage_links (
                    item_type TEXT NOT NULL,
                    item_number INTEGER NOT NULL,
                    subsystem TEXT NOT NULL DEFAULT 'other',
                    linked_pr INTEGER,
                    linked_issue INTEGER,
                    duplicate_of INTEGER,
                    cluster_id TEXT NOT NULL DEFAULT '',
                    triage_verdict TEXT NOT NULL DEFAULT 'READY',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    reason TEXT NOT NULL DEFAULT '',
                    target_files_json TEXT NOT NULL DEFAULT '[]',
                    rerank_candidates_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (item_type, item_number)
                );
                """
            )

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def replace_prs(self, prs: list[BacklogPR]) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM prs")
            conn.executemany(
                """
                INSERT INTO prs (
                    number, title, body, author, author_name, author_email,
                    head_ref, head_oid, base_ref, is_draft, mergeable,
                    merge_state_status, review_decision, additions, deletions,
                    changed_files_count, files_json, labels_json, reviews_json,
                    status_checks_json, closing_issues_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        p.number,
                        p.title,
                        p.body,
                        p.author,
                        p.author_name,
                        p.author_email,
                        p.head_ref,
                        p.head_oid,
                        p.base_ref,
                        int(p.is_draft),
                        p.mergeable,
                        p.merge_state_status,
                        p.review_decision,
                        p.additions,
                        p.deletions,
                        p.changed_files_count,
                        json.dumps(p.files),
                        json.dumps(p.labels),
                        json.dumps(p.reviews),
                        json.dumps(p.status_checks),
                        json.dumps(p.closing_issues),
                        p.created_at,
                        p.updated_at,
                    )
                    for p in prs
                ],
            )

    def replace_issues(self, issues: list[BacklogIssue]) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM issues")
            conn.executemany(
                """
                INSERT INTO issues (
                    number, title, body, author, labels_json, comments_count,
                    linked_prs_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        i.number,
                        i.title,
                        i.body,
                        i.author,
                        json.dumps(i.labels),
                        i.comments_count,
                        json.dumps(i.linked_prs),
                        i.created_at,
                        i.updated_at,
                    )
                    for i in issues
                ],
            )

    def load_prs(self) -> list[BacklogPR]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM prs ORDER BY number DESC").fetchall()
        return [
            BacklogPR(
                number=r["number"],
                title=r["title"],
                body=r["body"],
                author=r["author"],
                author_name=r["author_name"],
                author_email=r["author_email"],
                head_ref=r["head_ref"],
                head_oid=r["head_oid"],
                base_ref=r["base_ref"],
                is_draft=bool(r["is_draft"]),
                mergeable=r["mergeable"],
                merge_state_status=r["merge_state_status"],
                review_decision=r["review_decision"],
                additions=r["additions"],
                deletions=r["deletions"],
                changed_files_count=r["changed_files_count"],
                files=json.loads(r["files_json"]),
                labels=json.loads(r["labels_json"]),
                reviews=json.loads(r["reviews_json"]),
                status_checks=json.loads(r["status_checks_json"]),
                closing_issues=json.loads(r["closing_issues_json"]),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def load_issues(self) -> list[BacklogIssue]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM issues ORDER BY number DESC").fetchall()
        return [
            BacklogIssue(
                number=r["number"],
                title=r["title"],
                body=r["body"],
                author=r["author"],
                labels=json.loads(r["labels_json"]),
                comments_count=r["comments_count"],
                linked_prs=json.loads(r["linked_prs_json"]),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def save_static_analyses(self, analyses: list[PRStaticAnalysis]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO pr_static_analysis (
                    pr_number, head_oid, develop_sha, merge_tree_status, merge_tree_oid,
                    conflict_files_json, subsystem, risk_tier, ruff_ok, ruff_findings_json,
                    ast_ok, ast_findings_json, security_ok, security_findings_json,
                    version_ok, impacted_tests_json, gate_status, gate_reasons_json, analyzed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pr_number) DO UPDATE SET
                    head_oid = excluded.head_oid,
                    develop_sha = excluded.develop_sha,
                    merge_tree_status = excluded.merge_tree_status,
                    merge_tree_oid = excluded.merge_tree_oid,
                    conflict_files_json = excluded.conflict_files_json,
                    subsystem = excluded.subsystem,
                    risk_tier = excluded.risk_tier,
                    ruff_ok = excluded.ruff_ok,
                    ruff_findings_json = excluded.ruff_findings_json,
                    ast_ok = excluded.ast_ok,
                    ast_findings_json = excluded.ast_findings_json,
                    security_ok = excluded.security_ok,
                    security_findings_json = excluded.security_findings_json,
                    version_ok = excluded.version_ok,
                    impacted_tests_json = excluded.impacted_tests_json,
                    gate_status = excluded.gate_status,
                    gate_reasons_json = excluded.gate_reasons_json,
                    analyzed_at = excluded.analyzed_at
                """,
                [
                    (
                        a.pr_number,
                        a.head_oid,
                        a.develop_sha,
                        a.merge_tree_status,
                        a.merge_tree_oid,
                        json.dumps(a.conflict_files),
                        a.subsystem,
                        a.risk_tier.value,
                        int(a.ruff_ok),
                        json.dumps(a.ruff_findings),
                        int(a.ast_ok),
                        json.dumps(a.ast_findings),
                        int(a.security_ok),
                        json.dumps(a.security_findings),
                        int(a.version_ok),
                        json.dumps(a.impacted_tests),
                        a.gate_status.value,
                        json.dumps(a.gate_reasons),
                        now,
                    )
                    for a in analyses
                ],
            )

    def load_static_analyses(self) -> dict[int, PRStaticAnalysis]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM pr_static_analysis").fetchall()
        result: dict[int, PRStaticAnalysis] = {}
        for r in rows:
            result[r["pr_number"]] = PRStaticAnalysis(
                pr_number=r["pr_number"],
                head_oid=r["head_oid"],
                develop_sha=r["develop_sha"],
                merge_tree_status=r["merge_tree_status"],
                merge_tree_oid=r["merge_tree_oid"],
                conflict_files=json.loads(r["conflict_files_json"]),
                subsystem=r["subsystem"],
                risk_tier=RiskTier(r["risk_tier"]),
                ruff_ok=bool(r["ruff_ok"]),
                ruff_findings=json.loads(r["ruff_findings_json"]),
                ast_ok=bool(r["ast_ok"]),
                ast_findings=json.loads(r["ast_findings_json"]),
                security_ok=bool(r["security_ok"]),
                security_findings=json.loads(r["security_findings_json"]),
                version_ok=bool(r["version_ok"]),
                impacted_tests=json.loads(r["impacted_tests_json"]),
                gate_status=GateStatus(r["gate_status"]),
                gate_reasons=json.loads(r["gate_reasons_json"]),
            )
        return result

    def save_triage_links(self, links: list[TriageLinkResult]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO triage_links (
                    item_type, item_number, subsystem, linked_pr, linked_issue,
                    duplicate_of, cluster_id, triage_verdict, confidence, reason,
                    target_files_json, rerank_candidates_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_type, item_number) DO UPDATE SET
                    subsystem = excluded.subsystem,
                    linked_pr = excluded.linked_pr,
                    linked_issue = excluded.linked_issue,
                    duplicate_of = excluded.duplicate_of,
                    cluster_id = excluded.cluster_id,
                    triage_verdict = excluded.triage_verdict,
                    confidence = excluded.confidence,
                    reason = excluded.reason,
                    target_files_json = excluded.target_files_json,
                    rerank_candidates_json = excluded.rerank_candidates_json,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        t.item_type,
                        t.item_number,
                        t.subsystem,
                        t.linked_pr,
                        t.linked_issue,
                        t.duplicate_of,
                        t.cluster_id,
                        t.triage_verdict,
                        t.confidence,
                        t.reason,
                        json.dumps(t.target_files),
                        json.dumps(t.rerank_candidates),
                        now,
                    )
                    for t in links
                ],
            )

    def load_triage_links(self) -> dict[tuple[str, int], TriageLinkResult]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM triage_links").fetchall()
        out: dict[tuple[str, int], TriageLinkResult] = {}
        for r in rows:
            out[(r["item_type"], r["item_number"])] = TriageLinkResult(
                item_type=r["item_type"],
                item_number=r["item_number"],
                subsystem=r["subsystem"],
                linked_pr=r["linked_pr"],
                linked_issue=r["linked_issue"],
                duplicate_of=r["duplicate_of"],
                cluster_id=r["cluster_id"],
                triage_verdict=r["triage_verdict"],
                confidence=float(r["confidence"]),
                reason=r["reason"],
                target_files=json.loads(r["target_files_json"]),
                rerank_candidates=json.loads(r["rerank_candidates_json"]),
            )
        return out


class BacklogSyncer:
    """Fetches all open PRs and issues in bulk via GraphQL + local git PR ref sync."""

    def __init__(
        self,
        repo: str = "MemPalace/mempalace",
        repo_root: Path = REPO_ROOT,
        store: Optional[BacklogStore] = None,
        remote: str = "origin",
    ):
        self.repo = repo
        self.owner, self.name = repo.split("/", 1)
        self.repo_root = Path(repo_root)
        self.store = store or BacklogStore()
        self.remote = remote

    def _run_graphql(
        self,
        query: str,
        cursor: Optional[str] = None,
        page_size: int = 25,
        max_retries: int = 4,
    ) -> dict[str, Any]:
        cur_size = max(5, page_size)
        last_err = ""
        for attempt in range(max_retries):
            cmd = [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={self.owner}",
                "-f",
                f"name={self.name}",
                "-F",
                f"pageSize={cur_size}",
            ]
            if cursor:
                cmd.extend(["-f", f"cursor={cursor}"])
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.repo_root),
            )
            if proc.returncode == 0:
                payload = json.loads(proc.stdout)
                if "errors" in payload:
                    last_err = f"GraphQL errors: {payload['errors']}"
                else:
                    return payload
            else:
                last_err = proc.stderr.strip()

            # On transient GitHub 502/503/504 timeouts, halve page size and back off
            if any(
                code in last_err
                for code in ("502", "503", "504", "timeout", "Something went wrong")
            ):
                cur_size = max(5, cur_size // 2)
                wait_s = 1.5 * (attempt + 1)
                logger.warning(
                    "GitHub GraphQL transient failure (%s); retrying with pageSize=%d in %.1fs",
                    last_err[:120],
                    cur_size,
                    wait_s,
                )
                time.sleep(wait_s)
                continue
            break
        raise RuntimeError(f"gh graphql failed: {last_err}")

    def fetch_all_open_prs(
        self,
        max_prs: Optional[int] = None,
        page_size: int = 25,
    ) -> list[BacklogPR]:
        prs: list[BacklogPR] = []
        cursor: Optional[str] = None
        while True:
            payload = self._run_graphql(OPEN_PRS_GRAPHQL, cursor=cursor, page_size=page_size)
            conn = payload["data"]["repository"]["pullRequests"]
            for node in conn["nodes"]:
                if not node:
                    continue
                author_login = (node.get("author") or {}).get("login") or "ghost"
                commits_nodes = (node.get("commits") or {}).get("nodes") or []
                commit_obj = commits_nodes[0]["commit"] if commits_nodes else {}
                commit_author = commit_obj.get("author") or {}
                rollup = commit_obj.get("statusCheckRollup") or {}
                contexts = (rollup.get("contexts") or {}).get("nodes") or []
                checks = []
                for ctx in contexts:
                    if not ctx:
                        continue
                    if ctx.get("__typename") == "CheckRun":
                        checks.append(
                            {
                                "name": ctx.get("name", ""),
                                "conclusion": ctx.get("conclusion") or ctx.get("status") or "",
                            }
                        )
                    else:
                        checks.append(
                            {
                                "name": ctx.get("context", ""),
                                "conclusion": ctx.get("state") or "",
                            }
                        )
                reviews = []
                for rev in (node.get("latestReviews") or {}).get("nodes") or []:
                    if not rev:
                        continue
                    reviews.append(
                        {
                            "author": (rev.get("author") or {}).get("login") or "unknown",
                            "state": rev.get("state") or "",
                            "submittedAt": rev.get("submittedAt") or "",
                            "body": (rev.get("body") or "")[:400],
                        }
                    )
                prs.append(
                    BacklogPR(
                        number=int(node["number"]),
                        title=node.get("title") or "",
                        body=node.get("body") or "",
                        author=author_login,
                        author_name=commit_author.get("name") or author_login,
                        author_email=commit_author.get("email") or "",
                        head_ref=node.get("headRefName") or "",
                        head_oid=node.get("headRefOid") or "",
                        base_ref=node.get("baseRefName") or "develop",
                        is_draft=bool(node.get("isDraft", False)),
                        mergeable=node.get("mergeable") or "",
                        merge_state_status=node.get("mergeStateStatus") or "",
                        review_decision=node.get("reviewDecision") or "",
                        additions=int(node.get("additions") or 0),
                        deletions=int(node.get("deletions") or 0),
                        changed_files_count=int(node.get("changedFiles") or 0),
                        files=[
                            f["path"]
                            for f in ((node.get("files") or {}).get("nodes") or [])
                            if f and f.get("path")
                        ],
                        labels=[
                            lb["name"]
                            for lb in ((node.get("labels") or {}).get("nodes") or [])
                            if lb and lb.get("name")
                        ],
                        reviews=reviews,
                        status_checks=checks,
                        closing_issues=[
                            int(ci["number"])
                            for ci in (
                                (node.get("closingIssuesReferences") or {}).get("nodes") or []
                            )
                            if ci and ci.get("number")
                        ],
                        created_at=node.get("createdAt") or "",
                        updated_at=node.get("updatedAt") or "",
                    )
                )
                if max_prs and len(prs) >= max_prs:
                    return prs
            page_info = conn["pageInfo"]
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
        return prs

    def fetch_all_open_issues(
        self,
        max_issues: Optional[int] = None,
        page_size: int = 100,
    ) -> list[BacklogIssue]:
        issues: list[BacklogIssue] = []
        cursor: Optional[str] = None
        while True:
            payload = self._run_graphql(OPEN_ISSUES_GRAPHQL, cursor=cursor, page_size=page_size)
            conn = payload["data"]["repository"]["issues"]
            for node in conn["nodes"]:
                if not node:
                    continue
                issues.append(
                    BacklogIssue(
                        number=int(node["number"]),
                        title=node.get("title") or "",
                        body=node.get("body") or "",
                        author=(node.get("author") or {}).get("login") or "ghost",
                        labels=[
                            lb["name"]
                            for lb in ((node.get("labels") or {}).get("nodes") or [])
                            if lb and lb.get("name")
                        ],
                        comments_count=int((node.get("comments") or {}).get("totalCount") or 0),
                        created_at=node.get("createdAt") or "",
                        updated_at=node.get("updatedAt") or "",
                    )
                )
                if max_issues and len(issues) >= max_issues:
                    return issues
            page_info = conn["pageInfo"]
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
        return issues

    def get_local_pr_refs(self) -> dict[int, str]:
        """Return currently cached local `refs/remotes/pr/<num>` -> commit OID."""
        proc = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/pr/"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.repo_root),
        )
        refs: dict[int, str] = {}
        if proc.returncode != 0:
            return refs
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) != 2:
                continue
            refname, oid = parts
            suffix = refname.removeprefix("refs/remotes/pr/")
            if suffix.isdigit():
                refs[int(suffix)] = oid
        return refs

    def fetch_pr_refs(self, prs: list[BacklogPR], chunk_size: int = 80) -> tuple[int, int, int]:
        """Incrementally fetch missing/stale PR head refs into `refs/remotes/pr/<n>`."""
        existing = self.get_local_pr_refs()
        to_fetch: list[BacklogPR] = []
        skipped = 0
        for pr in prs:
            if existing.get(pr.number) == pr.head_oid and pr.head_oid:
                skipped += 1
            else:
                to_fetch.append(pr)

        fetched = 0
        failed = 0
        for idx in range(0, len(to_fetch), chunk_size):
            chunk = to_fetch[idx : idx + chunk_size]
            refspecs = [f"+refs/pull/{pr.number}/head:refs/remotes/pr/{pr.number}" for pr in chunk]
            proc = subprocess.run(
                ["git", "fetch", self.remote, "--no-tags", "--quiet", *refspecs],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.repo_root),
            )
            if proc.returncode == 0:
                fetched += len(chunk)
            else:
                # Fallback: fetch in smaller groups so one deleted/corrupt PR ref doesn't abort all
                logger.warning(
                    "Batch git fetch chunk failed (%s); falling back to smaller chunks",
                    proc.stderr.strip()[:200],
                )
                for pr in chunk:
                    p2 = subprocess.run(
                        [
                            "git",
                            "fetch",
                            self.remote,
                            "--no-tags",
                            "--quiet",
                            f"+refs/pull/{pr.number}/head:refs/remotes/pr/{pr.number}",
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        cwd=str(self.repo_root),
                    )
                    if p2.returncode == 0:
                        fetched += 1
                    else:
                        failed += 1
        return fetched, skipped, failed

    def complete_truncated_file_lists(self, prs: list[BacklogPR], base_sha: str) -> int:
        """Replace file lists the GraphQL page cut short with the full list from git.

        The bulk query returns only the first page of `files`. Routing, lint,
        conflict and scope checks all read that list, so a large PR would be judged
        on part of its diff. Returns how many PRs were completed; a PR whose head
        ref is not available locally keeps its partial list.
        """
        completed = 0
        for pr in prs:
            if pr.changed_files_count <= len(pr.files):
                continue
            proc = subprocess.run(
                [
                    "git",
                    "diff",
                    "--name-only",
                    f"{base_sha}...refs/remotes/pr/{pr.number}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.repo_root),
            )
            names = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            if proc.returncode != 0 or not names:
                logger.warning(
                    "PR #%d lists %d of %d changed files and its head ref is unavailable",
                    pr.number,
                    len(pr.files),
                    pr.changed_files_count,
                )
                continue
            pr.files = names
            completed += 1
        return completed

    def resolve_develop_sha(self, ref: str = "origin/develop") -> str:
        if ref.startswith(f"{self.remote}/"):
            branch = ref.removeprefix(f"{self.remote}/")
            subprocess.run(
                ["git", "fetch", self.remote, branch, "--quiet"],
                capture_output=True,
                text=True,
                cwd=str(self.repo_root),
            )
        proc = subprocess.run(
            ["git", "rev-parse", ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.repo_root),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Could not resolve git ref {ref}: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def sync(
        self,
        fetch_refs: bool = True,
        base_ref: str = "develop",
        max_prs: Optional[int] = None,
        max_issues: Optional[int] = None,
    ) -> SyncSummary:
        """Run full GraphQL sync + cross-link closing issues + optional local PR ref fetch."""
        prs = self.fetch_all_open_prs(max_prs=max_prs)
        issues = self.fetch_all_open_issues(max_issues=max_issues)

        # Back-populate issue.linked_prs from PR closingIssuesReferences
        issue_to_prs: dict[int, list[int]] = {}
        for pr in prs:
            for issue_num in pr.closing_issues:
                issue_to_prs.setdefault(issue_num, []).append(pr.number)
        for issue in issues:
            issue.linked_prs = sorted(set(issue_to_prs.get(issue.number, [])))

        develop_sha = self.resolve_develop_sha(base_ref)

        fetched = skipped = failed = 0
        if fetch_refs and prs:
            fetched, skipped, failed = self.fetch_pr_refs(prs)
        self.complete_truncated_file_lists(prs, develop_sha)

        self.store.replace_prs(prs)
        self.store.replace_issues(issues)

        synced_at = datetime.now(timezone.utc).isoformat()
        self.store.set_meta("repo", self.repo)
        self.store.set_meta("develop_sha", develop_sha)
        self.store.set_meta("synced_at", synced_at)

        return SyncSummary(
            repo=self.repo,
            develop_sha=develop_sha,
            pr_count=len(prs),
            issue_count=len(issues),
            refs_fetched=fetched,
            refs_skipped_cached=skipped,
            refs_failed=failed,
            synced_at=synced_at,
        )
