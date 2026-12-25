"""Gate and attribution behaviour of the pipeline: what must block, and what must be kept."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tools.pipeline.core.backlog_sync import BacklogStore, BacklogSyncer
from tools.pipeline.core.conflict_graph import ConflictGraphEngine
from tools.pipeline.core.models import (
    BacklogPR,
    GateStatus,
    RiskTier,
    SubsystemWave,
    WaveItem,
    WaveTrack,
)
from tools.pipeline.review import panel as panel_module
from tools.pipeline.review.panel import ReviewPanel
from tools.pipeline.review.systemone_gate import GateDecision, SystemOneGateResult
from tools.pipeline.workers.close_subsumed import close_subsumed_prs
from tools.pipeline.workers.patch_compiler import ASTPatchCompiler
from tools.pipeline.workers.train_builder import TrainBuilder


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    run_env = dict(os.environ)
    if env:
        run_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=run_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "develop")
    _git(repo, "config", "user.email", "maint@example.com")
    _git(repo, "config", "user.name", "Maintainer")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "base.txt").write_bytes(b"base\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_generated_edit_keeps_the_files_line_endings(tmp_path, newline):
    target = tmp_path / "mod.py"
    target.write_bytes(newline.join([b"a = 1", b"b = 2", b"c = 3", b""]))

    ok, touched, err = ASTPatchCompiler._apply_edits(
        tmp_path,
        {
            "edits": [{"file": "mod.py", "search": "b = 2\n", "replace": "b = 20\n"}],
            "new_test_file": "tests/test_mod.py",
            "new_test_content": "def test_mod():\n    assert True",
        },
    )

    assert (ok, err) == (True, "")
    assert touched == ["mod.py", "tests/test_mod.py"]
    assert target.read_bytes() == newline.join([b"a = 1", b"b = 20", b"c = 3", b""])
    assert b"\r" not in (tmp_path / "tests" / "test_mod.py").read_bytes()


class _Proc:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


def _train_gh(history: list[dict] | None, merge_oid: str = "f" * 40):
    """Fake `gh` for a merged train PR whose branch commit for #2930 is `aaaa...`."""
    branch_commits = [
        {
            "oid": "a" * 40,
            "messageHeadline": "fix: first (#2930)",
            "messageBody": "Source-PR: #2930",
        }
    ]

    def run(args):
        if args[:3] == ["pr", "view", "3149"]:
            return _Proc(
                json.dumps(
                    {
                        "state": "MERGED",
                        "baseRefName": "develop",
                        "commits": branch_commits,
                        "mergeCommit": {"oid": merge_oid},
                    }
                )
            )
        if args[0] == "api":
            assert merge_oid in args[1]
            if history is None:
                return _Proc("", returncode=1, stderr="HTTP 502")
            return _Proc(json.dumps(history))
        if args[:3] == ["pr", "view", "2930"]:
            return _Proc(json.dumps({"state": "OPEN", "author": {"login": "alice"}}))
        raise AssertionError(f"Unexpected gh call: {args}")

    return run


def test_close_comment_cites_the_rebased_commit_not_the_branch_commit():
    history = [
        {"sha": "f" * 40, "commit": {"message": "fix: later (#3000)\n\nSource-PR: #3000"}},
        {"sha": "d" * 40, "commit": {"message": "fix: first (#2930)\n\nSource-PR: #2930"}},
    ]
    report = close_subsumed_prs(3149, dry_run=True, gh_runner=_train_gh(history))

    assert report.entries[0].commit_sha == "d" * 40
    assert f"commit/{'d' * 40}" in report.entries[0].comment
    assert "a" * 8 not in report.entries[0].comment


def test_close_comment_cites_the_squash_commit_when_trailers_are_folded_into_it():
    history = [
        {
            "sha": "f" * 40,
            "commit": {
                "message": "Train batch (#3149)\n\n* fix: first (#2930)\n\nSource-PR: #2930"
            },
        }
    ]
    report = close_subsumed_prs(3149, dry_run=True, gh_runner=_train_gh(history))
    assert report.entries[0].commit_sha == "f" * 40


