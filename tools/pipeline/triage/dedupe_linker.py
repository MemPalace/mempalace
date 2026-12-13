"""Multi-layer cross-backlog PR<->Issue linker, duplicate PR detector, and issue router.

Combines all three local NInfer APIs cleanly (all at $0 cloud cost):
- Pass 1 (0 tokens): explicit closing_issues, regex `#N` refs, competing PR quality ranking
- Pass 1.5 (`embeddinggemma-2` on `:8011`, ~1.5s): 768-dim cosine semantic index over all
  open PRs, open issues, repo files, and recent develop commits (replaces crude lexical filter)
- Pass 2 (`ninfer-choice-rerank-v1` on `:8010/v1/rerank`): high-precision cross-encoder scoring
  of semantic top-K PR<->Issue, duplicate PR, and recent-commit ALREADY_FIXED candidates
- Pass 3 (`POST /v1/systemone`, 0 output tokens!): calibrated next-token probability routing
  for subsystem, verdict, and real target file choice (ZERO JSON truncation errors; never approves!)
"""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

from tools.pipeline.core.ast_index import RepoASTIndex, classify_files_subsystem
from tools.pipeline.core.models import (
    BacklogIssue,
    BacklogPR,
    GateStatus,
    PRStaticAnalysis,
    RiskTier,
    TriageLinkResult,
)
from tools.pipeline.core.ninfer_client import NInferClient
from tools.pipeline.core.semantic_index import SemanticBacklogIndex

logger = logging.getLogger("tools.pipeline.dedupe_linker")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "when",
    "into",
    "does",
    "not",
    "fix",
    "feat",
    "bug",
    "add",
    "use",
    "file",
    "error",
    "fail",
    "fails",
    "failed",
    "issue",
    "mempalace",
    "after",
    "before",
    "should",
    "instead",
    "without",
}

SUBSYSTEM_CRITERIA: dict[str, str] = {
    "mcp_server": "MCP server tools, schemas, stdio/HTTP proxy, protocol",
    "cli": "CLI subcommands, argument parsing, hooks CLI",
    "searcher": "Hybrid search, BM25/FTS, ranking, reranking",
    "backends_chroma": "ChromaDB storage backend, HNSW index, file locks",
    "backends_sqlite": "SQLite exact vector/FTS storage backend",
    "backends_qdrant": "Qdrant storage backend",
    "backends_milvus": "Milvus storage backend",
    "backends_core": "Abstract backend base interface or embedding wrapper",
    "rust_native": "Rust crates, native wheel, maturin/PyO3 FFI",
    "hooks": "Hook shell scripts, Stop/PreCompact lifecycle, cursor tracking",
    "miner": "Project file miner, conversation miner, transcript normalizer",
    "knowledge_graph": "Temporal knowledge graph, entities, tunnels, hallways",
    "palace_ops": "Palace repair, integrity, migrate, export, backup",
    "logstream_sync": "Logstream coordination, mesh peers, sync/replica",
    "integrations": "IDE/agent plugins (Claude/Codex/Cursor/OpenClaw/Hermes/OpenCode)",
    "ci_deps": "GitHub Actions workflows, pyproject/uv/Cargo dependencies, Docker",
    "docs": "Documentation, README, website, guides",
    "benchmarks": "Evaluation benchmarks and scoring scripts",
    "core_misc": "Core Python config, layers, spellcheck, dialect, sanitizer",
    "other": "General discussion, meta issue, or outside repo scope",
}

VERDICT_CRITERIA: dict[str, str] = {
    "READY": "Clear, actionable bug or small feature solvable by a targeted local patch worker",
    "ESCALATE_NEON": "Complex architecture, storage corruption, security, multi-subsystem redesign, or Rust/Python FFI",
    "ALREADY_FIXED": "Clearly already resolved by one of the provided recent develop commits or existing modules",
    "NEEDS_INFO": "Too vague, missing reproduction steps, or open-ended discussion without concrete spec",
    "REJECT": "Violates MemPalace CLAUDE.md principles (cloud sync/storage, telemetry, lossy drawer summarization, default external API) or third-party announcement",
}

