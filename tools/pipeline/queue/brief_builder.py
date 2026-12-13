"""Brief Builder: constructs 60-second Maintainer Executive Briefs and manages READY_QUEUE.md."""

from __future__ import annotations

import datetime
from pathlib import Path

from tools.pipeline.core.models import ReadyQueueEntry

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
QUEUE_FILE = REPO_ROOT / "READY_QUEUE.md"


class BriefBuilder:
    """Generates concise maintainer executive briefs for the human-in-the-loop merge gate."""

    def __init__(self, queue_file: Path = QUEUE_FILE, repo: str = "MemPalace/mempalace"):
        self.queue_file = queue_file
        self.repo = repo

    def build_brief(self, entry: ReadyQueueEntry) -> str:
        """Format an individual executive brief for maintainer Igor."""
        now_str = entry.enqueued_at or datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        files_formatted = (
            "\n".join(f"- `{f}`" for f in entry.blast_radius)
            if entry.blast_radius
            else "- *(Clean / non-colliding)*"
        )
        pr_url = f"https://github.com/{self.repo}/pull/{entry.pr_id}"
        commit_short = entry.verified_commit[:7] if entry.verified_commit else ""
        commit_link = (
            f"[`{commit_short}`](https://github.com/{self.repo}/commit/{entry.verified_commit})"
            if len(entry.verified_commit) >= 7
            else f"`{commit_short}`"
        )
        clean_author = entry.author.lstrip("@")
        author_link = f"[@{clean_author}](https://github.com/{clean_author})"
        gates_str = (
            ", ".join(entry.gates_executed)
            if entry.gates_executed
            else "review-state, merge-state, checks"
        )

        if entry.verdict == "MERGE" or entry.verdict.value == "MERGE":
            merge_cmd = entry.merge_command or f"gh pr merge {entry.pr_id} --squash --delete-branch"
            return f"""### 🟢 [PR #{entry.pr_id}: {entry.title}]({pr_url})
* **PR Link**: [{pr_url}]({pr_url})
* **Author**: {author_link}
* **Branch**: `{entry.branch}` | **Commit**: {commit_link}
* **Gates Executed**: `{gates_str}`
* **Enqueued**: {now_str}

#### Intent vs Code Reality
{entry.summary}

#### Verification & Test Proof
{entry.test_proof}

#### Blast Radius ({len(entry.blast_radius)} files)
{files_formatted}

#### ⚡ 1-Click Maintainer Merge Command
```bash
{merge_cmd}
```
---
"""
        if entry.verdict == "FIX_FIRST" or entry.verdict.value == "FIX_FIRST":
            remediation = entry.remediation_draft or "Please reformat with `uv run ruff format`."
            reasons = (
                "\n".join(f"- {r}" for r in entry.blocking_reasons)
                if entry.blocking_reasons
                else "- Formatting/lint adjustments required."
            )
            return f"""### 🟡 [PR #{entry.pr_id}: {entry.title}]({pr_url})
* **PR Link**: [{pr_url}]({pr_url})
* **Author**: {author_link}
* **Branch**: `{entry.branch}` | **Commit**: {commit_link}
* **Gates Executed**: `{gates_str}`
* **Enqueued**: {now_str}

#### Deterministic Issue Detected
{reasons}

#### 💬 Ready-to-Post Contributor Feedback Draft
{remediation}

#### Blast Radius ({len(entry.blast_radius)} files)
{files_formatted}
---
"""
        reasons = (
            "\n".join(f"- {r}" for r in entry.blocking_reasons)
            if entry.blocking_reasons
            else "- Blocked or not ready."
        )
        unaddressed = ""
        if entry.unaddressed_items:
            unaddressed = "\n\n#### Unaddressed Maintainer Review Items\n" + "\n".join(
                f"- {item}" for item in entry.unaddressed_items
            )
        return f"""### 🔴 [PR #{entry.pr_id}: {entry.title}]({pr_url})
* **PR Link**: [{pr_url}]({pr_url})
* **Author**: {author_link}
* **Branch**: `{entry.branch}` | **Commit**: {commit_link}
* **Gates Executed**: `{gates_str}`
* **Enqueued**: {now_str}

#### Blocking Findings
{reasons}{unaddressed}

#### Blast Radius ({len(entry.blast_radius)} files)
{files_formatted}
---
"""

    def render_queue(self, entries: list[ReadyQueueEntry]) -> str:
        """Render complete READY_QUEUE.md file."""
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

        merge_entries = [e for e in entries if (e.verdict == "MERGE" or e.verdict.value == "MERGE")]
        fix_entries = [
            e for e in entries if (e.verdict == "FIX_FIRST" or e.verdict.value == "FIX_FIRST")
        ]
        blocked_entries = [e for e in entries if e not in merge_entries and e not in fix_entries]

        header = f"""# MemPalace Maintainer Ready Queue

> [!IMPORTANT]
> **Human-in-the-Loop Gate**: Autonomous agents never merge to `develop` directly.
> All PRs listed under **MERGE** have passed 100% of Stage A fast gates and Stage B content verifications on their audited head SHAs.
>
> **Queue Depth**: {len(merge_entries)} PR(s) ready for merge | {len(fix_entries)} fix first | {len(blocked_entries)} blocked/not ready
> **Last Synchronized**: {now_str}

---

"""
        if not entries:
            body = "*(No PRs currently pending maintainer review. All queues clear.)*\n"
        else:
            table_lines = [
                "## 📋 Quick Navigation & Review Links\n",
                "| Status | PR | Author | Title | Verified Commit | Action / 1-Click Merge |",
                "| :---: | :--- | :--- | :--- | :---: | :--- |",
            ]
            for e in entries:
                pr_url = f"https://github.com/{self.repo}/pull/{e.pr_id}"
                clean_auth = e.author.lstrip("@")
                auth_link = f"[@{clean_auth}](https://github.com/{clean_auth})"
                c_short = e.verified_commit[:7] if e.verified_commit else ""
                c_link = (
                    f"[`{c_short}`](https://github.com/{self.repo}/commit/{e.verified_commit})"
                    if len(e.verified_commit) >= 7
                    else f"`{c_short}`"
                )
                safe_title = e.title.replace("|", "\\|")
                is_merge = e.verdict == "MERGE" or e.verdict.value == "MERGE"
                is_fix = e.verdict == "FIX_FIRST" or e.verdict.value == "FIX_FIRST"

                badge = "🟢 MERGE" if is_merge else ("🟡 FIX FIRST" if is_fix else "🔴 BLOCKED")
                action_col = (
                    f"`{e.merge_command or f'gh pr merge {e.pr_id} --squash --delete-branch'}`"
                    if is_merge
                    else ("Post formatting diff" if is_fix else "Awaiting changes")
                )
                table_lines.append(
                    f"| {badge} | [**#{e.pr_id}**]({pr_url}) | {auth_link} | [{safe_title}]({pr_url}) | {c_link} | {action_col} |"
                )

            body_sections = ["\n".join(table_lines) + "\n\n---\n\n"]
            if merge_entries:
                body_sections.append(
                    "## 🟢 Merge-Ready Pull Requests\n\n"
                    + "\n".join(self.build_brief(e) for e in merge_entries)
                )
            if fix_entries:
                body_sections.append(
                    "## 🟡 Fix-First Pull Requests (Actionable Remediation)\n\n"
                    + "\n".join(self.build_brief(e) for e in fix_entries)
                )
            if blocked_entries:
                body_sections.append(
                    "## 🔴 Blocked & Not-Ready Pull Requests\n\n"
                    + "\n".join(self.build_brief(e) for e in blocked_entries)
                )

            body = "".join(body_sections)

        return header + body

    def save_queue(self, entries: list[ReadyQueueEntry]) -> None:
        """Write updated ready queue to READY_QUEUE.md."""
        content = self.render_queue(entries)
        self.queue_file.write_text(content, encoding="utf-8")
