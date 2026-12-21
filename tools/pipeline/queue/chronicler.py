"""Durable Memory Chronicler: logs merge outcomes and contributor reputation into MemPalace."""

from __future__ import annotations

import logging
import subprocess

from tools.pipeline.core.models import ReadyQueueEntry

logger = logging.getLogger("tools.pipeline.chronicler")


class DurableMemoryChronicler:
    """Records durable merge decisions and KG contributor history in MemPalace."""

    def __init__(self, dry_run: bool = True):
        self.dry_run = dry_run

    def record_merge(self, entry: ReadyQueueEntry) -> bool:
        """Store merged PR decision in durable memory drawer and KG."""
        drawer_content = (
            f"PR #{entry.pr_id} merged into develop.\n"
            f"Author: {entry.author}\n"
            f"Branch: {entry.branch}\n"
            f"Summary: {entry.summary}\n"
            f"Blast radius: {', '.join(entry.blast_radius)}\n"
        )

        if self.dry_run:
            logger.info(
                "[DRY-RUN] Chronicling PR #%d to mempalace/pr-decisions:\n%s",
                entry.pr_id,
                drawer_content,
            )
            logger.info(
                "[DRY-RUN] Adding KG triple: contributor:%s -[authored_pr]-> pr:%d",
                entry.author,
                entry.pr_id,
            )
            return True

        # MemPalace CLI commands to file drawer and KG
        cmd_drawer = [
            "mempalace",
            "drawers",
            "add",
            "--wing",
            "mempalace",
            "--room",
            "pr-decisions",
            "--content",
            drawer_content,
        ]
        cmd_kg = [
            "mempalace",
            "kg",
            "add",
            f"contributor:{entry.author}",
            "authored_pr",
            f"pr:{entry.pr_id}",
        ]

        try:
            p1 = subprocess.run(cmd_drawer, capture_output=True, text=True)
            p2 = subprocess.run(cmd_kg, capture_output=True, text=True)
            return p1.returncode == 0 and p2.returncode == 0
        except Exception as e:
            logger.warning("Chronicler execution error: %s", e)
            return False
