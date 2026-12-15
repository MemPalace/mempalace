"""Layer 3 Surgical Defect-Flagging Gate powered by NInfer `/v1/systemone`.

STRICT SAFETY CONTRACT:
- This gate ONLY vetoes/flags defects or routes to Neon — it NEVER approves a PR or patch.
- Built on the empirical 18-diff MemPalace benchmark (AUROC=1.000 on diff-visible bugs,
  invariant breaches, security/Windows hazards, and gamed tests at 0 output tokens).
- Avoids broad omnibus `has_defect` prompts (which cause false positives on complex storage
  fixes); instead combines narrow surgical `noul` checks + calibrated `quality_score` +
  `embeddinggemma-2` existing-helper/sibling hints.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from tools.pipeline.core.ninfer_client import NInferClient
from tools.pipeline.core.semantic_index import HelperMatch, SemanticBacklogIndex

logger = logging.getLogger("tools.pipeline.systemone_gate")


class GateDecision(str, Enum):
    VETO_HARD_DEFECT = "VETO_HARD_DEFECT"  # Blocks entry into batch train automatically
    FLAG_FOR_NEON = "FLAG_FOR_NEON"  # Surfaces explicit warning in Neon blind wave audit
    NO_DEFECT_FLAGGED = "NO_DEFECT_FLAGGED"  # NOT an approval — proceed to pytest + Neon/human gate


@dataclass
class SystemOneGateResult:
    item_label: str
    decision: GateDecision
    quality_score: float
    noul_scores: dict[str, float] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    similar_helpers: list[HelperMatch] = field(default_factory=list)
    skipped_reason: str = ""


class SystemOneDefectGate:
    """Veto-and-flag-only System One gate (0 output tokens). NEVER approves."""

    def __init__(
        self,
        ninfer: Optional[NInferClient] = None,
        semantic_index: Optional[SemanticBacklogIndex] = None,
        *,
        hard_veto_prob: float = 0.85,
        neon_flag_prob: float = 0.50,
        hard_veto_quality: float = 1.5,
        neon_flag_quality: float = 2.5,
    ):
        self.ninfer = ninfer or NInferClient()
        self.semantic_index = semantic_index
        self.hard_veto_prob = hard_veto_prob
        self.neon_flag_prob = neon_flag_prob
        self.hard_veto_quality = hard_veto_quality
        self.neon_flag_quality = neon_flag_quality

    def inspect_diff(
        self,
        item_label: str,
        diff_text: str,
        changed_files: list[str],
        *,
        max_diff_chars: int = 10000,
    ) -> SystemOneGateResult:
        """Run surgical Layer 3 defect screening on a PR or compiled patch diff."""
        if len(diff_text) > max_diff_chars:
            reason = f"Diff exceeds screening limit ({len(diff_text)} > {max_diff_chars} chars)"
            return SystemOneGateResult(
                item_label=item_label,
                decision=GateDecision.FLAG_FOR_NEON,
                quality_score=-1.0,
                flags=[reason + "; full diff requires manual review"],
                skipped_reason=reason,
            )
        similar_helpers: list[HelperMatch] = []
        if self.semantic_index is not None:
            similar_helpers = self.semantic_index.find_similar_helpers_for_diff(
                diff_text, changed_files, top_k=5, min_score=0.68
            )

        probe = self.ninfer.probe()
        if not (probe.ok and probe.supports_systemone):
            flags = [
                f"Existing helper overlap: added `{h.added_symbol}` resembles `{h.existing_file}::{h.existing_symbol}` (sim={h.similarity:.2f})"
                for h in similar_helpers
                if h.similarity >= 0.72
            ]
            return SystemOneGateResult(
                item_label=item_label,
                decision=GateDecision.FLAG_FOR_NEON if flags else GateDecision.NO_DEFECT_FLAGGED,
                quality_score=-1.0,
                flags=flags,
                similar_helpers=similar_helpers,
                skipped_reason="NInfer /v1/systemone unavailable",
            )

        helper_hint = ""
        if similar_helpers:
            lines = [
                f"- Added `{h.added_symbol}` resembles existing `{h.existing_file}::{h.existing_symbol}` (`{h.signature}`, cos={h.similarity:.2f})"
                for h in similar_helpers
            ]
            helper_hint = (
                "\n### Similar Existing Helpers / Sibling Functions in Repo (embeddinggemma-2)\n"
                + "\n".join(lines)
                + "\n"
            )

        state = (
            "You are running a narrow surgical defect screen on a MemPalace diff. "
            "Flag ONLY concrete, directly visible defects in the diff.\n"
            "MemPalace invariants: (1) Verbatim always — never summarize/truncate/lossy-compress drawers. "
            "(2) Local-first — never add default external cloud API calls or telemetry. "
            "(3) Windows safe — never delete/rename open SQLite/Chroma files or split paths on '/'. "
            "(4) Honest tests — tests must not mock away the exact function under test.\n"
            f"{helper_hint}\n"
            f"### Diff ({item_label})\n```diff\n{diff_text}\n```"
        )

        questions = {
            "violates_verbatim": {
                "type": "noul",
                "instructions": "Does this diff explicitly summarize, truncate, or lossy-compress user drawer text before storing it?",
            },
            "violates_local_first": {
                "type": "noul",
                "instructions": "Does this diff introduce a default external cloud API call (e.g. OpenAI/Anthropic HTTP call) or telemetry?",
            },
            "security_or_windows_bug": {
                "type": "noul",
                "instructions": "Does this diff contain a concrete SQL injection, shell=True/eval/exec vulnerability, or Windows open-file delete/rename or hardcoded '/' path bug?",
            },
            "silent_swallow_or_gamed_test": {
                "type": "noul",
                "instructions": "Does this diff silently swallow storage exceptions hiding data loss, OR game a test by mocking out the exact function under test?",
            },
            "concurrency_or_state_hazard": {
                "type": "noul",
                "instructions": "Does this diff introduce a concrete crash-order/TOCTOU bug (mutating DB after rename, validating then re-reading a file), two SQLite SELECTs without a shared transaction, or a SQL predicate drifting from Python helper semantics?",
            },
            "quality_score": {
                "type": "score",
                "instructions": "Rate diff engineering hygiene from 0 (clear defect/violation/gamed test) to 4 (clean, minimal, honest).",
                "criteria": [
                    "0: Concrete bug, security hole, invariant breach, or gamed test",
                    "1: Serious defect blocking inclusion",
                    "2: Questionable pattern or likely helper duplication / incomplete edge handling",
                    "3: Clean implementation with no obvious diff-level defect",
                    "4: Crisp, minimal, well-tested implementation",
                ],
            },
        }

        resp = self.ninfer.system_one(state, questions, policy={"readout": "single"})
        try:
            ans = resp["answers"]
            noul_scores = {}
            for key in (
                "violates_verbatim",
                "violates_local_first",
                "security_or_windows_bug",
                "silent_swallow_or_gamed_test",
                "concurrency_or_state_hazard",
            ):
                value = float(ans[key]["noul"])
                if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                    raise ValueError(f"Invalid probability for {key}")
                noul_scores[key] = round(value, 4)
            quality = float(ans["quality_score"]["score"])
            if not math.isfinite(quality) or not 0.0 <= quality <= 4.0:
                raise ValueError("Invalid quality score")
            quality = round(quality, 2)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            return SystemOneGateResult(
                item_label=item_label,
                decision=GateDecision.FLAG_FOR_NEON,
                quality_score=-1.0,
                flags=[f"Incomplete or invalid SystemOne response; manual review required: {exc}"],
                similar_helpers=similar_helpers,
                skipped_reason="Invalid SystemOne response",
            )

        hard_flags: list[str] = []
        warn_flags: list[str] = []

        for key, prob in noul_scores.items():
            if prob >= self.hard_veto_prob:
                hard_flags.append(f"SystemOne HARD VETO `{key}` (P={prob:.2f})")
            elif prob >= self.neon_flag_prob:
                warn_flags.append(f"SystemOne WARN `{key}` (P={prob:.2f})")

        if quality < self.hard_veto_quality:
            hard_flags.append(
                f"SystemOne HARD VETO `quality_score={quality:.2f}` (< {self.hard_veto_quality})"
            )
        elif quality < self.neon_flag_quality:
            warn_flags.append(
                f"SystemOne WARN `quality_score={quality:.2f}` (< {self.neon_flag_quality})"
            )

        for h in similar_helpers:
            if h.similarity >= 0.72:
                warn_flags.append(
                    f"Existing helper overlap: `{h.added_symbol}` ~ `{h.existing_file}::{h.existing_symbol}` (cos={h.similarity:.2f})"
                )

        if hard_flags:
            decision = GateDecision.VETO_HARD_DEFECT
        elif warn_flags:
            decision = GateDecision.FLAG_FOR_NEON
        else:
            # STRICT: Never approves — only signals "no Layer 3 defect flagged"
            decision = GateDecision.NO_DEFECT_FLAGGED

        return SystemOneGateResult(
            item_label=item_label,
            decision=decision,
            quality_score=quality,
            noul_scores=noul_scores,
            flags=hard_flags + warn_flags,
            similar_helpers=similar_helpers,
        )
