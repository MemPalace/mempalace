"""Tests for mempalace.convo_scanner."""

import json
from pathlib import Path

import pytest

from mempalace.convo_scanner import (
    _decode_slug_fallback,
    _extract_cwd_from_session,
    _resolve_project_name,
    _safe_mtime,
    is_claude_projects_root,
    scan_claude_projects,
)
from mempalace.project_scanner import discover_entities

# ── is_claude_projects_root ─────────────────────────────────────────────


def test_is_claude_projects_root_true(tmp_path):
    project_dir = tmp_path / "-home-user-dev-foo"
    project_dir.mkdir()
    (project_dir / "abc.jsonl").write_text("{}\n")
    assert is_claude_projects_root(tmp_path)


def test_is_claude_projects_root_false_no_dash_prefix(tmp_path):
    project_dir = tmp_path / "normal-folder"
    project_dir.mkdir()
    (project_dir / "abc.jsonl").write_text("{}\n")
    assert not is_claude_projects_root(tmp_path)


def test_is_claude_projects_root_false_no_jsonl(tmp_path):
    project_dir = tmp_path / "-home-user-foo"
    project_dir.mkdir()
    (project_dir / "other.txt").write_text("hello")
    assert not is_claude_projects_root(tmp_path)


def test_is_claude_projects_root_false_empty(tmp_path):
    assert not is_claude_projects_root(tmp_path)


def test_is_claude_projects_root_false_nonexistent(tmp_path):
    assert not is_claude_projects_root(tmp_path / "does-not-exist")


# ── cwd extraction ──────────────────────────────────────────────────────


def test_extract_cwd_from_session(tmp_path):
    f = tmp_path / "session.jsonl"
    lines = [
        json.dumps({"type": "file-history-snapshot", "messageId": "x"}),
        json.dumps({"type": "user", "cwd": "/home/user/dev/myproj", "content": "hi"}),
    ]
    f.write_text("\n".join(lines) + "\n")
    assert _extract_cwd_from_session(f) == "/home/user/dev/myproj"


def test_extract_cwd_from_session_skips_malformed(tmp_path):
    f = tmp_path / "session.jsonl"
    f.write_text(
        "{not valid json\n" + json.dumps({"type": "user", "cwd": "/home/user/dev/good"}) + "\n"
    )
    assert _extract_cwd_from_session(f) == "/home/user/dev/good"


def test_extract_cwd_from_session_none_if_absent(tmp_path):
    f = tmp_path / "session.jsonl"
    f.write_text(json.dumps({"type": "x", "messageId": "y"}) + "\n")
    assert _extract_cwd_from_session(f) is None


def test_extract_cwd_from_session_none_if_file_missing(tmp_path):
    assert _extract_cwd_from_session(tmp_path / "missing.jsonl") is None


# ── slug fallback ───────────────────────────────────────────────────────


def test_decode_slug_fallback_last_segment():
    assert _decode_slug_fallback("-home-user-dev-foo") == "foo"


def test_decode_slug_fallback_double_dash():
    assert _decode_slug_fallback("-home-user--bentokit") == "bentokit"


def test_decode_slug_fallback_empty():
    assert _decode_slug_fallback("") == ""


def test_decode_slug_fallback_only_dashes():
    assert _decode_slug_fallback("---") == "---"


# ── safe metadata helpers ───────────────────────────────────────────────


def test_safe_mtime_returns_zero_on_stat_error(tmp_path, monkeypatch):
    f = tmp_path / "session.jsonl"
    f.write_text("{}\n")
    original_stat = Path.stat

    def fail_stat(self):
        if self == f:
            raise OSError("permission denied")
        return original_stat(self)

    monkeypatch.setattr(Path, "stat", fail_stat)
    assert _safe_mtime(f) == 0.0


# ── _resolve_project_name ───────────────────────────────────────────────


def test_resolve_project_name_uses_cwd(tmp_path):
    pdir = tmp_path / "-home-user-dev-coolproj"
    pdir.mkdir()
    session = pdir / "a.jsonl"
    session.write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/cool-proj-real"}) + "\n")
    assert _resolve_project_name(pdir) == "cool-proj-real"


def test_resolve_project_name_falls_back_when_no_cwd(tmp_path):
    pdir = tmp_path / "-home-user-dev-foo"
    pdir.mkdir()
    (pdir / "a.jsonl").write_text(json.dumps({"type": "x"}) + "\n")
    assert _resolve_project_name(pdir) == "foo"


def test_resolve_project_name_prefers_newer_session(tmp_path):
    """Newest session's cwd wins — covers the case where user renamed the
    project directory between sessions."""

    pdir = tmp_path / "-home-user-dev-old"
    pdir.mkdir()
    old = pdir / "old.jsonl"
    old.write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/old"}) + "\n")
    # Ensure distinguishable mtimes
    old_mtime = old.stat().st_mtime - 100
    import os

    os.utime(old, (old_mtime, old_mtime))

    new = pdir / "new.jsonl"
    new.write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/new-name"}) + "\n")
    assert _resolve_project_name(pdir) == "new-name"


# ── scan_claude_projects ────────────────────────────────────────────────


def test_scan_claude_projects_empty_dir(tmp_path):
    assert scan_claude_projects(tmp_path) == []


