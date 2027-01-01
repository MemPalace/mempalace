#!/usr/bin/env python3
"""Smoke-test the MemPalace installed in the Python that runs this script.

    python scripts/smoke_installed.py [--model-cache DIR]

Prints every installed version, then mines a tiny folder into a throwaway
palace and searches it with the ``mempalace`` command. Exits non-zero unless
the search returns the right drawer verbatim.

``.github/workflows/published-package.yml`` runs this every day on a fresh
``pip install mempalace``. tokenizers 1.0 broke embedding in every new install
of 3.12.0 while CI stayed green (#3236): nothing installed the published
package again after its release.

HOME and the palace live in a temporary folder, so your own palace is never
read or written. The embedding model (about 80 MB) is therefore downloaded on
every run, as it is on a user's first. To skip that locally, pass a cache to
copy it from: ``--model-cache ~/.cache/chroma``.

Standard library only, so it adds nothing to the versions it reports.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import platform
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

NEEDLE = "the mobile client made eleven round trips to render one screen"
NOTES = {
    "decision.md": f"# Architecture decision\n\nREST became GraphQL because {NEEDLE}.\n",
    "bread.md": "# Sourdough\n\nFeed the starter with rye flour twice a day and keep it warm.\n",
}
# Shares no word with either note, and only the top hit is requested: keyword
# matching cannot find the drawer when the embedding side is broken.
QUERY = "slow smartphone app network requests"
STEP_TIMEOUT = 600


class SmokeFailure(Exception):
    """A step did not do what a new user would need it to do."""


def installed_versions() -> list[str]:
    """``name==version`` for every distribution, without needing pip."""
    found = {
        f"{dist.metadata['Name']}=={dist.version}" for dist in importlib.metadata.distributions()
    }
    return sorted(found, key=str.lower)


def isolated_env(home: Path) -> dict[str, str]:
    """This environment with a private home and palace, and no caller settings."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("MEMPALACE_", "MEMPAL_", "CHROMA_"))
        and key.upper() != "PYTHONPATH"
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        MEMPALACE_PALACE_PATH=str(home / "palace"),
    )
    return env


def run_step(command: list[str], *args: str, env: dict[str, str], cwd: Path) -> str:
    """Run one ``mempalace`` command, echo its output, and return that output."""
    print(f"\n== mempalace {shlex.join(args)}", flush=True)
    try:
        done = subprocess.run(
            [*command, *args],
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=STEP_TIMEOUT,
        )
    except OSError as exc:
        raise SmokeFailure(f"cannot run {command[0]}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SmokeFailure(f"'{args[0]}' did not finish in {STEP_TIMEOUT} seconds") from exc
    print(done.stdout, flush=True)
    if done.returncode != 0:
        raise SmokeFailure(f"'{args[0]}' exited with status {done.returncode}")
    return done.stdout


def smoke(command: list[str], model_cache: Path | None = None) -> None:
    """Mine two notes and search one back, or raise :class:`SmokeFailure`."""
    # ignore_cleanup_errors: Windows can hold a database file briefly after exit.
    with tempfile.TemporaryDirectory(
        prefix="mempalace-smoke-", ignore_cleanup_errors=True
    ) as folder:
        root = Path(folder)
        home, notes = root / "home", root / "notes"
        home.mkdir()
        notes.mkdir()
        for name, text in NOTES.items():
            (notes / name).write_text(text, encoding="utf-8")
        if model_cache is not None:
            shutil.copytree(model_cache, home / ".cache" / "chroma")

        env = isolated_env(home)
        run_step(command, "--version", env=env, cwd=root)
        run_step(command, "mine", str(notes), env=env, cwd=root)
        found = run_step(command, "search", QUERY, "--results", "1", env=env, cwd=root)
        if NEEDLE not in found:
            raise SmokeFailure("'search' did not return the mined text")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model-cache",
        type=Path,
        help="copy the embedding model from this folder instead of downloading it",
    )
    args = parser.parse_args(argv)

    # Notes and tracebacks hold characters a Windows pipe's code page lacks.
    sys.stdout.reconfigure(errors="replace")
    print(f"Python {platform.python_version()} on {platform.platform()}")
    print("\n".join(installed_versions()), flush=True)

    suffix = ".exe" if os.name == "nt" else ""
    command = [str(Path(sysconfig.get_path("scripts")) / f"mempalace{suffix}")]
    try:
        smoke(command, args.model_cache)
    except SmokeFailure as exc:
        prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
        print(f"{prefix}SMOKE TEST FAILED: {exc}", flush=True)
        return 1
    print("Smoke test passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
