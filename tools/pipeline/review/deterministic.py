"""Deterministic Gatekeeper: runs native non-LLM checks (Ruff, Cargo, and version guard)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

from tools.pipeline.core.models import AuditCheckResult

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


class DeterministicGatekeeper:
    """Verifies deterministic linters, formatters, and multi-manifest version synchrony."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = repo_root

    def check_version_guard(self) -> AuditCheckResult:
        """Verify that version numbers in all 6 manifests match exactly."""
        findings = []
        versions: dict[str, Optional[str]] = {}

        # 1. mempalace/version.py
        v_file = self.repo_root / "mempalace" / "version.py"
        if v_file.is_file():
            match = re.search(
                r'__version__\s*=\s*["\']([^"\']+)["\']', v_file.read_text(encoding="utf-8")
            )
            versions["mempalace/version.py"] = match.group(1) if match else None
        else:
            versions["mempalace/version.py"] = None

        # 2. pyproject.toml
        pyproj = self.repo_root / "pyproject.toml"
        if pyproj.is_file():
            match = re.search(
                r'version\s*=\s*["\']([^"\']+)["\']', pyproj.read_text(encoding="utf-8")
            )
            versions["pyproject.toml"] = match.group(1) if match else None
        else:
            versions["pyproject.toml"] = None

        # 3. .claude-plugin/marketplace.json
        cp_market = self.repo_root / ".claude-plugin" / "marketplace.json"
        if cp_market.is_file():
            try:
                data = json.loads(cp_market.read_text(encoding="utf-8"))
                # could be top-level or in plugins list
                v = data.get("version")
                if not v and "plugins" in data and len(data["plugins"]) > 0:
                    v = data["plugins"][0].get("version")
                versions[".claude-plugin/marketplace.json"] = v
            except Exception:
                versions[".claude-plugin/marketplace.json"] = None
        else:
            versions[".claude-plugin/marketplace.json"] = None

        # 4. .claude-plugin/plugin.json
        cp_plug = self.repo_root / ".claude-plugin" / "plugin.json"
        if cp_plug.is_file():
            try:
                data = json.loads(cp_plug.read_text(encoding="utf-8"))
                versions[".claude-plugin/plugin.json"] = data.get("version")
            except Exception:
                versions[".claude-plugin/plugin.json"] = None
        else:
            versions[".claude-plugin/plugin.json"] = None

        # 5. .codex-plugin/plugin.json
        codex_plug = self.repo_root / ".codex-plugin" / "plugin.json"
        if codex_plug.is_file():
            try:
                data = json.loads(codex_plug.read_text(encoding="utf-8"))
                versions[".codex-plugin/plugin.json"] = data.get("version")
            except Exception:
                versions[".codex-plugin/plugin.json"] = None
        else:
            versions[".codex-plugin/plugin.json"] = None

        # 6. integrations/openclaw/SKILL.md
        openclaw = self.repo_root / "integrations" / "openclaw" / "SKILL.md"
        if openclaw.is_file():
            match = re.search(
                r'version:\s*["\']?([^"\'\n]+)["\']?', openclaw.read_text(encoding="utf-8")
            )
            versions["integrations/openclaw/SKILL.md"] = match.group(1).strip() if match else None
        else:
            versions["integrations/openclaw/SKILL.md"] = None

        # Check for consistency
        distinct_versions = {v for v in versions.values() if v is not None}
        if len(distinct_versions) > 1:
            findings.append(f"Version mismatch across manifests: {versions}")
        elif None in versions.values():
            missing = [k for k, v in versions.items() if v is None]
            findings.append(f"Could not read version in: {missing}")

        passed = len(findings) == 0
        return AuditCheckResult(
            check_name="version_guard",
            passed=passed,
            findings=findings,
            details=versions,
        )

    def check_ruff(
        self, files: Optional[list[str]] = None, head_oid: Optional[str] = None
    ) -> AuditCheckResult:
        """Run ruff check and ruff format --check against PR files at head_oid."""
        findings = []
        details = {}
        format_diff = ""

        py_files = [f for f in (files or []) if f.endswith(".py")]

        # Check for legacy god-file collisions
        if files:
            for f in files:
                if f == "mempalace/mcp_server.py":
                    findings.append(
                        "Branch collision: 'mempalace/mcp_server.py' was decomposed into the 'mempalace/mcp_server/' package. "
                        "Please rebase your branch on latest 'develop' and target the relevant module under 'mempalace/mcp_server/'."
                    )
                elif f == "mempalace/cli.py":
                    findings.append(
                        "Branch collision: 'mempalace/cli.py' was decomposed into the 'mempalace/cli/' package. "
                        "Please rebase your branch on latest 'develop' and target the relevant module under 'mempalace/cli/'."
                    )

        if head_oid and py_files:
            # Audit exact file contents from git tree at head_oid
            for py_f in py_files:
                show_proc = subprocess.run(
                    ["git", "show", f"{head_oid}:{py_f}"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(self.repo_root),
                )
                if show_proc.returncode != 0:
                    continue  # File might have been deleted

                content = show_proc.stdout

                # 1. ruff check via stdin
                res_lint = subprocess.run(
                    [sys.executable, "-m", "ruff", "check", "--stdin-filename", py_f, "-"],
                    input=content,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(self.repo_root),
                )
                if res_lint.returncode != 0:
                    findings.append(f"Ruff lint failures on {py_f}:\n{res_lint.stdout.strip()}")

                # 2. ruff format --check via stdin
                res_fmt = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "ruff",
                        "format",
                        "--check",
                        "--stdin-filename",
                        py_f,
                        "-",
                    ],
                    input=content,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(self.repo_root),
                )
                if res_fmt.returncode != 0:
                    findings.append(f"Ruff format failure: {py_f} would be reformatted")
                    diff_proc = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "ruff",
                            "format",
                            "--diff",
                            "--stdin-filename",
                            py_f,
                            "-",
                        ],
                        input=content,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        cwd=str(self.repo_root),
                    )
                    if diff_proc.stdout:
                        format_diff += diff_proc.stdout + "\n"

            details["format_diff"] = format_diff
        else:
            existing_py_files = [f for f in py_files if (self.repo_root / f).is_file()]
            cmd_lint = [sys.executable, "-m", "ruff", "check"]
            if py_files:
                if not existing_py_files:
                    cmd_lint = None
                else:
                    cmd_lint.extend(existing_py_files)
            else:
                cmd_lint.append(".")

            if cmd_lint:
                res_lint = subprocess.run(
                    cmd_lint,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(self.repo_root),
                )
                if res_lint.returncode != 0:
                    findings.append(f"Ruff lint failures:\n{res_lint.stdout.strip()}")
                details["lint_exit"] = res_lint.returncode
            else:
                details["lint_exit"] = 0

            cmd_fmt = [sys.executable, "-m", "ruff", "format", "--check"]
            if py_files:
                if not existing_py_files:
                    cmd_fmt = None
                else:
                    cmd_fmt.extend(existing_py_files)
            else:
                cmd_fmt.append(".")

            if cmd_fmt:
                res_fmt = subprocess.run(
                    cmd_fmt,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(self.repo_root),
                )
                if res_fmt.returncode != 0:
                    findings.append(f"Ruff format failures:\n{res_fmt.stdout.strip()}")
                details["format_exit"] = res_fmt.returncode
            else:
                details["format_exit"] = 0

        passed = len(findings) == 0
        return AuditCheckResult(
            check_name="ruff",
            passed=passed,
            findings=findings,
            details=details,
        )
