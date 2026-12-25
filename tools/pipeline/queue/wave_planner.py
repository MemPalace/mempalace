"""Subsystem Wave Planner and Full-Backlog Read-Only Report Generator.

Partitions the entire open PR + open issue backlog into disjoint, conflict-free
Subsystem Waves targeting `develop` (10-20 atomic commits per wave):
- Track 1 (`track1_clean_pr`): Zero-LLM clean community PR commit stacks
- Track 2 (`track2_issue_repair`): AST context-packed LLM/reviewer fix & repair batches
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Optional

from tools.pipeline.core.models import (
    BacklogIssue,
    BacklogPR,
    GateStatus,
    PRStaticAnalysis,
    RiskTier,
    SubsystemWave,
    TriageLinkResult,
    WaveItem,
    WaveTrack,
)

CI_MINUTES_PER_PR = 27.0


def _format_co_author(pr: BacklogPR) -> str:
    name = pr.author_name or pr.author
    if pr.author_email:
        return f"Co-authored-by: {name} <{pr.author_email}>"
    return f"Co-authored-by: {name} <{pr.author}@users.noreply.github.com>"


class SubsystemWavePlanner:
    """Packs clean PRs and issues/repairs into 10-20 item subsystem waves."""

    def __init__(
        self,
        target_branch: str = "develop",
        min_wave_size: int = 10,
        max_wave_size: int = 20,
    ):
        self.target_branch = target_branch
        self.min_wave_size = max(1, min_wave_size)
        self.max_wave_size = max(self.min_wave_size, max_wave_size)

    def plan_waves(
        self,
        prs: list[BacklogPR],
        issues: list[BacklogIssue],
        analyses: dict[int, PRStaticAnalysis],
        pairwise_conflicts: dict[int, set[int]],
        triage_links: dict[tuple[str, int], TriageLinkResult],
    ) -> list[SubsystemWave]:
        """Build conflict-free Track 1 and Track 2 subsystem waves."""
        waves: list[SubsystemWave] = []

        # ------------------------------------------------------------------
        # TRACK 1: CLEAN non-duplicate community PRs (conflict-free packing)
        # ------------------------------------------------------------------
        t1_by_sub: dict[str, list[BacklogPR]] = defaultdict(list)
        for pr in prs:
            analysis = analyses.get(pr.number)
            triage = triage_links.get(("pr", pr.number))
            if not analysis or analysis.gate_status != GateStatus.CLEAN:
                continue
            if triage and triage.triage_verdict == "DUPLICATE":
                continue
            t1_by_sub[analysis.subsystem].append(pr)

        risk_order = {RiskTier.LOW: 0, RiskTier.MEDIUM: 1, RiskTier.HIGH: 2}
        for subsystem, sub_prs in sorted(t1_by_sub.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            # Prefer LOW-risk, smaller-churn PRs first for fastest clean waves
            remaining = sorted(
                sub_prs,
                key=lambda p: (
                    risk_order[analyses[p.number].risk_tier],
                    p.additions + p.deletions,
                    -p.number,
                ),
            )
            wave_idx = 1
            while remaining:
                chosen: list[BacklogPR] = []
                chosen_nums: set[int] = set()
                deferred: list[BacklogPR] = []
                avoided = 0

                for pr in remaining:
                    if len(chosen) >= self.max_wave_size:
                        deferred.append(pr)
                        continue
                    pr_conflicts = pairwise_conflicts.get(pr.number, set())
                    if pr_conflicts & chosen_nums:
                        avoided += 1
                        deferred.append(pr)
                        continue
                    chosen.append(pr)
                    chosen_nums.add(pr.number)

                if not chosen:
                    # Safety fallback if remaining had unexpected cycle
                    chosen = [remaining[0]]
                    deferred = remaining[1:]

                wave_items: list[WaveItem] = []
                touched: set[str] = set()
                tests: set[str] = set()
                review_req = False
                for pr in chosen:
                    an = analyses[pr.number]
                    tr = triage_links.get(("pr", pr.number))
                    needs_review = an.risk_tier == RiskTier.HIGH
                    if needs_review:
                        review_req = True
                    closes = sorted(
                        set(pr.closing_issues)
                        | ({tr.linked_issue} if tr and tr.linked_issue else set())
                    )
                    wave_items.append(
                        WaveItem(
                            item_type="pr",
                            number=pr.number,
                            title=pr.title,
                            author=pr.author,
                            subsystem=subsystem,
                            track=WaveTrack.TRACK1_CLEAN_PR,
                            risk_tier=an.risk_tier,
                            files=list(pr.files),
                            impacted_tests=list(an.impacted_tests),
                            co_author=_format_co_author(pr),
                            closes_issues=closes,
                            needs_review=needs_review,
                            notes=tr.reason if tr else "Clean merge-tree + ruff + AST pass",
                        )
                    )
                    touched.update(pr.files)
                    tests.update(an.impacted_tests)

                waves.append(
                    SubsystemWave(
                        wave_id=f"t1-{subsystem}-{wave_idx:02d}",
                        subsystem=subsystem,
                        track=WaveTrack.TRACK1_CLEAN_PR,
                        target_branch=self.target_branch,
                        items=wave_items,
                        touched_files=sorted(touched),
                        impacted_tests=sorted(tests),
                        estimated_ci_minutes_saved=max(0, len(wave_items) - 1) * CI_MINUTES_PER_PR,
                        review_required=review_req,
                        pairwise_conflicts_avoided=avoided,
                    )
                )
                remaining = deferred
                wave_idx += 1

        # ------------------------------------------------------------------
        # TRACK 2: Unlinked READY/ESCALATE_REVIEW issues + CONFLICT/STATIC_FAIL PRs
        # ------------------------------------------------------------------
        t2_by_sub: dict[str, list[WaveItem]] = defaultdict(list)

        # 2a. Actionable open issues not already covered by an open PR
        for issue in issues:
            tr = triage_links.get(("issue", issue.number))
            if not tr:
                continue
            if tr.linked_pr is not None:
                continue
            if tr.triage_verdict not in ("READY", "ESCALATE_REVIEW"):
                continue
            needs_review = tr.triage_verdict == "ESCALATE_REVIEW"
            t2_by_sub[tr.subsystem].append(
                WaveItem(
                    item_type="issue",
                    number=issue.number,
                    title=issue.title,
                    author=issue.author,
                    subsystem=tr.subsystem,
                    track=WaveTrack.TRACK2_ISSUE_REPAIR,
                    risk_tier=RiskTier.HIGH if needs_review else RiskTier.MEDIUM,
                    files=list(tr.target_files),
                    closes_issues=[issue.number],
                    needs_review=needs_review,
                    notes=tr.reason,
                )
            )

        # 2b. Non-duplicate CONFLICT or STATIC_FAIL PRs (need mechanical port / lint repair)
        for pr in prs:
            an = analyses.get(pr.number)
            tr = triage_links.get(("pr", pr.number))
            if not an or an.gate_status not in (GateStatus.CONFLICT, GateStatus.STATIC_FAIL):
                continue
            if tr and tr.triage_verdict == "DUPLICATE":
                continue
            needs_review = an.risk_tier == RiskTier.HIGH
            t2_by_sub[an.subsystem].append(
                WaveItem(
                    item_type="pr",
                    number=pr.number,
                    title=pr.title,
                    author=pr.author,
                    subsystem=an.subsystem,
                    track=WaveTrack.TRACK2_ISSUE_REPAIR,
                    risk_tier=an.risk_tier,
                    files=list(pr.files),
                    impacted_tests=list(an.impacted_tests),
                    co_author=_format_co_author(pr),
                    closes_issues=list(pr.closing_issues),
                    needs_review=needs_review,
                    notes="; ".join(an.gate_reasons[:2]),
                )
            )

        for subsystem, items in sorted(t2_by_sub.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            # Put LLM-solvable items before review escalations; PR repairs before raw issues
            ordered = sorted(
                items,
                key=lambda it: (
                    int(it.needs_review),
                    0 if it.item_type == "pr" else 1,
                    -it.number,
                ),
            )
            for idx in range(0, len(ordered), self.max_wave_size):
                chunk = ordered[idx : idx + self.max_wave_size]
                wave_num = (idx // self.max_wave_size) + 1
                touched = sorted({f for it in chunk for f in it.files})
                tests = sorted({t for it in chunk for t in it.impacted_tests})
                waves.append(
                    SubsystemWave(
                        wave_id=f"t2-{subsystem}-{wave_num:02d}",
                        subsystem=subsystem,
                        track=WaveTrack.TRACK2_ISSUE_REPAIR,
                        target_branch=self.target_branch,
                        items=chunk,
                        touched_files=touched,
                        impacted_tests=tests,
                        estimated_ci_minutes_saved=max(0, len(chunk) - 1) * CI_MINUTES_PER_PR,
                        review_required=any(it.needs_review for it in chunk),
                    )
                )

        return waves


def build_backlog_report(
    *,
    develop_sha: str,
    prs: list[BacklogPR],
    issues: list[BacklogIssue],
    analyses: dict[int, PRStaticAnalysis],
    triage_links: dict[tuple[str, int], TriageLinkResult],
    waves: list[SubsystemWave],
    ninfer_stats: Optional[dict[str, Any]] = None,
) -> tuple[str, dict[str, Any]]:
    """Build both a concise Markdown report and structured JSON payload for the full backlog."""
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    pr_gate_counts: Counter[str] = Counter()
    pr_risk_counts: Counter[str] = Counter()
    pr_subsystem_counts: Counter[str] = Counter()
    dup_prs: list[tuple[BacklogPR, TriageLinkResult]] = []
    product_queue_prs: list[tuple[BacklogPR, PRStaticAnalysis]] = []
    governance_prs: list[tuple[BacklogPR, PRStaticAnalysis]] = []
    legacy_collisions: list[BacklogPR] = []

    for pr in prs:
        an = analyses.get(pr.number)
        tr = triage_links.get(("pr", pr.number))
        if tr and tr.triage_verdict == "DUPLICATE":
            dup_prs.append((pr, tr))
            pr_gate_counts["DUPLICATE"] += 1
        elif an:
            pr_gate_counts[an.gate_status.value] += 1
            if an.gate_status == GateStatus.PRODUCT_QUEUE:
                product_queue_prs.append((pr, an))
            elif an.gate_status == GateStatus.GOVERNANCE_STANDALONE:
                governance_prs.append((pr, an))
        else:
            pr_gate_counts["UNANALYZED"] += 1
        if an:
            pr_risk_counts[an.risk_tier.value] += 1
            pr_subsystem_counts[an.subsystem] += 1
            if any("Legacy decomposed module collision" in f for f in an.ast_findings):
                legacy_collisions.append(pr)

    issue_bucket_counts: Counter[str] = Counter()
    issue_subsystem_counts: Counter[str] = Counter()
    already_fixed_issues: list[tuple[BacklogIssue, TriageLinkResult]] = []
    reject_issues: list[tuple[BacklogIssue, TriageLinkResult]] = []
    for issue in issues:
        tr = triage_links.get(("issue", issue.number))
        if not tr:
            issue_bucket_counts["UNTRIAGED"] += 1
            continue
        issue_subsystem_counts[tr.subsystem] += 1
        if tr.linked_pr is not None:
            issue_bucket_counts["LINKED_TO_OPEN_PR"] += 1
        else:
            issue_bucket_counts[tr.triage_verdict] += 1
            if tr.triage_verdict == "ALREADY_FIXED":
                already_fixed_issues.append((issue, tr))
            elif tr.triage_verdict == "REJECT":
                reject_issues.append((issue, tr))

    t1_waves = [w for w in waves if w.track == WaveTrack.TRACK1_CLEAN_PR]
    t2_waves = [w for w in waves if w.track == WaveTrack.TRACK2_ISSUE_REPAIR]
    t1_items = sum(len(w.items) for w in t1_waves)
    t2_items = sum(len(w.items) for w in t2_waves)
    total_ci_saved = sum(w.estimated_ci_minutes_saved for w in waves)
    pr_by_pr_ci = (t1_items + t2_items) * CI_MINUTES_PER_PR
    batched_ci = len(waves) * CI_MINUTES_PER_PR
    t1_no_review = sum(1 for w in t1_waves for it in w.items if not it.needs_review)
    t2_llm_items = sum(1 for w in t2_waves for it in w.items if not it.needs_review)
    t2_review_items = sum(1 for w in t2_waves for it in w.items if it.needs_review)

    # JSON summary
    summary_json: dict[str, Any] = {
        "generated_at": generated_at,
        "develop_sha": develop_sha,
        "totals": {
            "open_prs": len(prs),
            "open_issues": len(issues),
            "total_backlog": len(prs) + len(issues),
            "track1_waves": len(t1_waves),
            "track1_prs": t1_items,
            "track1_no_review_prs": t1_no_review,
            "track2_waves": len(t2_waves),
            "track2_items": t2_items,
            "track2_llm_items": t2_llm_items,
            "track2_review_escalations": t2_review_items,
            "duplicate_prs_eliminated": len(dup_prs),
            "product_queue_prs": len(product_queue_prs),
            "governance_standalone_prs": len(governance_prs),
            "issues_linked_to_open_prs": issue_bucket_counts["LINKED_TO_OPEN_PR"],
            "issues_already_fixed": len(already_fixed_issues),
            "legacy_godfile_collisions": len(legacy_collisions),
            "ci_minutes_pr_by_pr": round(pr_by_pr_ci, 1),
            "ci_minutes_batched": round(batched_ci, 1),
            "ci_minutes_saved": round(total_ci_saved, 1),
        },
        "pr_gates": dict(pr_gate_counts),
        "pr_risks": dict(pr_risk_counts),
        "pr_subsystems": dict(pr_subsystem_counts),
        "issue_buckets": dict(issue_bucket_counts),
        "issue_subsystems": dict(issue_subsystem_counts),
        "ninfer_stats": ninfer_stats or {},
        "waves": [asdict(w) for w in waves],
        "duplicate_prs": [
            {
                "pr": p.number,
                "title": p.title,
                "duplicate_of": tr.duplicate_of,
                "reason": tr.reason,
            }
            for p, tr in dup_prs
        ],
        "already_fixed_issues": [
            {
                "issue": i.number,
                "title": i.title,
                "confidence": tr.confidence,
                "reason": tr.reason,
            }
            for i, tr in already_fixed_issues
        ],
    }

    # Markdown report
    md: list[str] = [
        "# MemPalace Full-Backlog Static & Wave Plan Report",
        "",
        f"> **Generated**: {generated_at} | **Base `develop`**: `{develop_sha[:10]}` | **Mode**: Read-Only (Zero GitHub mutations)",
        "",
        "## 1. Executive Summary",
        "",
        "| Metric | Count / Value |",
        "|---|---|",
        f"| Open PRs analyzed | **{len(prs)}** |",
        f"| Open Issues analyzed | **{len(issues)}** |",
        f"| **Track 1 — Clean PR Waves** (conflict-free `merge-tree` + Ruff + AST pass) | **{len(t1_waves)} waves / {t1_items} PRs** ({t1_no_review} low/med risk = no review needed) |",
        f"| **Track 2 — Issue & Repair Waves** (AST context-packed LLM + review escalation) | **{len(t2_waves)} waves / {t2_items} items** ({t2_llm_items} LLM local, {t2_review_items} review escalations) |",
        f"| Backlog Eliminated at $0 (Duplicate PRs + Linked Issues + Already-Fixed Issues) | **{len(dup_prs)} dup PRs**, **{issue_bucket_counts['LINKED_TO_OPEN_PR']} PR-linked issues**, **{len(already_fixed_issues)} likely already-fixed** |",
        f"| Legacy decomposed-module collisions (`mcp_server.py` / `cli.py` / `searcher.py`) | **{len(legacy_collisions)} PRs** |",
        f"| Estimated CI Runner-Minutes (1-by-1 vs. Batched Waves) | **{pr_by_pr_ci:,.0f} min -> {batched_ci:,.0f} min** (**{total_ci_saved:,.0f} min saved**) |",
    ]
    if ninfer_stats:
        md.append(
            f"| Local NInfer (embeddings + `rerank` + `systemone` + chat) Cost | **$0.00** "
            f"({ninfer_stats.get('embed_texts', 0):,} embedded, {ninfer_stats.get('rerank_calls', 0)} reranks, "
            f"{ninfer_stats.get('systemone_calls', 0)} systemone, {ninfer_stats.get('chat_calls', 0)} chat, "
            f"{ninfer_stats.get('errors', 0)} errors) |"
        )

    md.extend(
        [
            "",
            "## 2. Open PR Deterministic Gate Breakdown",
            "",
            "| Gate Status | Count | Meaning |",
            "|---|---|---|",
            f"| `CLEAN` | **{pr_gate_counts['CLEAN']}** | Track 1 bugfix/perf/test/docs ready: clean 3-way merge, Ruff + AST pass, no public-surface expansion |",
            f"| `PRODUCT_QUEUE` | **{pr_gate_counts['PRODUCT_QUEUE']}** | Clean PR expanding public surface (`feat:`, CLI flags, MCP tools, config keys, Hub bypass, 3rd-party docs) -> Maintainer Product Queue |",
            f"| `GOVERNANCE_STANDALONE` | **{pr_gate_counts['GOVERNANCE_STANDALONE']}** | Clean PR touching release/governance/workflow files (`CHANGELOG`, `ROADMAP`, `RELEASING`, `.github/workflows`) -> standalone review |",
            f"| `CONFLICT` | **{pr_gate_counts['CONFLICT']}** | Track 2 repair/port: `git merge-tree` conflict with `develop` |",
            f"| `STATIC_FAIL` | **{pr_gate_counts['STATIC_FAIL']}** | Track 2 repair: clean merge, but fails Ruff, AST invariants, or security check |",
            f"| `CHANGES_REQUESTED` | **{pr_gate_counts['CHANGES_REQUESTED']}** | Blocked awaiting contributor or maintainer follow-up |",
            f"| `DUPLICATE` | **{pr_gate_counts['DUPLICATE']}** | Superseded by a stronger competing PR targeting the same issue/files |",
            f"| `DRAFT` | **{pr_gate_counts['DRAFT']}** | Marked Draft by author |",
            f"| `WRONG_BASE` | **{pr_gate_counts['WRONG_BASE']}** | Targets a branch other than the train target |",
            "",
            "### PR Risk Distribution",
            f"- **LOW**: {pr_risk_counts['LOW']} | **MEDIUM**: {pr_risk_counts['MEDIUM']} | **HIGH** (review audit required): {pr_risk_counts['HIGH']}",
            "",
            "## 3. Open Issue Triage Breakdown",
            "",
            "| Triage Bucket | Count | Next Action |",
            "|---|---|---|",
            f"| `LINKED_TO_OPEN_PR` | **{issue_bucket_counts['LINKED_TO_OPEN_PR']}** | Covered automatically when linked PR lands |",
            f"| `READY` | **{issue_bucket_counts['READY']}** | Track 2: AST context-packed LLM Patch Compiler |",
            f"| `ESCALATE_REVIEW` | **{issue_bucket_counts['ESCALATE_REVIEW']}** | Track 2: Pre-packed AST bundle -> reviewer agent |",
            f"| `ALREADY_FIXED` | **{issue_bucket_counts['ALREADY_FIXED']}** | Verify & close (likely fixed by recent `develop` commit) |",
            f"| `NEEDS_INFO` | **{issue_bucket_counts['NEEDS_INFO']}** | Auto-draft clarification request (missing repro/target) |",
            f"| `REJECT` | **{issue_bucket_counts['REJECT']}** | Violates `CLAUDE.md` invariants (review & close) |",
            "",
            "## 4. Planned Track 1 Subsystem Waves (Clean Community PR Trains)",
            "",
            "| Wave ID | Subsystem | PRs | Files | Impacted Tests | Review Audit? | Conflicts Avoided | CI Min Saved |",
            "|---|---|---:|---:|---:|:---:|---:|---:|",
        ]
    )
    for w in t1_waves:
        md.append(
            f"| `{w.wave_id}` | `{w.subsystem}` | **{len(w.items)}** | {len(w.touched_files)} | "
            f"{len(w.impacted_tests)} | {'Yes (HIGH)' if w.review_required else 'No (0 tokens)'} | "
            f"{w.pairwise_conflicts_avoided} | {w.estimated_ci_minutes_saved:.0f} |"
        )

    md.extend(
        [
            "",
            "### Top Recommended Pilot Waves (Best First Trains to Ship)",
            "",
        ]
    )
    pilot_candidates = sorted(
        t1_waves,
        key=lambda w: (int(w.review_required), -len(w.items)),
    )[:5]
    for w in pilot_candidates:
        pr_list = ", ".join(f"#{it.number}" for it in w.items[:15])
        if len(w.items) > 15:
            pr_list += f" (+{len(w.items) - 15} more)"
        md.append(
            f"- **`{w.wave_id}`** (`{w.subsystem}`, {len(w.items)} PRs, saves ~{w.estimated_ci_minutes_saved:.0f} CI min): {pr_list}"
        )

    md.extend(
        [
            "",
            "## 5. Planned Track 2 Subsystem Waves (Issues + Conflict/Lint Repairs)",
            "",
            "| Wave ID | Subsystem | Items | PR Repairs | Raw Issues | Local LLM | Review Escalations | CI Min Saved |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for w in t2_waves[:30]:
        pr_cnt = sum(1 for it in w.items if it.item_type == "pr")
        iss_cnt = sum(1 for it in w.items if it.item_type == "issue")
        q_cnt = sum(1 for it in w.items if not it.needs_review)
        n_cnt = sum(1 for it in w.items if it.needs_review)
        md.append(
            f"| `{w.wave_id}` | `{w.subsystem}` | **{len(w.items)}** | {pr_cnt} | {iss_cnt} | {q_cnt} | {n_cnt} | {w.estimated_ci_minutes_saved:.0f} |"
        )
    if len(t2_waves) > 30:
        md.append(
            f"\n*... plus {len(t2_waves) - 30} additional smaller Track 2 waves in JSON output.*"
        )

    _append_report_tail_sections(
        md,
        product_queue_prs=product_queue_prs,
        governance_prs=governance_prs,
        dup_prs=dup_prs,
        already_fixed_issues=already_fixed_issues,
        reject_issues=reject_issues,
    )
    return "\n".join(md) + "\n", summary_json


def _append_report_tail_sections(
    md: list[str],
    *,
    product_queue_prs: list[tuple[BacklogPR, PRStaticAnalysis]],
    governance_prs: list[tuple[BacklogPR, PRStaticAnalysis]],
    dup_prs: list[tuple[BacklogPR, TriageLinkResult]],
    already_fixed_issues: list[tuple[BacklogIssue, TriageLinkResult]],
    reject_issues: list[tuple[BacklogIssue, TriageLinkResult]],
) -> None:
    if product_queue_prs or governance_prs:
        md.extend(
            ["", "## 6. Maintainer Product & Governance Queue (Excluded from Batch Trains)", ""]
        )
        md.append("| PR | Route | Subsystem | Reason |")
        md.append("|---|---|---|---|")
        for p, an in sorted(product_queue_prs + governance_prs, key=lambda pair: -pair[0].number):
            reasons = "; ".join(an.gate_reasons[:2])
            md.append(
                f"| **#{p.number}** ({p.title[:58]}) | `{an.gate_status.value}` | `{an.subsystem}` | {reasons[:110]} |"
            )

    if dup_prs:
        md.extend(["", "## 7. Duplicate / Competing PR Clusters (Sample Top 20)", ""])
        for p, tr in dup_prs[:20]:
            md.append(
                f"- PR **#{p.number}** ({p.title[:75]}) -> duplicate of **#{tr.duplicate_of}** — {tr.reason}"
            )

    if already_fixed_issues:
        md.extend(["", "## 8. Likely Already-Fixed Issues (Sample Top 20)", ""])
        for iss, tr in already_fixed_issues[:20]:
            md.append(f"- Issue **#{iss.number}** ({iss.title[:75]}) — {tr.reason}")

    if reject_issues:
        md.extend(["", "## 9. Possible `CLAUDE.md` Policy Rejections", ""])
        for iss, tr in reject_issues[:15]:
            md.append(f"- Issue **#{iss.number}** ({iss.title[:75]}) — {tr.reason}")
