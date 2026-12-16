"""Core domain models for the MemPalace Team-of-Teams Multi-Agent Pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class Priority(str, Enum):
    P0 = "P0"  # Critical regression / data loss / security
    P1 = "P1"  # Core functional bug affecting normal workflows
    P2 = "P2"  # Edge case bug or popular enhancement
    P3 = "P3"  # Minor polish / nit / docs


class TriageAction(str, Enum):
    ELECT = "elect"
    FLAG_DUPLICATE = "flag_duplicate"
    NEED_INFO = "need_info"
    ALREADY_SOLVED = "already_solved"
    IGNORE = "ignore"


@dataclass
class TriageDecision:
    issue_id: int
    title: str
    author: str
    priority: Priority
    category: str
    action: TriageAction
    reason: str
    cluster_id: Optional[str] = None
    duplicate_of: Optional[int] = None
    repro_test_path: Optional[str] = None
    is_reproducible: Optional[bool] = None
    confidence: float = 1.0


@dataclass
class AuditCheckResult:
    check_name: str
    passed: bool
    findings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


class ReviewVerdict(str, Enum):
    MERGE = "MERGE"
    FIX_FIRST = "FIX_FIRST"
    NOT_READY = "NOT_READY"
    BLOCKED = "BLOCKED"
    PENDING = "PENDING"

    # Backward compatibility aliases
    APPROVE = "MERGE"
    REQUEST_CHANGES = "BLOCKED"
    AUTO_REMEDIATED = "FIX_FIRST"


@dataclass
class PRReviewAudit:
    pr_id: int
    title: str
    author: str
    head_ref: str
    base_ref: str
    is_internal: bool
    head_oid: str = ""
    checks: dict[str, AuditCheckResult] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    verdict: ReviewVerdict = ReviewVerdict.BLOCKED
    summary: str = ""
    remediation_patch: Optional[str] = None
    diff_suggestion: Optional[str] = None
    blocking_reasons: list[str] = field(default_factory=list)
    unaddressed_items: list[str] = field(default_factory=list)
    remediation_draft: str = ""
    gates_executed: list[str] = field(default_factory=list)
    gates_skipped: list[str] = field(default_factory=list)
    test_proof: str = ""


@dataclass
class ReadyQueueEntry:
    pr_id: int
    title: str
    author: str
    branch: str
    verified_commit: str
    summary: str
    test_proof: str
    blast_radius: list[str] = field(default_factory=list)
    merge_command: str = ""
    enqueued_at: str = ""
    verdict: ReviewVerdict = ReviewVerdict.MERGE
    blocking_reasons: list[str] = field(default_factory=list)
    unaddressed_items: list[str] = field(default_factory=list)
    remediation_draft: str = ""
    gates_executed: list[str] = field(default_factory=list)
    gates_skipped: list[str] = field(default_factory=list)


class RiskTier(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class GateStatus(str, Enum):
    CLEAN = "CLEAN"  # Track 1 bugfix/perf/test/docs candidate
    PRODUCT_QUEUE = "PRODUCT_QUEUE"  # Clean PR that adds features / public CLI/MCP/config surface
    GOVERNANCE_STANDALONE = "GOVERNANCE_STANDALONE"  # Release-prep / governance / workflow files
    CONFLICT = "CONFLICT"  # Merge conflict with base branch (Track 2 repair/port candidate)
    STATIC_FAIL = "STATIC_FAIL"  # Fails ruff, AST invariants, security, or version guard
    CHANGES_REQUESTED = "CHANGES_REQUESTED"  # Maintainer explicitly requested changes
    DRAFT = "DRAFT"  # Draft PR
    WRONG_BASE = "WRONG_BASE"  # Targets a base branch other than develop/main


class WaveTrack(str, Enum):
    TRACK1_CLEAN_PR = "track1_clean_pr"
    TRACK2_ISSUE_REPAIR = "track2_issue_repair"


@dataclass
class BacklogPR:
    number: int
    title: str
    body: str
    author: str
    author_name: str = ""
    author_email: str = ""
    head_ref: str = ""
    head_oid: str = ""
    base_ref: str = "develop"
    is_draft: bool = False
    mergeable: str = ""
    merge_state_status: str = ""
    review_decision: str = ""
    additions: int = 0
    deletions: int = 0
    changed_files_count: int = 0
    files: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    status_checks: list[dict[str, Any]] = field(default_factory=list)
    closing_issues: list[int] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


@dataclass
class BacklogIssue:
    number: int
    title: str
    body: str
    author: str
    labels: list[str] = field(default_factory=list)
    comments_count: int = 0
    linked_prs: list[int] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


@dataclass
class PRStaticAnalysis:
    pr_number: int
    head_oid: str
    develop_sha: str
    merge_tree_status: str  # "clean" | "conflict" | "missing_ref" | "error"
    merge_tree_oid: str = ""
    conflict_files: list[str] = field(default_factory=list)
    subsystem: str = "other"
    risk_tier: RiskTier = RiskTier.MEDIUM
    ruff_ok: bool = True
    ruff_findings: list[str] = field(default_factory=list)
    ast_ok: bool = True
    ast_findings: list[str] = field(default_factory=list)
    security_ok: bool = True
    security_findings: list[str] = field(default_factory=list)
    version_ok: bool = True
    impacted_tests: list[str] = field(default_factory=list)
    gate_status: GateStatus = GateStatus.CLEAN
    gate_reasons: list[str] = field(default_factory=list)


@dataclass
class TriageLinkResult:
    item_type: str  # "pr" | "issue"
    item_number: int
    subsystem: str = "other"
    linked_pr: Optional[int] = None
    linked_issue: Optional[int] = None
    duplicate_of: Optional[int] = None
    cluster_id: str = ""
    triage_verdict: str = "READY"  # READY | DUPLICATE | ALREADY_FIXED | NEEDS_REPAIR | ESCALATE_NEON | REJECT | NEEDS_INFO
    confidence: float = 0.0
    reason: str = ""
    target_files: list[str] = field(default_factory=list)
    rerank_candidates: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ContextBundle:
    item_type: str
    item_number: int
    title: str
    subsystem: str
    target_files: list[str] = field(default_factory=list)
    symbols: list[dict[str, Any]] = field(default_factory=list)
    callers: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    estimated_tokens: int = 0
    packed_prompt: str = ""


@dataclass
class WaveItem:
    item_type: str  # "pr" | "issue"
    number: int
    title: str
    author: str
    subsystem: str
    track: WaveTrack
    risk_tier: RiskTier = RiskTier.LOW
    files: list[str] = field(default_factory=list)
    impacted_tests: list[str] = field(default_factory=list)
    co_author: str = ""
    closes_issues: list[int] = field(default_factory=list)
    needs_neon: bool = False
    notes: str = ""


@dataclass
class SubsystemWave:
    wave_id: str
    subsystem: str
    track: WaveTrack
    target_branch: str = "develop"
    items: list[WaveItem] = field(default_factory=list)
    touched_files: list[str] = field(default_factory=list)
    impacted_tests: list[str] = field(default_factory=list)
    estimated_ci_minutes_saved: float = 0.0
    neon_review_required: bool = False
    pairwise_conflicts_avoided: int = 0
