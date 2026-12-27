"""Write SHA-256 checksums for the files staged for a GitHub release."""

import argparse
import hashlib
from pathlib import Path


def write_checksums(directory: Path) -> Path:
    """Hash every staged asset, excluding the manifest from a previous run."""
    manifest = directory / "SHA256SUMS"
    if manifest.is_symlink():
        raise ValueError("SHA256SUMS must not be a symbolic link")

    assets = sorted(
        (entry for entry in directory.iterdir() if entry.name != manifest.name),
        key=lambda p: p.name,
    )
    if not assets:
        raise ValueError("no release assets to hash")

    lines = []
    for asset in assets:
        if asset.is_symlink() or not asset.is_file():
            raise ValueError(f"not a regular file: {asset.name}")
        if any(char in asset.name for char in "\\\r\n"):
            raise ValueError(f"unsupported asset filename: {asset.name!r}")
        digest = hashlib.sha256()
        with asset.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        lines.append(f"{digest.hexdigest()}  {asset.name}\n")

    manifest.write_text("".join(lines), encoding="utf-8", newline="\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing release assets")
    args = parser.parse_args()
    try:
        print(write_checksums(args.directory))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
