"""Generated patch paths must stay inside their disposable checkout."""

import pytest

from tools.pipeline.workers.patch_compiler import ASTPatchCompiler


@pytest.mark.parametrize("route", ["parent", "symlink", "new_test"])
def test_generated_edit_cannot_write_prefix_sibling(tmp_path, route):
    worktree = tmp_path / "checkout"
    sibling = tmp_path / "checkout-sibling"
    worktree.mkdir()
    sibling.mkdir()
    (worktree / "tests").mkdir()
    victim = sibling / "test_existing.py"
    victim.write_text("ORIGINAL\n")
    ordinary = worktree / "module.py"
    ordinary.write_text("old\n")
    if route == "symlink":
        try:
            (worktree / "outside").symlink_to(sibling, target_is_directory=True)
        except OSError:
            pytest.skip("symlink creation requires elevated privileges on Windows")
        path = "outside/test_existing.py"
    else:
        path = "../checkout-sibling/test_existing.py"
    spec = {"edits": [{"file": path, "search": "ORIGINAL", "replace": "CHANGED"}]}
    if route == "new_test":
        spec = {
            "edits": [{"file": "module.py", "search": "old", "replace": "new"}],
            "new_test_file": "tests/../../checkout-sibling/test_existing.py",
            "new_test_content": "CHANGED\n",
        }
    ok, _, _ = ASTPatchCompiler._apply_edits(worktree, spec)
    assert not ok
    assert victim.read_text() == "ORIGINAL\n"


def test_valid_generated_edit_and_new_test(tmp_path):
    source = tmp_path / "module.py"
    source.write_text("old\n")
    ok, touched, reason = ASTPatchCompiler._apply_edits(
        tmp_path,
        {
            "edits": [{"file": "module.py", "search": "old", "replace": "new"}],
            "new_test_file": "tests/test_generated.py",
            "new_test_content": "def test_example(): assert True",
        },
    )
    assert ok, reason
    assert set(touched) == {"module.py", "tests/test_generated.py"}
    assert source.read_text() == "new\n"
    assert (tmp_path / "tests/test_generated.py").is_file()
