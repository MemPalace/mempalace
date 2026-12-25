"""A project mine says which files it left out because of their type.

``scan_project`` drops every suffix outside ``READABLE_EXTENSIONS``. It used to
do so without a word, so a project whose ``.vue`` or ``.mdx`` files were all
missing from the palace still ended with "Files skipped: 0".
"""

import argparse
from collections import Counter
from unittest.mock import patch

import pytest

from mempalace.miner import format_skipped_types, mine, scan_project

TEXT = "Some real content that is long enough to be filed. " * 10


def _write(root, *names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEXT, encoding="utf-8")


def _scan(root, **kwargs):
    counts = Counter()
    files = scan_project(str(root), skipped_types=counts, **kwargs)
    return sorted(p.relative_to(root).as_posix() for p in files), dict(counts)


def _project(tmp_path):
    root = tmp_path / "proj"
    _write(root, "notes.md", "a.vue", "src/b.VUE", "src/c.mdx", "Makefile", "logo.png")
    (root / "mempalace.yaml").write_text(
        "wing: proj\nrooms:\n  - name: general\n    description: General\n", encoding="utf-8"
    )
    return root


def test_scan_counts_dropped_types_per_lowercase_suffix(tmp_path):
    files, counts = _scan(_project(tmp_path))
    assert files == ["notes.md"]
    assert counts == {".vue": 2, ".mdx": 1, "": 1}


def test_scan_returns_the_same_files_with_and_without_counting(tmp_path):
    root = _project(tmp_path)
    counted, _ = _scan(root)
    plain = sorted(p.relative_to(root).as_posix() for p in scan_project(str(root)))
    assert counted == plain


def test_scan_does_not_count_what_no_type_list_would_mine(tmp_path):
    _write(
        tmp_path,
        "keep.vue",
        # pruned folders, gitignored and excluded paths
        "node_modules/pkg/x.vue",
        "generated/x.vue",
        "x.gen",
        "drafts/x.mdx",
        "old.mdx",
        # the miner's own files, desktop litter, media, archives, databases, lockfiles
        "mempalace.yaml",
        "docs/.DS_Store",
        "photo.JPG",
        "backup.zip",
        "cache.sqlite3",
        "poetry.lock",
    )
    (tmp_path / ".gitignore").write_text("*.gen\ngenerated/\n", encoding="utf-8")

    files, counts = _scan(tmp_path, exclude_patterns=["drafts/", "old.mdx"])

    assert files == []
    assert counts == {".vue": 1}


def test_scan_counts_gitignored_types_when_gitignore_is_off(tmp_path):
    _write(tmp_path, "x.gen")
    (tmp_path / ".gitignore").write_text("*.gen\n", encoding="utf-8")
    assert _scan(tmp_path, respect_gitignore=False)[1] == {".gen": 1}


def test_scan_does_not_count_a_force_included_file(tmp_path):
    _write(tmp_path, "a.vue", "b.vue")
    files, counts = _scan(tmp_path, include_ignored=["a.vue"])
    assert files == ["a.vue"]
    assert counts == {".vue": 1}


def test_format_orders_by_count_then_name():
    line = format_skipped_types(Counter({".rst": 2, ".vue": 7, "": 2, ".mdx": 3}))
    assert line == "Not mined by file type: 14 (.vue 7, .mdx 3, no extension 2, .rst 2)"


def test_format_caps_the_list_and_keeps_the_total():
    counts = Counter({f".t{i}": 10 - i for i in range(8)})
    assert format_skipped_types(counts) == (
        "Not mined by file type: 52 (.t0 10, .t1 9, .t2 8, .t3 7, .t4 6, other 12)"
    )


@pytest.mark.parametrize(
    "suffix", [". first draft", ".a\nb", ".\x1b[31m", ".caf\udce9", "." + "x" * 80]
)
def test_format_never_prints_an_odd_suffix(suffix):
    line = format_skipped_types(Counter({suffix: 9, ".vue": 1}))
    assert line == "Not mined by file type: 10 (.vue 1, other 9)"


@pytest.mark.parametrize("dry_run", [True, False])
def test_mine_summary_reports_dropped_types_once(tmp_path, capsys, dry_run):
    mine(str(_project(tmp_path)), str(tmp_path / "palace"), dry_run=dry_run)
    out = capsys.readouterr().out
    assert out.count("Not mined by file type") == 1
    assert "\n  Not mined by file type: 4 (.vue 2, no extension 1, .mdx 1)\n" in out


def test_mine_summary_has_no_line_when_nothing_was_dropped(tmp_path, capsys):
    root = _project(tmp_path)
    for name in ("a.vue", "src/b.VUE", "src/c.mdx", "Makefile"):
        (root / name).unlink()
    mine(str(root), str(tmp_path / "palace"), dry_run=True)
    assert "Not mined by file type" not in capsys.readouterr().out


def test_init_reports_dropped_types_before_the_prompt(tmp_path, capsys):
    """init hands mine() a finished file list, so it reports the scan itself."""
    from mempalace.cli import _maybe_run_mine_after_init

    seen = {}

    def _answer(_prompt):
        seen["out"] = capsys.readouterr().out
        return "n"

    args = argparse.Namespace(dir=str(_project(tmp_path)), yes=False, auto_mine=False)
    with patch("builtins.input", side_effect=_answer):
        _maybe_run_mine_after_init(args, cfg=None)

    assert "~1 files" in seen["out"]
    assert "  Not mined by file type: 4 (.vue 2, no extension 1, .mdx 1)\n" in seen["out"]