def test_close_comment_falls_back_to_the_merge_commit_when_history_is_unavailable():
    report = close_subsumed_prs(3149, dry_run=True, gh_runner=_train_gh(None))
    assert report.entries[0].commit_sha == "f" * 40


def test_pr_against_another_base_is_not_batched_into_the_train(tmp_path):
    _init_repo(tmp_path)
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-b", "pr")
    (tmp_path / "a.txt").write_bytes(b"a\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "pr")
    head = _git(tmp_path, "rev-parse", "HEAD")
    for number in (1, 2):
        _git(tmp_path, "update-ref", f"refs/remotes/pr/{number}", head)
    _git(tmp_path, "checkout", "develop")

    prs = [
        BacklogPR(number=1, title="fix: a", body="", author="a", head_oid=head, files=["a.txt"]),
        BacklogPR(
            number=2,
            title="fix: a",
            body="",
            author="a",
            head_oid=head,
            files=["a.txt"],
            base_ref="main",
        ),
    ]
    engine = ConflictGraphEngine(repo_root=tmp_path, target_branch="origin/develop")
    analyses = engine.analyze_all_prs(prs, base_sha, run_ruff=False, max_workers=1)

    assert analyses[1].gate_status == GateStatus.CLEAN
    assert analyses[2].gate_status == GateStatus.WRONG_BASE


def test_co_author_trailers_written_by_the_contributor_survive_the_squash(tmp_path):
    _init_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "pr")
    (tmp_path / "a.txt").write_bytes(b"a\n")
    _git(tmp_path, "add", ".")
    _git(
        tmp_path,
        "commit",
        "-m",
        "fix: a\n\nCo-authored-by: Bob Stone <bob@example.com>",
        env={"GIT_AUTHOR_NAME": "Alice Reed", "GIT_AUTHOR_EMAIL": "alice@example.com"},
    )

    trailers = TrainBuilder(repo_root=tmp_path)._resolve_content_co_authors("pr", "develop", "")

    assert trailers == [
        "Co-authored-by: Alice Reed <alice@example.com>",
        "Co-authored-by: Bob Stone <bob@example.com>",
    ]


def test_malformed_co_author_trailers_are_dropped_and_trailer_only_credit_is_reported(tmp_path):
    _init_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "pr")
    (tmp_path / "a.txt").write_bytes(b"a\n")
    _git(tmp_path, "add", ".")
    message = "\n".join(
        [
            "fix: a",
            "",
            "Co-authored-by: Bob Stone <bob@example.com>",
            "Co-authored-by: Alice Reed <alice@example.com>",
            "Co-authored-by: Mallory <m@example.com> <second@example.com>",
            "Co-authored-by: Eve <eve at example.com>",
            "Co-authored-by: no address here",
        ]
    )
    _git(
        tmp_path,
        "commit",
        "-m",
        message,
        env={"GIT_AUTHOR_NAME": "Alice Reed", "GIT_AUTHOR_EMAIL": "alice@example.com"},
    )
    builder = TrainBuilder(repo_root=tmp_path)

    assert builder._resolve_content_co_authors("pr", "develop", "") == [
        "Co-authored-by: Alice Reed <alice@example.com>",
        "Co-authored-by: Bob Stone <bob@example.com>",
    ]
    # Alice authored the commit; only Bob's credit rests on the trailer alone.
    assert builder._trailer_only_credits("pr", "develop") == ["Bob Stone <bob@example.com>"]


