"""Community Feedback Synthesizer: crafts constructive, polite GitHub reviews for community PRs."""

from __future__ import annotations

from tools.pipeline.core.models import PRReviewAudit


class CommunityFeedbackSynthesizer:
    """Formats review panel findings into structured, respectful GitHub PR feedback."""

    def format_review_body(self, audit: PRReviewAudit) -> str:
        """Generate markdown review body for community contributors."""
        lines = [
            f"### MemPalace Multi-Agent Review Panel: PR #{audit.pr_id}",
            "",
            f"Thank you @{audit.author} for contributing to MemPalace! Our automated audit panel has reviewed your pull request against our repository invariants and test suites.",
            "",
            "#### Audit Results Summary",
            "",
            "| Auditor / Gate | Status | Details |",
            "| :--- | :---: | :--- |",
        ]

        for name, check in audit.checks.items():
            status_badge = "✅ Passed" if check.passed else "❌ Action Required"
            finding_summary = (
                "All checks clean" if check.passed else f"{len(check.findings)} issue(s) detected"
            )
            lines.append(
                f"| **{name.replace('_', ' ').title()}** | {status_badge} | {finding_summary} |"
            )

        lines.append("")

        failed_checks = [c for c in audit.checks.values() if not c.passed]
        if failed_checks:
            lines.append("#### Findings & Next Steps")
            lines.append("")
            for check in failed_checks:
                lines.append(f"**{check.check_name.replace('_', ' ').title()}**:")
                for finding in check.findings:
                    lines.append(f"- {finding}")
                lines.append("")

            if audit.diff_suggestion:
                lines.append("#### Suggested Fix")
                lines.append("```diff")
                lines.append(audit.diff_suggestion.strip())
                lines.append("```")
                lines.append("")

            lines.append(
                "> Once you update your branch with these adjustments, our review panel will automatically re-evaluate."
            )
        else:
            lines.append(
                "🎉 **All audits passed!** This PR complies with MemPalace architecture invariants, security rules, and code standards. Enqueuing for maintainer final review."
            )

        return "\n".join(lines)