def test_scan_claude_projects_not_a_projects_root(tmp_path):
    """Returns empty list if the dir doesn't look like .claude/projects/."""
    (tmp_path / "some-folder").mkdir()
    (tmp_path / "some-folder" / "readme.md").write_text("hi")
    assert scan_claude_projects(tmp_path) == []


def test_scan_claude_projects_finds_projects(tmp_path):
    p1 = tmp_path / "-home-user-dev-alpha"
    p1.mkdir()
    (p1 / "a.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/alpha"}) + "\n")
    (p1 / "b.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/alpha"}) + "\n")

    p2 = tmp_path / "-home-user-dev-beta"
    p2.mkdir()
    (p2 / "x.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/beta"}) + "\n")

    result = scan_claude_projects(tmp_path)
    names = [p.name for p in result]
    assert "alpha" in names
    assert "beta" in names
    # alpha has 2 sessions, beta has 1 — alpha ranks higher
    alpha = next(p for p in result if p.name == "alpha")
    beta = next(p for p in result if p.name == "beta")
    assert alpha.user_commits == 2
    assert beta.user_commits == 1


def test_scan_claude_projects_ignores_dirs_without_jsonl(tmp_path):
    empty_proj = tmp_path / "-home-user-dev-empty"
    empty_proj.mkdir()
    (empty_proj / "notes.md").write_text("hi")
    assert scan_claude_projects(tmp_path) == []


def test_scan_claude_projects_marks_as_mine(tmp_path):
    p = tmp_path / "-home-user-dev-owned"
    p.mkdir()
    (p / "s.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/dev/owned"}) + "\n")
    result = scan_claude_projects(tmp_path)
    assert len(result) == 1
    assert result[0].is_mine is True


def test_scan_claude_projects_dedup_by_name(tmp_path):
    """Two encoded dirs resolving to the same project name collapse to one."""
    p1 = tmp_path / "-home-user-a-proj"
    p1.mkdir()
    (p1 / "s.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/a/proj"}) + "\n")
    (p1 / "t.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/a/proj"}) + "\n")

    p2 = tmp_path / "-home-user-b-proj"
    p2.mkdir()
    (p2 / "u.jsonl").write_text(json.dumps({"type": "user", "cwd": "/home/user/b/proj"}) + "\n")

    result = scan_claude_projects(tmp_path)
    # Both decode to "proj"; only one remains — the one with more sessions wins
    assert len(result) == 1
    assert result[0].name == "proj"
    assert result[0].user_commits == 2


# ── Windows drive folders (``D:\Code\foo`` → ``D--Code-foo``) ───────────


def _write_session(root, folder, *records):
    pdir = root / folder
    pdir.mkdir()
    (pdir / "s.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n"
    )
    return pdir


def test_scan_claude_projects_finds_windows_drive_folders(tmp_path):
    _write_session(tmp_path, "C--Users-me-code-my-app", {"cwd": "C:\\Users\\me\\code\\my-app"})
    # The folder and the recorded cwd can differ in the case of the drive letter.
    _write_session(tmp_path, "p--GitHub-foo", {"cwd": "P:\\GitHub\\foo"})
    # Once the root is recognized, a session without cwd counts as on POSIX.
    _write_session(tmp_path, "D--Code-bar", {"type": "summary"})

    assert is_claude_projects_root(tmp_path)
    assert [p.name for p in scan_claude_projects(tmp_path)] == ["bar", "foo", "my-app"]


def test_discover_entities_reports_windows_claude_projects(tmp_path):
    _write_session(tmp_path, "D--Code-foo", {"cwd": "D:\\Code\\foo"})
    detected = discover_entities(str(tmp_path))
    assert [p["name"] for p in detected["projects"]] == ["foo"]


@pytest.mark.parametrize(
    ("folder", "record"),
    [
        ("a--b", {"text": "a dataset row"}),
        ("a--b", ["not", "an", "object"]),
        ("a--b", {"cwd": "/home/me/b"}),
        ("a--b", {"cwd": "C:\\b"}),
        ("ab--c", {"cwd": "A:\\c"}),
        ("D--", {"cwd": "D:\\"}),
    ],
)
def test_ordinary_folder_with_double_dash_is_not_a_projects_root(tmp_path, folder, record):
    _write_session(tmp_path, folder, record)
    assert not is_claude_projects_root(tmp_path)
    assert scan_claude_projects(tmp_path) == []


@pytest.mark.parametrize(
    "line", ["not json", "[" * 200_000, "9" * 5000], ids=["text", "deep nesting", "long number"]
)
def test_extract_cwd_skips_a_line_that_cannot_be_parsed(tmp_path, line):
    session = tmp_path / "s.jsonl"
    session.write_text(line + '\n{"cwd": "/code/foo"}\n', encoding="utf-8")
    assert _extract_cwd_from_session(session) == "/code/foo"


@pytest.mark.parametrize("cwd", ["C:\\code\\foo", "C:/code/foo/", "\\\\server\\share\\foo"])
def test_resolve_project_name_reads_windows_cwd_on_any_platform(tmp_path, cwd):
    """A Windows transcript read on Linux or macOS still names its last folder."""
    assert _resolve_project_name(_write_session(tmp_path, "C--code-foo", {"cwd": cwd})) == "foo"
