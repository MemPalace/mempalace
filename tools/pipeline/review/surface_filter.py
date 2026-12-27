"""Deterministic 0-token Public-Surface & Governance Filter for MemPalace PRs.

Enforces the maintainer policy that Track 1 batch trains accept ONLY bug fixes,
performance improvements, tests, and routine doc fixes. PRs that expand the public
product contract or touch release/governance files are routed cleanly to dedicated
Maintainer Product / Governance queues instead of being auto-batched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

GOVERNANCE_EXACT_FILES = {
    "CHANGELOG.md",
    "ROADMAP.md",
    "docs/RELEASING.md",
    "CLAUDE.md",
    "MISSION.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
}

GOVERNANCE_PREFIXES = (".github/workflows/",)

FEAT_TITLE_RE = re.compile(r"^\s*feat(?:\([^)]*\))?!?:\s*", re.IGNORECASE)
CLI_FLAG_ADD_RE = re.compile(r"\.(?:add_argument|add_parser)\s*\(")
MCP_TOOL_SCHEMA_RE = re.compile(r"""["']name["']\s*:\s*["']mempalace_""")
CONFIG_KEY_ADD_RE = re.compile(
    r"""^\s*(?:def\s+\w+\(self|["'][a-z][a-z0-9_]+["']\s*:|self\.[a-z][a-z0-9_]+\s*=)"""
)
EXTERNAL_GH_LINK_RE = re.compile(
    r"https?://github\.com/(?!MemPalace/)[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+",
    re.IGNORECASE,
)


@dataclass
class SurfaceAuditResult:
    route: str  # "BATCH_ELIGIBLE" | "PRODUCT_QUEUE" | "GOVERNANCE_STANDALONE"
    reasons: list[str] = field(default_factory=list)


class PublicSurfaceRouter:
    """Zero-token classifier separating bugfixes from features, public-API changes, and governance."""

    def classify(
        self,
        title: str,
        files: list[str],
        diff_text: str = "",
    ) -> SurfaceAuditResult:
        norm_files = [f.replace("\\", "/") for f in files]
        gov_reasons: list[str] = []
        prod_reasons: list[str] = []

        # 1. Release-prep & governance files (always standalone)
        for f in norm_files:
            if f in GOVERNANCE_EXACT_FILES or f.startswith(GOVERNANCE_PREFIXES):
                gov_reasons.append(f"Touches governance/release file `{f}`")

        # 2. Conventional commit `feat:` title
        if FEAT_TITLE_RE.match(title or ""):
            prod_reasons.append("Feature PR (`feat:` title) — requires product sign-off")

        # 3. Executable shell scripts inside docs/ or examples/
        for f in norm_files:
            if f.startswith(("docs/", "examples/")) and f.endswith((".sh", ".ps1", ".bat")):
                prod_reasons.append(f"Adds executable script `{f}` inside docs/examples")

        # 4. Diff-level public surface expansion checks (parsed per file from unified diff)
        if diff_text:
            current_file = ""
            is_new_file = False
            for line in diff_text.splitlines():
                if line.startswith("--- "):
                    is_new_file = line.strip() == "--- /dev/null"
                    continue
                if line.startswith("+++ b/"):
                    current_file = line[6:].strip().replace("\\", "/")
                    if (
                        is_new_file
                        and current_file.startswith("hooks/")
                        and current_file.endswith((".sh", ".ps1", ".bat"))
                    ):
                        msg = f"Adds new executable hook script `{current_file}`"
                        if msg not in prod_reasons:
                            prod_reasons.append(msg)
                    continue
                if not line.startswith("+") or line.startswith("+++"):
                    continue
                added = line[1:]

                if current_file.startswith("mempalace/cli/") and CLI_FLAG_ADD_RE.search(added):
                    msg = f"Adds CLI argument/subcommand in `{current_file}`"
                    if msg not in prod_reasons:
                        prod_reasons.append(msg)

                if current_file == "mempalace/mcp_server/schemas.py" and MCP_TOOL_SCHEMA_RE.search(
                    added
                ):
                    msg = "Adds/modifies MCP tool schema in `mempalace/mcp_server/schemas.py`"
                    if msg not in prod_reasons:
                        prod_reasons.append(msg)

                if current_file == "mempalace/cli/_hub.py" and "return False" in added:
                    msg = "Adds HTTP Hub forwarding bypass (`return False`) in `mempalace/cli/_hub.py`"
                    if msg not in prod_reasons:
                        prod_reasons.append(msg)

                if current_file == "mempalace/config.py" and CONFIG_KEY_ADD_RE.search(added):
                    msg = "Expands configuration schema/keys in `mempalace/config.py`"
                    if msg not in prod_reasons:
                        prod_reasons.append(msg)

                if current_file.startswith("website/guide/") and EXTERNAL_GH_LINK_RE.search(added):
                    msg = f"Adds third-party GitHub repo link in official guide `{current_file}`"
                    if msg not in prod_reasons:
                        prod_reasons.append(msg)

        if prod_reasons:
            return SurfaceAuditResult(route="PRODUCT_QUEUE", reasons=prod_reasons + gov_reasons)
        if gov_reasons:
            return SurfaceAuditResult(route="GOVERNANCE_STANDALONE", reasons=gov_reasons)
        return SurfaceAuditResult(route="BATCH_ELIGIBLE", reasons=[])
