"""Security & Supply Chain Auditor: evaluates PR diffs in read-only zero-execution isolation."""

from __future__ import annotations

import re
from typing import Optional

from tools.pipeline.core.models import AuditCheckResult

BIDI_CHARS = [
    "\u202a",
    "\u202b",
    "\u202c",
    "\u202d",
    "\u202e",
    "\u2066",
    "\u2067",
    "\u2068",
    "\u2069",
]

SUSPICIOUS_PATTERNS = [
    (
        r"(?i)ignore\s+(?:all\s+)?(?:prior|previous)\s+instructions",
        "Prompt injection pattern detected",
    ),
    (r"(?i)system\s+prompt\s*:", "Possible system prompt override attempt"),
    (
        r"(?i)eval\s*\(\s*(?:request|input|sys\.stdin|event)",
        "Dangerous eval() on unvalidated input",
    ),
    (r"(?i)os\.system\s*\(", "Raw os.system call (use subprocess without shell=True)"),
    (
        r"(?i)subprocess\.(?:run|Popen|call)\s*\([^)]*shell\s*=\s*True",
        "subprocess call with shell=True is forbidden",
    ),
    (r"(?i)curl\s+-[skSK]*\s*http[s]?://", "Unvetted curl command in diff"),
]


class SecurityAuditor:
    """Audits diffs for supply chain attacks, prompt injection, and dangerous execution."""

    def audit_diff(
        self, diff_text: str, modified_files: Optional[list[str]] = None
    ) -> AuditCheckResult:
        findings = []
        details: dict[str, list[str]] = {"bidi_occurrences": [], "suspicious_patterns": []}

        # 1. Trojan Source Check (Unicode Bidi)
        for char in BIDI_CHARS:
            if char in diff_text:
                findings.append(f"Trojan Source character detected: {repr(char)}")
                details["bidi_occurrences"].append(repr(char))

        # 2. Suspicious Patterns & Injections in Added Lines
        added_lines = [
            line[1:]
            for line in diff_text.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        for idx, line in enumerate(added_lines):
            for pat, desc in SUSPICIOUS_PATTERNS:
                if re.search(pat, line):
                    msg = f"{desc} on added line {idx + 1}: {line.strip()[:100]}"
                    findings.append(msg)
                    details["suspicious_patterns"].append(msg)

        # 3. Lockfile Tampering Check
        if modified_files:
            for f in modified_files:
                if f.endswith(("uv.lock", "Cargo.lock", "package-lock.json")):
                    # Flag lockfile changes for manual inspection if code didn't touch dependencies
                    if not any(
                        f.endswith(("pyproject.toml", "Cargo.toml", "package.json"))
                        for f in modified_files
                    ):
                        findings.append(
                            f"Lockfile {f} modified without corresponding manifest changes"
                        )

        passed = len(findings) == 0
        return AuditCheckResult(
            check_name="security",
            passed=passed,
            findings=findings,
            details=details,
        )
