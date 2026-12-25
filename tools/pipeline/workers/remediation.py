"""Auto-Remediation Worker: automatically fixes deterministic review failures on internal PR branches."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

from tools.pipeline.core.models import PRReviewAudit
from tools.pipeline.core.textio import rewrite_text

logger = logging.getLogger("tools.pipeline.remediation")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


class RemediationWorker:
    """Fixes formatting, lint, and version-guard violations directly on-branch."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = repo_root

    def auto_fix_ruff(self, files: Optional[list[str]] = None) -> bool:
        """Run ruff format and ruff check --fix on target files."""
        cmd_fmt = [sys.executable, "-m", "ruff", "format"]
        cmd_lint = [sys.executable, "-m", "ruff", "check", "--fix"]

        targets = [f for f in files if f.endswith(".py")] if files else ["."]
        if not targets:
            return True

        res_fmt = subprocess.run(cmd_fmt + targets, cwd=str(self.repo_root), capture_output=True)
        res_lint = subprocess.run(cmd_lint + targets, cwd=str(self.repo_root), capture_output=True)

        return res_fmt.returncode == 0 and res_lint.returncode == 0

    def sync_versions(self) -> bool:
        """Align all 6 manifests with the canonical version in mempalace/version.py."""
        v_file = self.repo_root / "mempalace" / "version.py"
        if not v_file.is_file():
            return False

        content = v_file.read_text(encoding="utf-8")
        match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', content)
        if not match:
            return False
        canonical_version = match.group(1)

        # 1. pyproject.toml
        pyproj = self.repo_root / "pyproject.toml"
        if pyproj.is_file():
            rewrite_text(
                pyproj,
                lambda text: re.sub(
                    r'version\s*=\s*["\'][^"\']+["\']',
                    f'version = "{canonical_version}"',
                    text,
                    count=1,
                ),
            )

        # 2. .claude-plugin/marketplace.json
        cp_market = self.repo_root / ".claude-plugin" / "marketplace.json"
        if cp_market.is_file():
            try:
                data = json.loads(cp_market.read_text(encoding="utf-8"))
                if "version" in data:
                    data["version"] = canonical_version
                if "plugins" in data:
                    for p in data["plugins"]:
                        p["version"] = canonical_version
                cp_market.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                logger.warning("Failed updating marketplace.json: %s", e)

        # 3. .claude-plugin/plugin.json
        cp_plug = self.repo_root / ".claude-plugin" / "plugin.json"
        if cp_plug.is_file():
            try:
                data = json.loads(cp_plug.read_text(encoding="utf-8"))
                data["version"] = canonical_version
                cp_plug.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                logger.warning("Failed updating plugin.json: %s", e)

        # 4. .codex-plugin/plugin.json
        codex_plug = self.repo_root / ".codex-plugin" / "plugin.json"
        if codex_plug.is_file():
            try:
                data = json.loads(codex_plug.read_text(encoding="utf-8"))
                data["version"] = canonical_version
                codex_plug.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                logger.warning("Failed updating codex plugin.json: %s", e)

        # 5. integrations/openclaw/SKILL.md
        openclaw = self.repo_root / "integrations" / "openclaw" / "SKILL.md"
        if openclaw.is_file():
            rewrite_text(
                openclaw,
                lambda text: re.sub(
                    r'version:\s*["\']?[^"\'\n]+["\']?',
                    f"version: {canonical_version}",
                    text,
                    count=1,
                ),
            )

        return True

    def remediate_audit(self, audit: PRReviewAudit, files: Optional[list[str]] = None) -> bool:
        """Attempt automated remediation of audit failures."""
        if not audit.is_internal:
            return False

        remediated = False
        if "ruff" in audit.checks and not audit.checks["ruff"].passed:
            logger.info("Attempting auto-remediation for ruff on PR #%d", audit.pr_id)
            if self.auto_fix_ruff(files):
                remediated = True

        if "version_guard" in audit.checks and not audit.checks["version_guard"].passed:
            logger.info("Attempting auto-remediation for version_guard on PR #%d", audit.pr_id)
            if self.sync_versions():
                remediated = True

        return remediated