ISSUE_ROUTE_FALLBACK_SYSTEM = (
    "You are a strict triage classifier for MemPalace. Return ONLY a JSON array of objects "
    'with keys: "number" (int), "subsystem" (str), "target_files" (list[str]), '
    '"verdict" ("READY"|"NEEDS_INFO"|"ESCALATE_NEON"|"ALREADY_FIXED"|"REJECT"), '
    '"confidence" (float), "reason" (str).'
)


def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9_]{3,}", text.lower())
        if tok not in STOPWORDS and not tok.isdigit()
    }


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _extract_issue_refs(text: str) -> set[int]:
    return {int(m) for m in re.findall(r"(?:^|[\s(])#(\d{2,5})\b", text)}


def _pr_quality_rank(
    pr: BacklogPR, analysis: Optional[PRStaticAnalysis]
) -> tuple[int, int, int, int]:
    """Higher tuple = better canonical PR when deduplicating competing PRs."""
    gate_score = 0
    if analysis:
        if analysis.gate_status == GateStatus.CLEAN:
            gate_score = 4
        elif analysis.gate_status == GateStatus.STATIC_FAIL:
            gate_score = 2
        elif analysis.gate_status == GateStatus.CONFLICT:
            gate_score = 1
    has_tests = int(any(f.startswith("tests/") for f in pr.files))
    ci_ok = int(
        bool(pr.status_checks)
        and not any(c.get("conclusion") == "FAILURE" for c in pr.status_checks)
    )
    return (gate_score, ci_ok, has_tests, pr.number)


