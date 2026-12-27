"""Issue Reproducer: generates and executes minimal failing tests on develop."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger("tools.pipeline.reproducer")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
REPRO_DIR = REPO_ROOT / "tests" / "repro"


class Reproducer:
    """Automates reproduction verification by generating minimal pytest scripts."""

    def __init__(self, repro_dir: Path = REPRO_DIR):
        self.repro_dir = repro_dir
        self.repro_dir.mkdir(parents=True, exist_ok=True)

    def write_repro_test(self, issue_id: int, test_code: str) -> Path:
        """Write a reproduction test file to tests/repro/test_issue_<id>.py."""
        target_file = self.repro_dir / f"test_issue_{issue_id}.py"
        target_file.write_text(test_code, encoding="utf-8")
        return target_file

    def run_repro_test(self, test_path: Path, timeout: int = 30) -> tuple[bool, str]:
        """Run pytest on the reproduction test.

        Returns (is_reproducible, output).
        An issue is confirmed reproducible if the reproduction test FAILS cleanly (exit code 1)
        due to an assertion failure or expected exception, rather than syntax/import crash.
        """
        cmd = [sys.executable, "-m", "pytest", str(test_path), "-v", "--tb=short"]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=str(REPO_ROOT),
            )
            output = proc.stdout + "\n" + proc.stderr
            # If the test fails (exit 1) and contains FAILED in pytest output, the bug is reproduced!
            if proc.returncode == 1 and "FAILED" in proc.stdout:
                logger.info("Issue reproduction confirmed: test failed as expected on develop.")
                return True, output
            if proc.returncode == 0:
                logger.info(
                    "Test passed on develop (issue may already be fixed or test is invalid)."
                )
                return False, output
            logger.warning(
                "Test errored or crashed during setup (exit %d):\n%s", proc.returncode, output
            )
            return False, output
        except subprocess.TimeoutExpired:
            logger.warning("Reproduction test timed out after %ds", timeout)
            return False, "TIMEOUT"
        except Exception as e:
            logger.warning("Reproduction runner exception: %s", e)
            return False, str(e)
