"""Review Panel: orchestrates all audit specialists across community and internal PRs."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

from tools.pipeline.core.github_client import GitHubClient
from tools.pipeline.core.logstream_bus import LogstreamBus
from tools.pipeline.core.models import AuditCheckResult, PRReviewAudit, ReviewVerdict
from tools.pipeline.queue.rebase_guardian import RebaseGuardian
from tools.pipeline.review.architecture import ArchitectureGuardian
from tools.pipeline.review.community_scribe import CommunityFeedbackSynthesizer
from tools.pipeline.review.deterministic import DeterministicGatekeeper
from tools.pipeline.review.security import SecurityAuditor

logger = logging.getLogger("tools.pipeline.panel")
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# Known internal bot / maintainer accounts
INTERNAL_AUTHORS = {"igorls", "mempalace-bot", "mempalace-worker", "copilot-pull-request-reviewer"}


class ReviewPanel:
    """Coordinates deterministic, security, and architectural review for a PR."""

    def __init__(
        self,
        github_client: Optional[GitHubClient] = None,
        logstream_bus: Optional[LogstreamBus] = None,
    ):
        self.github = github_client or GitHubClient()
        self.logstream = logstream_bus or LogstreamBus()
        self.gatekeeper = DeterministicGatekeeper()
        self.security = SecurityAuditor()
        self.architecture = ArchitectureGuardian()
        self.guardian = RebaseGuardian(github_client=self.github)
        self.scribe = CommunityFeedbackSynthesizer()

    @staticmethod
    def _classify_status_checks(status_checks: list[dict]) -> tuple[list[str], list[str]]:
        """Split a status rollup into `(failed, unfinished)` check descriptions.

        Only a completed SUCCESS / NEUTRAL / SKIPPED counts as passing: a run that
        is queued, in progress, cancelled or timed out has not verified the head.
        """
        failed: list[str] = []
        unfinished: list[str] = []
        for check in status_checks:
            if not check:
                continue
            if "context" in check or check.get("__typename") == "StatusContext":
                name = check.get("context") or "status"
                url = check.get("targetUrl") or ""
                state = str(check.get("state") or "").upper()
                if state == "SUCCESS":
                    continue
                target = unfinished if state in ("PENDING", "EXPECTED", "") else failed
                target.append(f"'{name}' is {state or 'UNKNOWN'} {url}".rstrip())
                continue
            name = check.get("name") or "check"
            url = check.get("detailsUrl") or ""
            status = str(check.get("status") or "").upper()
            conclusion = str(check.get("conclusion") or "").upper()
            if status and status != "COMPLETED":
                unfinished.append(f"'{name}' is {status} {url}".rstrip())
            elif conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                continue
            elif conclusion:
                failed.append(f"'{name}' concluded {conclusion} {url}".rstrip())
            else:
                unfinished.append(f"'{name}' has no conclusion {url}".rstrip())
        return failed, unfinished

    def _run_stage_b_tests(
        self,
        head_oid: str,
        test_files: list[str],
        pr_id: Optional[int] = None,
    ) -> tuple[bool, str]:
        """Run tests in a throwaway worktree at head_oid.

        Anything that stops the tests from running is reported as not passed, so
        a merge verdict always rests on a real run.
        """
        if not test_files:
            return True, "No test files modified; non-test PR."
        if not head_oid:
            return False, "Tests not run: the PR reports no head commit."

        worktree_path = REPO_ROOT / ".worktrees" / f"audit-{head_oid[:7]}"
        worktree_path.parent.mkdir(parents=True, exist_ok=True)

        def _add_worktree() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "worktree", "add", "--detach", str(worktree_path), head_oid],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
            )

        try:
            if worktree_path.exists():
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(worktree_path)],
                    capture_output=True,
                    cwd=str(REPO_ROOT),
                )
            add_proc = _add_worktree()
            if add_proc.returncode != 0 and pr_id is not None:
                # A fork PR's head commit is not local until its pull ref is fetched.
                subprocess.run(
                    ["git", "fetch", "origin", "--no-tags", "--quiet", f"refs/pull/{pr_id}/head"],
                    capture_output=True,
                    cwd=str(REPO_ROOT),
                )
                add_proc = _add_worktree()
            if add_proc.returncode != 0:
                return (
                    False,
                    f"Tests not run: could not check out {head_oid[:7]} "
                    f"({add_proc.stderr.strip()[:200]})",
                )

            target_tests = [
                str(worktree_path / t) for t in test_files if (worktree_path / t).is_file()
            ]
            if not target_tests:
                return True, "No executable test files found in worktree."

            proc = subprocess.run(
                ["uv", "run", "pytest", *target_tests, "-q"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(REPO_ROOT),
            )
            passed = proc.returncode == 0
            lines = [line.strip() for line in proc.stdout.strip().splitlines() if line.strip()]
            summary = lines[-1] if lines else proc.stderr.strip()
            return passed, f"`pytest {' '.join(test_files)} -q`: {summary}"
        except Exception as e:
            return False, f"Test execution error: {e}"
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(worktree_path)],
                capture_output=True,
                cwd=str(REPO_ROOT),
            )

    def _verify_workflow_sha_pins(self, diff: str) -> tuple[bool, list[str]]:
        """Verify immutable SHA pins against upstream GitHub API tags."""
        pattern = r"uses:\s*([a-zA-Z0-9_\-\./]+)@([0-9a-f]{40})\s+#\s*([v0-9.]+)"
        matches = re.findall(pattern, diff)
        if not matches:
            return True, ["No action pins found in workflow diff."]
        findings = []
        all_ok = True
        seen = set()
        for action_path, sha, tag in matches:
            key = f"{action_path}@{tag}"
            if key in seen:
                continue
            seen.add(key)
            parts = action_path.split("/")
            if len(parts) < 2:
                continue
            owner_repo = f"{parts[0]}/{parts[1]}"
            try:
                res = self.github._run_gh(["api", f"repos/{owner_repo}/git/ref/tags/{tag}"])
                data = json.loads(res.stdout)
                obj = data.get("object", {})
                target_sha = obj.get("sha")
                if obj.get("type") == "tag":
                    tag_res = self.github._run_gh(
                        ["api", f"repos/{owner_repo}/git/tags/{target_sha}"]
                    )
                    tag_data = json.loads(tag_res.stdout)
                    target_sha = tag_data.get("object", {}).get("sha")
                if target_sha == sha:
                    findings.append(f"OK: {action_path}@{sha[:7]} matches tag {tag}")
                else:
                    all_ok = False
                    findings.append(
                        f"MISMATCH: {action_path}@{sha} does not match {tag} (expected {target_sha})"
                    )
            except Exception as e:
                findings.append(f"NOT_VERIFIED: {action_path}@{tag} ({e})")
        return all_ok, findings

    def audit_pr(self, pr_id: int) -> PRReviewAudit:
        """Execute Stage A (Gate) and Stage B (Content) verification per protocol."""
        pr_data = self.github.get_pr(pr_id)
        author = pr_data.get("author", {}).get("login", "unknown")
        title = pr_data.get("title", "")
        head_ref = pr_data.get("headRefName", "")
        head_oid = pr_data.get("headRefOid", "")
        base_ref = pr_data.get("baseRefName", "develop")
        merge_status = pr_data.get("mergeStateStatus", "")
        mergeable = pr_data.get("mergeable", "")
        review_decision = pr_data.get("reviewDecision", "")
        status_checks = pr_data.get("statusCheckRollup", []) or []
        reviews = pr_data.get("reviews", []) or []
        commits = pr_data.get("commits", []) or []
        files = [f["path"] for f in pr_data.get("files", [])]

        is_internal = author in INTERNAL_AUTHORS or head_ref.startswith(
            ("worker/", "fix/", "refactor/")
        )

        gates_executed = ["review-state", "merge-state", "status-checks"]
        blocking_reasons = []
        unaddressed_items = []
        remediation_draft = ""
        test_proof = ""

        # ==========================================
        # STAGE A — FAST GATE (gh metadata only)
        # ==========================================

        # 1. Maintainer Review Gate (author self-reviews weight zero)
        external_reviews = [r for r in reviews if r.get("author", {}).get("login") != author]
        changes_requested_reviews = [
            r for r in external_reviews if r.get("state") == "CHANGES_REQUESTED"
        ]

        if review_decision == "CHANGES_REQUESTED" or changes_requested_reviews:
            latest_cr = changes_requested_reviews[-1] if changes_requested_reviews else None
            reviewer = (
                latest_cr.get("author", {}).get("login", "maintainer")
                if latest_cr
                else "maintainer"
            )
            cr_date = latest_cr.get("submittedAt", "") if latest_cr else ""
            cr_body = latest_cr.get("body", "") if latest_cr else ""

            commits_after = (
                [c for c in commits if c.get("committedDate", "") > cr_date] if cr_date else commits
            )

            items = re.findall(r"(?:^|\n)\s*(\d+\.\s+[^\n]+)", cr_body)
            if not items:
                items = [cr_body[:120] + "..."] if cr_body else ["Maintainer requested changes."]

            unaddressed_items.extend(items)
            reason = f"Maintainer @{reviewer} requested changes on {cr_date[:10]} (reviewDecision: CHANGES_REQUESTED)."
            if not commits_after:
                reason += " Zero commits pushed since review."
            else:
                reason += (
                    f" {len(commits_after)} commit(s) pushed but required items remain unaddressed."
                )
            blocking_reasons.append(reason)

            audit = PRReviewAudit(
                pr_id=pr_id,
                title=title,
                author=author,
                head_ref=head_ref,
                head_oid=head_oid,
                base_ref=base_ref,
                is_internal=is_internal,
                files=files,
                verdict=ReviewVerdict.BLOCKED,
                summary=reason,
                blocking_reasons=blocking_reasons,
                unaddressed_items=unaddressed_items,
                gates_executed=gates_executed,
                gates_skipped=["lint", "tests", "ast-security", "architecture"],
                test_proof="Stage A Gate: Review changes requested by maintainer.",
            )
            self.logstream.publish_review_verdict(audit)
            return audit

        # 2. Merge Conflict Gate
        if mergeable == "CONFLICTING" or merge_status == "DIRTY":
            reason = f"PR has merge conflicts with develop (mergeStateStatus: {merge_status}, mergeable: {mergeable})."
            for f in files:
                if f == "mempalace/mcp_server.py":
                    reason += " Branch collision: 'mempalace/mcp_server.py' was decomposed into 'mempalace/mcp_server/'."
                elif f == "mempalace/cli.py":
                    reason += " Branch collision: 'mempalace/cli.py' was decomposed into 'mempalace/cli/'."
            blocking_reasons.append(reason)

            audit = PRReviewAudit(
                pr_id=pr_id,
                title=title,
                author=author,
                head_ref=head_ref,
                head_oid=head_oid,
                base_ref=base_ref,
                is_internal=is_internal,
                files=files,
                verdict=ReviewVerdict.BLOCKED,
                summary=reason,
                blocking_reasons=blocking_reasons,
                gates_executed=gates_executed,
                gates_skipped=["lint", "tests", "ast-security", "architecture"],
                test_proof="Stage A Gate: Git merge conflict with develop.",
            )
            self.logstream.publish_review_verdict(audit)
            return audit

        # 3. Status Check Rollup Gate
        failed_checks, unfinished_checks = self._classify_status_checks(status_checks)
        if failed_checks or unfinished_checks or not status_checks:
            for desc in failed_checks:
                blocking_reasons.append(f"CI check {desc} on head {head_oid[:7]}")
            for desc in unfinished_checks:
                blocking_reasons.append(f"CI check {desc} on head {head_oid[:7]}")
            if failed_checks:
                ci_summary = (
                    f"{len(failed_checks)} CI check(s) did not pass on head {head_oid[:7]}."
                )
            elif unfinished_checks:
                ci_summary = f"{len(unfinished_checks)} CI check(s) have not finished on head {head_oid[:7]}."
            else:
                ci_summary = f"No CI checks reported for head {head_oid[:7]}."
                blocking_reasons.append(ci_summary)

            audit = PRReviewAudit(
                pr_id=pr_id,
                title=title,
                author=author,
                head_ref=head_ref,
                head_oid=head_oid,
                base_ref=base_ref,
                is_internal=is_internal,
                files=files,
                verdict=ReviewVerdict.NOT_READY,
                summary=ci_summary,
                blocking_reasons=blocking_reasons,
                gates_executed=gates_executed,
                gates_skipped=["tests"],
                test_proof=f"Stage A Gate: {ci_summary}",
            )
            self.logstream.publish_review_verdict(audit)
            return audit

        # ==========================================
        # STAGE B — CONTENT VERIFICATION
        # ==========================================
        diff = self.github.get_pr_diff(pr_id)
        checks = {}

        # 1. AST Security Diff Audit
        gates_executed.append("ast-security")
        checks["security"] = self.security.audit_diff(diff, files)

        # 2. Architectural Invariant Audit
        gates_executed.append("architecture")
        checks["architecture"] = self.architecture.audit_code(diff, files)

        # 3. Version Guard Manifest Audit
        if any(
            f
            in {
                "pyproject.toml",
                "uv.lock",
                ".pre-commit-config.yaml",
                "website/package.json",
                ".github/workflows/ci.yml",
            }
            for f in files
        ):
            gates_executed.append("version-guard")
            checks["version_guard"] = self.gatekeeper.check_version_guard()

        # 4. Ruff Check & Ruff Format Check on PR files at head_oid
        gates_executed.append(f"lint@{head_oid[:7]}")
        checks["ruff"] = self.gatekeeper.check_ruff(files, head_oid=head_oid)

        # 5. Workflow SHA Pin verification
        sha_pin_findings = []
        if any(f.startswith(".github/workflows/") for f in files):
            gates_executed.append("sha-pin-verify")
            sha_ok, sha_pin_findings = self._verify_workflow_sha_pins(diff)
            if not sha_ok:
                checks["sha_pins"] = AuditCheckResult(
                    check_name="sha_pins",
                    passed=False,
                    findings=sha_pin_findings,
                )

        # 6. Test Execution in Throwaway Worktree
        test_files = [f for f in files if f.startswith("tests/") and f.endswith(".py")]
        gates_executed.append(f"tests@{head_oid[:7]}")
        tests_passed, test_summary = self._run_stage_b_tests(head_oid, test_files, pr_id=pr_id)
        test_proof = test_summary

        if not tests_passed:
            checks["tests"] = AuditCheckResult(
                check_name="tests",
                passed=False,
                findings=[test_summary],
            )

        # Determine Final Verdict
        if (
            not checks["security"].passed
            or not checks["architecture"].passed
            or ("sha_pins" in checks and not checks["sha_pins"].passed)
        ):
            verdict = ReviewVerdict.BLOCKED
            blocking_reasons.extend(checks["security"].findings + checks["architecture"].findings)
            summary = "Blocked by security or architectural invariant failure."
        elif not checks["ruff"].passed:
            # Deterministic lint failure
            format_diff = checks["ruff"].details.get("format_diff", "")
            if format_diff:
                verdict = ReviewVerdict.FIX_FIRST
                remediation_draft = f"```diff\n{format_diff}\n```"
                summary = "Ruff formatting check failed. Ready-to-post diff available."
                blocking_reasons.extend(checks["ruff"].findings)
            else:
                verdict = ReviewVerdict.FIX_FIRST
                summary = "Ruff lint check failed."
                blocking_reasons.extend(checks["ruff"].findings)
        elif not tests_passed:
            verdict = ReviewVerdict.NOT_READY
            summary = f"Stage B test execution failed on head {head_oid[:7]}."
            blocking_reasons.append(test_summary)
        else:
            verdict = ReviewVerdict.MERGE
            if sha_pin_findings:
                test_proof = f"Workflow SHA pins verified: {'; '.join(sha_pin_findings)}"
            summary = f"Passed all Stage A gates and Stage B content audits on head {head_oid[:7]}."

        audit = PRReviewAudit(
            pr_id=pr_id,
            title=title,
            author=author,
            head_ref=head_ref,
            head_oid=head_oid,
            base_ref=base_ref,
            is_internal=is_internal,
            checks=checks,
            files=files,
            verdict=verdict,
            summary=summary,
            blocking_reasons=blocking_reasons,
            unaddressed_items=unaddressed_items,
            remediation_draft=remediation_draft,
            gates_executed=gates_executed,
            gates_skipped=[],
            test_proof=test_proof,
        )

        # Publish to MemPalace logstream (room=reviews, topic=merge-queue)
        self.logstream.publish_review_verdict(audit)

        return audit

    def audit_batch(self, limit: int = 5) -> list[PRReviewAudit]:
        """Audit a batch of open PRs."""
        prs = self.github.get_open_prs(limit=limit)
        results = []
        for pr in prs:
            pr_id = pr["number"]
            try:
                res = self.audit_pr(pr_id)
                results.append(res)
            except Exception as e:
                logger.error("Failed auditing PR #%d: %s", pr_id, e)
        return results
