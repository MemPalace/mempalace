"""Release manifests must describe the bytes actually being uploaded."""

import hashlib
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "write_release_checksums.py"


def run_manifest(directory: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(directory)], capture_output=True, text=True
    )


def test_lists_each_asset_by_filename_with_a_sha256_digest(tmp_path: Path) -> None:
    assets = {"mempalace-native.exe": b"exe bytes", "package.whl": b"wheel bytes"}
    for name, data in assets.items():
        (tmp_path / name).write_bytes(data)
    result = run_manifest(tmp_path)
    assert result.returncode == 0, result.stderr
    expected = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(assets.items())
    )
    assert (tmp_path / "SHA256SUMS").read_text(encoding="utf-8") == expected

    # A rerun recomputes all digests and does not hash the old manifest itself.
    (tmp_path / "package.whl").write_bytes(b"changed wheel")
    result = run_manifest(tmp_path)
    assert result.returncode == 0, result.stderr
    lines = (tmp_path / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[1] == f"{hashlib.sha256(b'changed wheel').hexdigest()}  package.whl"


def test_empty_asset_directory_fails_without_creating_a_manifest(tmp_path: Path) -> None:
    result = run_manifest(tmp_path)
    assert result.returncode != 0
    assert "no release assets" in result.stderr
    assert not (tmp_path / "SHA256SUMS").exists()


def test_unexpected_directory_is_not_silently_uploaded_without_a_checksum(tmp_path: Path) -> None:
    (tmp_path / "package.whl").write_bytes(b"wheel bytes")
    (tmp_path / "unexpected").mkdir()
    result = run_manifest(tmp_path)
    assert result.returncode != 0
    assert "not a regular file" in result.stderr
    assert not (tmp_path / "SHA256SUMS").exists()
