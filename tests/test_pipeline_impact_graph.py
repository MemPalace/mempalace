"""Impacted tests follow real package wiring and shared-helper dependencies."""

from pathlib import Path

import pytest

from tools.pipeline.core.ast_index import RepoASTIndex


def write(root, name, text=""):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_shared_helper_keeps_all_impacted_tests_and_context_targets(tmp_path):
    write(tmp_path, "mempalace/fsio.py", "def atomic_write_text(): pass\n")
    expected = set()
    for n in range(35):
        name = f"tests/test_consumer_{n:02d}.py"
        write(tmp_path, name, "from mempalace.fsio import atomic_write_text\n")
        expected.add(name)
    idx = RepoASTIndex(tmp_path).build()
    assert set(idx.impacted_tests_for_files(["mempalace/fsio.py"])) == expected
    bundle = idx.pack_context_bundle("issue", 1, "file write", "", ["mempalace/fsio.py"])
    assert set(bundle.test_files) == expected
    assert len(idx.impacted_tests_for_files(["mempalace/fsio.py"], max_tests=6)) == 6


def test_dependency_walk_reaches_deep_consumers_and_handles_cycles(tmp_path):
    write(tmp_path, "mempalace/fsio.py", "from mempalace import service\n")
    write(tmp_path, "mempalace/storage.py", "from mempalace import fsio\n")
    write(tmp_path, "mempalace/service.py", "from mempalace import storage\n")
    write(tmp_path, "mempalace/entry.py", "from mempalace import service\n")
    write(tmp_path, "tests/test_user_workflow.py", "from mempalace import entry\n")
    write(tmp_path, "tests/benchmarks/test_scale.py", "from mempalace import fsio\n")
    idx = RepoASTIndex(tmp_path).build()
    assert idx.impacted_tests_for_files(["mempalace/fsio.py"]) == ["tests/test_user_workflow.py"]
    assert idx.impacted_tests_for_files(["tests/benchmarks/test_scale.py"]) == []


def test_package_relative_import_and_fragment_dependencies(tmp_path):
    write(tmp_path, "mempalace/__init__.py")
    write(
        tmp_path,
        "mempalace/searcher/__init__.py",
        "from .ranking import rank\n_FRAGMENTS = ('query.py',)\n",
    )
    write(tmp_path, "mempalace/searcher/ranking.py", "def rank(): pass\n")
    write(tmp_path, "mempalace/searcher/query.py", "def search(): pass\n")
    write(tmp_path, "tests/test_search.py", "from mempalace import searcher\n")
    idx = RepoASTIndex(tmp_path).build()
    for file in ("ranking.py", "query.py"):
        assert idx.impacted_tests_for_files([f"mempalace/searcher/{file}"]) == [
            "tests/test_search.py"
        ]


def test_pipeline_implementation_is_indexed(tmp_path):
    write(tmp_path, "tools/pipeline/core/backlog_sync.py", "class BacklogStore: pass\n")
    write(
        tmp_path,
        "tests/test_cache.py",
        "from tools.pipeline.core.backlog_sync import BacklogStore\n",
    )
    idx = RepoASTIndex(tmp_path).build()
    assert idx.impacted_tests_for_files(["tools/pipeline/core/backlog_sync.py"]) == [
        "tests/test_cache.py"
    ]


@pytest.fixture(scope="module")
def real_repo_index() -> RepoASTIndex:
    """Build the real repository AST index once for the module's read-only checks."""
    return RepoASTIndex(Path(__file__).resolve().parents[1]).build()


@pytest.mark.parametrize("package", ["searcher", "palace", "cli", "mcp_server"])
def test_real_palace_fragment_reaches_every_package_consumer(real_repo_index, package):
    init = f"mempalace/{package}/__init__.py"
    fragments = sorted(
        f
        for f in real_repo_index.imports[init]
        if f.startswith(f"mempalace/{package}/") and f != init
    )
    assert fragments, f"No registered {package} fragment dependencies"
    expected = set(real_repo_index.impacted_tests_for_files([init]))
    assert expected
    for fragment in fragments:
        assert expected <= set(real_repo_index.impacted_tests_for_files([fragment]))


def test_real_shared_file_helper_keeps_its_own_tests(real_repo_index):
    tests = real_repo_index.impacted_tests_for_files(["mempalace/fsio.py"])
    assert "tests/test_fsio.py" in tests
    assert "tests/test_fsio_writers.py" in tests