class BacklogDedupeLinker:
    """Multi-layer PR<->Issue linker, duplicate clusterer, and System One issue router."""

    def __init__(
        self,
        ast_index: RepoASTIndex,
        ninfer: Optional[NInferClient] = None,
        semantic_index: Optional[SemanticBacklogIndex] = None,
        repo_root: Path = REPO_ROOT,
    ):
        self.ast_index = ast_index
        self.ninfer = ninfer or NInferClient()
        self.semantic_index = semantic_index
        self.repo_root = Path(repo_root)

    def _recent_develop_commits(self, limit: int = 120) -> list[str]:
        proc = subprocess.run(
            ["git", "log", f"-n{limit}", "--oneline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.repo_root),
        )
        if proc.returncode != 0:
            return []
        return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]

    def run(
        self,
        prs: list[BacklogPR],
        issues: list[BacklogIssue],
        analyses: dict[int, PRStaticAnalysis],
        *,
        use_ninfer: bool = True,
        issue_batch_size: int = 6,
    ) -> list[TriageLinkResult]:
        """Run full multi-layer triage across all open PRs and open issues."""
        self.ast_index.ensure_built()
        probe = self.ninfer.probe() if use_ninfer else None
        can_rerank = bool(probe and probe.ok and probe.supports_rerank)
        can_systemone = bool(probe and probe.ok and probe.supports_systemone)
        can_chat = bool(probe and probe.ok and probe.supports_chat)

        recent_commits = self._recent_develop_commits(limit=120)
        sem_ready = False
        if use_ninfer and self.semantic_index is not None:
            sem_ready = self.semantic_index.index_backlog(prs, issues, recent_commits)

        pr_by_num = {p.number: p for p in prs}
        issue_by_num = {i.number: i for i in issues}

        pr_results, issue_to_prs = self._pass1_init_prs(prs, analyses, issue_by_num)
        self._pass1_dedupe_prs(prs, pr_by_num, analyses, issue_to_prs, pr_results, sem_ready)
        issue_results, unlinked_issues = self._pass1_init_issues(
            issues, pr_by_num, analyses, issue_to_prs, pr_results
        )

        if can_rerank and unlinked_issues:
            self._pass2_rerank_links(
                prs,
                pr_by_num,
                unlinked_issues,
                recent_commits,
                pr_results,
                issue_results,
                sem_ready,
            )

        if unlinked_issues:
            if can_systemone:
                self._pass3_systemone_route_issues(
                    unlinked_issues, recent_commits, issue_results, sem_ready
                )
            elif can_chat:
                self._pass3_chat_fallback_route_issues(
                    unlinked_issues, recent_commits, issue_results, issue_batch_size
                )

        return list(pr_results.values()) + list(issue_results.values())

    @staticmethod
    def _classify_pr_gate_verdict(analysis: Optional[PRStaticAnalysis]) -> tuple[str, str]:
        if not analysis:
            return "READY", "Passed deterministic gate"
        if analysis.gate_status == GateStatus.CLEAN:
            if analysis.risk_tier == RiskTier.HIGH:
                return (
                    "ESCALATE_NEON",
                    "Clean bugfix/perf PR (HIGH risk — schedule Neon wave audit)",
                )
            return "READY", "Clean bugfix/perf/docs PR ready for Track 1 batch train"
        if analysis.gate_status == GateStatus.PRODUCT_QUEUE:
            return (
                "ESCALATE_NEON",
                analysis.gate_reasons[0]
                if analysis.gate_reasons
                else "Feature / public-surface PR -> Maintainer Product Queue",
            )
        if analysis.gate_status == GateStatus.GOVERNANCE_STANDALONE:
            return (
                "ESCALATE_NEON",
                analysis.gate_reasons[0]
                if analysis.gate_reasons
                else "Release/governance file PR -> standalone Maintainer Queue",
            )
        if analysis.gate_status == GateStatus.CONFLICT:
            return (
                "NEEDS_REPAIR",
                analysis.gate_reasons[0] if analysis.gate_reasons else "Merge conflict",
            )
        if analysis.gate_status == GateStatus.STATIC_FAIL:
            return (
                "NEEDS_REPAIR",
                analysis.gate_reasons[0] if analysis.gate_reasons else "Static check failed",
            )
        if analysis.gate_status == GateStatus.CHANGES_REQUESTED:
            return (
                "NEEDS_REPAIR",
                analysis.gate_reasons[0] if analysis.gate_reasons else "Changes requested",
            )
        if analysis.gate_status == GateStatus.DRAFT:
            return "NEEDS_INFO", "Draft PR"
        return (
            "NEEDS_INFO",
            analysis.gate_reasons[0] if analysis.gate_reasons else "Non-default base",
        )

    def _pass1_init_prs(
        self,
        prs: list[BacklogPR],
        analyses: dict[int, PRStaticAnalysis],
        issue_by_num: dict[int, BacklogIssue],
    ) -> tuple[dict[int, TriageLinkResult], dict[int, set[int]]]:
        pr_results: dict[int, TriageLinkResult] = {}
        issue_to_prs: dict[int, set[int]] = {}
        for pr in prs:
            analysis = analyses.get(pr.number)
            sub = analysis.subsystem if analysis else classify_files_subsystem(pr.files)
            refs = set(pr.closing_issues) | (
                _extract_issue_refs(f"{pr.title}\n{pr.body[:1500]}") & set(issue_by_num)
            )
            linked_issue = min(refs) if refs else None
            for inum in refs:
                issue_to_prs.setdefault(inum, set()).add(pr.number)
            verdict, reason = self._classify_pr_gate_verdict(analysis)
            pr_results[pr.number] = TriageLinkResult(
                item_type="pr",
                item_number=pr.number,
                subsystem=sub,
                linked_issue=linked_issue,
                triage_verdict=verdict,
                confidence=0.9 if linked_issue else 0.7,
                reason=reason,
                target_files=pr.files[:10],
            )
        return pr_results, issue_to_prs

    def _pass1_dedupe_prs(
        self,
        prs: list[BacklogPR],
        pr_by_num: dict[int, BacklogPR],
        analyses: dict[int, PRStaticAnalysis],
        issue_to_prs: dict[int, set[int]],
        pr_results: dict[int, TriageLinkResult],
        sem_ready: bool,
    ) -> None:
        # 1) Multiple PRs targeting the same issue
        for inum, competing_prs in issue_to_prs.items():
            if len(competing_prs) < 2:
                continue
            ranked = sorted(
                competing_prs,
                key=lambda n: _pr_quality_rank(pr_by_num[n], analyses.get(n)),
                reverse=True,
            )
            winner = ranked[0]
            cluster_id = f"issue-{inum}"
            pr_results[winner].cluster_id = cluster_id
            for loser in ranked[1:]:
                pr_results[loser].duplicate_of = winner
                pr_results[loser].cluster_id = cluster_id
                pr_results[loser].triage_verdict = "DUPLICATE"
                pr_results[loser].confidence = 0.95
                pr_results[
                    loser
                ].reason = f"Competing PR for Issue #{inum}; superseded by PR #{winner}"

        # 2) Competing PRs with file+title overlap OR high embeddinggemma-2 semantic similarity + shared files
        pr_list_sorted = sorted(
            prs,
            key=lambda p: _pr_quality_rank(p, analyses.get(p.number)),
            reverse=True,
        )
        file_index: dict[str, list[int]] = {}
        accepted_rank_pos = {p.number: idx for idx, p in enumerate(pr_list_sorted)}

        for pr in pr_list_sorted:
            if pr_results[pr.number].duplicate_of is not None:
                continue
            prod_files = {
                f for f in pr.files if f.startswith(("mempalace/", "crates/", "hooks/", ".github/"))
            }
            candidates: set[int] = set()
            for pf in prod_files:
                candidates.update(file_index.get(pf, []))

            best_dup: Optional[tuple[int, float, str]] = None
            for cand_num in candidates:
                cand_pr = pr_by_num[cand_num]
                cand_prod = {
                    f
                    for f in cand_pr.files
                    if f.startswith(("mempalace/", "crates/", "hooks/", ".github/"))
                }
                if not prod_files or not cand_prod:
                    continue
                file_jacc = len(prod_files & cand_prod) / len(prod_files | cand_prod)
                title_jacc = _jaccard(_tokenize(pr.title), _tokenize(cand_pr.title))
                if file_jacc >= 0.5 and title_jacc >= 0.45:
                    score = 0.5 * file_jacc + 0.5 * title_jacc
                    if best_dup is None or score > best_dup[1]:
                        best_dup = (cand_num, score, "file+title overlap")

            # Semantic duplicate check via embeddinggemma-2 (catches differently worded duplicates!)
            if best_dup is None and sem_ready and self.semantic_index is not None:
                for cand_num, cos_score in self.semantic_index.top_similar_prs(
                    pr.number, top_k=3, min_score=0.86
                ):
                    if accepted_rank_pos.get(cand_num, 10**9) >= accepted_rank_pos[pr.number]:
                        continue
                    if pr_results[cand_num].duplicate_of is not None:
                        continue
                    cand_files = set(pr_by_num[cand_num].files)
                    if prod_files and cand_files and (prod_files & cand_files):
                        best_dup = (cand_num, cos_score, "embeddinggemma-2 semantic match")
                        break

            if best_dup is not None:
                winner, score, method = best_dup
                pr_results[pr.number].duplicate_of = winner
                pr_results[pr.number].cluster_id = f"dup-pr-{winner}"
                pr_results[pr.number].triage_verdict = "DUPLICATE"
                pr_results[pr.number].confidence = round(min(0.95, score), 2)
                pr_results[
                    pr.number
                ].reason = f"Duplicate of stronger PR #{winner} ({method}, score={score:.2f})"
            else:
                for pf in prod_files:
                    file_index.setdefault(pf, []).append(pr.number)

    def _pass1_init_issues(
        self,
        issues: list[BacklogIssue],
        pr_by_num: dict[int, BacklogPR],
        analyses: dict[int, PRStaticAnalysis],
        issue_to_prs: dict[int, set[int]],
        pr_results: dict[int, TriageLinkResult],
    ) -> tuple[dict[int, TriageLinkResult], list[BacklogIssue]]:
        issue_results: dict[int, TriageLinkResult] = {}
        unlinked_issues: list[BacklogIssue] = []
        for issue in issues:
            cand_files = self.ast_index.extract_candidate_files_from_text(
                f"{issue.title}\n{issue.body}"
            )
            sub = classify_files_subsystem(cand_files) if cand_files else "other"
            linked_set = issue_to_prs.get(issue.number, set()) | set(issue.linked_prs)
            linked_pr = (
                sorted(
                    linked_set,
                    key=lambda n: (
                        _pr_quality_rank(pr_by_num[n], analyses.get(n))
                        if n in pr_by_num
                        else (0, 0, 0, n)
                    ),
                    reverse=True,
                )[0]
                if linked_set
                else None
            )
            if linked_pr is not None:
                if linked_pr in pr_results and sub == "other":
                    sub = pr_results[linked_pr].subsystem
                issue_results[issue.number] = TriageLinkResult(
                    item_type="issue",
                    item_number=issue.number,
                    subsystem=sub,
                    linked_pr=linked_pr,
                    triage_verdict="READY",
                    confidence=0.95,
                    reason=f"Already linked to open PR #{linked_pr}",
                    target_files=cand_files,
                )
            else:
                issue_results[issue.number] = TriageLinkResult(
                    item_type="issue",
                    item_number=issue.number,
                    subsystem=sub,
                    triage_verdict="READY" if cand_files else "NEEDS_INFO",
                    confidence=0.6 if cand_files else 0.3,
                    reason="Static symbol hit" if cand_files else "Awaiting semantic routing",
                    target_files=cand_files,
                )
                unlinked_issues.append(issue)
        return issue_results, unlinked_issues

    def _pass2_rerank_links(
        self,
        prs: list[BacklogPR],
        pr_by_num: dict[int, BacklogPR],
        unlinked_issues: list[BacklogIssue],
        recent_commits: list[str],
        pr_results: dict[int, TriageLinkResult],
        issue_results: dict[int, TriageLinkResult],
        sem_ready: bool,
    ) -> None:
        pr_tokens = (
            {}
            if sem_ready
            else {
                p.number: _tokenize(f"{p.title} {p.body[:400]} {' '.join(p.files[:10])}")
                for p in prs
            }
        )
        issue_tokens = (
            {}
            if sem_ready
            else {i.number: _tokenize(f"{i.title} {i.body[:500]}") for i in unlinked_issues}
        )
        recent_commit_tokens = [] if sem_ready else [(c, _tokenize(c)) for c in recent_commits]

        def _rerank_issue(
            issue: BacklogIssue,
        ) -> tuple[int, Optional[tuple[int, float]], Optional[tuple[str, float]]]:
            query = f"{issue.title}\n{issue.body[:500]}"

            # Retrieve top-10 candidate PRs via embeddinggemma-2 (or lexical fallback)
            if sem_ready and self.semantic_index is not None:
                top_prs = [
                    n
                    for n, _sc in self.semantic_index.top_prs_for_issue(
                        issue.number, top_k=10, min_score=0.45
                    )
                ]
                top_commits = [
                    c
                    for c, _sc in self.semantic_index.top_commits_for_issue(
                        issue.number, top_k=6, min_score=0.45
                    )
                ]
            else:
                itoks = issue_tokens[issue.number]
                pr_scored = sorted(
                    ((p.number, _jaccard(itoks, pr_tokens[p.number])) for p in prs),
                    key=lambda pair: pair[1],
                    reverse=True,
                )
                top_prs = [num for num, sc in pr_scored[:10] if sc >= 0.08]
                commit_scored = sorted(
                    ((c, _jaccard(itoks, ctoks)) for c, ctoks in recent_commit_tokens),
                    key=lambda pair: pair[1],
                    reverse=True,
                )
                top_commits = [c for c, sc in commit_scored[:6] if sc >= 0.12]

            best_pr_match: Optional[tuple[int, float]] = None
            if top_prs:
                docs = [
                    f"PR #{n}: {pr_by_num[n].title} | files: {', '.join(pr_by_num[n].files[:6])}"
                    for n in top_prs
                ]
                rr = self.ninfer.rerank(query, docs, top_n=2)
                if rr:
                    best_idx, best_score = rr[0]
                    best_pr_match = (top_prs[best_idx], best_score)

            best_commit_match: Optional[tuple[str, float]] = None
            if top_commits:
                rr_c = self.ninfer.rerank(query, top_commits, top_n=1)
                if rr_c:
                    c_idx, c_score = rr_c[0]
                    best_commit_match = (top_commits[c_idx], c_score)

            return issue.number, best_pr_match, best_commit_match

        for _issue, res_tuple, err in self.ninfer.map_concurrent(unlinked_issues, _rerank_issue):
            if err or res_tuple is None:
                continue
            inum, best_pr_match, best_commit_match = res_tuple
            tr = issue_results[inum]
            if best_pr_match:
                pr_num, score = best_pr_match
                tr.rerank_candidates.append({"pr": pr_num, "score": round(score, 4)})
                if score >= 0.65:
                    tr.linked_pr = pr_num
                    if tr.subsystem == "other" and pr_num in pr_results:
                        tr.subsystem = pr_results[pr_num].subsystem
                    tr.confidence = round(score, 2)
                    tr.reason = f"Semantic+rerank matched open PR #{pr_num} (score={score:.2f})"
            if best_commit_match:
                commit_line, c_score = best_commit_match
                tr.rerank_candidates.append(
                    {"commit": commit_line[:80], "score": round(c_score, 4)}
                )
                if c_score >= 0.72 and tr.linked_pr is None:
                    tr.triage_verdict = "ALREADY_FIXED"
                    tr.confidence = round(c_score, 2)
                    tr.reason = (
                        f"Likely fixed on develop by `{commit_line[:70]}` (score={c_score:.2f})"
                    )

    def _pass3_systemone_route_issues(
        self,
        unlinked_issues: list[BacklogIssue],
        recent_commits: list[str],
        issue_results: dict[int, TriageLinkResult],
        sem_ready: bool,
    ) -> None:
        """0-output-token calibrated routing via `/v1/systemone` + `embeddinggemma-2` file candidates."""
        targets = [
            issue
            for issue in unlinked_issues
            if issue_results[issue.number].linked_pr is None
            and issue_results[issue.number].triage_verdict != "ALREADY_FIXED"
        ]
        if not targets:
            return

        def _route_one(issue: BacklogIssue) -> tuple[int, dict]:
            tr = issue_results[issue.number]
            # Combine static AST hints + top embeddinggemma-2 semantic repo files (all guaranteed real!)
            cand_files: list[str] = list(tr.target_files)
            if sem_ready and self.semantic_index is not None:
                for fp, _sc in self.semantic_index.top_files_for_issue(issue.number, top_k=10):
                    if fp not in cand_files:
                        cand_files.append(fp)
            cand_files = cand_files[:12]

            top_commits = (
                [c for c, _ in self.semantic_index.top_commits_for_issue(issue.number, top_k=5)]
                if (sem_ready and self.semantic_index is not None)
                else recent_commits[:8]
            )

            state = {
                "issue_number": issue.number,
                "title": issue.title,
                "labels": issue.labels,
                "body": issue.body[:1200],
                "candidate_repo_files": cand_files,
                "nearest_recent_develop_commits": top_commits,
            }
            questions: dict[str, dict] = {
                "subsystem": {
                    "type": "choice",
                    "instructions": "Which MemPalace subsystem does this issue primarily belong to?",
                    "criteria": SUBSYSTEM_CRITERIA,
                },
                "verdict": {
                    "type": "choice",
                    "instructions": "How should this open GitHub issue be triaged for the engineering swarm?",
                    "criteria": VERDICT_CRITERIA,
                },
            }
            if cand_files:
                file_criteria: dict[str, Optional[str]] = {fp: None for fp in cand_files}
                file_criteria["none"] = "None of the listed files clearly owns this issue"
                questions["primary_file"] = {
                    "type": "choice",
                    "instructions": "Which candidate repository file is the primary target for fixing this issue?",
                    "criteria": file_criteria,
                }

            resp = self.ninfer.system_one(state, questions, policy={"readout": "single"})
            return issue.number, resp["answers"]

        for _issue, pair, err in self.ninfer.map_concurrent(targets, _route_one):
            if err or pair is None:
                continue
            inum, ans = pair
            tr = issue_results[inum]
            sub_choice = ans["subsystem"]["choice"]
            verdict_choice = ans["verdict"]["choice"]
            verdict_conf = round(float(ans["verdict"]["confidence"]), 2)

            tr.subsystem = sub_choice
            tr.triage_verdict = verdict_choice
            tr.confidence = verdict_conf
            if "primary_file" in ans:
                pf_probs = ans["primary_file"].get("probabilities") or {}
                ranked_files = [
                    fp
                    for fp, p in sorted(pf_probs.items(), key=lambda kv: kv[1], reverse=True)
                    if fp != "none" and p >= 0.15
                ][:4]
                if ranked_files:
                    tr.target_files = ranked_files

            tr.reason = (
                f"SystemOne routed -> {sub_choice} / {verdict_choice} (conf={verdict_conf:.2f})"
            )

    def _pass3_chat_fallback_route_issues(
        self,
        unlinked_issues: list[BacklogIssue],
        recent_commits: list[str],
        issue_results: dict[int, TriageLinkResult],
        issue_batch_size: int,
    ) -> None:
        """Fallback when /v1/systemone is unavailable: puts static repo map in system prompt + reasoning_effort='none'."""
        targets = [
            issue
            for issue in unlinked_issues
            if issue_results[issue.number].linked_pr is None
            and issue_results[issue.number].triage_verdict != "ALREADY_FIXED"
        ]
        if not targets:
            return
        repo_map = self.ast_index.compact_repo_map(max_files=90)
        recent_block = "\n".join(recent_commits[:30])
        system_prompt = (
            f"{ISSUE_ROUTE_FALLBACK_SYSTEM}\n\n"
            f"## Repository Map\n{repo_map}\n\n"
            f"## Recent develop commits\n{recent_block}"
        )
        batches = [
            targets[i : i + issue_batch_size] for i in range(0, len(targets), issue_batch_size)
        ]

        def _route_batch(batch: list[BacklogIssue]) -> list[dict]:
            items_text = [
                f"Issue #{iss.number}\nTitle: {iss.title}\nLabels: {', '.join(iss.labels)}\n"
                f"Hints: {', '.join(issue_results[iss.number].target_files) or 'none'}\n"
                f"Body: {iss.body[:600]}\n---"
                for iss in batch
            ]
            parsed = self.ninfer.chat_json(
                system_prompt,
                "## Issues to Classify\n" + "\n".join(items_text),
                max_tokens=2048,
                temperature=0.0,
                reasoning_effort="none",
            )
            return parsed if isinstance(parsed, list) else []

        valid_verdicts = set(VERDICT_CRITERIA) | {"DUPLICATE"}
        for _batch, parsed_list, err in self.ninfer.map_concurrent(batches, _route_batch):
            if err or not parsed_list:
                continue
            for entry in parsed_list:
                if not isinstance(entry, dict) or "number" not in entry:
                    continue
                try:
                    inum = int(entry["number"])
                except (TypeError, ValueError):
                    continue
                if inum not in issue_results:
                    continue
                tr = issue_results[inum]
                tr.subsystem = str(entry.get("subsystem") or tr.subsystem).strip() or tr.subsystem
                verdict = str(entry.get("verdict") or tr.triage_verdict).upper()
                if verdict in valid_verdicts:
                    tr.triage_verdict = verdict
                tfiles = entry.get("target_files")
                if isinstance(tfiles, list) and tfiles:
                    valid = [
                        str(f).replace("\\", "/")
                        for f in tfiles
                        if isinstance(f, str)
                        and (self.repo_root / str(f).replace("\\", "/")).is_file()
                    ]
                    if valid:
                        tr.target_files = valid[:6]
                reason = str(entry.get("reason") or "").strip()
                if reason:
                    tr.reason = reason[:180]
