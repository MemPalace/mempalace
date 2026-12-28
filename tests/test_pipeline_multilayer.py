"""Unit tests for Multi-Layer NInfer wiring (embeddings, /v1/systemone veto gate, TrainBuilder, bisect_eject)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tools.pipeline.core.ast_index import RepoASTIndex
from tools.pipeline.core.models import RiskTier, SubsystemWave, WaveItem, WaveTrack
from tools.pipeline.core.ninfer_client import EmbedProbeResult, NInferProbeResult, cosine_top_k
from tools.pipeline.core.semantic_index import HelperMatch, SemanticBacklogIndex
from tools.pipeline.review.ast_invariants import ASTInvariantAuditor
from tools.pipeline.review.surface_filter import PublicSurfaceRouter
from tools.pipeline.review.systemone_gate import GateDecision, SystemOneDefectGate
from tools.pipeline.workers.bisect_eject import eject_commit_from_branch, eject_commits_from_branch
from tools.pipeline.workers.close_subsumed import (
    close_subsumed_prs,
    extract_subsumed_commits,
)
from tools.pipeline.workers.train_builder import TrainBuilder


def test_pr_history_commentary_blocked_in_prod_allowed_in_tests():
    auditor = ASTInvariantAuditor()
    src = "def helper():\n    # workaround from (#2990)\n    return 1\n"
    ast_prod, _ = auditor.audit_python_source("mempalace/miner.py", src)
    assert not ast_prod.passed
    assert any("test_no_pr_history" in f for f in ast_prod.findings)

    ast_test, _ = auditor.audit_python_source("tests/test_miner.py", src)
    assert ast_test.passed


def test_cosine_top_k_and_semantic_helper_lookup(tmp_path: Path):
    (tmp_path / "mempalace").mkdir()
    (tmp_path / "mempalace" / "fsio.py").write_text(
        "def atomic_write_json(path, data):\n    pass\n", encoding="utf-8"
    )
    ast_idx = RepoASTIndex(repo_root=tmp_path).build()

    class _FakeEmbed:
        def probe(self):
            return EmbedProbeResult(
                ok=True, base_url="http://embed.invalid/v1", model="embed-model", dim=3
            )

        def embed_texts(self, texts, *, max_chars=2400):
            vecs = []
            for t in texts:
                low = t.lower()
                if "atomic" in low or "json" in low:
                    vecs.append([0.98, 0.19, 0.0])
                else:
                    vecs.append([0.0, 0.0, 1.0])
            return vecs

    sem = SemanticBacklogIndex(ast_index=ast_idx, embed_client=_FakeEmbed())  # type: ignore[arg-type]
    assert sem.ensure_repo_indexed()
    diff = "+def _write_json_atomic(path, obj):\n+    pass\n"
    matches = sem.find_similar_helpers_for_diff(diff, ["mempalace/diary.py"], min_score=0.6)
    assert matches
    assert matches[0].existing_file == "mempalace/fsio.py"
    assert matches[0].existing_symbol == "atomic_write_json"

    hits = cosine_top_k([1.0, 0.0], [[1.0, 0.0], [0.0, 1.0]], top_k=1)
    assert hits == [(0, 1.0)]


def test_systemone_defect_gate_never_approves_and_enforces_veto():
    # Hard architectural invariant: GateDecision must NEVER contain an approval state
    assert all("APPROVE" not in m.name and "MERGE" not in m.name for m in GateDecision)

    class _FakeNInfer:
        def __init__(self, quality: float, verbatim: float = 0.01):
            self.quality = quality
            self.verbatim = verbatim

        def probe(self):
            return NInferProbeResult(
                ok=True,
                base_url="http://llm.invalid/v1",
                supports_chat=True,
                supports_rerank=True,
                supports_systemone=True,
            )

        def system_one(self, state, questions, *, policy=None, temperature=None):
            return {
                "answers": {
                    "violates_verbatim": {"type": "noul", "noul": self.verbatim},
                    "violates_local_first": {"type": "noul", "noul": 0.001},
                    "security_or_windows_bug": {"type": "noul", "noul": 0.001},
                    "silent_swallow_or_gamed_test": {"type": "noul", "noul": 0.001},
                    "concurrency_or_state_hazard": {"type": "noul", "noul": 0.001},
                    "quality_score": {"type": "score", "score": self.quality},
                }
            }

    # 1. Hard veto on invariant breach
    veto_gate = SystemOneDefectGate(ninfer=_FakeNInfer(quality=0.2, verbatim=0.98))  # type: ignore[arg-type]
    r_veto = veto_gate.inspect_diff("PR#bad", "+truncate drawer", ["mempalace/miner.py"])
    assert r_veto.decision == GateDecision.VETO_HARD_DEFECT

    # 2. Clean diff -> NO_DEFECT_FLAGGED (explicitly NOT approved)
    clean_gate = SystemOneDefectGate(ninfer=_FakeNInfer(quality=3.4, verbatim=0.01))  # type: ignore[arg-type]
    r_clean = clean_gate.inspect_diff("PR#ok", "+x = 1", ["mempalace/cli/cmd.py"])
    assert r_clean.decision == GateDecision.NO_DEFECT_FLAGGED

    # 3. Helper overlap flags for the reviewer even when SystemOne scores clean
    class _FakeSem:
        def find_similar_helpers_for_diff(self, diff_text, changed_files, **kw):
            return [
                HelperMatch(
                    added_symbol="_atomic_save",
                    existing_file="mempalace/fsio.py",
                    existing_symbol="atomic_write_json",
                    signature="def atomic_write_json(path, data)",
                    similarity=0.88,
                )
            ]

    flag_gate = SystemOneDefectGate(
        ninfer=_FakeNInfer(quality=3.2),  # type: ignore[arg-type]
        semantic_index=_FakeSem(),  # type: ignore[arg-type]
    )
    r_flag = flag_gate.inspect_diff("PR#3012", "+def _atomic_save(): pass", ["mempalace/diary.py"])
    assert r_flag.decision == GateDecision.FLAG_FOR_REVIEW
    assert any("atomic_write_json" in fl for fl in r_flag.flags)


def test_train_builder_and_bisect_eject_real_git_repo(tmp_path: Path):
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-b", "develop")
    git("config", "user.email", "maint@example.com")
    git("config", "user.name", "Maintainer")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("base a\n", encoding="utf-8")
    (tmp_path / "docs" / "b.md").write_text("base b\n", encoding="utf-8")
    (tmp_path / "docs" / "c.md").write_text("base c\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")

    # Create 3 clean PR refs
    for num, fname, txt in [
        (101, "a.md", "fix a\n"),
        (102, "b.md", "fix b\n"),
        (103, "c.md", "fix c\n"),
    ]:
        git("checkout", "-B", f"tmp-{num}", "develop")
        (tmp_path / "docs" / fname).write_text(txt, encoding="utf-8")
        git("commit", "-am", f"docs: update {fname}")
        sha = git("rev-parse", "HEAD")
        git("update-ref", f"refs/remotes/pr/{num}", sha)
    git("checkout", "develop")

    wave = SubsystemWave(
        wave_id="t1-docs-test",
        subsystem="docs",
        track=WaveTrack.TRACK1_CLEAN_PR,
        target_branch="develop",
        items=[
            WaveItem(
                item_type="pr",
                number=n,
                title=f"docs: update #{n}",
                author=f"user{n}",
                subsystem="docs",
                track=WaveTrack.TRACK1_CLEAN_PR,
                risk_tier=RiskTier.LOW,
                files=[f"docs/{fn}"],
                co_author=f"Co-authored-by: User {n} <u{n}@example.com>",
            )
            for n, fn in [(101, "a.md"), (102, "b.md"), (103, "c.md")]
        ],
    )

    builder = TrainBuilder(repo_root=tmp_path)
    res = builder.build_wave(wave, run_tests=False, run_systemone_gate=False, keep_branch=True)
    assert len(res.landed) == 3
    assert len(res.quarantined) == 0
    assert Path(res.audit_packet_path).is_file()
    packet_text = Path(res.audit_packet_path).read_text(encoding="utf-8")
    assert "NEVER approves PRs" in packet_text

    # Now eject middle commit (#102) via bisect_eject, then test PR-number selector (#101)
    bad_sha = res.landed[1].commit_sha
    ej = eject_commit_from_branch(res.branch_name, bad_sha, base_ref="develop", repo_root=tmp_path)
    assert len(ej.remaining_commits) == 2
    ej2 = eject_commits_from_branch(
        res.branch_name, ["#101"], base_ref="develop", repo_root=tmp_path
    )
    assert len(ej2.remaining_commits) == 1
    log_msgs = git("log", "--format=%s", f"develop..{res.branch_name}")
    assert "#103" in log_msgs
    assert "#101" not in log_msgs
    assert "#102" not in log_msgs


def test_public_surface_router_separates_features_and_governance_from_bugfixes():
    router = PublicSurfaceRouter()

    # 1. Pure bugfix -> BATCH_ELIGIBLE
    pure = router.classify(
        "fix(search): handle empty query safely",
        ["mempalace/searcher/query.py", "tests/test_searcher.py"],
        "+++ b/mempalace/searcher/query.py\n+    if not query:\n+        return []\n",
    )
    assert pure.route == "BATCH_ELIGIBLE"

    # 2. Disguised fix: adding CLI flag (#2612 pattern) -> PRODUCT_QUEUE
    cli_flag = router.classify(
        "fix(cli): pass Codex launch options",
        ["mempalace/cli/parser.py"],
        "+++ b/mempalace/cli/parser.py\n+    p_task.add_argument('--codex-path')\n",
    )
    assert cli_flag.route == "PRODUCT_QUEUE"

    # 3. Hub forwarding bypass (#2934 pattern) -> PRODUCT_QUEUE
    hub_bypass = router.classify(
        "fix(mine): direct path for new flag",
        ["mempalace/cli/_hub.py"],
        "+++ b/mempalace/cli/_hub.py\n+    if args.custom:\n+        return False\n",
    )
    assert hub_bypass.route == "PRODUCT_QUEUE"

    # 4. Third-party link in website/guide/ (#3013 pattern) -> PRODUCT_QUEUE
    third_party = router.classify(
        "docs(mcp): document SMURF connector",
        ["website/guide/mcp-integration.md"],
        "+++ b/website/guide/mcp-integration.md\n+[SMURF](https://github.com/SomeoneElse/smurf)\n",
    )
    assert third_party.route == "PRODUCT_QUEUE"

    # 5. Governance / release file (#3144 / #1677 pattern) -> GOVERNANCE_STANDALONE
    gov = router.classify(
        "docs(changelog): fill in Unreleased",
        ["CHANGELOG.md", "docs/RELEASING.md"],
        "",
    )
    assert gov.route == "GOVERNANCE_STANDALONE"


def test_markdown_cited_path_verifier_catches_missing_paths(tmp_path: Path):
    (tmp_path / "hooks" / "devin").mkdir(parents=True)
    (tmp_path / "hooks" / "devin" / "mcp_validate.py").write_text("", encoding="utf-8")

    auditor = ASTInvariantAuditor()
    bad_diff = (
        "+Setup is in `.devin/README.md` using `.devin/hooks/mcp_validate.py` "
        "and real `hooks/devin/mcp_validate.py`.\n"
    )
    res = auditor.audit_markdown_cited_paths("CHANGELOG.md", bad_diff, tmp_path)
    assert not res.passed
    assert any(".devin/README.md" in f for f in res.findings)
    assert any(".devin/hooks/mcp_validate.py" in f for f in res.findings)
    assert not any("hooks/devin/mcp_validate.py" in f for f in res.findings)


def test_train_builder_uses_non_merge_content_author_and_defaults_to_refs(tmp_path: Path):
    def git(*args: str, env: dict[str, str] | None = None) -> str:
        import os

        run_env = dict(os.environ)
        if env:
            run_env.update(env)
        return subprocess.run(
            ["git", *args],
            cwd=str(tmp_path),
            env=run_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-b", "develop")
    git("config", "user.email", "maint@example.com")
    git("config", "user.name", "Maintainer")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text(
        "Line one of existing documentation prose.\nLine two of existing documentation prose.\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "base")

    # Contributor commits content on a PR branch
    git("checkout", "-b", "pr-2077")
    (tmp_path / "docs" / "guide.md").write_text(
        "Replaced line one of docs.\nReplaced line two of docs.\nSee `docs/missing_file.md`.\n",
        encoding="utf-8",
    )
    git(
        "commit",
        "-am",
        "docs: update guide",
        env={
            "GIT_AUTHOR_NAME": "Test Contributor",
            "GIT_AUTHOR_EMAIL": "contributor@example.com",
            "GIT_COMMITTER_NAME": "Test Contributor",
            "GIT_COMMITTER_EMAIL": "contributor@example.com",
        },
    )
    # Maintainer advances develop and merges develop into PR branch (last commit is maintainer merge!)
    git("checkout", "develop")
    (tmp_path / "other.txt").write_text("hi\n", encoding="utf-8")
    git("add", "other.txt")
    git("commit", "-m", "advance develop")
    git("checkout", "pr-2077")
    git("merge", "--no-ff", "develop", "-m", "Merge branch 'develop' into pr-2077")
    pr_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/pr/2077", pr_sha)
    git("checkout", "develop")

    wave = SubsystemWave(
        wave_id="t1-docs-check",
        subsystem="docs",
        track=WaveTrack.TRACK1_CLEAN_PR,
        target_branch="develop",
        items=[
            WaveItem(
                item_type="pr",
                number=2077,
                title="docs: update guide",
                author="test-contributor",
                subsystem="docs",
                track=WaveTrack.TRACK1_CLEAN_PR,
                risk_tier=RiskTier.LOW,
                files=["docs/guide.md"],
                co_author="Co-authored-by: Maintainer <maint@example.com>",  # wrong merge-commit fallback!
                closes_issues=[2438],
            )
        ],
    )
    builder = TrainBuilder(repo_root=tmp_path)
    res = builder.build_wave(wave, run_tests=False, run_systemone_gate=False, keep_branch=True)
    assert len(res.landed) == 1
    msg = git("show", "-s", "--format=%B", res.landed[0].commit_sha)
    # Must credit Test Contributor (non-merge author), NOT Maintainer, and emit Refs #2438 (not Closes)
    assert "Co-authored-by: Test Contributor <contributor@example.com>" in msg
    assert "Refs #2438" in msg
    assert "Closes #2438" not in msg
    # Must flag both missing cited path and deleted prose lines in Audit Packet
    assert any("docs/missing_file.md" in fl for fl in res.landed[0].flags)
    assert any("Docs prose deletion" in fl for fl in res.landed[0].flags)


def test_close_subsumed_prs_enforces_merged_state_and_dry_run():
    import json

    import pytest

    commits = [
        {
            "oid": "a" * 40,
            "messageHeadline": "fix: first (#2930)",
            "messageBody": "Source-PR: #2930\nCo-authored-by: Alice <a@example.com>",
        },
        {
            "oid": "b" * 40,
            "messageHeadline": "fix: second (#3128)",
            "messageBody": "Source-PR: #3128\nCo-authored-by: Bob <b@example.com>",
        },
        {
            "oid": "c" * 40,
            "messageHeadline": "fix: polish commit without source pr",
            "messageBody": "",
        },
    ]
    assert extract_subsumed_commits(commits) == [(2930, "a" * 40), (3128, "b" * 40)]

    class _Proc:
        def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = ""):
            self.stdout = stdout
            self.returncode = returncode
            self.stderr = stderr

    # 1. Refuses unmerged train PR unless force=True
    def _unmerged_gh(args):
        return _Proc(json.dumps({"state": "OPEN", "baseRefName": "develop", "commits": commits}))

    with pytest.raises(RuntimeError, match="not 'MERGED'"):
        close_subsumed_prs(3149, dry_run=True, gh_runner=_unmerged_gh)

    # 2. Merged train PR: skips already-closed #3128, dry-runs open #2930 without calling gh pr close
    closed_calls: list[list[str]] = []

    def _merged_gh(args):
        if args[:3] == ["pr", "view", "3149"]:
            return _Proc(
                json.dumps({"state": "MERGED", "baseRefName": "develop", "commits": commits})
            )
        if args[:3] == ["pr", "view", "2930"]:
            return _Proc(json.dumps({"state": "OPEN", "author": {"login": "alice"}}))
        if args[:3] == ["pr", "view", "3128"]:
            return _Proc(json.dumps({"state": "CLOSED", "author": {"login": "bob"}}))
        if args[:2] == ["pr", "close"]:
            closed_calls.append(args)
            return _Proc("")
        raise AssertionError(f"Unexpected gh call: {args}")

    dry = close_subsumed_prs(3149, dry_run=True, gh_runner=_merged_gh)
    assert [e.action for e in dry.entries] == ["dry_run", "already_closed"]
    assert not closed_calls
    assert "Thanks @alice!" in dry.entries[0].comment
    assert "aaaaaaa" in dry.entries[0].comment

    live = close_subsumed_prs(3149, dry_run=False, gh_runner=_merged_gh)
    assert [e.action for e in live.entries] == ["closed", "already_closed"]
    assert len(closed_calls) == 1
    assert closed_calls[0][2] == "2930"


def test_public_surface_router_routes_new_hook_scripts_only():
    router = PublicSurfaceRouter()

    new_hook_diff = (
        "diff --git a/hooks/setup_multi_session.sh b/hooks/setup_multi_session.sh\n"
        "new file mode 100755\n"
        "--- /dev/null\n"
        "+++ b/hooks/setup_multi_session.sh\n"
        "@@ -0,0 +1,2 @@\n"
        "+#!/usr/bin/env bash\n"
        "+echo hi\n"
    )
    res_new = router.classify(
        "Multi session contribution", ["hooks/setup_multi_session.sh"], new_hook_diff
    )
    assert res_new.route == "PRODUCT_QUEUE"
    assert any("new executable hook script" in r for r in res_new.reasons)

    edit_hook_diff = (
        "diff --git a/hooks/mempal_hook_run.sh b/hooks/mempal_hook_run.sh\n"
        "--- a/hooks/mempal_hook_run.sh\n"
        "+++ b/hooks/mempal_hook_run.sh\n"
        "@@ -1,2 +1,2 @@\n"
        "-set -e\n"
        "+set -euo pipefail\n"
    )
    res_edit = router.classify(
        "fix(hooks): harden shell options", ["hooks/mempal_hook_run.sh"], edit_hook_diff
    )
    assert res_edit.route == "BATCH_ELIGIBLE"


def test_parse_failed_pytest_nodes_extracts_exact_node_ids():
    stdout = (
        "....FF..\n"
        "short test summary info\n"
        "FAILED tests/test_hook_resolver.py::test_codex_hook[mempalace] - AssertionError: 127\n"
        "FAILED tests/test_hook_resolver.py::test_resolver_replies_empty\n"
        "2 failed, 6 passed in 1.23s\n"
    )
    assert TrainBuilder._parse_failed_pytest_nodes(stdout) == {
        "tests/test_hook_resolver.py::test_codex_hook[mempalace]",
        "tests/test_hook_resolver.py::test_resolver_replies_empty",
    }


def test_audit_structural_hazards_catches_all_five_review_patterns():
    diff = (
        "diff --git a/tests/test_ext.py b/tests/test_ext.py\n"
        "+++ b/tests/test_ext.py\n"
        "+@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX')\n"
        "+def test_posix_only(): pass\n"
        "diff --git a/mempalace/staging.py b/mempalace/staging.py\n"
        "+++ b/mempalace/staging.py\n"
        "+tmp = dst + '.tmp'\n"
        "+if candidate.stat().st_mtime < cutoff: candidate.unlink()\n"
        "diff --git a/mempalace/status.py b/mempalace/status.py\n"
        "+++ b/mempalace/status.py\n"
        "+state = probe(_config.hallway_file)\n"
        "diff --git a/mempalace/chroma_guard.py b/mempalace/chroma_guard.py\n"
        "+++ b/mempalace/chroma_guard.py\n"
        "+for op, arg, _ in pickletools.genops(f): pass\n"
        "+f.seek(0)\n"
        "+os.rename(a, b)\n"
        "+conn.execute('DELETE FROM max_seq_id WHERE segment_id = ?')\n"
    )
    flags = ASTInvariantAuditor.audit_structural_hazards(
        diff,
        [
            "tests/test_ext.py",
            "mempalace/staging.py",
            "mempalace/status.py",
            "mempalace/chroma_guard.py",
        ],
    )
    joined = "\n".join(flags)
    assert "Windows-skipped test" in joined
    assert "Fixed `.tmp` path" in joined
    assert "Age-only temp unlink" in joined
    assert "Legacy migrated-store" in joined
    assert "TOCTOU hazard" in joined
    assert "Crash-window hazard" in joined

    # Clean unique temp + immutable bytes buffer should produce zero flags
    clean_diff = (
        "diff --git a/mempalace/clean.py b/mempalace/clean.py\n"
        "+++ b/mempalace/clean.py\n"
        "+tmp = f'{dst}.{os.getpid()}.{os.urandom(6).hex()}.tmp'\n"
        "+data = f.read()\n"
        "+for op, arg, _ in pickletools.genops(io.BytesIO(data)): pass\n"
    )
    assert ASTInvariantAuditor.audit_structural_hazards(clean_diff, ["mempalace/clean.py"]) == []
