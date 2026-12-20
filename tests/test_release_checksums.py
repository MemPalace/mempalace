"""Release manifests must describe the bytes actually being uploaded."""

import hashlib
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "write_release_checksums.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-native.yml"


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


def _publish_steps() -> list:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["publish-assets"]
    assert job["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    return job["steps"]


def test_publish_checkout_does_not_leave_the_write_token_in_git_config() -> None:
    # The job holds contents: write and uploads through gh with GH_TOKEN, so no
    # later step needs git credentials persisted in .git/config.
    checkouts = [s for s in _publish_steps() if s.get("uses", "").startswith("actions/checkout@")]
    assert checkouts, "publish-assets must check out the release tag to run the script"
    for step in checkouts:
        assert step.get("with", {}).get("persist-credentials") == "false"


def test_publish_runs_the_checksum_script_with_an_explicit_python3() -> None:
    # The job installs no Python, so it must name the interpreter the runner
    # image ships instead of relying on a bare `python` being on PATH.
    runs = [s["run"] for s in _publish_steps() if "write_release_checksums.py" in s.get("run", "")]
    assert len(runs) == 1
    commands = [line.split()[0] for line in runs[0].splitlines() if "write_release" in line]
    assert commands == ["python3"]
    assert "sha256sum --check SHA256SUMS" in runs[0]


def test_publish_attests_every_checksummed_asset_before_uploading() -> None:
    # The attestation covers exactly the files SHA256SUMS lists, is made after
    # the manifest is written and checked, and before anything is uploaded.
    steps = _publish_steps()
    attest = [i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/attest@")]
    assert len(attest) == 1
    step = steps[attest[0]]
    assert step["with"] == {"subject-checksums": "native-assets/SHA256SUMS"}
    ref = step["uses"].split("@", 1)[1]
    assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), (
        "pin the action by commit SHA"
    )
    checksum = next(
        i for i, s in enumerate(steps) if "write_release_checksums.py" in s.get("run", "")
    )
    upload = next(i for i, s in enumerate(steps) if "gh release upload" in s.get("run", ""))
    assert checksum < attest[0] < upload