def test_file_list_cut_short_by_the_api_page_is_completed_from_git(tmp_path):
    _init_repo(tmp_path)
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-b", "pr")
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_bytes(b"x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "pr")
    _git(tmp_path, "update-ref", "refs/remotes/pr/7", _git(tmp_path, "rev-parse", "HEAD"))
    _git(tmp_path, "checkout", "develop")

    truncated = BacklogPR(
        number=7, title="t", body="", author="a", files=["a.txt"], changed_files_count=3
    )
    no_ref = BacklogPR(
        number=8, title="t", body="", author="a", files=["a.txt"], changed_files_count=3
    )
    complete = BacklogPR(
        number=9, title="t", body="", author="a", files=["z.txt"], changed_files_count=1
    )
    syncer = BacklogSyncer(repo_root=tmp_path, store=BacklogStore(tmp_path / "backlog.sqlite"))

    assert syncer.complete_truncated_file_lists([truncated, no_ref, complete], base_sha) == 1
    assert truncated.files == ["a.txt", "b.txt", "c.txt"]
    assert no_ref.files == ["a.txt"]
    assert complete.files == ["z.txt"]


def test_only_a_finished_passing_check_counts_as_green():
    failed, unfinished = ReviewPanel._classify_status_checks(
        [
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "docs", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "test-linux", "status": "IN_PROGRESS", "conclusion": ""},
            {"name": "test-macos", "status": "COMPLETED", "conclusion": "CANCELLED"},
            {"name": "build", "status": "COMPLETED", "conclusion": "TIMED_OUT"},
            {"__typename": "StatusContext", "context": "ci/ext", "state": "PENDING"},
            {"__typename": "StatusContext", "context": "ci/sec", "state": "ERROR"},
            {"__typename": "StatusContext", "context": "ci/ok", "state": "SUCCESS"},
        ]
    )

    assert [d.split("'")[1] for d in failed] == ["test-macos", "build", "ci/sec"]
    assert [d.split("'")[1] for d in unfinished] == ["test-linux", "ci/ext"]


def test_tests_that_could_not_run_do_not_count_as_passed(tmp_path, monkeypatch):
    # Not a git repository, so the throwaway worktree cannot be created.
    monkeypatch.setattr(panel_module, "REPO_ROOT", tmp_path)
    review_panel = ReviewPanel()

    passed, summary = review_panel._run_stage_b_tests("0" * 40, ["tests/test_x.py"])
    assert passed is False
    assert "Tests not run" in summary

    passed, summary = review_panel._run_stage_b_tests("", ["tests/test_x.py"])
    assert passed is False

    assert review_panel._run_stage_b_tests("0" * 40, [])[0] is True


def test_audit_packet_says_when_the_systemone_screen_did_not_run(tmp_path):
    _init_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "pr-5")
    (tmp_path / "notes.txt").write_bytes(b"note\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "fix: notes")
    _git(tmp_path, "update-ref", "refs/remotes/pr/5", _git(tmp_path, "rev-parse", "HEAD"))
    _git(tmp_path, "checkout", "develop")

    class _OfflineGate:
        def inspect_diff(self, item_label, diff_text, changed_files):
            return SystemOneGateResult(
                item_label=item_label,
                decision=GateDecision.NO_DEFECT_FLAGGED,
                quality_score=-1.0,
                skipped_reason="server unavailable",
            )

    wave = SubsystemWave(
        wave_id="t1-offline",
        subsystem="other",
        track=WaveTrack.TRACK1_CLEAN_PR,
        target_branch="develop",
        items=[
            WaveItem(
                item_type="pr",
                number=5,
                title="fix: notes",
                author="alice",
                subsystem="other",
                track=WaveTrack.TRACK1_CLEAN_PR,
                risk_tier=RiskTier.LOW,
                files=["notes.txt"],
            )
        ],
    )
    builder = TrainBuilder(repo_root=tmp_path, defect_gate=_OfflineGate())
    res = builder.build_wave(wave, run_tests=False, audit_dir=tmp_path / "packets")

    assert len(res.landed) == 1
    assert res.landed[0].systemone_decision == "SKIPPED"
    assert any("did not run: server unavailable" in fl for fl in res.landed[0].flags)
    packet = Path(res.audit_packet_path).read_text(encoding="utf-8")
    assert "`SKIPPED`" in packet
    assert "did not run: server unavailable" in packet
