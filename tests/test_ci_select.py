"""Unit tests for scripts/ci_select.py (inner/outer loop CI planner)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.ci_select import (
    ALL_LINUX_VERSIONS,
    ALL_RUST_OSES,
    FAST_LINUX_VERSIONS,
    ChangedFile,
    build_ci_plan,
    detect_changed_files,
    is_comment_or_whitespace_only_py_edit,
    main,
)


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_mini_repo(tmp_path: Path) -> Path:
    _write(tmp_path, "mempalace/__init__.py", "__version__ = '3.13.0'\n")
    _write(tmp_path, "mempalace/alpha.py", "def compute(x):\n    return x + 1\n")
    _write(
        tmp_path,
        "mempalace/beta.py",
        "from mempalace.alpha import compute\ndef run(x):\n    return compute(x)\n",
    )
    _write(tmp_path, "mempalace/backends/__init__.py", "")
    _write(tmp_path, "mempalace/backends/milvus.py", "class MilvusBackend: pass\n")
    _write(tmp_path, "mempalace/backends/rust_exact.py", "class RustExactBackend: pass\n")
    _write(tmp_path, "tests/test_alpha.py", "from mempalace.alpha import compute\n")
    _write(tmp_path, "tests/test_beta.py", "from mempalace.beta import run\n")
    _write(tmp_path, "tests/test_unrelated.py", "def test_ok(): assert True\n")
    _write(tmp_path, "tests/test_no_pr_history.py", "def test_clean(): pass\n")
    _write(tmp_path, "tests/test_readme_claims.py", "def test_readme(): pass\n")
    _write(tmp_path, "tests/test_version_guard.py", "def test_ver(): pass\n")
    _write(tmp_path, "tests/test_claude_plugin_hook_config.py", "def test_claude(): pass\n")
    _write(tmp_path, "tests/test_hooks_shell.py", "def test_hooks(): pass\n")
    _write(
        tmp_path,
        "tests/test_milvus_backend.py",
        "from mempalace.backends.milvus import MilvusBackend\n",
    )
    _write(
        tmp_path,
        "tests/test_rust_exact_backend.py",
        "from mempalace.backends.rust_exact import RustExactBackend\n",
    )
    _write(tmp_path, "tests/test_coverage_gate.py", "def test_cov(): pass\n")
    _write(tmp_path, "tests/test_helper_base.py", "SHARED = 1\n")
    _write(tmp_path, "tests/test_helper_consumer.py", "from test_helper_base import SHARED\n")
    return tmp_path


@pytest.mark.parametrize(
    ("kwargs", "expected_reason_fragment"),
    [
        ({"event": "push", "base_ref": "develop"}, "push"),
        ({"event": "schedule"}, "scheduled"),
        ({"event": "workflow_dispatch"}, "workflow_dispatch"),
        ({"event": "pull_request", "base_ref": "main", "head_ref": "develop"}, "main"),
        ({"event": "pull_request", "base_ref": "develop", "head_ref": "train/t1-core"}, "train"),
        (
            {"event": "pull_request", "base_ref": "develop", "labels": ["bug", "full-ci"]},
            "full-ci",
        ),
        ({"event": "pull_request", "base_ref": "develop", "changed_files": None}, "failing safe"),
    ],
)
def test_outer_loop_triggers(tmp_path, kwargs, expected_reason_fragment):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(repo_root=repo, **kwargs)
    assert plan.mode == "full"
    assert expected_reason_fragment in plan.reason
    assert plan.run_python is True
    assert plan.python_scope == "full"
    assert plan.linux_versions == ALL_LINUX_VERSIONS
    assert plan.run_windows is True
    assert plan.run_macos is True
    assert plan.run_rust is True
    assert plan.rust_os == ALL_RUST_OSES
    assert plan.run_milvus is True


def test_docs_and_website_deps_only_skip_heavy_matrices(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[
            ChangedFile("docs/architecture.md"),
            ChangedFile("website/bun.lock"),
            ChangedFile("CHANGELOG.md"),
        ],
    )
    assert plan.mode == "skip"
    assert plan.run_python is False
    assert plan.python_scope == "none"
    assert plan.linux_versions == []
    assert plan.run_windows is False
    assert plan.run_macos is False
    assert plan.run_rust is False
    assert plan.run_milvus is False
    # GitHub Actions rejects empty matrix arrays even on skipped jobs.
    outputs = plan.to_github_outputs()
    assert json.loads(outputs["linux_versions"]) == ["3.13"]
    assert json.loads(outputs["rust_os"]) == ["ubuntu-latest"]


def test_readme_and_website_guide_run_minimal_doc_tests(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("website/reference/mcp-tools.md")],
    )
    assert plan.mode == "fast"
    assert plan.run_python is True
    assert plan.python_scope == "impacted"
    assert plan.impacted_tests == ["tests/test_readme_claims.py"]
    assert plan.run_rust is False
    assert plan.run_milvus is False
    # GitHub Actions rejects empty matrix arrays even on skipped jobs.
    outputs = plan.to_github_outputs()
    assert json.loads(outputs["linux_versions"]) == ["3.13"]
    assert json.loads(outputs["rust_os"]) == ["ubuntu-latest"]


def test_rust_only_pr_skips_python_matrix_and_runs_rust_matrix(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("crates/mempalace-core/src/math.rs"), ChangedFile("Cargo.lock")],
    )
    assert plan.mode == "fast"
    assert plan.run_rust is True
    assert plan.rust_os == ALL_RUST_OSES
    assert plan.run_python is False
    assert plan.python_scope == "none"
    assert plan.run_windows is False
    assert plan.run_macos is False
    assert plan.run_milvus is False


def test_python_pr_selects_only_transitive_impacted_tests(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("mempalace/alpha.py")],
    )
    assert plan.mode == "fast"
    assert plan.run_python is True
    assert plan.python_scope == "impacted"
    assert plan.linux_versions == FAST_LINUX_VERSIONS
    assert plan.run_rust is False
    assert plan.run_milvus is False
    # GitHub Actions rejects empty matrix arrays even on skipped jobs.
    outputs = plan.to_github_outputs()
    assert json.loads(outputs["linux_versions"]) == ["3.13"]
    assert json.loads(outputs["rust_os"]) == ["ubuntu-latest"]
    assert plan.run_windows is False
    assert plan.run_macos is False
    assert plan.impacted_tests == [
        "tests/test_alpha.py",
        "tests/test_beta.py",
        "tests/test_no_pr_history.py",
    ]


def test_sibling_test_importers_are_selected(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("tests/test_helper_base.py")],
    )
    assert plan.python_scope == "impacted"
    assert "tests/test_helper_base.py" in plan.impacted_tests
    assert "tests/test_helper_consumer.py" in plan.impacted_tests


def test_milvus_edit_gates_milvus_job(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("mempalace/backends/milvus.py")],
    )
    assert plan.run_milvus is True
    assert plan.run_rust is False
    assert "tests/test_milvus_backend.py" in plan.impacted_tests


def test_hook_edit_runs_hook_tests_and_windows(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("hooks/mempal_save_hook.sh")],
    )
    assert plan.mode == "fast"
    assert plan.run_python is True
    assert plan.run_windows is True
    assert plan.run_macos is False
    assert "tests/test_hooks_shell.py" in plan.impacted_tests
    assert "tests/test_no_pr_history.py" in plan.impacted_tests


def test_shared_config_or_deleted_module_escalates_to_full_linux(tmp_path):
    repo = _make_mini_repo(tmp_path)
    for cf in (
        ChangedFile("tests/conftest.py"),
        ChangedFile("pyproject.toml"),
        ChangedFile("mempalace/old_module.py", status="D"),
    ):
        plan = build_ci_plan(
            repo_root=repo,
            event="pull_request",
            base_ref="develop",
            changed_files=[cf],
        )
        assert plan.mode == "fast"
        assert plan.run_python is True
        assert plan.python_scope == "full"
        assert plan.linux_versions == FAST_LINUX_VERSIONS


def test_exceeding_impact_threshold_escalates_to_full_linux(tmp_path):
    repo = _make_mini_repo(tmp_path)
    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("mempalace/alpha.py")],
        max_impacted_files=1,
    )
    assert plan.mode == "fast"
    assert plan.python_scope == "full"
    assert plan.impacted_tests == []


def test_comment_only_edit_avoids_expanding_reverse_importers(tmp_path):
    repo = _make_mini_repo(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "ci@test.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    # Pure comment edit -> identical AST.
    _write(repo, "mempalace/alpha.py", "# explain why\ndef compute(x):\n    return x + 1\n")
    subprocess.run(["git", "add", "mempalace/alpha.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "comment"], cwd=repo, check=True)

    changed, resolved = detect_changed_files(repo, base_sha=base_sha, head_sha="HEAD")
    assert changed == [ChangedFile("mempalace/alpha.py", status="M")]
    assert resolved == base_sha
    assert is_comment_or_whitespace_only_py_edit(repo, "mempalace/alpha.py", resolved)

    plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=changed,
        base_sha=resolved,
    )
    assert plan.mode == "fast"
    assert plan.python_scope == "impacted"
    assert plan.impacted_tests == ["tests/test_no_pr_history.py"]
    assert plan.comment_only_files == ["mempalace/alpha.py"]

    # Docstring edit changes AST (ast.Constant), so impacted tests DO run.
    _write(
        repo,
        "mempalace/alpha.py",
        'def compute(x):\n    """New docstring."""\n    return x + 1\n',
    )
    assert not is_comment_or_whitespace_only_py_edit(repo, "mempalace/alpha.py", resolved)


def test_facade_hub_does_not_broadcast_leaf_edits_but_runs_on_hub_fragment(tmp_path):
    repo = _make_mini_repo(tmp_path)
    _write(repo, "mempalace/leaf.py", "def leaf(): return 1\n")
    _write(repo, "mempalace/facade/__init__.py", "_FRAGMENTS = ('cmd.py',)\n")
    _write(repo, "mempalace/facade/cmd.py", "from mempalace.leaf import leaf\n")
    _write(repo, "tests/test_leaf.py", "from mempalace.leaf import leaf\n")
    for n in range(4):
        _write(repo, f"tests/test_facade_{n}.py", "from mempalace import facade\n")

    # With hub_threshold=3, mempalace/facade/__init__.py is a facade hub.
    # Editing leaf.py runs test_leaf.py without broadcasting to all facade tests.
    leaf_plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("mempalace/leaf.py")],
        hub_threshold=3,
    )
    assert leaf_plan.python_scope == "impacted"
    assert "tests/test_leaf.py" in leaf_plan.impacted_tests
    assert "tests/test_facade_0.py" not in leaf_plan.impacted_tests

    # Editing a fragment inside facade/ DOES select facade's direct tests.
    frag_plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile("mempalace/facade/cmd.py")],
        hub_threshold=3,
    )
    assert frag_plan.python_scope == "impacted"
    for n in range(4):
        assert f"tests/test_facade_{n}.py" in frag_plan.impacted_tests


def test_dotfile_paths_keep_leading_dot_and_ci_yml_triggers_outer_loop(tmp_path):
    from scripts.ci_select import _norm

    assert _norm(".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert _norm("./.claude-plugin/plugin.json") == ".claude-plugin/plugin.json"
    assert _norm(".\\docs\\guide.md") == "docs/guide.md"

    repo = _make_mini_repo(tmp_path)
    # Editing ci.yml or ci_select.py validates the full outer-loop matrix.
    ci_plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile(_norm(".github/workflows/ci.yml"))],
    )
    assert ci_plan.mode == "full"
    assert ci_plan.run_windows is True
    assert ci_plan.run_macos is True
    assert ci_plan.run_rust is True
    assert ci_plan.run_milvus is True

    # Dotdir plugin assets still route to their plugin tests.
    plugin_plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile(_norm(".claude-plugin/hooks/hooks.json"))],
    )
    assert plugin_plan.mode == "fast"
    assert plugin_plan.python_scope == "impacted"
    assert plugin_plan.run_windows is True
    assert "tests/test_claude_plugin_hook_config.py" in plugin_plan.impacted_tests

    # Unrelated workflow file (docker-publish.yml) stays pure skip in Tests workflow.
    docker_plan = build_ci_plan(
        repo_root=repo,
        event="pull_request",
        base_ref="develop",
        changed_files=[ChangedFile(_norm(".github/workflows/docker-publish.yml"))],
    )
    assert docker_plan.mode == "skip"


def test_cli_writes_github_output_and_summary(tmp_path):
    repo = _make_mini_repo(tmp_path)
    out_file = tmp_path / "github_output.txt"
    summary_file = tmp_path / "summary.md"

    rc = main(
        [
            "--repo-root",
            str(repo),
            "--event",
            "pull_request",
            "--base-ref",
            "develop",
            "--changed-file",
            "mempalace/alpha.py",
            "--github-output",
            str(out_file),
            "--github-summary",
            str(summary_file),
        ]
    )
    assert rc == 0
    outputs = dict(
        line.split("=", 1)
        for line in out_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert outputs["mode"] == "fast"
    assert outputs["python_scope"] == "impacted"
    assert json.loads(outputs["linux_versions"]) == ["3.13"]
    assert json.loads(outputs["impacted_tests_json"]) == [
        "tests/test_alpha.py",
        "tests/test_beta.py",
        "tests/test_no_pr_history.py",
    ]
    summary = summary_file.read_text(encoding="utf-8")
    assert "CI Execution Plan" in summary
    assert "tests/test_alpha.py" in summary
