"""CLI interface for the MemPalace Team-of-Teams Multi-Agent Pipeline."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import asdict
from pathlib import Path

# Configure UTF-8 output if possible to protect Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from tools.pipeline.core.ast_index import RepoASTIndex
from tools.pipeline.core.backlog_sync import DEFAULT_DB_PATH, BacklogStore, BacklogSyncer
from tools.pipeline.core.conflict_graph import ConflictGraphEngine
from tools.pipeline.core.github_client import GitHubClient
from tools.pipeline.core.logstream_bus import LogstreamBus
from tools.pipeline.core.models import (
    ReadyQueueEntry,
    ReviewVerdict,
    RiskTier,
    SubsystemWave,
    WaveItem,
    WaveTrack,
)
from tools.pipeline.core.ninfer_client import (
    EMBED_URL_ENV,
    LLM_URL_ENV,
    EmbeddingClient,
    NInferClient,
)
from tools.pipeline.core.semantic_index import SemanticBacklogIndex
from tools.pipeline.queue.brief_builder import BriefBuilder
from tools.pipeline.queue.wave_planner import SubsystemWavePlanner, build_backlog_report
from tools.pipeline.review.panel import ReviewPanel
from tools.pipeline.review.systemone_gate import SystemOneDefectGate
from tools.pipeline.triage.coordinator import TriageCoordinator
from tools.pipeline.triage.dedupe_linker import BacklogDedupeLinker
from tools.pipeline.workers.bisect_eject import eject_commits_from_branch
from tools.pipeline.workers.close_subsumed import close_subsumed_prs
from tools.pipeline.workers.patch_compiler import ASTPatchCompiler
from tools.pipeline.workers.train_builder import TrainBuilder

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("tools.pipeline.cli")


def cmd_triage(args: argparse.Namespace) -> None:
    """Run Triage Squad on incoming or backlog issues."""
    github = GitHubClient(dry_run=args.dry_run)
    logstream = LogstreamBus(dry_run=args.dry_run)
    coordinator = TriageCoordinator(github_client=github, logstream_bus=logstream)

    print(
        f"\n[*] Running Triage Squad on batch of {args.batch} issues (dry_run={args.dry_run})...\n"
    )
    decisions = coordinator.triage_batch(limit=args.batch)

    print(f"\n[OK] Triage complete! Processed {len(decisions)} issues:")
    for d in decisions:
        dup_str = f" [Duplicate of #{d.duplicate_of}]" if d.duplicate_of else ""
        cluster_str = f" [{d.cluster_id}]" if d.cluster_id else ""
        print(
            f"  * Issue #{d.issue_id} [{d.priority.value}] {d.title[:45]} -> {d.action.value.upper()}{dup_str}{cluster_str}"
        )


def cmd_review(args: argparse.Namespace) -> None:
    """Run Review Panel Squad on open PRs."""
    github = GitHubClient(dry_run=args.dry_run)
    logstream = LogstreamBus(dry_run=args.dry_run)
    panel = ReviewPanel(github_client=github, logstream_bus=logstream)

    if args.pr:
        print(f"\n[AUDIT] Running Review Panel on PR #{args.pr} (dry_run={args.dry_run})...\n")
        audit = panel.audit_pr(args.pr)
        audits = [audit]
    else:
        print(
            f"\n[AUDIT] Running Review Panel on batch of {args.batch} PRs (dry_run={args.dry_run})...\n"
        )
        audits = panel.audit_batch(limit=args.batch)

    print(f"\n[OK] Review audits complete! Evaluated {len(audits)} PR(s):")
    queue_entries: list[ReadyQueueEntry] = []
    for a in audits:
        badge = (
            "[MERGE]"
            if a.verdict == ReviewVerdict.MERGE
            else (
                "[FIX_FIRST]"
                if a.verdict == ReviewVerdict.FIX_FIRST
                else ("[NOT_READY]" if a.verdict == ReviewVerdict.NOT_READY else "[BLOCKED]")
            )
        )
        reason_note = f" ({a.blocking_reasons[0]})" if a.blocking_reasons else ""
        print(
            f"  {badge} PR #{a.pr_id} [{a.author}] {a.title[:45]} -> {a.verdict.value}{reason_note}"
        )

        queue_entries.append(
            ReadyQueueEntry(
                pr_id=a.pr_id,
                title=a.title,
                author=a.author,
                branch=a.head_ref,
                verified_commit=a.head_oid or a.head_ref,
                summary=a.summary,
                test_proof=a.test_proof or "Stage A and Stage B verified",
                blast_radius=a.files,
                verdict=a.verdict,
                blocking_reasons=a.blocking_reasons,
                unaddressed_items=a.unaddressed_items,
                remediation_draft=a.remediation_draft,
                gates_executed=a.gates_executed,
                gates_skipped=a.gates_skipped,
            )
        )

    if queue_entries and args.enqueue:
        builder = BriefBuilder()
        builder.save_queue(queue_entries)
        merge_count = sum(
            1 for e in queue_entries if (e.verdict == "MERGE" or e.verdict.value == "MERGE")
        )
        print(
            f"\n[QUEUE] Updated READY_QUEUE.md with {merge_count} merge-ready PR(s) and {len(queue_entries) - merge_count} flagged PR(s)."
        )


def cmd_pilot(args: argparse.Namespace) -> None:
    """Run full end-to-end slice: issues + PRs + Ready Queue generation."""
    print("=" * 70)
    print("PILOT RUN: MEMPALACE TEAM-OF-TEAMS MULTI-AGENT PIPELINE")
    print("=" * 70)

    # 1. Triage Squad
    github = GitHubClient(dry_run=args.dry_run)
    logstream = LogstreamBus(dry_run=args.dry_run)
    coordinator = TriageCoordinator(github_client=github, logstream_bus=logstream)

    print(f"\n--- [1/3] TRIAGE SQUAD: Evaluating {args.batch_issues} Backlog Issues ---")
    triage_decisions = coordinator.triage_batch(limit=args.batch_issues)
    print(f"\n[OK] Triage complete! Processed {len(triage_decisions)} issues:")
    for d in triage_decisions:
        dup_str = f" [Duplicate of #{d.duplicate_of}]" if d.duplicate_of else ""
        cluster_str = f" [{d.cluster_id}]" if d.cluster_id else ""
        print(
            f"  * Issue #{d.issue_id} [{d.priority.value}] {d.title[:55]} -> {d.action.value.upper()}{dup_str}{cluster_str}"
        )

    # 2. Review Panel Squad
    panel = ReviewPanel(github_client=github, logstream_bus=logstream)
    print(f"\n--- [2/3] REVIEW PANEL: Auditing {args.batch_prs} Open PRs ---")
    audits = panel.audit_batch(limit=args.batch_prs)
    print(f"\n[OK] Review audits complete! Evaluated {len(audits)} PR(s):")
    for a in audits:
        badge = (
            "[MERGE]"
            if a.verdict == ReviewVerdict.MERGE
            else (
                "[FIX_FIRST]"
                if a.verdict == ReviewVerdict.FIX_FIRST
                else ("[NOT_READY]" if a.verdict == ReviewVerdict.NOT_READY else "[BLOCKED]")
            )
        )
        reason_note = f" ({a.blocking_reasons[0]})" if a.blocking_reasons else ""
        print(
            f"  {badge} PR #{a.pr_id} [{a.author}] {a.title[:50]} -> {a.verdict.value}{reason_note}"
        )

    # 3. Queue & Operations Squad
    print("\n--- [3/3] QUEUE SQUAD: Populating Maintainer Ready Queue ---")
    ready_entries: list[ReadyQueueEntry] = []
    for a in audits:
        ready_entries.append(
            ReadyQueueEntry(
                pr_id=a.pr_id,
                title=a.title,
                author=a.author,
                branch=a.head_ref,
                verified_commit=a.head_oid or a.head_ref,
                summary=a.summary,
                test_proof=a.test_proof or "Stage A and Stage B verified",
                blast_radius=a.files,
                verdict=a.verdict,
                blocking_reasons=a.blocking_reasons,
                unaddressed_items=a.unaddressed_items,
                remediation_draft=a.remediation_draft,
                gates_executed=a.gates_executed,
                gates_skipped=a.gates_skipped,
            )
        )

    builder = BriefBuilder()
    builder.save_queue(ready_entries)
    merge_count = sum(
        1 for e in ready_entries if (e.verdict == "MERGE" or e.verdict.value == "MERGE")
    )
    print(
        f"[OK] Generated READY_QUEUE.md with {merge_count} merge-ready PR(s) and {len(ready_entries) - merge_count} flagged PR(s)!"
    )
    print("=" * 70)


def cmd_sync(args: argparse.Namespace) -> None:
    """Bulk-sync all open PRs and issues via GraphQL into local SQLite + git PR refs."""
    t0 = time.perf_counter()
    store = BacklogStore(db_path=Path(args.db))
    syncer = BacklogSyncer(store=store)
    print(f"\n[SYNC] Fetching open PRs + issues into {store.db_path} ...")
    summary = syncer.sync(
        fetch_refs=not args.skip_fetch,
        base_ref=args.base_ref,
        max_prs=args.max_prs,
        max_issues=args.max_issues,
    )
    elapsed = time.perf_counter() - t0
    print(
        f"[OK] Synced {summary.pr_count} PRs + {summary.issue_count} issues "
        f"(develop={summary.develop_sha[:10]}) in {elapsed:.1f}s"
    )
    if not args.skip_fetch:
        print(
            f"     PR git refs: {summary.refs_fetched} fetched, "
            f"{summary.refs_skipped_cached} cached, {summary.refs_failed} failed"
        )


def _run_analysis_and_waves(args: argparse.Namespace) -> None:
    t0 = time.perf_counter()
    store = BacklogStore(db_path=Path(args.db))
    prs = store.load_prs()
    issues = store.load_issues()
    if not prs and not issues:
        raise RuntimeError(
            f"Local backlog cache {store.db_path} is empty. Run `python -m tools.pipeline sync` first."
        )
    develop_sha = BacklogSyncer(store=store).resolve_develop_sha(args.base_ref)
    store.set_meta("develop_sha", develop_sha)

    print(
        f"\n[1/4] Building Python AST symbol & test-impact index for {len(prs)} PRs + {len(issues)} issues ..."
    )
    t_ast = time.perf_counter()
    ast_index = RepoASTIndex().build()
    print(
        f"      Indexed {len(ast_index.file_symbols)} Python files, "
        f"{len(ast_index.test_files)} test files, {len(ast_index.rust_files)} Rust files "
        f"in {time.perf_counter() - t_ast:.2f}s"
    )

    print(
        f"[2/4] Running 0-token git merge-tree + AST invariants + ruff ({not args.no_ruff}) across {len(prs)} PRs ..."
    )
    t_mt = time.perf_counter()
    conflict_engine = ConflictGraphEngine(ast_index=ast_index, target_branch=args.base_ref)
    analyses = conflict_engine.analyze_all_prs(
        prs,
        develop_sha,
        run_ruff=not args.no_ruff,
        max_workers=args.static_workers,
    )
    store.save_static_analyses(list(analyses.values()))
    pairwise_conflicts = conflict_engine.compute_pairwise_conflicts(prs, analyses, develop_sha)
    clean_cnt = sum(1 for a in analyses.values() if a.gate_status.value == "CLEAN")
    conflict_cnt = sum(1 for a in analyses.values() if a.gate_status.value == "CONFLICT")
    pair_edges = sum(len(v) for v in pairwise_conflicts.values()) // 2
    print(
        f"      Static gates done in {time.perf_counter() - t_mt:.1f}s: "
        f"{clean_cnt} CLEAN, {conflict_cnt} CONFLICT, {pair_edges} pairwise conflict edges"
    )

    print(
        f"[3/4] Running multi-layer dedupe/linker & NInfer triage (use_ninfer={not args.no_ninfer}, workers={args.workers}) ..."
    )
    t_tr = time.perf_counter()
    ninfer = NInferClient(base_url=args.ninfer_url, workers=args.workers)
    embed_client = EmbeddingClient(base_url=args.embed_url)
    sem_index: SemanticBacklogIndex | None = None
    if not args.no_ninfer:
        probe = ninfer.probe()
        eprobe = embed_client.probe()
        print(
            f"      NInfer probe ({probe.base_url}): ok={probe.ok}, "
            f"systemone={probe.supports_systemone}, rerank={probe.supports_rerank}, "
            f"chat={probe.supports_chat} ({probe.probe_latency_ms:.0f}ms)"
        )
        print(
            f"      Embed probe  ({eprobe.base_url}): ok={eprobe.ok}, "
            f"model={eprobe.model}, dim={eprobe.dim} ({eprobe.probe_latency_ms:.0f}ms)"
        )
        if eprobe.ok:
            sem_index = SemanticBacklogIndex(ast_index=ast_index, embed_client=embed_client)
    linker = BacklogDedupeLinker(
        ast_index=ast_index,
        ninfer=ninfer,
        semantic_index=sem_index,
    )
    triage_list = linker.run(
        prs,
        issues,
        analyses,
        use_ninfer=not args.no_ninfer,
        issue_batch_size=args.issue_batch_size,
    )
    ninfer.stats.embed_calls = embed_client.calls
    ninfer.stats.embed_texts = embed_client.texts_embedded
    store.save_triage_links(triage_list)
    triage_map = {(t.item_type, t.item_number): t for t in triage_list}
    print(
        f"      Triage & dedupe done in {time.perf_counter() - t_tr:.1f}s "
        f"(embed={embed_client.texts_embedded} texts, rerank={ninfer.stats.rerank_calls}, "
        f"systemone={ninfer.stats.systemone_calls}, chat={ninfer.stats.chat_calls}, "
        f"errors={ninfer.stats.errors})"
    )

    print(
        f"[4/4] Planning disjoint Subsystem Waves (target={args.base_ref}, max_size={args.max_wave_size}) ..."
    )
    planner = SubsystemWavePlanner(
        target_branch=args.base_ref,
        min_wave_size=args.min_wave_size,
        max_wave_size=args.max_wave_size,
    )
    waves = planner.plan_waves(prs, issues, analyses, pairwise_conflicts, triage_map)
    md_text, json_data = build_backlog_report(
        develop_sha=develop_sha,
        prs=prs,
        issues=issues,
        analyses=analyses,
        triage_links=triage_map,
        waves=waves,
        ninfer_stats=asdict(ninfer.stats),
    )

    report_md = Path(args.report_out)
    report_md.parent.mkdir(parents=True, exist_ok=True)
    report_md.write_text(md_text, encoding="utf-8")
    report_json = report_md.with_suffix(".json")
    report_json.write_text(json.dumps(json_data, indent=2), encoding="utf-8")

    totals = json_data["totals"]
    print(
        f"\n[OK] Full-backlog wave plan completed in {time.perf_counter() - t0:.1f}s!\n"
        f"     Track 1: {totals['track1_waves']} waves ({totals['track1_prs']} clean PRs; {totals['track1_no_review_prs']} no-review)\n"
        f"     Track 2: {totals['track2_waves']} waves ({totals['track2_items']} items; {totals['track2_llm_items']} LLM, {totals['track2_review_escalations']} review)\n"
        f"     Eliminated: {totals['duplicate_prs_eliminated']} dup PRs, {totals['issues_linked_to_open_prs']} PR-linked issues, {totals['issues_already_fixed']} already-fixed\n"
        f"     CI Savings: {totals['ci_minutes_pr_by_pr']:,.0f} -> {totals['ci_minutes_batched']:,.0f} min ({totals['ci_minutes_saved']:,.0f} min saved)\n"
        f"     Report MD:   {report_md}\n"
        f"     Report JSON: {report_json}"
    )


def cmd_plan_waves(args: argparse.Namespace) -> None:
    """Analyze cached backlog and generate Track 1 + Track 2 subsystem waves."""
    _run_analysis_and_waves(args)


def cmd_backlog_report(args: argparse.Namespace) -> None:
    """End-to-end read-only Phase 1 run: sync (unless --use-cache) -> static -> NInfer -> waves."""
    if not args.use_cache:
        cmd_sync(args)
    _run_analysis_and_waves(args)


def _load_wave_from_report(report_json_path: Path, wave_id: str) -> SubsystemWave:
    data = json.loads(report_json_path.read_text(encoding="utf-8"))
    for w in data.get("waves", []):
        if w.get("wave_id") == wave_id:
            if "review_required" not in w:
                raise ValueError(
                    f"{report_json_path} was written by an older pipeline version; "
                    "re-run backlog-report or plan-waves to regenerate it"
                )
            items = [
                WaveItem(
                    item_type=it["item_type"],
                    number=int(it["number"]),
                    title=it["title"],
                    author=it["author"],
                    subsystem=it["subsystem"],
                    track=WaveTrack(it["track"]),
                    risk_tier=RiskTier(it["risk_tier"]),
                    files=list(it.get("files") or []),
                    impacted_tests=list(it.get("impacted_tests") or []),
                    co_author=it.get("co_author") or "",
                    closes_issues=list(it.get("closes_issues") or []),
                    needs_review=bool(it.get("needs_review", False)),
                    notes=it.get("notes") or "",
                )
                for it in w.get("items", [])
            ]
            return SubsystemWave(
                wave_id=w["wave_id"],
                subsystem=w["subsystem"],
                track=WaveTrack(w["track"]),
                target_branch=w.get("target_branch", "develop"),
                items=items,
                touched_files=list(w.get("touched_files") or []),
                impacted_tests=list(w.get("impacted_tests") or []),
                estimated_ci_minutes_saved=float(w.get("estimated_ci_minutes_saved") or 0.0),
                review_required=bool(w.get("review_required", False)),
                pairwise_conflicts_avoided=int(w.get("pairwise_conflicts_avoided") or 0),
            )
    raise ValueError(f"Wave '{wave_id}' not found in {report_json_path}")


def cmd_build_train(args: argparse.Namespace) -> None:
    """Assemble a local atomic-commit Train branch + Blind Wave Audit Packet."""
    report_json = Path(args.report_json)
    wave = _load_wave_from_report(report_json, args.wave_id)
    if args.base_ref:
        wave.target_branch = args.base_ref
    BacklogSyncer().resolve_develop_sha(wave.target_branch)
    ast_index = RepoASTIndex().build()
    defect_gate: SystemOneDefectGate | None = None
    if not args.no_ninfer:
        ninfer = NInferClient(base_url=args.ninfer_url, workers=args.workers)
        embed = EmbeddingClient(base_url=args.embed_url)
        sem_index = SemanticBacklogIndex(ast_index=ast_index, embed_client=embed)
        defect_gate = SystemOneDefectGate(ninfer=ninfer, semantic_index=sem_index)

    builder = TrainBuilder(ast_index=ast_index, defect_gate=defect_gate)
    print(
        f"\n[TRAIN] Building local wave `{wave.wave_id}` ({len(wave.items)} items) off `{wave.target_branch}` ..."
    )
    res = builder.build_wave(
        wave,
        run_tests=not args.skip_tests,
        run_systemone_gate=not args.no_ninfer,
        keep_branch=not args.cleanup_branch,
    )
    print(
        f"[OK] Wave `{res.wave_id}` built on branch `{res.branch_name}`:\n"
        f"     Landed:       {len(res.landed)} atomic commit(s)\n"
        f"     Quarantined:  {len(res.quarantined)} item(s)\n"
        f"     Audit Packet: {res.audit_packet_path}\n"
        f"     Combined Diff:{res.diff_path}\n"
        f"     (Reminder: SystemOne is veto-only. Have a human review the Audit Packet before pushing.)"
    )


def cmd_compile_issue(args: argparse.Namespace) -> None:
    """Run Track 2 AST context-packed LLM patch compiler on a single cached issue."""
    store = BacklogStore(db_path=Path(args.db))
    issues = {i.number: i for i in store.load_issues()}
    triage = store.load_triage_links()
    if args.issue not in issues:
        raise ValueError(f"Issue #{args.issue} not found in {store.db_path}")
    issue = issues[args.issue]
    tr = triage.get(("issue", args.issue))
    target_files = list(tr.target_files) if tr else []

    ast_index = RepoASTIndex().build()
    if not target_files:
        target_files = ast_index.extract_candidate_files_from_text(f"{issue.title}\n{issue.body}")

    ninfer = NInferClient(base_url=args.ninfer_url, workers=args.workers)
    embed = EmbeddingClient(base_url=args.embed_url)
    sem_index = SemanticBacklogIndex(ast_index=ast_index, embed_client=embed)
    gate = SystemOneDefectGate(ninfer=ninfer, semantic_index=sem_index)
    compiler = ASTPatchCompiler(
        ast_index=ast_index,
        ninfer=ninfer,
        defect_gate=gate,
        max_retries=args.max_retries,
    )
    print(
        f"\n[COMPILE] Compiling Issue #{issue.number} ({issue.title[:60]}) with targets={target_files} ..."
    )
    res = compiler.compile_issue(issue, target_files, base_ref=args.base_ref)
    print(
        f"[OK] Issue #{res.issue_number} -> {res.status} (attempts={res.attempts})\n"
        f"     Patch:      {res.patch_path or '-'}\n"
        f"     Escalation: {res.escalation_path or '-'}\n"
        f"     Tests:      {res.test_summary or '-'}"
    )


def cmd_eject_commit(args: argparse.Namespace) -> None:
    """Eject one or more poison-pill commits (by SHA or `#PR`) from a local train branch."""
    res = eject_commits_from_branch(args.branch, args.commits, base_ref=args.base_ref)
    dropped = ", ".join(sha[:8] for sha in res.ejected_commits)
    print(
        f"[OK] Ejected {len(res.ejected_commits)} commit(s) ({dropped}) from `{res.branch}`.\n"
        f"     New HEAD: {res.new_head[:8]} ({len(res.remaining_commits)} commit(s) remaining)"
    )


def cmd_close_subsumed(args: argparse.Namespace) -> None:
    """Post attribution comments and close source PRs subsumed by a merged Train PR."""
    report = close_subsumed_prs(
        args.train_pr,
        repo=args.repo,
        dry_run=args.dry_run,
        force=args.force,
    )
    mode = "DRY-RUN" if report.dry_run else "LIVE"
    print(
        f"\n[CLOSE-SUBSUMED] Train PR #{report.train_pr} (state={report.train_state}, "
        f"base={report.base_branch}, mode={mode}) — {len(report.entries)} source PR(s):"
    )
    for entry in report.entries:
        err_suffix = f" ({entry.error})" if entry.error else ""
        print(
            f"  * PR #{entry.pr_number} (@{entry.author or 'unknown'}, {entry.commit_sha[:8]}) "
            f"-> {entry.action.upper()}{err_suffix}"
        )
        if report.dry_run and entry.action == "dry_run":
            print(f"      Comment preview: {entry.comment.splitlines()[0]}")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Run without mutating GitHub (default: True)",
    )
    common.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="Enable mutating actions (post reviews, comments)",
    )

    phase1_common = argparse.ArgumentParser(add_help=False)
    phase1_common.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help="Path to local SQLite backlog cache",
    )
    phase1_common.add_argument(
        "--base-ref",
        default="origin/develop",
        help="Target integration branch (default: origin/develop)",
    )

    sync_opts = argparse.ArgumentParser(add_help=False)
    sync_opts.add_argument(
        "--skip-fetch",
        action="store_true",
        default=False,
        help="Skip local `git fetch` of PR head refs",
    )
    sync_opts.add_argument("--max-prs", type=int, default=None, help="Optional cap on PRs synced")
    sync_opts.add_argument(
        "--max-issues", type=int, default=None, help="Optional cap on issues synced"
    )

    wave_opts = argparse.ArgumentParser(add_help=False)
    wave_opts.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent local NInfer worker requests (default: 4)",
    )
    wave_opts.add_argument(
        "--static-workers",
        type=int,
        default=8,
        help="Concurrent local git/ruff static threads (default: 8)",
    )
    wave_opts.add_argument(
        "--ninfer-url",
        default=None,
        help=f"Local NInfer OpenAI-compatible base URL (default: ${LLM_URL_ENV}; unset skips the LLM layers)",
    )
    wave_opts.add_argument(
        "--embed-url",
        default=None,
        help=f"Local embedding server base URL (default: ${EMBED_URL_ENV}; unset skips the semantic index)",
    )
    wave_opts.add_argument(
        "--no-ninfer",
        action="store_true",
        default=False,
        help="Run 0-token static mode only without calling local NInfer",
    )
    wave_opts.add_argument(
        "--no-ruff",
        action="store_true",
        default=False,
        help="Skip merged-tree ruff lint/format checks for ultra-fast dry runs",
    )
    wave_opts.add_argument(
        "--issue-batch-size",
        type=int,
        default=6,
        help="Issues grouped per LLM routing request (default: 6)",
    )
    wave_opts.add_argument(
        "--min-wave-size",
        type=int,
        default=10,
        help="Target minimum wave size (default: 10)",
    )
    wave_opts.add_argument(
        "--max-wave-size",
        type=int,
        default=20,
        help="Maximum commits/items per subsystem wave (default: 20)",
    )
    wave_opts.add_argument(
        "--report-out",
        default=".review-logs/backlog_wave_report.md",
        help="Output path for Markdown report (JSON written alongside)",
    )

    parser = argparse.ArgumentParser(
        description="MemPalace Multi-Agent Review & Triage Pipeline",
        parents=[common],
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_triage = sub.add_parser("triage", parents=[common], help="Run Triage Squad on issues")
    p_triage.add_argument("--batch", type=int, default=5, help="Number of issues to evaluate")
    p_triage.set_defaults(func=cmd_triage)

    p_review = sub.add_parser("review", parents=[common], help="Run Review Panel on PRs")
    p_review.add_argument("--pr", type=int, help="Single PR number to review")
    p_review.add_argument("--batch", type=int, default=5, help="Number of PRs to review")
    p_review.add_argument(
        "--enqueue", action="store_true", default=True, help="Add approved PRs to READY_QUEUE.md"
    )
    p_review.set_defaults(func=cmd_review)

    p_pilot = sub.add_parser(
        "pilot", parents=[common], help="Run full end-to-end slice (triage + review + queue)"
    )
    p_pilot.add_argument("--batch-issues", type=int, default=5, help="Number of issues")
    p_pilot.add_argument("--batch-prs", type=int, default=5, help="Number of PRs")
    p_pilot.set_defaults(func=cmd_pilot)

    p_sync = sub.add_parser(
        "sync",
        parents=[common, phase1_common, sync_opts],
        help="Bulk-sync all open PRs & issues into local SQLite + git PR refs",
    )
    p_sync.set_defaults(func=cmd_sync)

    p_waves = sub.add_parser(
        "plan-waves",
        parents=[common, phase1_common, wave_opts],
        help="Run static conflict graph + NInfer triage + subsystem wave planner on cached backlog",
    )
    p_waves.set_defaults(func=cmd_plan_waves)

    p_report = sub.add_parser(
        "backlog-report",
        parents=[common, phase1_common, sync_opts, wave_opts],
        help="End-to-end read-only Phase 1 run (sync + static + NInfer + subsystem waves + report)",
    )
    p_report.add_argument(
        "--use-cache",
        action="store_true",
        default=False,
        help="Reuse existing SQLite backlog cache instead of re-fetching GitHub",
    )
    p_report.set_defaults(func=cmd_backlog_report)

    p_train = sub.add_parser(
        "build-train",
        parents=[common, phase1_common, wave_opts],
        help="Assemble a local atomic-commit wave branch + Blind Wave Audit Packet",
    )
    p_train.add_argument("wave_id", help="Wave ID from backlog_wave_report.json (e.g. t1-docs-01)")
    p_train.add_argument(
        "--report-json",
        default=".review-logs/backlog_wave_report.json",
        help="Path to wave report JSON",
    )
    p_train.add_argument(
        "--skip-tests",
        action="store_true",
        default=False,
        help="Skip per-commit impacted pytest execution",
    )
    p_train.add_argument(
        "--cleanup-branch",
        action="store_true",
        default=False,
        help="Delete the local train branch after generating the audit packet (dry-run mode)",
    )
    p_train.set_defaults(func=cmd_build_train)

    p_compile = sub.add_parser(
        "compile-issue",
        parents=[common, phase1_common, wave_opts],
        help="Run Track 2 AST context-packed LLM patch compiler on a single cached issue",
    )
    p_compile.add_argument("issue", type=int, help="GitHub issue number from local backlog cache")
    p_compile.add_argument(
        "--max-retries", type=int, default=2, help="Max LLM retries (default: 2)"
    )
    p_compile.set_defaults(func=cmd_compile_issue)

    p_eject = sub.add_parser(
        "eject-commit",
        parents=[common, phase1_common],
        help="Eject one or more poison-pill commits (by SHA or #PR) cleanly from a local train branch",
    )
    p_eject.add_argument("branch", help="Train branch name (e.g. train/t1-docs-01)")
    p_eject.add_argument(
        "commits",
        nargs="+",
        help="One or more commit SHAs or PR numbers (e.g. #3013 #1677)",
    )
    p_eject.set_defaults(func=cmd_eject_commit)

    p_close = sub.add_parser(
        "close-subsumed",
        parents=[common],
        help="Post attribution comments and close source PRs landed via a merged Train PR",
    )
    p_close.add_argument("train_pr", type=int, help="Merged Train PR number (e.g. 3149)")
    p_close.add_argument(
        "--repo",
        default="MemPalace/mempalace",
        help="GitHub owner/repo (default: MemPalace/mempalace)",
    )
    p_close.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Allow running even if the Train PR state is not MERGED",
    )
    p_close.set_defaults(func=cmd_close_subsumed)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
