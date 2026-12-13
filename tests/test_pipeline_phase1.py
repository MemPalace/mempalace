"""Unit tests for Phase 1 Static Engine, AST Invariants, NInfer Client, Dedupe Linker, and Wave Planner."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tools.pipeline.core.ast_index import (
    RepoASTIndex,
    classify_file_subsystem,
    classify_risk_tier,
)
from tools.pipeline.core.backlog_sync import BacklogStore
from tools.pipeline.core.conflict_graph import ConflictGraphEngine
from tools.pipeline.core.models import (
    BacklogIssue,
    BacklogPR,
    GateStatus,
    PRStaticAnalysis,
    RiskTier,
    WaveTrack,
)
from tools.pipeline.core.ninfer_client import NInferProbeResult, extract_json_payload
from tools.pipeline.queue.wave_planner import SubsystemWavePlanner, build_backlog_report
from tools.pipeline.review.ast_invariants import ASTInvariantAuditor
from tools.pipeline.triage.dedupe_linker import BacklogDedupeLinker


def test_backlog_store_roundtrip(tmp_path: Path):
    store = BacklogStore(db_path=tmp_path / "backlog.sqlite")
    prs = [
        BacklogPR(
            number=3001,
            title="fix(mcp): preserve literal text",
            body="Fixes #2900",
            author="alice",
            author_name="Alice Dev",
            author_email="alice@example.com",
            head_ref="fix/literal",
            head_oid="a" * 40,
            base_ref="develop",
            files=["mempalace/mcp_server/tools_read.py", "tests/mcp/test_read_tools.py"],
            closing_issues=[2900],
        )
    ]
    issues = [
        BacklogIssue(
            number=2900,
            title="Search mangles literal query",
            body="Happens in tools_read.py",
            author="bob",
            linked_prs=[3001],
        )
    ]
    store.replace_prs(prs)
    store.replace_issues(issues)
    store.set_meta("develop_sha", "1" * 40)

    loaded_prs = store.load_prs()
    loaded_issues = store.load_issues()
    assert len(loaded_prs) == 1
    assert loaded_prs[0].number == 3001
    assert loaded_prs[0].closing_issues == [2900]
    assert len(loaded_issues) == 1
    assert loaded_issues[0].linked_prs == [3001]
    assert store.get_meta("develop_sha") == "1" * 40


def test_ast_index_symbols_impacts_and_packing(tmp_path: Path):
    (tmp_path / "mempalace" / "searcher").mkdir(parents=True)
    (tmp_path / "tests").mkdir(parents=True)

    (tmp_path / "mempalace" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "mempalace" / "searcher" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "mempalace" / "searcher" / "pipeline.py").write_text(
        "def run_hybrid_search(query: str) -> list[str]:\n    return [query]\n",
        encoding="utf-8",
    )
    (tmp_path / "mempalace" / "caller.py").write_text(
        "from mempalace.searcher.pipeline import run_hybrid_search\n\n"
        "def search_entry(q: str):\n    return run_hybrid_search(q)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_pipeline_search.py").write_text(
        "from mempalace.caller import search_entry\n\n"
        "def test_search_entry():\n    assert search_entry('hi') == ['hi']\n",
        encoding="utf-8",
    )

    idx = RepoASTIndex(repo_root=tmp_path).build()
    assert "run_hybrid_search" in idx.symbol_to_files
    impacted = idx.impacted_tests_for_files(["mempalace/searcher/pipeline.py"])
    assert "tests/test_pipeline_search.py" in impacted

    cands = idx.extract_candidate_files_from_text("Bug inside run_hybrid_search when empty")
    assert "mempalace/searcher/pipeline.py" in cands

    bundle = idx.pack_context_bundle(
        item_type="issue",
        item_number=42,
        title="Empty query crash",
        body="run_hybrid_search fails on empty query",
        target_files=["mempalace/searcher/pipeline.py"],
    )
    assert bundle.subsystem == "searcher"
    assert "mempalace/caller.py" in bundle.callers
    assert "tests/test_pipeline_search.py" in bundle.test_files
    assert "def run_hybrid_search" in bundle.packed_prompt
    assert bundle.estimated_tokens > 0


def test_subsystem_and_risk_classifiers():
    assert classify_file_subsystem("mempalace/mcp_server/tools_read.py") == "mcp_server"
    assert classify_file_subsystem("mempalace/backends/chroma.py") == "backends_chroma"
    assert classify_file_subsystem("crates/mempalace-core/src/lib.rs") == "rust_native"
    assert classify_risk_tier(["docs/guide.md"], 20, 5) == RiskTier.LOW
    assert classify_risk_tier(["mempalace/backends/chroma.py"], 15, 2) == RiskTier.HIGH
    assert classify_risk_tier(["mempalace/spellcheck.py"], 20, 5) == RiskTier.LOW


def test_ast_invariant_auditor_flags_security_and_local_first():
    auditor = ASTInvariantAuditor()

    bad_core = "import openai\n\ndef store(x):\n    return eval(x)\n"
    ast_res, sec_res = auditor.audit_python_source("mempalace/backends/chroma.py", bad_core)
    assert not ast_res.passed
    assert any("local-first" in f for f in ast_res.findings)
    assert not sec_res.passed
    assert any("eval()" in f for f in sec_res.findings)

    bad_shell = "import subprocess\nsubprocess.run('ls', shell=True)\n"
    _, sec_shell = auditor.audit_python_source("mempalace/cli/cmd_mine.py", bad_shell)
    assert not sec_shell.passed
    assert any("shell=True" in f for f in sec_shell.findings)

    clean = "import subprocess\nsubprocess.run(['git', 'status'], check=False)\n"
    ast_ok, sec_ok = auditor.audit_python_source("mempalace/cli/cmd_mine.py", clean)
    assert ast_ok.passed
    assert sec_ok.passed

    meta = auditor.audit_changed_files_metadata(["mempalace/mcp_server.py"])
    assert any("Legacy decomposed module collision" in m for m in meta)


def test_conflict_graph_merge_tree_real_git_repo(tmp_path: Path):
    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    git("init", "-b", "develop")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")

    # PR 1: modifies a.py cleanly
    git("checkout", "-b", "pr1")
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    git("commit", "-am", "pr1")
    pr1_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/pr/1", pr1_sha)

    # PR 2: modifies a.py differently -> conflicts pairwise with PR 1, clean against develop
    git("checkout", "develop")
    git("checkout", "-b", "pr2")
    (tmp_path / "a.py").write_text("x = 999\n", encoding="utf-8")
    git("commit", "-am", "pr2")
    pr2_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/pr/2", pr2_sha)

    # PR 3: modifies b.py -> clean against develop AND PR 1
    git("checkout", "develop")
    git("checkout", "-b", "pr3")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    git("commit", "-am", "pr3")
    pr3_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/pr/3", pr3_sha)
    git("checkout", "develop")

    prs = [
        BacklogPR(number=1, title="pr1", body="", author="a", head_oid=pr1_sha, files=["a.py"]),
        BacklogPR(number=2, title="pr2", body="", author="b", head_oid=pr2_sha, files=["a.py"]),
        BacklogPR(number=3, title="pr3", body="", author="c", head_oid=pr3_sha, files=["b.py"]),
    ]
    engine = ConflictGraphEngine(repo_root=tmp_path)
    analyses = engine.analyze_all_prs(prs, base_sha, run_ruff=False, max_workers=2)
    assert all(analyses[n].gate_status == GateStatus.CLEAN for n in (1, 2, 3))

    pairwise = engine.compute_pairwise_conflicts(prs, analyses, base_sha)
    assert 2 in pairwise[1]
    assert 1 in pairwise[2]
    assert pairwise[3] == set()


def test_extract_json_payload_variants():
    assert extract_json_payload('{"ok": true}') == {"ok": True}
    assert extract_json_payload('```json\n[{"number": 1}]\n```') == [{"number": 1}]
    assert extract_json_payload('Here is the result:\n{"a": 2}\nDone.') == {"a": 2}


def test_dedupe_linker_and_wave_planner_split_conflicting_prs(tmp_path: Path):
    idx = RepoASTIndex(repo_root=tmp_path).build()

    class _FakeNInfer:
        def probe(self):
            return NInferProbeResult(ok=False, base_url="http://127.0.0.1:8010/v1")

    prs = [
        BacklogPR(
            number=10,
            title="fix(mcp): handle empty query",
            body="Fixes #500",
            author="alice",
            author_name="Alice",
            author_email="alice@example.com",
            files=["mempalace/mcp_server/tools_read.py", "tests/mcp/test_read_tools.py"],
            closing_issues=[500],
            additions=15,
            deletions=3,
        ),
        BacklogPR(
            number=11,
            title="fix(mcp): handle empty query alt",
            body="Closes #500",
            author="bob",
            files=["mempalace/mcp_server/tools_read.py"],
            closing_issues=[500],
            additions=20,
            deletions=2,
        ),
        BacklogPR(
            number=12,
            title="fix(mcp): tighten timeout check",
            body="",
            author="carol",
            files=["mempalace/mcp_server/tools_read.py"],
            additions=10,
            deletions=1,
        ),
    ]
    issues = [
        BacklogIssue(number=500, title="Empty query bug", body="", author="dave"),
        BacklogIssue(number=501, title="Standalone bug", body="", author="eve"),
    ]
    analyses = {
        10: PRStaticAnalysis(
            pr_number=10,
            head_oid="a" * 40,
            develop_sha="0" * 40,
            merge_tree_status="clean",
            merge_tree_oid="1" * 40,
            subsystem="mcp_server",
            risk_tier=RiskTier.LOW,
            gate_status=GateStatus.CLEAN,
        ),
        11: PRStaticAnalysis(
            pr_number=11,
            head_oid="b" * 40,
            develop_sha="0" * 40,
            merge_tree_status="conflict",
            subsystem="mcp_server",
            risk_tier=RiskTier.LOW,
            gate_status=GateStatus.CONFLICT,
            gate_reasons=["merge conflict"],
        ),
        12: PRStaticAnalysis(
            pr_number=12,
            head_oid="c" * 40,
            develop_sha="0" * 40,
            merge_tree_status="clean",
            merge_tree_oid="2" * 40,
            subsystem="mcp_server",
            risk_tier=RiskTier.LOW,
            gate_status=GateStatus.CLEAN,
        ),
    }

    linker = BacklogDedupeLinker(ast_index=idx, ninfer=_FakeNInfer(), repo_root=tmp_path)  # type: ignore[arg-type]
    links = linker.run(prs, issues, analyses, use_ninfer=False)
    triage_map = {(t.item_type, t.item_number): t for t in links}

    # PR #11 should be flagged DUPLICATE of cleaner PR #10
    assert triage_map[("pr", 11)].triage_verdict == "DUPLICATE"
    assert triage_map[("pr", 11)].duplicate_of == 10
    # Issue #500 should link to PR #10
    assert triage_map[("issue", 500)].linked_pr == 10

    # Force a pairwise conflict between PR #10 and PR #12 -> planner must put them in separate Track 1 waves!
    pairwise = {10: {12}, 12: {10}}
    planner = SubsystemWavePlanner(min_wave_size=1, max_wave_size=20)
    waves = planner.plan_waves(prs, issues, analyses, pairwise, triage_map)
    t1_waves = [w for w in waves if w.track == WaveTrack.TRACK1_CLEAN_PR]
    assert len(t1_waves) == 2
    assert {w.items[0].number for w in t1_waves} == {10, 12}
    assert t1_waves[0].items[0].co_author.startswith("Co-authored-by:")

    md, payload = build_backlog_report(
        develop_sha="0" * 40,
        prs=prs,
        issues=issues,
        analyses=analyses,
        triage_links=triage_map,
        waves=waves,
    )
    assert "Track 1" in md
    assert payload["totals"]["duplicate_prs_eliminated"] == 1
