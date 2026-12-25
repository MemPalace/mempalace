"""A project mine leaves out files whose only purpose is to hold credentials.

Mining a folder with a ``credentials.json`` filed the password verbatim, and a
search then returned it. Such files are now left out by name, the summary names
them, and ``--include-ignored`` with the file's own path still mines one.
"""

import argparse
from unittest.mock import patch

import pytest

from mempalace.miner import is_credential_file, mine, scan_project

TEXT = '{"database_user": "billing", "database_password": "hunter2-swordfish-prod"}\n'
PROSE = "The app reads the billing database and reports usage every night. " * 4


def _write(root, *names, text=TEXT):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _project(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "mempalace.yaml").write_text(
        "wing: app\nrooms:\n  - name: general\n    description: all\n", encoding="utf-8"
    )
    _write(root, "notes.md", text=PROSE)
    _write(root, "config/credentials.json")
    return root


def _scan(root, **kwargs):
    """Return (mined paths, reported credential paths), both project-relative."""
    reported = []
    files = scan_project(str(root), credential_files=reported, **kwargs)
    base = root.resolve()
    return tuple(
        sorted(p.relative_to(base).as_posix() for p in found) for found in (files, reported)
    )


@pytest.mark.parametrize(
    "name",
    [
        "credentials.json",
        ".credentials.json",
        "Credentials.JSON",
        "credentials.toml",
        "credentials.yaml",
        "credentials.yml",
        "credentials.csv",
        "application_default_credentials.json",
        "client_secret.json",
        "client_secrets.json",
        "client_secret_123-abc.apps.googleusercontent.com.json",
        "service-account.json",
        "service_account.json",
        "serviceAccountKey.json",
        "my-app-firebase-adminsdk-x1y2z-0a1b2c3d4e.json",
        "oauth_creds.json",
        "secrets.json",
        "secrets.toml",
        "secrets.yaml",
        "secrets.yml",
        "deploy_accessKeys.csv",
        "rootkey.csv",
    ],
)
def test_known_credential_names(name):
    assert is_credential_file(name)


@pytest.mark.parametrize(
    "name",
    [
        "credentials.md",
        "credentials.py",
        "credentials.example.json",
        "my_credentials.json",
        "secrets.py",
        "secrets-management.md",
        "client_secret_rotation.json",
        "service_account.py",
        "auth.json",
        "token.json",
        "tokens.json",
        "config.json",
        "settings.yaml",
        "keys.csv",
    ],
)
def test_other_names_are_not_credentials(name):
    assert not is_credential_file(name)


def test_scan_leaves_out_and_reports_credential_files(tmp_path):
    root = _project(tmp_path)
    _write(root, "secrets.yaml")
    assert _scan(root) == (["notes.md"], ["config/credentials.json", "secrets.yaml"])


def test_scan_leaves_them_out_without_a_report_list(tmp_path):
    root = _project(tmp_path)
    assert [p.name for p in scan_project(str(root))] == ["notes.md"]


def test_naming_the_file_includes_it(tmp_path):
    root = _project(tmp_path)
    _write(root, "secrets.yaml")
    mined, reported = _scan(root, include_ignored=["config/credentials.json"])
    assert mined == ["config/credentials.json", "notes.md"]
    assert reported == ["secrets.yaml"]


def test_including_a_folder_does_not_include_its_credentials(tmp_path):
    """The folder is wanted for its other files; the summary says what was left out."""
    root = _project(tmp_path)
    _write(root, "build/credentials.json", "build/report.json")
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    mined, reported = _scan(root, include_ignored=["build"])
    assert mined == ["build/report.json", "notes.md"]
    assert reported == ["build/credentials.json", "config/credentials.json"]


def test_only_files_a_mine_would_take_are_reported(tmp_path):
    root = _project(tmp_path)
    _write(root, "ignored/credentials.json", "excluded/secrets.json")
    (root / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    assert _scan(root, exclude_patterns=["excluded/"])[1] == ["config/credentials.json"]


def test_key_files_without_a_mined_suffix_stay_out(tmp_path):
    """Not on the list, because the suffix filter never lets them through."""
    root = _project(tmp_path)
    _write(root, ".netrc", ".env", ".npmrc", "id_rsa", "server.pem", "tls.key")
    assert _scan(root) == (["notes.md"], ["config/credentials.json"])


@pytest.mark.parametrize("dry_run", [True, False])
def test_mine_names_the_file_and_the_way_to_include_it(tmp_path, capsys, dry_run):
    root = _project(tmp_path)
    mine(str(root), str(tmp_path / "palace"), dry_run=dry_run)

    out = capsys.readouterr().out
    # The hint follows the list, so it survives the MCP mine tool's cut to the
    # end of a long output.
    assert "Credential files not mined: 1\n    - config/credentials.json\n    To mine one" in out
    assert "--include-ignored <path above>\n" in out
    assert "Files processed: 1\n" in out
    assert "Still filed" not in out


def test_mine_says_nothing_without_credential_files(tmp_path, capsys):
    root = _project(tmp_path)
    (root / "config" / "credentials.json").unlink()
    mine(str(root), str(tmp_path / "palace"), dry_run=True)
    assert "Credential files" not in capsys.readouterr().out


def test_mine_keeps_and_names_drawers_filed_earlier(tmp_path, capsys):
    """Skipping the file must not read as if its text had left the palace."""
    from mempalace.palace import get_collection

    root = _project(tmp_path)
    _write(root, "secrets.yaml")
    palace = str(tmp_path / "palace")
    source = str(root.resolve() / "config" / "credentials.json")
    mine(str(root), palace, include_ignored=["config/credentials.json"])
    capsys.readouterr()

    mine(str(root), palace)

    out = capsys.readouterr().out
    assert "Credential files not mined: 2\n" in out
    still_filed = out.split("Still filed from an earlier mine:", 1)[1]
    assert f"    - {source}\n" in still_filed
    assert "secrets.yaml" not in still_filed
    # The tool previews by default, so the message has to name the argument.
    assert "mempalace_delete_by_source" in still_filed
    assert "dry_run=false" in still_filed
    assert get_collection(palace).get(where={"source_file": source})["ids"]


def test_a_failed_lookup_does_not_fail_the_mine(tmp_path, capsys):
    root = _project(tmp_path)
    with patch("mempalace.miner._still_filed", side_effect=RuntimeError("boom")):
        mine(str(root), str(tmp_path / "palace"))
    captured = capsys.readouterr()
    assert "    - config/credentials.json\n" in captured.out
    assert "Drawers filed: 1" in captured.out
    assert "boom" in captured.err


def test_init_names_them_before_the_prompt(tmp_path, capsys):
    """init hands mine() a file list, so it has to report what its own scan left out."""
    from mempalace.cli import _maybe_run_mine_after_init

    root = _project(tmp_path)
    seen = {}

    def answer(_prompt):
        seen["out"] = capsys.readouterr().out
        return "n"

    args = argparse.Namespace(dir=str(root), yes=False, auto_mine=False)
    cfg = argparse.Namespace(palace_path=str(tmp_path / "palace"))
    with patch("builtins.input", side_effect=answer):
        _maybe_run_mine_after_init(args, cfg)

    assert "~1 files" in seen["out"]
    assert "Credential files not mined: 1\n" in seen["out"]
    assert "    - config/credentials.json\n" in seen["out"]
