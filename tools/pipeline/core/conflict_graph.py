"""Zero-token static conflict graph & deterministic PR analyzer using `git merge-tree`.

Evaluates hundreds of open PRs in seconds without creating git worktrees:
- In-memory 3-way merge check against `develop` (`git merge-tree --write-tree`)
- Exact merged-tree `ruff check` + `ruff format --check` + AST invariant & security audit
- Maintainer `CHANGES_REQUESTED`, draft, and base-branch gates
- Pairwise compatibility matrix across clean PRs that touch overlapping files
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

from tools.pipeline.core.ast_index import (
    RepoASTIndex,
    classify_files_subsystem,
    classify_risk_tier,
)
from tools.pipeline.core.models import BacklogPR, GateStatus, PRStaticAnalysis
from tools.pipeline.review.ast_invariants import ASTInvariantAuditor
from tools.pipeline.review.surface_filter import PublicSurfaceRouter

logger = logging.getLogger("tools.pipeline.conflict_graph")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


class ConflictGraphEngine:
    """Runs 0-token git merge-tree analysis, merged-tree linting, and pairwise conflict checks."""

    def __init__(
        self,
        repo_root: Path = REPO_ROOT,
        ast_index: Optional[RepoASTIndex] = None,
        ast_auditor: Optional[ASTInvariantAuditor] = None,
        surface_router: Optional[PublicSurfaceRouter] = None,
        target_branch: str = "develop",
    ):
        # Branch the trains land on; a PR opened against any other base must not
        # be stacked onto it (it would be closed as landed without reaching its base).
        self.target_branch = target_branch.removeprefix("origin/")
        self.repo_root = Path(repo_root)
        self.ast_index = ast_index or RepoASTIndex(repo_root=self.repo_root)
        self.ast_auditor = ast_auditor or ASTInvariantAuditor()
        self.surface_router = surface_router or PublicSurfaceRouter()

    def _git(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.repo_root),
        )

    def merge_tree_check(
        self,
        base_ref: str,
        head_ref: str,
        merge_base: Optional[str] = None,
    ) -> tuple[str, str, list[str]]:
        """Run `git merge-tree --write-tree` and return (status, tree_oid, conflict_files)."""
        cmd = ["merge-tree", "--write-tree"]
        if merge_base:
            cmd.append(f"--merge-base={merge_base}")
        cmd.extend([base_ref, head_ref])

        proc = self._git(cmd)
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        tree_oid = lines[0] if lines and re.fullmatch(r"[0-9a-f]{40}", lines[0]) else ""

        if proc.returncode == 0:
            return "clean", tree_oid, []
        if proc.returncode == 1:
            conflicts: list[str] = []
            for ln in lines[1:]:
                # Parse stage table lines (tab-separated path) or CONFLICT lines
                if "\t" in ln:
                    path = ln.split("\t", 1)[1].strip()
                    if path and path not in conflicts:
                        conflicts.append(path)
                else:
                    m = re.search(r"Merge conflict in (.+)$", ln)
                    if m:
                        path = m.group(1).strip()
                        if path not in conflicts:
                            conflicts.append(path)
            return "conflict", tree_oid, conflicts

        stderr = proc.stderr.strip()
        if "Not a valid object name" in stderr or "bad revision" in stderr:
            return "missing_ref", "", []
        return "error", "", [stderr[:200]] if stderr else []

    def _read_blob(self, tree_or_commit: str, file_path: str) -> Optional[str]:
        proc = self._git(["show", f"{tree_or_commit}:{file_path}"])
        if proc.returncode != 0:
            return None
        return proc.stdout

    def _check_ruff_on_tree(
        self,
        tree_or_commit: str,
        py_files: list[str],
    ) -> tuple[bool, list[str]]:
        findings: list[str] = []
        for py_f in py_files:
            content = self._read_blob(tree_or_commit, py_f)
            if content is None:
                continue  # Deleted in PR
            res_lint = subprocess.run(
                [sys.executable, "-m", "ruff", "check", "--stdin-filename", py_f, "-"],
                input=content,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.repo_root),
            )
            if res_lint.returncode != 0:
                first_lines = "\n".join(res_lint.stdout.strip().splitlines()[:4])
                findings.append(f"ruff check failed on {py_f}: {first_lines}")

            res_fmt = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ruff",
                    "format",
                    "--check",
                    "--stdin-filename",
                    py_f,
                    "-",
                ],
                input=content,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.repo_root),
            )
            if res_fmt.returncode != 0:
                findings.append(f"ruff format mismatch on {py_f}")

        return len(findings) == 0, findings

    def analyze_pr(
        self,
        pr: BacklogPR,
        develop_sha: str,
        run_ruff: bool = True,
    ) -> PRStaticAnalysis:
        """Analyze one open PR purely locally with 0 LLM tokens and 0 GitHub API calls."""
        subsystem = classify_files_subsystem(pr.files)
        risk_tier = classify_risk_tier(pr.files, pr.additions, pr.deletions)
        impacted_tests = self.ast_index.impacted_tests_for_files(pr.files)

        pr_ref = f"refs/remotes/pr/{pr.number}"
        mt_status, mt_oid, conflict_files = self.merge_tree_check(develop_sha, pr_ref)
        if mt_status == "missing_ref" and pr.head_oid:
            mt_status, mt_oid, conflict_files = self.merge_tree_check(develop_sha, pr.head_oid)

        gate_reasons: list[str] = []

        # Structural metadata checks (e.g., decomposed god-file collisions)
        meta_findings = self.ast_auditor.audit_changed_files_metadata(pr.files)

        # Check AST invariants + security + ruff on merged tree (or PR head if conflict)
        inspect_ref = mt_oid if (mt_status == "clean" and mt_oid) else pr_ref
        py_files = [f for f in pr.files if f.endswith(".py")]

        ast_findings: list[str] = list(meta_findings)
        sec_findings: list[str] = []
        if mt_status != "missing_ref" and py_files:
            for py_f in py_files[:40]:
                src = self._read_blob(inspect_ref, py_f)
                if src is None:
                    continue
                ast_res, sec_res = self.ast_auditor.audit_python_source(py_f, src)
                ast_findings.extend(ast_res.findings)
                sec_findings.extend(sec_res.findings)

        ruff_ok = True
        ruff_findings: list[str] = []
        if run_ruff and mt_status == "clean" and mt_oid and py_files:
            ruff_ok, ruff_findings = self._check_ruff_on_tree(mt_oid, py_files[:40])

        ast_ok = len(ast_findings) == 0
        sec_ok = len(sec_findings) == 0

        # Maintainer CHANGES_REQUESTED check (ignore self-reviews)
        external_cr = [
            r
            for r in pr.reviews
            if r.get("state") == "CHANGES_REQUESTED" and r.get("author") != pr.author
        ]

        # Decide final deterministic GateStatus
        if pr.is_draft:
            gate_status = GateStatus.DRAFT
            gate_reasons.append("PR is marked as Draft")
        elif pr.base_ref != self.target_branch:
            gate_status = GateStatus.WRONG_BASE
            gate_reasons.append(
                f"PR targets base branch '{pr.base_ref}', not the train target '{self.target_branch}'"
            )
        elif pr.review_decision == "CHANGES_REQUESTED" or external_cr:
            gate_status = GateStatus.CHANGES_REQUESTED
            reviewers = sorted({r.get("author", "maintainer") for r in external_cr})
            gate_reasons.append(f"Changes requested by {', '.join(reviewers) or 'maintainer'}")
        elif mt_status == "conflict":
            gate_status = GateStatus.CONFLICT
            gate_reasons.append(
                f"git merge-tree conflict with develop ({len(conflict_files)} file(s): {', '.join(conflict_files[:5])})"
            )
        elif mt_status != "clean":
            gate_status = GateStatus.CONFLICT
            gate_reasons.append(f"Could not verify clean merge-tree ({mt_status})")
        elif not (ruff_ok and ast_ok and sec_ok):
            gate_status = GateStatus.STATIC_FAIL
            if not ruff_ok:
                gate_reasons.append(f"Ruff failed ({len(ruff_findings)} finding(s))")
            if not ast_ok:
                gate_reasons.append(f"AST/invariant check failed ({len(ast_findings)} finding(s))")
            if not sec_ok:
                gate_reasons.append(f"Security AST check failed ({len(sec_findings)} finding(s))")
        else:
            # Strict Bugfix/Perf/Test/Docs policy: check if this clean PR expands public surface or governance
            diff_text = ""
            if mt_oid and pr.files:
                dproc = self._git(
                    ["diff", "--unified=0", develop_sha, mt_oid, "--", *pr.files[:60]]
                )
                if dproc.returncode == 0:
                    diff_text = dproc.stdout
            surface = self.surface_router.classify(pr.title, pr.files, diff_text)
            if surface.route == "PRODUCT_QUEUE":
                gate_status = GateStatus.PRODUCT_QUEUE
                gate_reasons.extend(surface.reasons)
            elif surface.route == "GOVERNANCE_STANDALONE":
                gate_status = GateStatus.GOVERNANCE_STANDALONE
                gate_reasons.extend(surface.reasons)
            else:
                gate_status = GateStatus.CLEAN

        return PRStaticAnalysis(
            pr_number=pr.number,
            head_oid=pr.head_oid,
            develop_sha=develop_sha,
            merge_tree_status=mt_status,
            merge_tree_oid=mt_oid,
            conflict_files=conflict_files,
            subsystem=subsystem,
            risk_tier=risk_tier,
            ruff_ok=ruff_ok,
            ruff_findings=ruff_findings,
            ast_ok=ast_ok,
            ast_findings=ast_findings,
            security_ok=sec_ok,
            security_findings=sec_findings,
            version_ok=True,
            impacted_tests=impacted_tests,
            gate_status=gate_status,
            gate_reasons=gate_reasons,
        )

    def analyze_all_prs(
        self,
        prs: list[BacklogPR],
        develop_sha: str,
        *,
        run_ruff: bool = True,
        max_workers: int = 8,
    ) -> dict[int, PRStaticAnalysis]:
        """Analyze all open PRs concurrently using threads (I/O-bound git/ruff subprocesses)."""
        self.ast_index.ensure_built()
        results: dict[int, PRStaticAnalysis] = {}
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = {
                pool.submit(self.analyze_pr, pr, develop_sha, run_ruff): pr.number for pr in prs
            }
            for fut in as_completed(futs):
                num = futs[fut]
                try:
                    results[num] = fut.result()
                except Exception as exc:
                    logger.warning("Static analysis failed for PR #%d: %s", num, exc)
        return results

    def compute_pairwise_conflicts(
        self,
        prs: list[BacklogPR],
        analyses: dict[int, PRStaticAnalysis],
        develop_sha: str,
    ) -> dict[int, set[int]]:
        """For CLEAN PRs that share >=1 file, test real 3-way merge compatibility."""
        clean_prs = [
            pr
            for pr in prs
            if pr.number in analyses
            and analyses[pr.number].gate_status == GateStatus.CLEAN
            and analyses[pr.number].merge_tree_oid
        ]
        # Build file -> list of clean PRs touching that file
        file_to_prs: dict[str, list[BacklogPR]] = {}
        for pr in clean_prs:
            for f in pr.files:
                file_to_prs.setdefault(f, []).append(pr)

        candidate_pairs: set[tuple[int, int]] = set()
        for overlapping in file_to_prs.values():
            if len(overlapping) < 2:
                continue
            nums = sorted(p.number for p in overlapping)
            for i in range(len(nums)):
                for j in range(i + 1, len(nums)):
                    candidate_pairs.add((nums[i], nums[j]))

        conflicts: dict[int, set[int]] = {p.number: set() for p in clean_prs}
        for a, b in sorted(candidate_pairs):
            tree_a = analyses[a].merge_tree_oid
            tree_b = analyses[b].merge_tree_oid
            status, _, _ = self.merge_tree_check(tree_a, tree_b, merge_base=develop_sha)
            if status != "clean":
                conflicts[a].add(b)
                conflicts[b].add(a)
        return conflicts
