"""Exporting chosen wings as shareable JSONL."""

import json
import os
import re
import time

import pytest

from mempalace import wing_export
from mempalace.cli import main
from mempalace.wing_export import (
    REDACTED,
    Redactor,
    WingExportError,
    export_wings,
    is_blocked,
    load_blocklist,
    load_redact_patterns,
)


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    path = tmp_path / "config"
    path.mkdir()
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(path))
    monkeypatch.delenv("MEMPALACE_EXPORT_WINGS", raising=False)
    return path


def _add(col, wing, name, text="plain text", **meta):
    col.add(
        ids=[f"drawer_{wing}_{name}"],
        documents=[text],
        metadatas=[{"wing": wing, "room": "general", "chunk_index": 0, **meta}],
    )


def _read(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _run(monkeypatch, palace_path, *args):
    monkeypatch.setattr("sys.argv", ["mempalace", "--palace", palace_path, "export", *args])
    main()


# ── what is exported ───────────────────────────────────────────────────


def test_exports_only_the_named_wing_verbatim(seeded_collection, palace_path, config_dir, tmp_path):
    out = tmp_path / "shared" / "project.jsonl"

    stats = export_wings(palace_path, ["project"], str(out), config_dir=config_dir)

    rows = _read(out)
    assert [row["id"] for row in rows] == [
        "drawer_proj_backend_aaa",
        "drawer_proj_backend_bbb",
        "drawer_proj_frontend_ccc",
    ]
    stored = seeded_collection.get(ids=["drawer_proj_backend_aaa"])
    assert rows[0]["content"] == stored["documents"][0]
    assert rows[0]["metadata"] == stored["metadatas"][0]
    assert stats == {
        "drawers": 3,
        "redactions": 0,
        "wings": {"project": 3},
        "blocked": [],
        "missing": [],
    }


def test_several_wings_and_text_outside_ascii(collection, palace_path, config_dir, tmp_path):
    _add(collection, "b", "1", "Größe 日本語 🙂\nsecond line")
    _add(collection, "a", "1")
    _add(collection, "c", "1")
    out = tmp_path / "out.jsonl"

    export_wings(palace_path, ["b", "a", "b"], str(out), config_dir=config_dir)

    assert [row["metadata"]["wing"] for row in _read(out)] == ["a", "b"]
    assert _read(out)[1]["content"] == "Größe 日本語 🙂\nsecond line"
    assert "日本語" in out.read_text(encoding="utf-8")


def test_a_new_drawer_adds_one_line(collection, palace_path, config_dir, tmp_path, monkeypatch):
    # Smaller than the wing, so both the listing and the fetch span several pages.
    monkeypatch.setattr(wing_export, "_PAGE_SIZE", 3)
    monkeypatch.setattr(wing_export, "_FETCH_SIZE", 2)
    for name in ("h", "c", "a", "g", "b", "f", "e"):
        _add(collection, "app", name)
    before, again, after = (tmp_path / name for name in ("before", "again", "after"))

    export_wings(palace_path, ["app"], str(before), config_dir=config_dir)
    export_wings(palace_path, ["app"], str(again), config_dir=config_dir)
    _add(collection, "app", "d")
    export_wings(palace_path, ["app"], str(after), config_dir=config_dir)

    assert before.read_bytes() == again.read_bytes()
    old, new = before.read_text().splitlines(), after.read_text().splitlines()
    assert len(old) == 7
    assert [line for line in new if line not in old] == [new[3]]
    assert [line for line in new if line in old] == old


def test_bookkeeping_rows_are_left_out(collection, palace_path, config_dir, tmp_path):
    _add(collection, "app", "1")
    _add(collection, "app", "2", ingest_mode="registry")
    out = tmp_path / "out.jsonl"
    assert export_wings(palace_path, ["app"], str(out), config_dir=config_dir)["drawers"] == 1


def test_a_lone_surrogate_survives_as_valid_utf8_json():
    line = wing_export._json_line({"content": "a\udc80b"})
    assert json.loads(line.decode("utf-8")) == {"content": "a\udc80b"}


# ── private by default ─────────────────────────────────────────────────


def test_refuses_without_a_named_wing(seeded_collection, palace_path, config_dir, tmp_path):
    out = tmp_path / "out.jsonl"
    with pytest.raises(WingExportError, match="MEMPALACE_EXPORT_WINGS"):
        export_wings(palace_path, [], str(out), config_dir=config_dir)
    assert not out.exists()


def test_a_wing_is_shared_only_under_its_exact_name(collection, palace_path, config_dir, tmp_path):
    # The hooks file a project's diary under ``wing_<project>``. Sharing the
    # project must not share the diary with it.
    _add(collection, "my_app", "1")
    _add(collection, "wing_my_app", "1", "diary")
    out = tmp_path / "out.jsonl"

    export_wings(palace_path, ["my_app"], str(out), config_dir=config_dir)
    assert [row["content"] for row in _read(out)] == ["plain text"]

    with pytest.raises(WingExportError, match=r"my-app \(did you mean my_app, wing_my_app\?\)"):
        export_wings(palace_path, ["my-app"], str(out), config_dir=config_dir)


@pytest.mark.parametrize("entry", ["my_notes", "my-notes", "My Notes", "wing_my_notes"])
@pytest.mark.parametrize("stored", ["my_notes", "my-notes", "wing_my_notes", "My Notes"])
def test_the_blocklist_covers_every_spelling(entry, stored):
    assert is_blocked(stored, [entry])
    assert not is_blocked("my_notes_public", [entry])


def test_the_blocklist_wins_over_a_named_wing(collection, palace_path, config_dir, tmp_path):
    _add(collection, "app", "1")
    _add(collection, "diary", "1", "private")
    (config_dir / "export_blocklist").write_text("# personal\n\n  diary  \n")
    out = tmp_path / "out.jsonl"

    stats = export_wings(palace_path, ["app", "diary"], str(out), config_dir=config_dir)
    assert stats["blocked"] == ["diary"]
    assert "private" not in out.read_text()

    with pytest.raises(WingExportError, match="blocked by"):
        export_wings(palace_path, ["diary"], str(out), config_dir=config_dir)


def test_a_bom_does_not_disable_the_first_rule(config_dir):
    (config_dir / "export_blocklist").write_bytes(b"\xef\xbb\xbfdiary\r\nhealth\r\n")
    (config_dir / "redact_patterns").write_bytes(b"\xef\xbb\xbfACME\r\n")
    assert load_blocklist(config_dir) == ["diary", "health"]
    assert [p.pattern for p in load_redact_patterns(config_dir)] == ["ACME"]


@pytest.mark.parametrize("name", ["export_blocklist", "redact_patterns"])
def test_an_unusable_rule_file_refuses_the_export(
    name, seeded_collection, palace_path, config_dir, tmp_path
):
    out = tmp_path / "out.jsonl"
    out.write_text("previous export")
    (config_dir / name).write_bytes(b"caf\xe9\n")
    with pytest.raises(WingExportError, match=name):
        export_wings(palace_path, ["project"], str(out), config_dir=config_dir)

    (config_dir / name).unlink()
    (config_dir / name).mkdir()
    with pytest.raises(WingExportError, match=name):
        export_wings(palace_path, ["project"], str(out), config_dir=config_dir)
    assert out.read_text() == "previous export"


def test_an_invalid_pattern_names_its_line(seeded_collection, palace_path, config_dir):
    (config_dir / "redact_patterns").write_text("# names\nfine\n(broken\n")
    with pytest.raises(WingExportError, match="line 3 is not a valid regex"):
        export_wings(palace_path, ["project"], config_dir=config_dir)


# ── redaction ──────────────────────────────────────────────────────────

# Joined at run time, so no scanner takes this file for a leak.
GITHUB_TOKEN = "gh" + "p_" + "a1B2" * 9
AWS_KEY = "AK" + "IA" + "ABCDEFGH12345678"
KEY_LINE = "MIIEpAIBAAKCAQEA7vY3xk2bPq9sLmN0RtUvWxYzAbCdEfGhIjKlMnOpQrStUvWx"
BEGIN, END = ("-----" + word + " RSA PRIVATE KEY-----" for word in ("BEGIN", "END"))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/Users/sam/app/main.py", "/Users/[REDACTED]/app/main.py"),
        ("see /home/sam.", "see /home/[REDACTED]"),
        ("/mnt/c/Users/sam/app", "/mnt/c/Users/[REDACTED]/app"),
        (r"C:\Users\Sam Smith\app", r"C:\Users\[REDACTED]\app"),
        (r'"C:\\Users\\sam\\app"', r'"C:\\Users\\[REDACTED]\\app"'),
        ("/logs/projects/-Users-sam-app/x", "/logs/projects/-Users-[REDACTED]-app/x"),
        (r"\projects\C--Users-sam-app", r"\projects\C--Users-[REDACTED]-app"),
        ("mail sam.b+x@mail.example.com now", "mail [REDACTED] now"),
        (f"export T={GITHUB_TOKEN}", "export T=[REDACTED]"),
        ("github" + "_pat_" + "11AB2" * 5, "[REDACTED]"),
        (f"id {AWS_KEY}", "id [REDACTED]"),
        ("sk-" + "proj-4f" * 4, "[REDACTED]"),
        ("Authorization: Bearer abc123def456ghi789", "Authorization: Bearer [REDACTED]"),
        ('"api_key": "a8f5f167f44f"', '"api_key": "[REDACTED]"'),
        ("password = hunter2!x", "password = [REDACTED]"),
        ("postgres://app:s3cret@db/prod", "postgres://app:[REDACTED]@db/prod"),
        (f"a\n{BEGIN}\n{KEY_LINE}\n{END}\nb", "a\n[REDACTED]\nb"),
        # A key cut into chunks: its first, middle and last drawer.
        (f"a\n{BEGIN}\n{KEY_LINE}\n{KEY_LINE[:9]}", "a\n[REDACTED]"),
        (f"{KEY_LINE}\n" * 3, "[REDACTED]"),
        (f"{KEY_LINE[:9]}\n{END}\nb", "[REDACTED]\nb"),
    ],
)
def test_builtin_redaction(text, expected):
    redact = Redactor()
    assert redact(text) == expected
    assert redact.count == 1
    # An export that is imported and exported again stays as it is.
    assert redact(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "git clone git@github.com:MemPalace/mempalace.git",
        "https://example.com/home/page",
        "max_tokens = 100000000",
        "password = get_password()",
        "token: str = None",
        "a task-oriented, risk-sensitive plan for sk-learn",
        "@app.route('/users/<name>') def user(): ...",
        "ab12" * 16 + "\n" + "cd34" * 16 + "\n" + "ef56" * 16,
    ],
)
def test_ordinary_text_stays_verbatim(text):
    redact = Redactor()
    assert redact(text) == text
    assert redact.count == 0


