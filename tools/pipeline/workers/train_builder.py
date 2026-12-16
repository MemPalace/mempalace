"""Phase 2 Track 1 Train Builder: assembles atomic-commit wave branches + Neon Blind Audit Packets.

Multi-layer defense-in-depth per stacked PR:
  Layer 0: Clean git merge onto `train/<wave_id>` in an isolated worktree + ruff + AST invariants
  Layer 1: `embeddinggemma-2` existing-helper & sibling-handler lookup
  Layer 3: `/v1/systemone` veto-only surgical defect gate (NEVER approves!)
  Layer 4: Per-commit impacted `pytest` verification + auto-quarantine on failure
  Output:  Local atomic-commit branch (`Co-authored-by` preserved) + Neon Blind Wave Audit Packet.
           Never pushes to GitHub or merges without explicit human approval.
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from tools.pipeline.core.ast_index import RepoASTIndex
from tools.pipeline.core.models import SubsystemWave, WaveItem
from tools.pipeline.review.ast_invariants import ASTInvariantAuditor
from tools.pipeline.review.systemone_gate import GateDecision, SystemOneDefectGate

logger = logging.getLogger("tools.pipeline.train_builder")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# One `Name <local@domain>` identity: no angle brackets in the name, no
# whitespace in the address, no control characters anywhere.
CO_AUTHOR_IDENTITY_RE = re.compile(
    r"[^<>\x00-\x1f\x7f]*[^<>\s\x00-\x1f\x7f] <[^<>\s\x00-\x1f\x7f]+@[^<>\s\x00-\x1f\x7f]+>"
)


@dataclass
class LandedTrainCommit:
    pr_number: int
    commit_sha: str
    title: str
    author: str
    co_author: str
    risk_tier: str
    impacted_tests_run: list[str] = field(default_factory=list)
    test_summary: str = ""
    systemone_decision: str = ""
    systemone_quality: float = -1.0
    flags: list[str] = field(default_factory=list)
    helper_overlaps: list[str] = field(default_factory=list)


@dataclass
class QuarantinedWaveItem:
    pr_number: int
    title: str
    stage: str
    reason: str


@dataclass
class TrainBuildResult:
    wave_id: str
    branch_name: str
    base_ref: str
    landed: list[LandedTrainCommit] = field(default_factory=list)
    quarantined: list[QuarantinedWaveItem] = field(default_factory=list)
    audit_packet_path: str = ""
    diff_path: str = ""
    full_suite_summary: str = ""


class TrainBuilder:
    """Assembles an atomic-commit subsystem train branch locally inside `.worktrees/`."""

    def __init__(
        self,
        *,
        repo_root: Path = REPO_ROOT,
        ast_index: Optional[RepoASTIndex] = None,
        ast_auditor: Optional[ASTInvariantAuditor] = None,
        defect_gate: Optional[SystemOneDefectGate] = None,
    ):
        self.repo_root = Path(repo_root)
        self.ast_index = ast_index or RepoASTIndex(repo_root=self.repo_root)
        self.ast_auditor = ast_auditor or ASTInvariantAuditor()
        self.defect_gate = defect_gate

    def _git(self, args: list[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(cwd or self.repo_root),
        )

    @staticmethod
    def _parse_failed_pytest_nodes(stdout: str) -> set[str]:
        """Extract failing test node IDs from pytest `-q --tb=no` output."""
        failed: set[str] = set()
        for line in stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("FAILED "):
                node = stripped[len("FAILED ") :].split(" - ", 1)[0].strip()
                if node:
                    failed.add(node)
        return failed

    def _run_impacted_pytest(
        self, worktree: Path, test_files: list[str]
    ) -> tuple[bool, str, set[str]]:
        existing = [
            t
            for t in test_files
            if not t.replace("\\", "/").startswith("tests/benchmarks/") and (worktree / t).is_file()
        ]
        if not existing:
            return True, "No impacted Python tests for touched files", set()
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *existing,
            "--ignore=tests/benchmarks",
            "-q",
            "--tb=no",
        ]
        if len(existing) > 1:
            cmd.extend(["-n", "auto", "--dist", "loadfile"])
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(worktree),
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        summary = lines[-1] if lines else proc.stderr.strip()[:200]
        failed_nodes = (
            self._parse_failed_pytest_nodes(proc.stdout) if proc.returncode != 0 else set()
        )
        return proc.returncode == 0, summary, failed_nodes

    def _collect_baseline_failures(
        self,
        worktree: Path,
        branch_name: str,
        base_sha: str,
        failing_files: list[str],
        cache: dict[str, set[str]],
    ) -> set[str]:
        """Measure pre-existing baseline failures on `base_sha` for specific test files (cached)."""
        uncached = [f for f in failing_files if f not in cache]
        if uncached:
            self._git(["checkout", "--detach", base_sha], cwd=worktree)
            try:
                _, _, base_failed = self._run_impacted_pytest(worktree, uncached)
            finally:
                self._git(["checkout", branch_name], cwd=worktree)
            for f in uncached:
                norm_f = f.replace("\\", "/")
                cache[f] = {
                    node
                    for node in base_failed
                    if node.replace("\\", "/").split("::", 1)[0] == norm_f
                }
        out: set[str] = set()
        for f in failing_files:
            out.update(cache.get(f, set()))
        return out

    def _check_ruff_in_worktree(self, worktree: Path, files: list[str]) -> tuple[bool, str]:
        py_files = [f for f in files if f.endswith(".py") and (worktree / f).is_file()]
        if not py_files:
            return True, ""
        p_chk = subprocess.run(
            [sys.executable, "-m", "ruff", "check", *py_files],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(worktree),
        )
        if p_chk.returncode != 0:
            return False, f"ruff check failed: {p_chk.stdout.strip()[:240]}"
        p_fmt = subprocess.run(
            [sys.executable, "-m", "ruff", "format", "--check", *py_files],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(worktree),
        )
        if p_fmt.returncode != 0:
            return False, f"ruff format failed on {py_files}"
        return True, ""

    def _resolve_content_co_authors(
        self,
        pr_ref: str,
        base_ref: str,
        fallback_co_author: str,
    ) -> list[str]:
        """Credit the authors of non-merge content commits, plus the co-authors they named."""
        # The squash drops the original messages, so a `Co-authored-by:` trailer
        # the contributor wrote would lose its credit unless it is copied here.
        seen: set[str] = set()
        trailers: list[str] = []
        for identity in [
            *self._commit_author_identities(pr_ref, base_ref),
            *self._trailer_identities(pr_ref, base_ref),
        ]:
            low = identity.lower()
            if low in seen:
                continue
            seen.add(low)
            trailers.append(f"Co-authored-by: {identity}")
        if not trailers and fallback_co_author:
            trailers.append(fallback_co_author)
        return trailers

    def _commit_author_identities(self, pr_ref: str, base_ref: str) -> list[str]:
        proc = self._git(["log", "--no-merges", "--format=%an <%ae>", f"{base_ref}..{pr_ref}"])
        if proc.returncode != 0:
            return []
        return [ln.strip() for ln in proc.stdout.splitlines() if "<" in ln]

    def _trailer_identities(self, pr_ref: str, base_ref: str) -> list[str]:
        """`Name <email>` values of `Co-authored-by:` trailers in the source commits.

        Trailer text is free-form and written by the contributor, so anything that
        is not a single well-formed identity is dropped rather than copied into a
        commit message on the target branch.
        """
        proc = self._git(
            [
                "log",
                "--no-merges",
                "--format=%(trailers:key=Co-authored-by,valueonly,unfold)",
                f"{base_ref}..{pr_ref}",
            ]
        )
        if proc.returncode != 0:
            return []
        identities: list[str] = []
        for line in proc.stdout.splitlines():
            identity = line.strip()
            if identity and CO_AUTHOR_IDENTITY_RE.fullmatch(identity):
                identities.append(identity)
        return identities

    def _trailer_only_credits(self, pr_ref: str, base_ref: str) -> list[str]:
        """Trailer identities that authored no commit in the PR: credit nobody can verify from git."""
        authors = {a.lower() for a in self._commit_author_identities(pr_ref, base_ref)}
        credits: list[str] = []
        for identity in self._trailer_identities(pr_ref, base_ref):
            if identity.lower() not in authors and identity not in credits:
                credits.append(identity)
        return credits

    def _build_commit_message(
        self,
        item: WaveItem,
        *,
        co_authors: Optional[list[str]] = None,
        verified_closes: Optional[set[int]] = None,
    ) -> str:
        """Build atomic commit message defaulting to `Refs #N` (never auto-closing unverified issues)."""
        lines = [f"{item.title} (#{item.number})"]
        verified = verified_closes or set()
        ref_lines: list[str] = []
        for inum in item.closes_issues:
            keyword = "Closes" if inum in verified else "Refs"
            ref_lines.append(f"{keyword} #{inum}")
        if ref_lines:
            lines.append("")
            lines.extend(ref_lines)

        trailers = [f"Source-PR: #{item.number}"]
        authors = (
            co_authors if co_authors is not None else ([item.co_author] if item.co_author else [])
        )
        for ca in authors:
            if ca and ca not in trailers:
                trailers.append(ca)
        lines.append("")
        lines.extend(trailers)
        return "\n".join(lines) + "\n"

    def _check_docs_hygiene(
        self,
        worktree_path: Path,
        staged_files: list[str],
        staged_diff: str,
        pr_ref: str,
        base_ref: str,
    ) -> list[str]:
        """0-token checks for stale-base docs regressions, prose deletions, and broken cited paths."""
        md_files = [f for f in staged_files if f.lower().endswith(".md")]
        if not md_files:
            return []

        flags: list[str] = []
        # 1. Verify backticked repo paths added in .md / CHANGELOG.md actually exist
        for mf in md_files:
            file_diff = self._git(["diff", "--cached", "--", mf], cwd=worktree_path).stdout
            path_res = self.ast_auditor.audit_markdown_cited_paths(mf, file_diff, worktree_path)
            flags.extend(f"Docs cited-path error: {f}" for f in path_res.findings)

            # 2. Detect deletion/replacement of existing Markdown prose lines
            deleted_prose = [
                ln[1:].strip()
                for ln in file_diff.splitlines()
                if ln.startswith("-") and not ln.startswith("---") and len(ln[1:].strip()) >= 20
            ]
            if len(deleted_prose) >= 2:
                flags.append(
                    f"Docs prose deletion in `{mf}` ({len(deleted_prose)} existing lines removed — verify no stale regression)"
                )

        # 3. Stale merge-base warning (>30 days behind base_ref) on docs PRs
        mb = self._git(["merge-base", base_ref, pr_ref]).stdout.strip()
        if mb:
            ts_str = self._git(["show", "-s", "--format=%ct", mb]).stdout.strip()
            if ts_str.isdigit():
                age_days = (datetime.now(timezone.utc).timestamp() - int(ts_str)) / 86400.0
                if age_days > 30.0:
                    flags.append(
                        f"Stale PR merge-base ({age_days:.0f} days old) touching Markdown — check for regressions against current docs"
                    )
        return flags

    def build_wave(
        self,
        wave: SubsystemWave,
        *,
        run_tests: bool = True,
        run_systemone_gate: bool = True,
        keep_branch: bool = True,
        audit_dir: Optional[Path] = None,
    ) -> TrainBuildResult:
        """Stack clean PR items as atomic commits in `.worktrees/train-<wave_id>`."""
        branch_name = f"train/{wave.wave_id}"
        worktree_path = self.repo_root / ".worktrees" / f"train-{wave.wave_id}"
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        out_dir = audit_dir or (self.repo_root / ".review-logs" / "audit_packets")
        out_dir.mkdir(parents=True, exist_ok=True)

        # Clean any stale worktree with the same wave_id
        if worktree_path.exists():
            self._git(["worktree", "remove", "--force", str(worktree_path)])

        add_proc = self._git(
            ["worktree", "add", "-B", branch_name, str(worktree_path), wave.target_branch]
        )
        if add_proc.returncode != 0:
            raise RuntimeError(
                f"Failed creating worktree for {branch_name}: {add_proc.stderr.strip()}"
            )

        result = TrainBuildResult(
            wave_id=wave.wave_id,
            branch_name=branch_name,
            base_ref=wave.target_branch,
        )

        baseline_failure_cache: dict[str, set[str]] = {}
        try:
            base_head_sha = self._git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()
            for item in wave.items:
                if item.item_type != "pr":
                    continue
                pr_ref = f"refs/remotes/pr/{item.number}"
                prev_head = self._git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()

                # 1. Squash-merge PR into staged index (produces 1 clean atomic commit per PR)
                merge_proc = self._git(["merge", "--squash", pr_ref], cwd=worktree_path)
                if merge_proc.returncode != 0:
                    self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                    self._git(["clean", "-fd"], cwd=worktree_path)
                    result.quarantined.append(
                        QuarantinedWaveItem(
                            pr_number=item.number,
                            title=item.title,
                            stage="git_merge",
                            reason=f"Merge conflict while stacking onto {branch_name}",
                        )
                    )
                    continue

                # Ensure staged changes exist (skip already-applied PRs)
                diff_cached = self._git(["diff", "--cached", "--name-only"], cwd=worktree_path)
                staged_files = [f.strip() for f in diff_cached.stdout.splitlines() if f.strip()]
                if not staged_files:
                    result.quarantined.append(
                        QuarantinedWaveItem(
                            pr_number=item.number,
                            title=item.title,
                            stage="empty_diff",
                            reason="No effective diff remaining on top of current train branch",
                        )
                    )
                    continue

                # Hard File-Scope Guard: prevent stacked/diverged PR branches from pulling unrelated files
                if item.files:
                    declared = {f.replace("\\", "/") for f in item.files}
                    extra = sorted(f for f in staged_files if f.replace("\\", "/") not in declared)
                    if extra:
                        self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                        self._git(["clean", "-fd"], cwd=worktree_path)
                        result.quarantined.append(
                            QuarantinedWaveItem(
                                pr_number=item.number,
                                title=item.title,
                                stage="unexpected_extra_files",
                                reason=(
                                    f"Pulled {len(extra)} undeclared file(s) outside PR file list "
                                    f"(likely stacked branch or stale base): {', '.join(extra[:4])}"
                                ),
                            )
                        )
                        continue

                # 2. Layer 0: Ruff + AST invariants on staged files
                ruff_ok, ruff_err = self._check_ruff_in_worktree(worktree_path, staged_files)
                if not ruff_ok:
                    self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                    self._git(["clean", "-fd"], cwd=worktree_path)
                    result.quarantined.append(
                        QuarantinedWaveItem(
                            pr_number=item.number,
                            title=item.title,
                            stage="layer0_ruff",
                            reason=ruff_err,
                        )
                    )
                    continue

                ast_err: list[str] = []
                for sf in staged_files:
                    if not sf.endswith(".py") or not (worktree_path / sf).is_file():
                        continue
                    src = (worktree_path / sf).read_text(encoding="utf-8", errors="replace")
                    a_res, s_res = self.ast_auditor.audit_python_source(sf, src)
                    ast_err.extend(a_res.findings + s_res.findings)
                if ast_err:
                    self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                    self._git(["clean", "-fd"], cwd=worktree_path)
                    result.quarantined.append(
                        QuarantinedWaveItem(
                            pr_number=item.number,
                            title=item.title,
                            stage="layer0_ast",
                            reason="; ".join(ast_err[:3]),
                        )
                    )
                    continue

                # 3. Layer 0b (Docs hygiene + structural hazard flags) + Layer 1/3 (System One veto)
                s1_decision = "SKIPPED"
                s1_quality = -1.0
                flags: list[str] = []
                helper_overlaps: list[str] = []
                staged_diff = self._git(["diff", "--cached"], cwd=worktree_path).stdout
                doc_flags = self._check_docs_hygiene(
                    worktree_path, staged_files, staged_diff, pr_ref, wave.target_branch
                )
                structural_flags = self.ast_auditor.audit_structural_hazards(
                    staged_diff, staged_files
                )
                flags.extend(doc_flags)
                flags.extend(structural_flags)

                if run_systemone_gate and self.defect_gate is not None:
                    gate_res = self.defect_gate.inspect_diff(
                        f"PR#{item.number}", staged_diff, staged_files
                    )
                    s1_decision = gate_res.decision.value
                    s1_quality = gate_res.quality_score
                    flags.extend(gate_res.flags)
                    if gate_res.skipped_reason:
                        # "No defect flagged" must not read as "screened clean"
                        # when the screen never ran.
                        if gate_res.decision == GateDecision.NO_DEFECT_FLAGGED:
                            s1_decision = "SKIPPED"
                        flags.append(f"SystemOne screen did not run: {gate_res.skipped_reason}")
                    helper_overlaps = [
                        f"`{h.added_symbol}` ~ `{h.existing_file}::{h.existing_symbol}` (cos={h.similarity:.2f})"
                        for h in gate_res.similar_helpers
                    ]
                    if gate_res.decision == GateDecision.VETO_HARD_DEFECT:
                        self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                        self._git(["clean", "-fd"], cwd=worktree_path)
                        result.quarantined.append(
                            QuarantinedWaveItem(
                                pr_number=item.number,
                                title=item.title,
                                stage="layer3_systemone_veto",
                                reason="; ".join(gate_res.flags[:3]),
                            )
                        )
                        continue
                elif doc_flags or structural_flags:
                    s1_decision = GateDecision.FLAG_FOR_NEON.value

                # 4. Commit atomically preserving true non-merge content authors (never merge commits)
                co_authors = self._resolve_content_co_authors(
                    pr_ref, wave.target_branch, item.co_author
                )
                for credit in self._trailer_only_credits(pr_ref, wave.target_branch):
                    flags.append(
                        f"Co-author credit `{credit}` comes from a trailer the contributor wrote, "
                        "not from a commit author — confirm before merging"
                    )
                commit_msg = self._build_commit_message(item, co_authors=co_authors)
                commit_proc = self._git(["commit", "-m", commit_msg], cwd=worktree_path)
                if commit_proc.returncode != 0:
                    self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                    self._git(["clean", "-fd"], cwd=worktree_path)
                    result.quarantined.append(
                        QuarantinedWaveItem(
                            pr_number=item.number,
                            title=item.title,
                            stage="git_commit",
                            reason=commit_proc.stderr.strip()[:200],
                        )
                    )
                    continue

                new_sha = self._git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()

                # 5. Layer 4: Per-commit impacted pytest verification (baseline-diffed)
                test_summary = "skipped"
                impacted = item.impacted_tests or self.ast_index.impacted_tests_for_files(
                    staged_files
                )
                if run_tests and impacted:
                    ok_test, test_summary, failed_nodes = self._run_impacted_pytest(
                        worktree_path, impacted
                    )
                    if not ok_test and failed_nodes:
                        failing_files = sorted(
                            {n.replace("\\", "/").split("::", 1)[0] for n in failed_nodes}
                        )
                        baseline_nodes = self._collect_baseline_failures(
                            worktree_path,
                            branch_name,
                            base_head_sha,
                            failing_files,
                            baseline_failure_cache,
                        )
                        new_failures = failed_nodes - baseline_nodes
                        if not new_failures:
                            ok_test = True
                            flags.append(
                                f"Ignored {len(failed_nodes)} pre-existing baseline pytest failure(s) on `{wave.target_branch}`: "
                                + ", ".join(sorted(failed_nodes)[:3])
                            )
                            test_summary = f"{test_summary} (0 new failures; {len(failed_nodes)} pre-existing baseline)"
                        else:
                            test_summary = f"{test_summary} | new failures: {', '.join(sorted(new_failures)[:5])}"
                    if not ok_test:
                        self._git(["reset", "--hard", prev_head], cwd=worktree_path)
                        self._git(["clean", "-fd"], cwd=worktree_path)
                        result.quarantined.append(
                            QuarantinedWaveItem(
                                pr_number=item.number,
                                title=item.title,
                                stage="layer4_pytest",
                                reason=f"Impacted pytest failed: {test_summary}",
                            )
                        )
                        continue

                result.landed.append(
                    LandedTrainCommit(
                        pr_number=item.number,
                        commit_sha=new_sha,
                        title=item.title,
                        author=item.author,
                        co_author="; ".join(co_authors),
                        risk_tier=item.risk_tier.value,
                        impacted_tests_run=impacted,
                        test_summary=test_summary,
                        systemone_decision=s1_decision,
                        systemone_quality=s1_quality,
                        flags=flags,
                        helper_overlaps=helper_overlaps,
                    )
                )

            # Write combined wave diff + Neon Blind Wave Audit Packet
            diff_file = out_dir / f"{wave.wave_id}.diff"
            packet_file = out_dir / f"{wave.wave_id}.md"
            combined_diff = self._git(
                ["diff", f"{wave.target_branch}..HEAD"], cwd=worktree_path
            ).stdout
            diff_file.write_text(combined_diff, encoding="utf-8")
            packet_file.write_text(
                self._render_neon_audit_packet(wave, result, diff_file),
                encoding="utf-8",
            )
            result.diff_path = str(diff_file)
            result.audit_packet_path = str(packet_file)
        finally:
            self._git(["worktree", "remove", "--force", str(worktree_path)])
            if not keep_branch:
                self._git(["branch", "-D", branch_name])

        return result

    @staticmethod
    def _render_neon_audit_packet(
        wave: SubsystemWave,
        res: TrainBuildResult,
        diff_file: Path,
    ) -> str:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines = [
            f"# Neon Blind Wave Audit Packet — `{wave.wave_id}`",
            "",
            f"> **Generated**: {now} | **Branch**: `{res.branch_name}` -> `{res.base_ref}` | **Status**: AWAITING NEON & HUMAN APPROVAL",
            "> **Safety Policy**: Local NInfer `/v1/systemone` is **veto/flag-only** and NEVER approves PRs. Review this packet before pushing or opening a Train PR.",
            "",
            f"- **Landed Atomic Commits**: **{len(res.landed)}**",
            f"- **Auto-Quarantined**: **{len(res.quarantined)}**",
            f"- **Combined Diff**: `{diff_file}`",
            "",
            "## 1. Landed Atomic Commit Manifest",
            "",
            "| Commit | Source PR | Author | Risk | SystemOne Screen | Quality | Impacted Pytest |",
            "|---|---|---|---|---|---:|---|",
        ]
        for lc in res.landed:
            lines.append(
                f"| `{lc.commit_sha[:8]}` | #{lc.pr_number} ({lc.title[:50]}) | @{lc.author} | "
                f"`{lc.risk_tier}` | `{lc.systemone_decision}` | {lc.systemone_quality:.2f} | {lc.test_summary[:60]} |"
            )

        flagged = [lc for lc in res.landed if lc.flags or lc.helper_overlaps]
        if flagged:
            lines.extend(["", "## 2. Layer 1 & Layer 3 Flags for Neon Attention", ""])
            for lc in flagged:
                lines.append(f"### PR #{lc.pr_number} (`{lc.commit_sha[:8]}`)")
                for fl in lc.flags:
                    lines.append(f"- **Flag**: {fl}")
                for ho in lc.helper_overlaps:
                    lines.append(f"- **Existing Helper / Sibling Overlap**: {ho}")

        if res.quarantined:
            lines.extend(
                [
                    "",
                    "## 3. Auto-Quarantined Items (Dropped from Wave)",
                    "",
                    "| PR | Stage | Reason |",
                    "|---|---|---|",
                ]
            )
            for q in res.quarantined:
                lines.append(
                    f"| #{q.pr_number} ({q.title[:45]}) | `{q.stage}` | {q.reason[:140]} |"
                )

        return "\n".join(lines) + "\n"
