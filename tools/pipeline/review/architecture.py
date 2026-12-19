"""Architectural & Invariant Guardian: validates MemPalace architectural rules."""

from __future__ import annotations

import re
from typing import Optional

from tools.pipeline.core.models import AuditCheckResult

INVARIANT_VIOLATIONS = [
    (
        r"(?i)\b(?:summarize|summarise|paraphrase|lossy_compress)\b.*drawer",
        "Verbatim invariant violated: memories must never be summarized or paraphrased",
    ),
    (
        r"(?i)\brequires?_api_key\b.*=.*True",
        "Local-First invariant violated: core memory operations must never require external API keys",
    ),
    (
        r"(?i)openai\.api_key\s*=",
        "Local-First invariant violated: direct OpenAI client dependency in core storage",
    ),
    (
        r"(?i)anthropic\.Anthropic\(",
        "Local-First invariant violated: direct Anthropic client dependency in core storage",
    ),
]


class ArchitectureGuardian:
    """Enforces non-negotiable MemPalace architectural principles."""

    def audit_code(
        self, diff_text: str, modified_files: Optional[list[str]] = None
    ) -> AuditCheckResult:
        findings = []
        details: dict[str, list[str]] = {"invariant_violations": []}

        added_lines = [
            line[1:]
            for line in diff_text.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        for idx, line in enumerate(added_lines):
            for pat, desc in INVARIANT_VIOLATIONS:
                if re.search(pat, line):
                    msg = f"{desc} (line {idx + 1}: {line.strip()[:80]})"
                    findings.append(msg)
                    details["invariant_violations"].append(msg)

        passed = len(findings) == 0
        return AuditCheckResult(
            check_name="architecture",
            passed=passed,
            findings=findings,
            details=details,
        )