def test_own_patterns_apply_to_id_content_and_metadata(
    collection, palace_path, config_dir, tmp_path
):
    (config_dir / "redact_patterns").write_text("(?i)acme\nx*\n")
    _add(collection, "app", "acme_1", "ACME and acme", source_file="/Users/sam/Acme/a.py", line=7)
    out = tmp_path / "out.jsonl"

    stats = export_wings(palace_path, ["app"], str(out), config_dir=config_dir)

    (row,) = _read(out)
    assert row["id"] == f"drawer_app_{REDACTED}_1"
    assert row["content"] == f"{REDACTED} and {REDACTED}"
    assert row["metadata"]["source_file"] == f"/Users/{REDACTED}/{REDACTED}/a.py"
    assert row["metadata"]["line"] == 7
    assert stats["redactions"] == 5


def test_nested_metadata_is_redacted():
    assert Redactor([re.compile("acme")])({"a": ["acme", {"b": "acme"}], "n": 1.5}) == {
        "a": [REDACTED, {"b": REDACTED}],
        "n": 1.5,
    }


@pytest.mark.parametrize(
    "unit", ["aB3-", "aB3/", "a.b", "token=", "eyJaaaaaaaa.", "/home/", "A a "]
)
def test_redaction_stays_fast_on_long_runs(unit):
    start = time.perf_counter()
    Redactor()(unit * (200_000 // len(unit)))
    assert time.perf_counter() - start < 5


# ── output ─────────────────────────────────────────────────────────────


def test_a_failed_export_keeps_the_previous_file(
    seeded_collection, palace_path, config_dir, tmp_path, monkeypatch
):
    out = tmp_path / "out.jsonl"
    out.write_text("previous export")
    lines = iter([b"{}\n"])
    monkeypatch.setattr(wing_export, "_json_line", lambda record: next(lines))

    with pytest.raises(StopIteration):
        export_wings(palace_path, ["project"], str(out), config_dir=config_dir)

    assert out.read_text() == "previous export"
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_an_unwritable_output_is_refused(seeded_collection, palace_path, config_dir, tmp_path):
    (tmp_path / "file").write_text("")
    with pytest.raises(WingExportError, match="cannot write"):
        export_wings(palace_path, ["project"], str(tmp_path / "file" / "x"), config_dir=config_dir)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and symlinks")
def test_the_file_is_private_and_never_follows_a_symlink(
    seeded_collection, palace_path, config_dir, tmp_path
):
    out = tmp_path / "out.jsonl"
    export_wings(palace_path, ["project"], str(out), config_dir=config_dir)
    assert out.stat().st_mode & 0o777 == 0o600

    link = tmp_path / "link.jsonl"
    link.symlink_to(out)
    with pytest.raises(WingExportError, match="symbolic link"):
        export_wings(palace_path, ["project"], str(link), config_dir=config_dir)


def test_a_missing_palace_is_refused_and_not_created(config_dir, tmp_path):
    with pytest.raises(WingExportError, match="no palace found"):
        export_wings(str(tmp_path / "none"), ["app"], config_dir=config_dir)
    assert not (tmp_path / "none").exists()


# ── command line ───────────────────────────────────────────────────────


def test_cli_writes_only_jsonl_to_stdout(
    seeded_collection, palace_path, config_dir, monkeypatch, capsys
):
    _run(monkeypatch, palace_path, "--wing", "project", "--wing", "nowhere")
    captured = capsys.readouterr()
    assert [json.loads(line)["metadata"]["wing"] for line in captured.out.splitlines()] == [
        "project"
    ] * 3
    assert "Exported 3 drawers, 0 redactions" in captured.err
    assert "Skipped, no drawers: nowhere" in captured.err


def test_cli_reads_the_allowlist_and_a_named_wing_replaces_it(
    seeded_collection, palace_path, config_dir, monkeypatch, tmp_path
):
    monkeypatch.setenv("MEMPALACE_EXPORT_WINGS", " notes , ")
    out = tmp_path / "out.jsonl"
    _run(monkeypatch, palace_path, "--output", str(out))
    assert {row["metadata"]["wing"] for row in _read(out)} == {"notes"}
    _run(monkeypatch, palace_path, "--wing", "project", "--output", str(out))
    assert {row["metadata"]["wing"] for row in _read(out)} == {"project"}


def test_cli_refuses_when_nothing_is_named(
    seeded_collection, palace_path, config_dir, monkeypatch, capsys
):
    with pytest.raises(SystemExit) as exit_info:
        _run(monkeypatch, palace_path)
    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Export refused" in captured.err


def test_cli_does_not_mix_the_two_formats(
    seeded_collection, palace_path, config_dir, monkeypatch, tmp_path
):
    with pytest.raises(SystemExit) as exit_info:
        _run(monkeypatch, palace_path, str(tmp_path / "out"), "--wing", "project")
    assert exit_info.value.code == 2
    assert not (tmp_path / "out").exists()
