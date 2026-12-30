"""Triage Coordinator: evaluates backlog issues, scores priority, and elects tasks."""

from __future__ import annotations

import logging
from typing import Any, Optional

from tools.pipeline.core.github_client import GitHubClient
from tools.pipeline.core.logstream_bus import LogstreamBus
from tools.pipeline.core.models import Priority, TriageAction, TriageDecision
from tools.pipeline.triage.duplicate_scout import DuplicateScout
from tools.pipeline.triage.reproducer import Reproducer

logger = logging.getLogger("tools.pipeline.coordinator")


class TriageCoordinator:
    """Orchestrates issue triage, deduplication, and election into the delegation pipeline."""

    def __init__(
        self,
        github_client: Optional[GitHubClient] = None,
        logstream_bus: Optional[LogstreamBus] = None,
        duplicate_scout: Optional[DuplicateScout] = None,
        reproducer: Optional[Reproducer] = None,
    ):
        self.github = github_client or GitHubClient()
        self.logstream = logstream_bus or LogstreamBus()
        self.scout = duplicate_scout or DuplicateScout()
        self.reproducer = reproducer or Reproducer()

    def score_issue(self, issue: dict[str, Any]) -> TriageDecision:
        """Evaluate a single issue and produce a TriageDecision."""
        issue_id = issue["number"]
        title = issue.get("title", "")
        body = issue.get("body", "") or ""
        author = issue.get("author", {}).get("login", "unknown")
        labels = [lbl.get("name", "").lower() for lbl in issue.get("labels", [])]

        # 1. Determine Category
        category = "bug"
        if any(w in title.lower() or w in labels for w in ["enhancement", "feature", "idea"]):
            category = "enhancement"
        elif any(w in title.lower() or w in labels for w in ["doc", "docs", "readme"]):
            category = "documentation"
        elif any(w in title.lower() or w in labels for w in ["question", "help", "support"]):
            category = "question"

        # 2. Priority Scoring
        priority = Priority.P2
        text_lower = f"{title} {body}".lower()
        if any(
            w in text_lower
            for w in ["corrupt", "loss", "crash", "segfault", "security", "vulnerability"]
        ):
            priority = Priority.P0
        elif category == "bug" and any(
            w in text_lower for w in ["fail", "error", "deadlock", "lock", "broken"]
        ):
            priority = Priority.P1
        elif category in ["documentation", "question"]:
            priority = Priority.P3

        # 3. Cluster & Duplicate Scout Check
        cluster_id = self.scout.identify_cluster(title, body)
        duplicates = self.scout.find_potential_duplicates(issue_id, title, body, threshold=0.55)

        action = TriageAction.ELECT
        duplicate_of = None
        reason = f"Prioritized as {priority.value} {category}"

        if duplicates:
            duplicate_of = duplicates[0][0]
            action = TriageAction.FLAG_DUPLICATE
            reason = f"Duplicate of older Issue #{duplicate_of} (similarity: {duplicates[0][1]})"
        elif len(body.strip()) < 40 and not any(
            w in body.lower() for w in ["traceback", "error", "steps"]
        ):
            action = TriageAction.NEED_INFO
            reason = "Issue description is underspecified; reproduction steps missing"
        elif cluster_id:
            reason += f" [Belongs to cluster: {cluster_id}]"

        return TriageDecision(
            issue_id=issue_id,
            title=title,
            author=author,
            priority=priority,
            category=category,
            action=action,
            reason=reason,
            cluster_id=cluster_id,
            duplicate_of=duplicate_of,
        )

    def triage_batch(self, limit: int = 5) -> list[TriageDecision]:
        """Fetch open issues, score them, and publish elected issues to logstream."""
        issues = self.github.get_open_issues(limit=limit)
        self.scout.set_issues_pool(issues)

        decisions = []
        for issue in issues:
            decision = self.score_issue(issue)
            decisions.append(decision)
            self.logstream.publish_triage_decision(decision)
            logger.info(
                "Triaged Issue #%d [%s]: %s -> %s (%s)",
                decision.issue_id,
                decision.priority.value,
                decision.title,
                decision.action.value,
                decision.reason,
            )

        return decisions
