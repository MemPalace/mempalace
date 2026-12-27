"""MemPalace Logstream event bus integration for team-of-teams coordination."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Any, Optional

from tools.pipeline.core.models import PRReviewAudit, ReadyQueueEntry, TriageDecision

logger = logging.getLogger("tools.pipeline.logstream")


class LogstreamBus:
    """Bus for posting events to MemPalace RFC 006 rooms and topic lanes."""

    def __init__(
        self,
        agent_id: Optional[str] = None,
        palace_dir: Optional[str] = None,
        dry_run: bool = False,
    ):
        self.agent_id = agent_id or os.environ.get(
            "MEMPALACE_PIPELINE_AGENT_ID", "pipeline:mempalace"
        )
        self.palace_dir = palace_dir
        self.dry_run = dry_run

    def append_event(
        self,
        event_type: str,
        stream: str,
        room: str,
        topic: str,
        body: str,
        to_agent: str = "*",
        correlation_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Append an event to the MemPalace logstream via CLI or direct append."""
        if self.dry_run:
            logger.info(
                "[DRY-RUN] Logstream append:\n  Type: %s | Room: %s | Topic: %s | To: %s\n  Body: %s",
                event_type,
                room,
                topic,
                to_agent,
                body[:120] + "..." if len(body) > 120 else body,
            )
            return True

        cmd = [
            "mempalace",
            "logstream",
            "append",
            "--from-agent",
            self.agent_id,
            "--to-agent",
            to_agent,
            "--type",
            event_type,
            "--stream",
            stream,
            "--room",
            room,
            "--topic",
            topic,
            "--body",
            body,
        ]
        if correlation_id:
            cmd.extend(["--correlation-id", correlation_id])
        if self.palace_dir:
            cmd.extend(["--palace", self.palace_dir])

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if proc.returncode != 0:
                logger.warning(
                    "Logstream append failed (exit %d): %s", proc.returncode, proc.stderr.strip()
                )
                return False
            return True
        except Exception as e:
            logger.warning("Logstream append exception: %s", e)
            return False

    def publish_triage_decision(self, decision: TriageDecision) -> bool:
        """Publish an elected or deduplicated issue to room=triage."""
        body = json.dumps(
            {
                "issue_id": decision.issue_id,
                "title": decision.title,
                "priority": decision.priority.value,
                "category": decision.category,
                "action": decision.action.value,
                "reason": decision.reason,
                "duplicate_of": decision.duplicate_of,
                "repro_test": decision.repro_test_path,
                "is_reproducible": decision.is_reproducible,
            },
            indent=2,
        )
        return self.append_event(
            event_type="issue.elected" if decision.action.value == "elect" else "issue.triaged",
            stream="project/mempalace",
            room="triage",
            topic=f"issue-{decision.issue_id}",
            body=body,
            correlation_id=f"issue_{decision.issue_id}",
        )

    def publish_review_verdict(self, audit: PRReviewAudit) -> bool:
        """Publish an audit verdict to room=reviews."""
        body = json.dumps(
            {
                "pr_id": audit.pr_id,
                "title": audit.title,
                "author": audit.author,
                "is_internal": audit.is_internal,
                "verdict": audit.verdict.value,
                "summary": audit.summary,
                "checks": {name: res.passed for name, res in audit.checks.items()},
            },
            indent=2,
        )
        return self.append_event(
            event_type="review.verdict",
            stream="project/mempalace",
            room="reviews",
            topic=f"pr-{audit.pr_id}",
            body=body,
            correlation_id=f"pr_{audit.pr_id}",
        )

    def publish_queue_entry(self, entry: ReadyQueueEntry) -> bool:
        """Publish a merge-ready PR to room=queue."""
        body = json.dumps(
            {
                "pr_id": entry.pr_id,
                "title": entry.title,
                "author": entry.author,
                "branch": entry.branch,
                "verified_commit": entry.verified_commit,
                "summary": entry.summary,
                "blast_radius": entry.blast_radius,
                "merge_command": entry.merge_command,
            },
            indent=2,
        )
        return self.append_event(
            event_type="queue.enqueued",
            stream="project/mempalace",
            room="queue",
            topic=f"pr-{entry.pr_id}",
            body=body,
            correlation_id=f"pr_{entry.pr_id}",
        )
